# SPDX-License-Identifier: MIT
"""Plygon Substance 3D Painter MCP listener.

Runs inside Substance 3D Painter. Painter loads this file from the user
python/plugins folder when the plugin is enabled, or from python/startup at
launch. start_plugin() and close_plugin() are the names Painter calls.

Accept runs on a background thread. substance_painter calls run on the Qt
UI thread from a QTimer started in start_plugin(). Painter does not document
a scripted undo call. Layer edits are grouped with ScopedModification so the
user can undo that group in the Painter history.
"""

from __future__ import annotations

import errno
import inspect
import io
import json
import os
import queue
import re
import socket
import sys
import tempfile
import threading
import traceback
import uuid
from contextlib import redirect_stdout

__version__ = "0.2.4"
ADDON_PROTOCOL_VERSION = 1
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9881
# Layer stack editing shipped in Painter 10.0.0 (API 0.3.0).
MINIMUM_VERSION = (10, 0, 0)
# Qt6 / PySide6 shipped in Painter 10.1.0.
QT6_VERSION = (10, 1, 0)
UI_TIMER_MS = 50
MAX_BUFFER_BYTES = 4 * 1024 * 1024
MAX_EXECUTE_STDOUT_BYTES = 256 * 1024
MAX_PENDING_COMMANDS = 128
MAX_COMMANDS_PER_TICK = 1
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_EVENTS = 32

_server = None
_MALFORMED_JSON = object()
_HTTP_REQUEST_LINE = re.compile(
    rb"^\s*(GET|POST|PUT|DELETE|HEAD|OPTIONS|PATCH|CONNECT|TRACE) \S+ HTTP/"
)
_HTTP_METHODS = (
    b"GET",
    b"POST",
    b"PUT",
    b"DELETE",
    b"HEAD",
    b"OPTIONS",
    b"PATCH",
    b"CONNECT",
    b"TRACE",
)
_HTTP_GUARD_BYTES = 8192
_HTTP_WS = b" \t\n\r\f\v"


def _has_complete_json_frame(buffer: bytes) -> bool:
    """True when *buffer* already holds one protocol JSON value."""
    try:
        text = buffer.decode("utf-8")
    except UnicodeDecodeError:
        return False
    start = 0
    length = len(text)
    while start < length and text[start].isspace():
        start += 1
    if start >= length:
        return False
    try:
        _obj, end = json.JSONDecoder().raw_decode(text, start)
    except json.JSONDecodeError:
        return False
    return end > start


def _http_prefix_can_match(buffer: bytes) -> bool:
    """True if later bytes could still make _HTTP_REQUEST_LINE match."""
    index = 0
    length = len(buffer)
    while index < length and buffer[index] in _HTTP_WS:
        index += 1
    if index == length:
        return True

    method_start = index
    while index < length and buffer[index] not in _HTTP_WS:
        index += 1
    method = buffer[method_start:index]
    if index == length:
        return any(name.startswith(method) for name in _HTTP_METHODS)
    if method not in _HTTP_METHODS or buffer[index] != ord(" "):
        return False

    index += 1
    if index == length:
        return True
    if buffer[index] in _HTTP_WS:
        return False
    while index < length and buffer[index] not in _HTTP_WS:
        index += 1
    if index == length:
        return True
    if buffer[index] != ord(" "):
        return False

    index += 1
    tail = buffer[index:]
    return b"HTTP/".startswith(tail) or tail.startswith(b"HTTP/")


def _http_request_decision(buffer: bytes):
    """Return True to reject HTTP, False to parse, or None to keep reading."""
    if _HTTP_REQUEST_LINE.match(buffer):
        return True
    if _has_complete_json_frame(buffer):
        return False
    if not _http_prefix_can_match(buffer):
        return False
    if len(buffer) >= _HTTP_GUARD_BYTES:
        return True
    return None


def _encode_message(obj) -> bytes:
    return (json.dumps(obj, default=str) + "\n").encode("utf-8")


def _extract_json_objects(buffer: bytes):
    """Split concatenated JSON values. Agents often send two commands in one packet."""
    objects = []
    try:
        text = buffer.decode("utf-8")
    except UnicodeDecodeError:
        return objects, buffer
    decoder = json.JSONDecoder()
    idx = 0
    length = len(text)
    while idx < length:
        while idx < length and text[idx].isspace():
            idx += 1
        if idx >= length:
            return objects, b""
        try:
            obj, end = decoder.raw_decode(text, idx)
        except json.JSONDecodeError:
            newline = text.find("\n", idx)
            if newline < 0:
                break
            objects.append(_MALFORMED_JSON)
            idx = newline + 1
            continue
        if end <= idx:
            break
        objects.append(obj)
        idx = end
    return objects, text[idx:].encode("utf-8")


def _configure_listener_socket(sock: socket.socket) -> None:
    """Apply listen-socket options for an exclusive DCC listener.

    POSIX SO_REUSEADDR lets a restarted listener take a port that is still in
    TIME_WAIT. Two active listeners still cannot share that port.
    Windows SO_REUSEADDR allows a second process to bind the same port, so
    use SO_EXCLUSIVEADDRUSE and leave SO_REUSEADDR unset.
    """
    if sys.platform == "win32":
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        return
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)


def _address_in_use(exc: BaseException) -> bool:
    """True for POSIX EADDRINUSE and Windows WSAEADDRINUSE (10048)."""
    if not isinstance(exc, OSError):
        return False
    wsa_addr_in_use = 10048
    if exc.errno in (errno.EADDRINUSE, wsa_addr_in_use):
        return True
    return getattr(exc, "winerror", None) in (errno.EADDRINUSE, wsa_addr_in_use)


def _port_in_use_message(host: str, port: int) -> str:
    return (
        f"Port {port} is already in use on {host}. "
        "Stop the other listener, or choose a free port and set "
        "SUBSTANCE_PAINTER_PORT to the same value on Painter and on the MCP client."
    )


def _report_start_failure(server, exc: BaseException) -> None:
    if _address_in_use(exc):
        server.start_failure = _port_in_use_message(server.host, server.port)
        print(f"PlygonMCP: {server.start_failure}")
        return
    print(f"PlygonMCP: failed to start: {exc}")


def _truncate_stdout(text: str, limit: int = MAX_EXECUTE_STDOUT_BYTES) -> str:
    """Keep captured stdout inside the TCP frame limit.

    ``limit`` is a UTF-8 byte budget. When the capture is longer, the result
    ends with a newline and ``…[truncated N bytes]``, where N is how many
    bytes were removed.
    """
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    kept = raw[:limit].decode("utf-8", errors="ignore")
    dropped = len(raw) - len(kept.encode("utf-8"))
    return f"{kept}\n…[truncated {dropped} bytes]"


def _painter_module():
    import substance_painter

    return substance_painter


def _version_tuple(painter) -> tuple:
    application = getattr(painter, "application", None)
    getter = getattr(application, "version_info", None)
    if not callable(getter):
        return tuple()
    value = getter()
    if not isinstance(value, (tuple, list)):
        return tuple()
    numbers = []
    for item in list(value)[:3]:
        numbers.append(int(item))
    while len(numbers) < 3:
        numbers.append(0)
    return tuple(numbers)


def _load_qt(version: tuple):
    """Painter 10.1 moved plugins from PySide2 to PySide6."""
    if version >= QT6_VERSION:
        try:
            from PySide6 import QtCore

            return QtCore
        except ImportError:
            from PySide2 import QtCore

            return QtCore
    from PySide2 import QtCore

    return QtCore


def _call_or_value(obj, name, default=None):
    if obj is None:
        return default
    value = getattr(obj, name, None)
    if callable(value):
        try:
            return value()
        except TypeError:
            return value
    if value is None:
        return default
    return value


def _enum_name(value) -> str:
    name = getattr(value, "name", None)
    if isinstance(name, str):
        return name
    return "" if value is None else str(value)


class PainterMCPServer:
    """Accept JSON commands over TCP and run them on the Painter UI thread."""

    def __init__(self, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT):
        self.host = "127.0.0.1" if host in {"localhost", "::1", ""} else host
        self.port = port
        self.running = False
        self.socket = None
        self.server_thread = None
        self.start_failure: str | None = None
        self.command_queue: queue.Queue = queue.Queue(maxsize=MAX_PENDING_COMMANDS)
        self._clients = set()
        self._clients_lock = threading.Lock()
        self._stop_entered = False
        self._timer = None
        self._events = []
        self._version = tuple()

    def start(self) -> bool:
        self._stop_entered = False
        self.start_failure = None
        if self.host != "127.0.0.1":
            print(
                f"PlygonMCP: refusing to bind {self.host}. "
                "The listener only binds 127.0.0.1."
            )
            return False
        if self.running:
            print(f"PlygonMCP: server already running on {self.host}:{self.port}")
            return True

        try:
            painter = _painter_module()
        except ImportError:
            self.start_failure = (
                "plygon_substance_painter_mcp.py must run inside Substance 3D Painter "
                "(substance_painter module required)."
            )
            print(f"PlygonMCP: {self.start_failure}")
            return False

        self._version = _version_tuple(painter)
        if self._version and self._version < MINIMUM_VERSION:
            self.start_failure = (
                "Substance 3D Painter 10.0 or newer is required "
                f"(found {self._version[0]}.{self._version[1]}.{self._version[2]}). "
                "The layer stack API arrived in 10.0.0."
            )
            print(f"PlygonMCP: {self.start_failure}")
            return False
        if not self._version:
            self.start_failure = (
                "substance_painter.application.version_info() is missing. "
                "Substance 3D Painter 10.0 or newer is required."
            )
            print(f"PlygonMCP: {self.start_failure}")
            return False

        try:
            qt_core = _load_qt(self._version)
        except ImportError as exc:
            self.start_failure = f"PySide is not available inside Painter: {exc}"
            print(f"PlygonMCP: {self.start_failure}")
            return False

        try:
            self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            _configure_listener_socket(self.socket)
            self.socket.bind((self.host, self.port))
            self.socket.listen(5)
            bound_port = self.socket.getsockname()[1]
            if self.port == 0:
                self.port = bound_port
            self.running = True
            self.server_thread = threading.Thread(target=self._server_loop, daemon=True)
            self.server_thread.start()
            parent = None
            ui = getattr(painter, "ui", None)
            getter = getattr(ui, "get_main_window", None)
            if callable(getter):
                try:
                    parent = getter()
                except Exception:
                    parent = None
            self._timer = qt_core.QTimer(parent)
            self._timer.setInterval(UI_TIMER_MS)
            self._timer.timeout.connect(self._drain_command_queue)
            self._timer.start()
            self._subscribe_events(painter)
            message = f"PlygonMCP: listening on {self.host}:{self.port}"
            print(message)
            logger = getattr(painter, "logging", None)
            info = getattr(logger, "info", None)
            if callable(info):
                try:
                    info(message)
                except Exception:
                    pass
            return True
        except Exception as exc:
            _report_start_failure(self, exc)
            self.stop()
            return False

    def stop(self):
        if self._stop_entered:
            return
        self._stop_entered = True
        self.running = False
        if self._timer is not None:
            try:
                self._timer.stop()
            except Exception:
                pass
            self._timer = None
        if self.socket:
            try:
                self.socket.close()
            except Exception:
                pass
            self.socket = None
        with self._clients_lock:
            clients = list(self._clients)
            self._clients.clear()
        for client in clients:
            try:
                client.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                client.close()
            except Exception:
                pass
        while True:
            try:
                self.command_queue.get_nowait()
            except queue.Empty:
                break
        if self.server_thread and self.server_thread.is_alive():
            if threading.current_thread() is not self.server_thread:
                self.server_thread.join(timeout=1.0)
        self.server_thread = None
        print("PlygonMCP: server stopped")

    def _subscribe_events(self, painter):
        event = getattr(painter, "event", None)
        dispatcher = getattr(event, "DISPATCHER", None)
        connect = getattr(dispatcher, "connect", None)
        if not callable(connect):
            return
        for name in (
            "ProjectOpened",
            "ProjectCreated",
            "ProjectSaved",
            "ExportTexturesEnded",
            "BakingProcessEnded",
        ):
            event_type = getattr(event, name, None)
            if event_type is None:
                continue

            def _handler(payload, event_name=name):
                detail = str(payload)
                if len(detail) > 500:
                    detail = detail[:500]
                self._events.append({"event": event_name, "detail": detail})
                del self._events[:-MAX_EVENTS]

            try:
                connect(event_type, _handler)
            except Exception as exc:
                print(f"PlygonMCP: could not subscribe to {name}: {exc}")

    def _server_loop(self):
        self.socket.settimeout(1.0)
        while self.running:
            try:
                try:
                    client, address = self.socket.accept()
                    print(f"PlygonMCP: client connected {address}")
                    worker = threading.Thread(
                        target=self._handle_client, args=(client,), daemon=True
                    )
                    worker.start()
                except socket.timeout:
                    continue
                except Exception as exc:
                    if not self.running:
                        break
                    print(f"PlygonMCP: accept error: {exc}")
            except Exception as exc:
                print(f"PlygonMCP: server loop error: {exc}")
                if not self.running:
                    break

    def _drain_command_queue(self):
        """Run at most one queued command. QTimer calls this on the UI thread."""
        if not self.running:
            return
        processed = 0
        while processed < MAX_COMMANDS_PER_TICK:
            try:
                command, client, client_closed, protocol_error = self.command_queue.get_nowait()
            except queue.Empty:
                break
            if client_closed.is_set():
                continue
            try:
                if protocol_error:
                    response = {"status": "error", "message": protocol_error}
                else:
                    response = self.execute_command(command)
                payload = _encode_message(response)
            except Exception as exc:
                traceback.print_exc()
                payload = _encode_message({"status": "error", "message": str(exc)})
            self._send_payload(client, command, payload)
            processed += 1

    def _send_payload(self, client, command, payload: bytes):
        try:
            client.sendall(payload)
            command_name = command.get("type") if isinstance(command, dict) else "protocol_error"
            print(f"PlygonMCP: replied {command_name}")
        except Exception:
            print("PlygonMCP: failed to send response (client gone)")

    def _handle_client(self, client):
        client.settimeout(1.0)
        with self._clients_lock:
            self._clients.add(client)
        buffer = b""
        client_closed = threading.Event()
        http_checked = False
        try:
            while self.running:
                try:
                    data = client.recv(8192)
                    if not data:
                        break
                    buffer += data
                    if not http_checked:
                        decision = _http_request_decision(buffer)
                        if decision is None:
                            continue
                        http_checked = True
                        if decision:
                            print("PlygonMCP: rejected HTTP request on the bridge port")
                            break
                    if len(buffer) > MAX_BUFFER_BYTES:
                        print(
                            f"PlygonMCP: closing client with more than "
                            f"{MAX_BUFFER_BYTES} buffered bytes"
                        )
                        break
                    commands, buffer = _extract_json_objects(buffer)
                    for command in commands:
                        if command is _MALFORMED_JSON:
                            item = (
                                None,
                                client,
                                client_closed,
                                "Malformed newline-delimited JSON command",
                            )
                        elif not isinstance(command, dict):
                            item = (
                                None,
                                client,
                                client_closed,
                                "Command must be a JSON object",
                            )
                        else:
                            print(f"PlygonMCP: queued {command.get('type')}")
                            item = (command, client, client_closed, None)
                        try:
                            self.command_queue.put_nowait(item)
                        except queue.Full:
                            print(
                                f"PlygonMCP: closing client because {MAX_PENDING_COMMANDS} "
                                "commands are already pending"
                            )
                            client_closed.set()
                            return
                except socket.timeout:
                    continue
                except Exception as exc:
                    print(f"PlygonMCP: recv error: {exc}")
                    break
        finally:
            client_closed.set()
            with self._clients_lock:
                self._clients.discard(client)
            try:
                client.close()
            except Exception:
                pass

    def execute_command(self, command):
        try:
            return self._execute_command_internal(command)
        except Exception as exc:
            traceback.print_exc()
            return {"status": "error", "message": str(exc)}

    def _execute_command_internal(self, command):
        cmd_type = command.get("type")
        params = command.get("params") or {}
        if params and not isinstance(params, dict):
            return {"status": "error", "message": "params must be a JSON object"}
        handlers = {
            "ping": self.ping,
            "get_painter_info": self.get_painter_info,
            "get_project_info": self.get_project_info,
            "open_project": self.open_project,
            "save_project": self.save_project,
            "list_texture_sets": self.list_texture_sets,
            "list_layers": self.list_layers,
            "insert_fill_layer": self.insert_fill_layer,
            "set_layer_blending": self.set_layer_blending,
            "delete_layer": self.delete_layer,
            "export_textures": self.export_textures,
            "start_bake": self.start_bake,
            "import_resource": self.import_resource,
            "get_camera": self.get_camera,
            "set_camera": self.set_camera,
            "capture_main_window": self.capture_main_window,
            "list_events": self.list_events,
            "execute_python": self.execute_python,
        }
        handler = handlers.get(cmd_type)
        if not handler:
            return {"status": "error", "message": f"Unknown command type: {cmd_type}"}
        result = self._invoke_handler(handler, params)
        return {"status": "success", "result": result}

    def _invoke_handler(self, handler, params):
        params = params or {}
        try:
            sig = inspect.signature(handler)
        except (TypeError, ValueError):
            return handler(**params)
        allowed = {
            name
            for name, param in sig.parameters.items()
            if param.kind
            in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        }
        return handler(**{key: value for key, value in params.items() if key in allowed})

    def _scoped(self, painter, name: str):
        layerstack = getattr(painter, "layerstack", None)
        scope = getattr(layerstack, "ScopedModification", None)
        if scope is None:
            raise RuntimeError(
                "substance_painter.layerstack.ScopedModification is missing. "
                "Painter 10.0 or newer is required for layer edits."
            )
        return scope(name)

    def ping(self):
        painter = _painter_module()
        application = getattr(painter, "application", None)
        version = ""
        getter = getattr(application, "version", None)
        if callable(getter):
            version = str(getter() or "")
        return {"pong": True, "version": version, "listener": __version__}

    def get_painter_info(self):
        painter = _painter_module()
        application = getattr(painter, "application", None)
        version = ""
        getter = getattr(application, "version", None)
        if callable(getter):
            version = str(getter() or "")
        project = getattr(painter, "project", None)
        return {
            "listener_version": __version__,
            "protocol": ADDON_PROTOCOL_VERSION,
            "painter_version": version,
            "painter_version_info": list(self._version or _version_tuple(painter)),
            "project_open": bool(_call_or_value(project, "is_open", False)),
            "host": self.host,
            "port": self.port,
            "pump": "QTimer",
            "undo": (
                "Layer edits use substance_painter.layerstack.ScopedModification. "
                "Painter documents no scripted undo call. Undo the group in the Painter history."
            ),
            "screenshot": (
                "capture_main_window is a Qt grab of the main window. "
                "Painter documents no viewport screenshot function."
            ),
        }

    def get_project_info(self):
        painter = _painter_module()
        project = painter.project
        if not project.is_open():
            return {"open": False}
        uuid_value = _call_or_value(project, "get_uuid", None)
        info = {
            "open": True,
            "name": _call_or_value(project, "name", None),
            "file_path": _call_or_value(project, "file_path", None),
            "needs_saving": bool(_call_or_value(project, "needs_saving", False)),
            "busy": bool(_call_or_value(project, "is_busy", False)),
            "in_edition": bool(_call_or_value(project, "is_in_edition_state", False)),
            "uuid": str(uuid_value) if uuid_value is not None else None,
        }
        try:
            sets = painter.textureset.all_texture_sets()
            info["texture_set_count"] = len(list(sets))
        except Exception:
            info["texture_set_count"] = None
        return info

    def open_project(self, path: str):
        if not path:
            raise ValueError("path is required")
        painter = _painter_module()
        painter.project.open(path)
        return self.get_project_info()

    def save_project(self, path: str = ""):
        painter = _painter_module()
        project = painter.project
        if not project.is_open():
            raise RuntimeError("No project is open.")
        if path:
            project.save_as(path)
        else:
            project.save()
        return self.get_project_info()

    def _texture_set_name(self, texture_set) -> str:
        name = getattr(texture_set, "name", None)
        if callable(name):
            return str(name())
        if isinstance(name, str):
            return name
        return str(texture_set)

    def _stack_summary(self, stack) -> dict:
        return {"name": str(_call_or_value(stack, "name", "") or "")}

    def list_texture_sets(self, limit: int = 64):
        painter = _painter_module()
        project = painter.project
        if not project.is_open():
            raise RuntimeError("No project is open.")
        limit = max(0, int(limit))
        rows = []
        for texture_set in list(painter.textureset.all_texture_sets()):
            stacks = []
            all_stacks = getattr(texture_set, "all_stacks", None)
            if callable(all_stacks):
                stacks = [self._stack_summary(stack) for stack in list(all_stacks())]
            resolution = _call_or_value(texture_set, "resolution", None)
            rows.append(
                {
                    "name": self._texture_set_name(texture_set),
                    "resolution": list(resolution) if isinstance(resolution, (list, tuple)) else resolution,
                    "stacks": stacks,
                }
            )
        return {"texture_sets": rows[:limit], "count": len(rows)}

    def _require_stack(self, painter, texture_set: str):
        if texture_set:
            found = painter.textureset.TextureSet.from_name(texture_set)
        else:
            active = getattr(painter.textureset, "get_active_stack", None)
            if not callable(active):
                raise RuntimeError("substance_painter.textureset.get_active_stack is missing.")
            stack = active()
            if stack is None:
                raise RuntimeError("No texture set stack is active. Pass texture_set.")
            return stack
        getter = getattr(found, "get_stack", None)
        if not callable(getter):
            raise RuntimeError("This texture set has no get_stack().")
        return getter()

    def _layer_row(self, node, depth: int) -> dict:
        return {
            "uid": _call_or_value(node, "uid", None),
            "name": str(_call_or_value(node, "get_name", "") or ""),
            "type": node.__class__.__name__,
            "depth": depth,
        }

    def list_layers(self, texture_set: str = "", limit: int = 64):
        painter = _painter_module()
        if not painter.project.is_open():
            raise RuntimeError("No project is open.")
        stack = self._require_stack(painter, texture_set)
        limit = max(0, int(limit))
        roots = list(painter.layerstack.get_root_layer_nodes(stack))
        rows = []

        def walk(nodes, depth):
            for node in nodes:
                rows.append(self._layer_row(node, depth))
                if len(rows) >= limit:
                    return
                children = getattr(node, "sub_layers", None)
                if callable(children):
                    walk(list(children()), depth + 1)
                    if len(rows) >= limit:
                        return

        walk(roots, 0)
        return {"layers": rows, "count": len(rows)}

    def insert_fill_layer(self, texture_set: str = ""):
        painter = _painter_module()
        if not painter.project.is_open():
            raise RuntimeError("No project is open.")
        stack = self._require_stack(painter, texture_set)
        position = painter.layerstack.InsertPosition.from_textureset_stack(stack)
        with self._scoped(painter, "Plygon insert fill"):
            node = painter.layerstack.insert_fill(position)
        return self._layer_row(node, 0)

    def _node_by_uid(self, painter, uid: int):
        nodes = painter.layerstack.get_node_by_uid(int(uid))
        if isinstance(nodes, (list, tuple)):
            if not nodes:
                raise ValueError(f"No layer with uid {uid}")
            return nodes[0]
        if nodes is None:
            raise ValueError(f"No layer with uid {uid}")
        return nodes

    def set_layer_blending(self, uid: int, mode: str, channel: str = ""):
        if not mode:
            raise ValueError("mode is required")
        painter = _painter_module()
        node = self._node_by_uid(painter, uid)
        blending = getattr(painter.layerstack, "BlendingMode", None)
        member = getattr(blending, mode, None) if blending is not None else None
        if member is None:
            raise ValueError(
                f"Unknown blending mode {mode!r}. Use a BlendingMode name such as Normal or Multiply."
            )
        channel_value = None
        if channel:
            channel_type = getattr(painter.textureset, "ChannelType", None)
            channel_value = getattr(channel_type, channel, None) if channel_type is not None else None
            if channel_value is None:
                raise ValueError(f"Unknown channel {channel!r}.")
        with self._scoped(painter, "Plygon set blending"):
            node.set_blending_mode(member, channel_value)
        row = self._layer_row(node, 0)
        row["blending_mode"] = _enum_name(member)
        row["channel"] = channel
        return row

    def delete_layer(self, uid: int):
        painter = _painter_module()
        node = self._node_by_uid(painter, uid)
        row = self._layer_row(node, 0)
        with self._scoped(painter, "Plygon delete layer"):
            painter.layerstack.delete_node(node)
        row["deleted"] = True
        return row

    def export_textures(
        self,
        export_path: str,
        texture_set: str = "",
        preset: str = "",
        file_format: str = "png",
        bit_depth: str = "8",
    ):
        if not export_path:
            raise ValueError("export_path is required")
        painter = _painter_module()
        if not painter.project.is_open():
            raise RuntimeError("No project is open.")
        if texture_set:
            names = [texture_set]
        else:
            names = [
                self._texture_set_name(item)
                for item in list(painter.textureset.all_texture_sets())
            ]
        config = {
            "exportShaderParams": False,
            "exportPath": export_path,
            "exportList": [{"rootPath": name} for name in names],
            "exportParameters": [
                {
                    "parameters": {
                        "fileFormat": file_format or "png",
                        "bitDepth": str(bit_depth or "8"),
                    }
                }
            ],
        }
        if preset:
            config["defaultExportPreset"] = preset
        result = painter.export.export_project_textures(config)
        status = getattr(result, "status", None)
        textures = getattr(result, "textures", {}) or {}
        files = []
        if isinstance(textures, dict):
            for key, paths in textures.items():
                if isinstance(key, tuple):
                    stack_key = [str(part) for part in key]
                else:
                    stack_key = [str(key)]
                files.append({"stack": stack_key, "paths": [str(path) for path in list(paths)]})
        return {
            "status": _enum_name(status),
            "message": str(getattr(result, "message", "") or ""),
            "textures": files,
        }

    def start_bake(self, texture_set: str = ""):
        painter = _painter_module()
        if not painter.project.is_open():
            raise RuntimeError("No project is open.")
        baking = getattr(painter, "baking", None)
        if baking is None:
            raise RuntimeError(
                "substance_painter.baking is missing. Baking arrived in Painter 8.3.0."
            )
        if texture_set:
            target = painter.textureset.TextureSet.from_name(texture_set)
            bake = getattr(baking, "bake_async", None)
            if not callable(bake):
                raise RuntimeError("substance_painter.baking.bake_async is missing.")
            bake(target)
        else:
            bake = getattr(baking, "bake_selected_textures_async", None)
            if not callable(bake):
                raise RuntimeError(
                    "substance_painter.baking.bake_selected_textures_async is missing."
                )
            bake()
        return {
            "started": True,
            "async": True,
            "texture_set": texture_set,
            "note": (
                "Baking returns before the maps are finished. "
                "get_project_info reports busy while Painter is baking."
            ),
        }

    def import_resource(self, path: str, usage: str = "TEXTURE", name: str = ""):
        if not path:
            raise ValueError("path is required")
        if not usage:
            raise ValueError("usage is required")
        painter = _painter_module()
        if not painter.project.is_open():
            raise RuntimeError("No project is open.")
        usage_enum = getattr(painter.resource, "Usage", None)
        member = getattr(usage_enum, usage, None) if usage_enum is not None else None
        if member is None:
            raise ValueError(
                f"Unknown resource usage {usage!r}. Use a Usage name such as TEXTURE."
            )
        kwargs = {"name": name} if name else {}
        try:
            resource = painter.resource.import_project_resource(path, member, **kwargs)
        except TypeError:
            resource = painter.resource.import_project_resource(path, member, name or None)
        identifier = resource.identifier() if hasattr(resource, "identifier") else None
        url = ""
        if identifier is not None and hasattr(identifier, "url"):
            url = str(identifier.url())
        return {"path": path, "usage": usage, "url": url}

    def get_camera(self):
        painter = _painter_module()
        if not painter.project.is_open():
            raise RuntimeError("No project is open.")
        display = getattr(painter, "display", None)
        camera_type = getattr(display, "Camera", None)
        getter = getattr(camera_type, "get_default_camera", None)
        if not callable(getter):
            raise RuntimeError(
                "substance_painter.display.Camera is missing. The camera API arrived in Painter 9.1.0."
            )
        camera = getter()
        return {
            "position": list(camera.position),
            "rotation": list(camera.rotation),
            "field_of_view": float(camera.field_of_view),
            "projection_type": _enum_name(camera.projection_type),
        }

    def set_camera(
        self,
        position=None,
        rotation=None,
        field_of_view=None,
        projection: str = "",
    ):
        painter = _painter_module()
        if not painter.project.is_open():
            raise RuntimeError("No project is open.")
        camera = painter.display.Camera.get_default_camera()
        if position is not None:
            camera.position = [float(item) for item in position]
        if rotation is not None:
            camera.rotation = [float(item) for item in rotation]
        if field_of_view is not None:
            camera.field_of_view = float(field_of_view)
        if projection:
            projection_type = getattr(painter.display, "CameraProjectionType", None)
            member = getattr(projection_type, projection, None)
            if member is None:
                raise ValueError(
                    f"Unknown projection {projection!r}. Use Perspective or Orthographic."
                )
            camera.projection_type = member
        return self.get_camera()

    def capture_main_window(self, filepath: str = ""):
        painter = _painter_module()
        ui = getattr(painter, "ui", None)
        getter = getattr(ui, "get_main_window", None)
        if not callable(getter):
            raise RuntimeError("substance_painter.ui.get_main_window is missing.")
        show = getattr(ui, "show_main_window", None)
        if callable(show):
            show()
        window = getter()
        grab = getattr(window, "grab", None)
        if not callable(grab):
            raise RuntimeError(
                "Painter documents no viewport screenshot function. "
                "The main window has no Qt grab() method in this session."
            )
        if not filepath:
            filepath = os.path.join(
                tempfile.gettempdir(),
                f"plygon_painter_{os.getpid()}_{uuid.uuid4().hex}.png",
            )
        pixmap = grab()
        if pixmap is None or (hasattr(pixmap, "isNull") and pixmap.isNull()):
            raise RuntimeError("Qt grab of the Painter main window returned an empty image.")
        saved = True
        if hasattr(pixmap, "save"):
            saved = pixmap.save(filepath, "PNG")
        if saved is False or not os.path.isfile(filepath):
            raise RuntimeError(f"Could not write the main window grab to {filepath}")
        size = os.path.getsize(filepath)
        if size > MAX_IMAGE_BYTES:
            try:
                os.remove(filepath)
            except OSError:
                pass
            raise RuntimeError(
                f"Main window grab is {size} bytes, above the {MAX_IMAGE_BYTES} byte limit."
            )
        width = pixmap.width() if hasattr(pixmap, "width") else None
        height = pixmap.height() if hasattr(pixmap, "height") else None
        return {
            "filepath": filepath,
            "width": width,
            "height": height,
            "bytes": size,
            "note": "Qt grab of the main window, not a Painter viewport render.",
        }

    def list_events(self, limit: int = 32):
        limit = max(0, int(limit))
        events = list(self._events)
        return {"events": events[-limit:], "count": len(events)}

    def execute_python(self, code: str):
        if not isinstance(code, str) or not code.strip():
            raise ValueError("code is required")
        painter = _painter_module()
        capture = io.StringIO()

        def _print(*args, sep=" ", end="\n", file=None, flush=False):
            del flush
            text = sep.join(str(arg) for arg in args) + end
            if file is None:
                capture.write(text)
            else:
                file.write(text)

        namespace = {"substance_painter": painter, "print": _print}
        with redirect_stdout(capture):
            exec(code, namespace)
        return {"executed": True, "result": _truncate_stdout(capture.getvalue())}


def start_plugin():
    """Called by Substance 3D Painter when the plugin starts."""
    global _server
    if _server is not None and _server.running:
        return True
    host = os.environ.get("SUBSTANCE_PAINTER_HOST", DEFAULT_HOST)
    port_text = os.environ.get("SUBSTANCE_PAINTER_PORT", "")
    port = int(port_text) if port_text else DEFAULT_PORT
    _server = PainterMCPServer(host=host, port=port)
    if not _server.start():
        _server = None
        return False
    return True


def close_plugin():
    """Called by Substance 3D Painter when the plugin stops."""
    global _server
    if _server is not None:
        _server.stop()
        _server = None


if __name__ == "__main__":
    start_plugin()

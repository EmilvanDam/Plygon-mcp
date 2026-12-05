# SPDX-License-Identifier: MIT
"""Plygon Substance 3D Designer MCP listener.

Runs inside Substance 3D Designer. Designer calls initializeSDPlugin() when
the plugin loads and uninitializeSDPlugin() when it unloads.

Accept runs on a background thread. sd API calls run on the Qt UI thread
from a QTimer started in initializeSDPlugin(). Adobe's thread page says most
API calls are main-thread only. Edits are grouped with SDHistoryUtils.UndoGroup.
The public undo page does not document a scripted undo call.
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

__version__ = "0.2.5"
ADDON_PROTOCOL_VERSION = 1
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9882
# SDApplication.getVersion() arrived in Designer 11.2.1.
MINIMUM_VERSION = (11, 2, 1)
UI_TIMER_MS = 50
MAX_BUFFER_BYTES = 4 * 1024 * 1024
MAX_EXECUTE_STDOUT_BYTES = 256 * 1024
MAX_PENDING_COMMANDS = 128
MAX_COMMANDS_PER_TICK = 1
MAX_IMAGE_BYTES = 8 * 1024 * 1024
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
        "SUBSTANCE_DESIGNER_PORT to the same value on Designer and on the MCP client."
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


def _safe_filename(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("._")
    return cleaned or "item"


def _parse_version(value) -> tuple:
    if isinstance(value, (tuple, list)) and value:
        numbers = [int(item) for item in list(value)[:3]]
        while len(numbers) < 3:
            numbers.append(0)
        return tuple(numbers)
    if value is not None:
        for names in (("major", "minor", "patch"), ("major", "minor", "micro")):
            if all(hasattr(value, name) for name in names[:2]):
                numbers = [int(getattr(value, name)) for name in names if hasattr(value, name)]
                while len(numbers) < 3:
                    numbers.append(0)
                return tuple(numbers[:3])
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", "" if value is None else str(value))
    if not match:
        return tuple()
    return (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))


def _load_qt():
    """Designer documents PySide2. Later builds can ship PySide6 instead."""
    try:
        from PySide2 import QtCore

        return QtCore
    except ImportError:
        from PySide6 import QtCore

        return QtCore


def _application():
    import sd

    context = sd.getContext()
    return context.getSDApplication()


def _ui_manager(app):
    getter = getattr(app, "getQtForPythonUIMgr", None)
    if callable(getter):
        manager = getter()
        if manager is not None:
            return manager
    getter = getattr(app, "getUIMgr", None)
    if callable(getter):
        manager = getter()
        if manager is not None:
            return manager
    raise RuntimeError("Designer UI manager is not available.")


def _api_attr(module_name: str, class_name: str):
    import sd

    module = getattr(getattr(sd, "api", None), module_name, None)
    if module is None:
        module = __import__(f"sd.api.{module_name}", fromlist=[class_name])
    value = getattr(module, class_name, None)
    if value is None:
        raise RuntimeError(
            f"sd.api.{module_name}.{class_name} is not available in this Designer."
        )
    return value


class DesignerMCPServer:
    """Accept JSON commands over TCP and run them on the Designer UI thread."""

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
            app = _application()
        except ImportError:
            self.start_failure = (
                "plygon_substance_designer_mcp.py must run inside Substance 3D Designer "
                "(sd module required)."
            )
            print(f"PlygonMCP: {self.start_failure}")
            return False
        getter = getattr(app, "getVersion", None)
        if not callable(getter):
            self.start_failure = (
                "SDApplication.getVersion() is missing. "
                "Substance 3D Designer 11.2.1 or newer is required."
            )
            print(f"PlygonMCP: {self.start_failure}")
            return False
        self._version = _parse_version(getter())
        if not self._version or self._version < MINIMUM_VERSION:
            found = ".".join(str(part) for part in self._version) if self._version else "unknown"
            self.start_failure = (
                "Substance 3D Designer 11.2.1 or newer is required "
                f"(found {found})."
            )
            print(f"PlygonMCP: {self.start_failure}")
            return False
        try:
            qt_core = _load_qt()
        except ImportError as exc:
            self.start_failure = f"PySide is not available inside Designer: {exc}"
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
            try:
                window_getter = getattr(_ui_manager(app), "getMainWindow", None)
                if callable(window_getter):
                    parent = window_getter()
            except Exception:
                parent = None
            self._timer = qt_core.QTimer(parent)
            self._timer.setInterval(UI_TIMER_MS)
            self._timer.timeout.connect(self._drain_command_queue)
            self._timer.start()
            print(f"PlygonMCP: listening on {self.host}:{self.port}")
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
            "get_designer_info": self.get_designer_info,
            "list_packages": self.list_packages,
            "open_package": self.open_package,
            "save_package": self.save_package,
            "get_graph_info": self.get_graph_info,
            "list_nodes": self.list_nodes,
            "create_node": self.create_node,
            "set_node_input": self.set_node_input,
            "connect_nodes": self.connect_nodes,
            "delete_node": self.delete_node,
            "compute_graph": self.compute_graph,
            "export_graph_outputs": self.export_graph_outputs,
            "capture_main_window": self.capture_main_window,
            "execute_python": self.execute_python,
        }
        handler = handlers.get(cmd_type)
        if not handler:
            return {"status": "error", "message": f"Unknown command type: {cmd_type}"}
        return {"status": "success", "result": self._invoke_handler(handler, params)}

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

    def _undo(self, name: str):
        history = _api_attr("sdhistoryutils", "SDHistoryUtils")
        group = getattr(history, "UndoGroup", None)
        if group is None:
            raise RuntimeError(
                "SDHistoryUtils.UndoGroup is missing. Designer 9.1 or newer groups undo."
            )
        return group(name)

    def ping(self):
        app = _application()
        return {
            "pong": True,
            "version": str(app.getVersion()),
            "listener": __version__,
        }

    def get_designer_info(self):
        app = _application()
        _mgr, packages = self._packages(app)
        graph = None
        try:
            graph = _ui_manager(app).getCurrentGraph()
        except Exception:
            graph = None
        return {
            "listener_version": __version__,
            "protocol": ADDON_PROTOCOL_VERSION,
            "designer_version": str(app.getVersion()),
            "designer_version_info": list(self._version or _parse_version(app.getVersion())),
            "package_count": len(packages),
            "current_graph": self._identifier(graph) if graph is not None else "",
            "host": self.host,
            "port": self.port,
            "pump": "QTimer",
            "undo": (
                "Edits use SDHistoryUtils.UndoGroup. The public docs show that class "
                "and do not show a scripted undo call. Undo the named group with Edit > Undo."
            ),
            "screenshot": (
                "capture_main_window is a Qt grab of the main window. "
                "Designer documents no 2D-view screenshot function in the Python API."
            ),
        }

    def _packages(self, app):
        manager = app.getPackageMgr()
        for name in ("getUserPackages", "getPackages"):
            getter = getattr(manager, name, None)
            if not callable(getter):
                continue
            packages = list(getter() or [])
            if packages or name == "getPackages":
                return manager, packages
        return manager, []

    def _resources(self, package):
        for name in ("getChildrenResources", "getChildren"):
            getter = getattr(package, name, None)
            if not callable(getter):
                continue
            try:
                return list(getter(True) or [])
            except TypeError:
                return list(getter() or [])
        return []

    def _identifier(self, obj) -> str:
        getter = getattr(obj, "getIdentifier", None)
        if callable(getter):
            return str(getter() or "")
        return ""

    def _package_row(self, package) -> dict:
        path_getter = getattr(package, "getFilePath", None)
        file_path = str(path_getter() or "") if callable(path_getter) else ""
        graphs = []
        for resource in self._resources(package):
            if not hasattr(resource, "getNodes"):
                continue
            graphs.append(self._identifier(resource))
        return {
            "identifier": self._identifier(package),
            "file_path": file_path,
            "graphs": graphs,
        }

    def list_packages(self, limit: int = 64):
        app = _application()
        _manager, packages = self._packages(app)
        limit = max(0, int(limit))
        rows = [self._package_row(package) for package in packages]
        return {"packages": rows[:limit], "count": len(rows)}

    def open_package(self, path: str):
        if not path:
            raise ValueError("path is required")
        app = _application()
        manager = app.getPackageMgr()
        with self._undo("Plygon open package"):
            package = manager.loadUserPackage(path)
        return self._package_row(package)

    def _find_package(self, packages, identifier: str, path: str):
        for package in packages:
            if identifier and self._identifier(package) == identifier:
                return package
            file_path = ""
            getter = getattr(package, "getFilePath", None)
            if callable(getter):
                file_path = str(getter() or "")
            if path and file_path == path:
                return package
        return None

    def save_package(self, identifier: str = "", path: str = "", save_as: str = ""):
        app = _application()
        manager, packages = self._packages(app)
        package = self._find_package(packages, identifier, path)
        if package is None and len(packages) == 1 and not identifier and not path:
            package = packages[0]
        if package is None:
            raise ValueError("Name the package with identifier or path.")
        with self._undo("Plygon save package"):
            if save_as:
                saver = getattr(manager, "savePackageAs", None)
                if not callable(saver):
                    raise RuntimeError("SDPackageMgr.savePackageAs is not available.")
                saver(package, save_as)
            else:
                manager.savePackage(package)
        return self._package_row(package)

    def _current_graph(self, app, graph_id: str = ""):
        manager = _ui_manager(app)
        if not graph_id:
            graph = manager.getCurrentGraph()
            if graph is None:
                raise RuntimeError("No graph is open. Pass graph_id or open a graph in Designer.")
            return graph
        _pkg_mgr, packages = self._packages(app)
        for package in packages:
            if self._identifier(package) == graph_id and hasattr(package, "getNodes"):
                return package
            for resource in self._resources(package):
                if self._identifier(resource) == graph_id and hasattr(resource, "getNodes"):
                    return resource
        current = None
        try:
            current = manager.getCurrentGraph()
        except Exception:
            current = None
        if current is not None and self._identifier(current) == graph_id:
            return current
        raise ValueError(f"Graph not found: {graph_id}")

    def _node_row(self, node) -> dict:
        definition = node.getDefinition() if hasattr(node, "getDefinition") else None
        label = ""
        if definition is not None and hasattr(definition, "getLabel"):
            label = str(definition.getLabel() or "")
        position = node.getPosition() if hasattr(node, "getPosition") else None
        pos = None
        if position is not None and hasattr(position, "x"):
            pos = [float(position.x), float(position.y)]
        elif isinstance(position, (list, tuple)):
            pos = [float(item) for item in position]
        return {"id": self._identifier(node), "label": label, "position": pos}

    def get_graph_info(self, graph_id: str = ""):
        app = _application()
        graph = self._current_graph(app, graph_id)
        nodes = list(graph.getNodes() or [])
        selected = []
        try:
            selection = _ui_manager(app).getCurrentGraphSelectedNodes()
            selected = [self._identifier(node) for node in list(selection or [])]
        except Exception:
            selected = []
        return {
            "identifier": self._identifier(graph),
            "node_count": len(nodes),
            "selected": selected,
        }

    def list_nodes(self, graph_id: str = "", limit: int = 100):
        app = _application()
        graph = self._current_graph(app, graph_id)
        limit = max(0, int(limit))
        nodes = [self._node_row(node) for node in list(graph.getNodes() or [])]
        return {"nodes": nodes[:limit], "count": len(nodes), "graph": self._identifier(graph)}

    def create_node(self, definition_id: str, graph_id: str = "", x: float = 0.0, y: float = 0.0):
        if not definition_id:
            raise ValueError("definition_id is required")
        app = _application()
        graph = self._current_graph(app, graph_id)
        with self._undo("Plygon create node"):
            node = graph.newNode(definition_id)
            if hasattr(node, "setPosition"):
                try:
                    float2 = _api_attr("sdbasetypes", "float2")
                    node.setPosition(float2(float(x), float(y)))
                except Exception:
                    node.setPosition(float(x), float(y))
        row = self._node_row(node)
        row["definition_id"] = definition_id
        return row

    def _make_value(self, value, value_type: str = ""):
        kind = (value_type or "").strip().lower()
        if not kind:
            if isinstance(value, bool):
                kind = "bool"
            elif isinstance(value, int) and not isinstance(value, bool):
                kind = "int"
            elif isinstance(value, float):
                kind = "float"
            elif isinstance(value, str):
                kind = "string"
            elif isinstance(value, (list, tuple)) and len(value) == 2:
                kind = "int2"
            elif isinstance(value, (list, tuple)) and len(value) == 3:
                kind = "float3"
            elif isinstance(value, (list, tuple)) and len(value) == 4:
                kind = "float4"
            else:
                raise ValueError(
                    "Pass value_type: bool, int, float, string, int2, float3, or float4."
                )
        if kind == "bool":
            return _api_attr("sdvaluebool", "SDValueBool").sNew(bool(value))
        if kind == "int":
            return _api_attr("sdvalueint", "SDValueInt").sNew(int(value))
        if kind == "float":
            return _api_attr("sdvaluefloat", "SDValueFloat").sNew(float(value))
        if kind == "string":
            return _api_attr("sdvaluestring", "SDValueString").sNew(str(value))
        if kind == "int2":
            base = _api_attr("sdbasetypes", "int2")
            return _api_attr("sdvalueint2", "SDValueInt2").sNew(base(int(value[0]), int(value[1])))
        if kind == "float3":
            base = _api_attr("sdbasetypes", "float3")
            return _api_attr("sdvaluefloat3", "SDValueFloat3").sNew(
                base(float(value[0]), float(value[1]), float(value[2]))
            )
        if kind == "float4":
            base = _api_attr("sdbasetypes", "float4")
            return _api_attr("sdvaluefloat4", "SDValueFloat4").sNew(
                base(float(value[0]), float(value[1]), float(value[2]), float(value[3]))
            )
        raise ValueError(f"Unsupported value_type {value_type!r}.")

    def _require_node(self, graph, node_id: str):
        if not node_id:
            raise ValueError("node id is required")
        getter = getattr(graph, "getNodeFromId", None)
        if not callable(getter):
            raise RuntimeError("This graph has no getNodeFromId().")
        node = getter(node_id)
        if node is None:
            raise ValueError(f"Node not found: {node_id}")
        return node

    def set_node_input(self, node_id: str, prop_id: str, value, value_type: str = "", graph_id: str = ""):
        if not prop_id:
            raise ValueError("prop_id is required")
        app = _application()
        graph = self._current_graph(app, graph_id)
        node = self._require_node(graph, node_id)
        sd_value = self._make_value(value, value_type)
        with self._undo("Plygon set node input"):
            node.setInputPropertyValueFromId(prop_id, sd_value)
        return {"node": node_id, "prop_id": prop_id, "graph": self._identifier(graph)}

    def _property(self, node, prop_id: str, category_name: str):
        category_enum = _api_attr("sdproperty", "SDPropertyCategory")
        category = getattr(category_enum, category_name)
        definition = node.getDefinition()
        props = definition.getProperties(category)
        for prop in list(props or []):
            if str(prop.getId()) == prop_id:
                return prop
        raise ValueError(f"Property {prop_id!r} was not found on {category_name}.")

    def connect_nodes(
        self,
        src_id: str,
        src_output: str,
        dst_id: str,
        dst_input: str,
        graph_id: str = "",
    ):
        if not src_output or not dst_input:
            raise ValueError("src_output and dst_input are required")
        app = _application()
        graph = self._current_graph(app, graph_id)
        source = self._require_node(graph, src_id)
        dest = self._require_node(graph, dst_id)
        output_prop = self._property(source, src_output, "Output")
        input_prop = self._property(dest, dst_input, "Input")
        with self._undo("Plygon connect nodes"):
            source.newPropertyConnection(output_prop, dest, input_prop)
        return {
            "src": src_id,
            "src_output": src_output,
            "dst": dst_id,
            "dst_input": dst_input,
            "graph": self._identifier(graph),
        }

    def delete_node(self, node_id: str, graph_id: str = ""):
        app = _application()
        graph = self._current_graph(app, graph_id)
        node = self._require_node(graph, node_id)
        deleter = getattr(graph, "deleteNode", None)
        if not callable(deleter):
            raise RuntimeError(
                "This graph has no deleteNode(). The public scripting pages document "
                "newNode and connections. Node removal is not confirmed on this build."
            )
        with self._undo("Plygon delete node"):
            deleter(node)
        return {"deleted": node_id, "graph": self._identifier(graph)}

    def compute_graph(self, graph_id: str = ""):
        app = _application()
        graph = self._current_graph(app, graph_id)
        compute = getattr(graph, "compute", None)
        if not callable(compute):
            raise RuntimeError(
                "This graph has no compute(). Adobe's output exporter calls compute() "
                "before reading textures. It is not on this graph object."
            )
        compute()
        return {"computed": True, "graph": self._identifier(graph)}

    def export_graph_outputs(self, directory: str, extension: str = "png", graph_id: str = ""):
        if not directory:
            raise ValueError("directory is required")
        app = _application()
        graph = self._current_graph(app, graph_id)
        os.makedirs(directory, exist_ok=True)
        before = set(os.listdir(directory))
        used_helper = False
        helper = None
        try:
            import sd

            tools = getattr(sd, "tools", None)
            export_mod = getattr(tools, "export", None)
            helper = getattr(export_mod, "exportSDGraphOutputs", None)
        except Exception:
            helper = None
        if callable(helper):
            helper(graph, directory, extension or "png")
            used_helper = True
        else:
            self._export_outputs_directly(graph, directory, extension or "png")
        written = sorted(set(os.listdir(directory)) - before)
        return {
            "directory": directory,
            "files": written,
            "used_adobe_helper": used_helper,
            "graph": self._identifier(graph),
        }

    def _export_outputs_directly(self, graph, directory: str, extension: str):
        """Write output textures without vendoring Adobe's exporter."""
        compute = getattr(graph, "compute", None)
        if not callable(compute):
            raise RuntimeError(
                "sd.tools.export.exportSDGraphOutputs is not available and this graph "
                "has no compute()."
            )
        compute()
        getter = getattr(graph, "getOutputNodes", None)
        if not callable(getter):
            raise RuntimeError("This graph has no getOutputNodes().")
        category = _api_attr("sdproperty", "SDPropertyCategory").Output
        graph_name = _safe_filename(self._identifier(graph) or "graph")
        for node in list(getter() or []):
            definition = node.getDefinition()
            props = definition.getProperties(category) if definition is not None else []
            for prop in list(props or []):
                value = node.getPropertyValue(prop)
                texture = value.get() if value is not None and hasattr(value, "get") else None
                if texture is None or not hasattr(texture, "save"):
                    continue
                filename = (
                    f"{graph_name}_{_safe_filename(self._identifier(node))}_"
                    f"{_safe_filename(str(prop.getId()))}.{extension}"
                )
                texture.save(os.path.join(directory, filename))

    def capture_main_window(self, filepath: str = ""):
        app = _application()
        manager = _ui_manager(app)
        getter = getattr(manager, "getMainWindow", None)
        if not callable(getter):
            raise RuntimeError("The Designer UI manager has no getMainWindow().")
        window = getter()
        grab = getattr(window, "grab", None)
        if not callable(grab):
            raise RuntimeError(
                "Designer documents no 2D-view screenshot in the Python API. "
                "The main window has no Qt grab() method in this session."
            )
        if not filepath:
            filepath = os.path.join(
                tempfile.gettempdir(),
                f"plygon_designer_{os.getpid()}_{uuid.uuid4().hex}.png",
            )
        pixmap = grab()
        if pixmap is None or (hasattr(pixmap, "isNull") and pixmap.isNull()):
            raise RuntimeError("Qt grab of the Designer main window returned an empty image.")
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
            "note": "Qt grab of the main window, not a 2D-view render.",
        }

    def execute_python(self, code: str):
        if not isinstance(code, str) or not code.strip():
            raise ValueError("code is required")
        import sd

        capture = io.StringIO()

        def _print(*args, sep=" ", end="\n", file=None, flush=False):
            del flush
            text = sep.join(str(arg) for arg in args) + end
            if file is None:
                capture.write(text)
            else:
                file.write(text)

        namespace = {"sd": sd, "print": _print}
        with self._undo("Plygon execute_python"):
            with redirect_stdout(capture):
                exec(code, namespace)
        return {"executed": True, "result": _truncate_stdout(capture.getvalue())}


def initializeSDPlugin():
    """Called by Substance 3D Designer when the plugin loads."""
    global _server
    if _server is not None and _server.running:
        return True
    host = os.environ.get("SUBSTANCE_DESIGNER_HOST", DEFAULT_HOST)
    port_text = os.environ.get("SUBSTANCE_DESIGNER_PORT", "")
    port = int(port_text) if port_text else DEFAULT_PORT
    _server = DesignerMCPServer(host=host, port=port)
    if not _server.start():
        _server = None
        return False
    return True


def uninitializeSDPlugin():
    """Called by Substance 3D Designer when the plugin unloads."""
    global _server
    if _server is not None:
        _server.stop()
        _server = None


if __name__ == "__main__":
    initializeSDPlugin()

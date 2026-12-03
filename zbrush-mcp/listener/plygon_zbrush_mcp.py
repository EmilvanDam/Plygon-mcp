# SPDX-License-Identifier: MIT
"""Plygon ZBrush MCP listener. TCP command bridge for Cursor / MCP clients.

Runs inside full ZBrush 2026 or newer. ZBRUSH_PLUGIN_PATH executes this file
on startup. Accept runs on a background thread. zbrush.commands runs only on
the UI thread.

ZBrush has no per-tick callback. On Windows this file calls user32.SetTimer
so a timer started on the UI thread can drain one queued command at a time.
Maxon does not document or support SetTimer. If that call fails, the
ZScript > Plygon MCP > Serve button runs a loop that calls
zbrush.commands.update() until Stop.

The port is 9880.
"""

from __future__ import annotations

import errno
import inspect
import io
import json
import math
import os
import queue
import re
import socket
import sys
import threading
import time
import traceback
from contextlib import redirect_stdout

__version__ = "0.2.3"
ADDON_PROTOCOL_VERSION = 1
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9880
MINIMUM_VERSION = 2026.0
UI_TIMER_MS = 50
MAX_BUFFER_BYTES = 4 * 1024 * 1024
MAX_EXECUTE_STDOUT_BYTES = 256 * 1024
MAX_PENDING_COMMANDS = 128
MAX_COMMANDS_PER_TICK = 1
MAX_SUBDIVIDE_LEVELS = 6

# query_mesh3d property ids from the Modeling API.
MESH_POINT_COUNT = 0
MESH_FACE_COUNT = 1
MESH_BBOX = 2
MESH_AREA = 8
BBOX_VISIBLE_SUBTOOL = 0

# get_subtool_status masks from the Modeling API.
SUBTOOL_VISIBLE = 0x0001
SUBTOOL_FOLDER_VISIBLE = 0x0002

# Documented item paths.
SUBDIVIDE_BUTTON = "Tool:Geometry:Divide"  # Maxon freeze example
FIT_VIEW_BUTTON = "Transform:Fit Mesh To View"  # Maxon getting started example
EXPORT_BUTTON = "Tool:Export"  # Maxon subtool export example

# UI labels. Item paths are palette text. exists() checks them at runtime.
IMPORT_BUTTON = "Tool:Import"
CANVAS_EXPORT_BUTTON = "Document:Export"
DYNAMESH_BUTTONS = (
    "Tool:Geometry:DynaMesh",
    "Tool:Geometry:DynaMesh:DynaMesh",
)
DYNAMESH_RESOLUTION = ("Tool:Geometry:DynaMesh:Resolution",)
ZREMESH_BUTTONS = (
    "Tool:Geometry:ZRemesher",
    "Tool:Geometry:ZRemesher:ZRemesher",
)
ZREMESH_TARGET = ("Tool:Geometry:ZRemesher:Target Polygons Count",)

EDITION_NAMES = {0: "demo", 1: "beta", 2: "full"}
OS_NAMES = {0: "pc", 1: "mac", 2: "macosx"}

LABEL_NOTE = (
    "label is the last path segment of get_active_tool_path() after that "
    "subtool was selected. Maxon's subtool export example uses this as the "
    "subtool name. get_active_tool_path() documents the tool path, so the "
    "label can be the tool file name. The previously active subtool is selected again."
)

COMMANDS = (
    "ping",
    "get_zbrush_info",
    "list_subtools",
    "select_subtool",
    "get_mesh_info",
    "set_transform",
    "press_button",
    "get_value",
    "set_value",
    "dynamesh",
    "zremesh",
    "subdivide",
    "import_mesh",
    "export_mesh",
    "get_canvas_screenshot",
    "undo",
    "execute_python",
)

_server = None
_serve_stop = threading.Event()
_TIMER_CALLBACK = None
_TIMER_ID = 0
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
# An undecided prefix longer than this is closed. A request line is one short
# line; a JSON command stops looking like a method on the first byte.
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
    """Return True to reject HTTP, False to parse, or None to keep reading.

    The first recv() may be only a prefix such as b"GE". Hold those bytes,
    under the guard cap and the socket's existing timeout, until the prefix
    is long enough to decide. That is the longest method token plus a space
    (and the rest of the line, while it still looks like a request line),
    the newline that ends the line, or one complete JSON frame.
    """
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
            # Every message we emit is newline terminated. If decoding fails
            # before a newline, discard that malformed frame so one bad
            # request cannot block every later request on this connection.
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


# Socket option helpers match blender_mcp_addon.py. Each DCC ships its own
# copy. The port-in-use sentence below is ZBrush-specific.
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
        "Stop the other listener, or choose a free port and set ZBRUSH_PORT to the same value "
        "in both ZBrush and Cursor."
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
    ends with a newline and ``...[truncated N bytes]``, where N is how many
    bytes were removed.
    """
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    kept = raw[:limit].decode("utf-8", errors="ignore")
    dropped = len(raw) - len(kept.encode("utf-8"))
    return f"{kept}\n...[truncated {dropped} bytes]"


def _finite_number(value, label: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{label} must be a finite number")
    return number


def host_rejection_reason(zbc) -> str | None:
    """Return a startup error when this ZBrush build is outside the supported set."""
    try:
        version = float(zbc.zbrush_info(0))
    except Exception as exc:
        return f"Could not read the ZBrush version from zbrush_info(0): {exc}"
    if version < MINIMUM_VERSION:
        return (
            f"ZBrush {version} is unsupported. "
            "Full ZBrush 2026.0 or newer is required. ZBrushCore is unsupported."
        )
    try:
        edition = int(float(zbc.zbrush_info(1)))
    except Exception:
        edition = None
    if edition == 0:
        return (
            "This session reports a demo edition (zbrush_info(1) is 0). "
            "Full ZBrush 2026.0 or newer is required."
        )
    return None


def _safe_call(fn, *args, default=None):
    try:
        return fn(*args)
    except Exception:
        return default


class ZBrushMCPServer:
    """Accept JSON commands over TCP and run them on the ZBrush UI thread."""

    def __init__(self, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, zbc=None):
        self.host = "127.0.0.1" if host in {"localhost", "::1", ""} else host
        self.port = port
        self.zbc = zbc
        self.running = False
        self.serving = False
        self.pump_mode = "not_started"
        self.socket = None
        self.server_thread = None
        self.start_failure: str | None = None
        self.command_queue: queue.Queue = queue.Queue(maxsize=MAX_PENDING_COMMANDS)
        self._clients = set()
        self._clients_lock = threading.Lock()
        self._stop_entered = False

    def start(self) -> bool:
        self._stop_entered = False
        self.start_failure = None
        if self.host != "127.0.0.1":
            print(
                f"PlygonMCP: refusing to bind {self.host}. "
                "The listener only binds 127.0.0.1."
            )
            return False

        if self.zbc is not None:
            reason = host_rejection_reason(self.zbc)
            if reason:
                self.start_failure = reason
                print(f"PlygonMCP: {reason}")
                return False

        if self.running:
            print(f"PlygonMCP: server already running on {self.host}:{self.port}")
            return True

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
        _serve_stop.set()
        uninstall_ui_timer()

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
                    time.sleep(0.5)
            except Exception as exc:
                print(f"PlygonMCP: server loop error: {exc}")
                if not self.running:
                    break
                time.sleep(0.5)

    def drain_one(self) -> None:
        """Run at most one queued command. Call this on the ZBrush UI thread."""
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
                        # Reject cross-protocol requests (e.g. a browser fetch()
                        # POSTing to 127.0.0.1:9880). The MCP client always sends a
                        # bare JSON object, never an HTTP request line. A split
                        # first segment ("GE" then "T / HTTP/1.1") stays buffered
                        # until that line can be accepted or rejected.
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
        if self.zbc is None and cmd_type != "ping":
            return {
                "status": "error",
                "message": "zbrush.commands is not available. Run this listener inside ZBrush.",
            }

        handlers = {
            "ping": self.ping,
            "get_zbrush_info": self.get_zbrush_info,
            "list_subtools": self.list_subtools,
            "select_subtool": self.select_subtool,
            "get_mesh_info": self.get_mesh_info,
            "set_transform": self.set_transform,
            "press_button": self.press_button,
            "get_value": self.get_value,
            "set_value": self.set_value,
            "dynamesh": self.dynamesh,
            "zremesh": self.zremesh,
            "subdivide": self.subdivide,
            "import_mesh": self.import_mesh,
            "export_mesh": self.export_mesh,
            "get_canvas_screenshot": self.get_canvas_screenshot,
            "undo": self.undo,
            "execute_python": self.execute_python,
        }
        handler = handlers.get(cmd_type)
        if handler is None:
            return {"status": "error", "message": f"Unknown command type: {cmd_type}"}
        result = self._invoke_handler(handler, params)
        return {"status": "success", "result": result}

    def _invoke_handler(self, handler, params):
        params = params or {}
        try:
            sig = inspect.signature(handler)
        except (TypeError, ValueError):
            return handler(**params)
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
            return handler(**params)
        allowed = {
            name
            for name, parameter in sig.parameters.items()
            if parameter.kind
            in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
            and name != "self"
        }
        return handler(**{key: value for key, value in params.items() if key in allowed})

    def _require_zbc(self):
        if self.zbc is None:
            raise RuntimeError("zbrush.commands is not available. Run this listener inside ZBrush.")
        return self.zbc

    def _exists(self, item_path: str) -> bool:
        try:
            return bool(self._require_zbc().exists(item_path))
        except Exception:
            return False

    def _first_existing(self, paths):
        for path in paths:
            if self._exists(path):
                return path
        return None

    def _require_item(self, item_path: str) -> str:
        if not isinstance(item_path, str) or not item_path.strip():
            raise ValueError("item_path is required")
        if not self._exists(item_path):
            raise RuntimeError(
                f"ZBrush has no interface item {item_path!r}. "
                "Item paths are UI labels and can change between ZBrush versions."
            )
        return item_path

    def ping(self):
        version = None
        if self.zbc is not None:
            version = _safe_call(self.zbc.zbrush_info, 0)
        return {"pong": True, "zbrush_version": version, "pump": self.pump_mode}

    def get_zbrush_info(self):
        zbc = self._require_zbc()
        version = float(zbc.zbrush_info(0))
        edition = _safe_call(zbc.zbrush_info, 1)
        edition_id = int(float(edition)) if edition is not None else None
        operating_system = _safe_call(zbc.zbrush_info, 6)
        os_id = int(float(operating_system)) if operating_system is not None else None
        return {
            "experimental": True,
            "timer_documented_by_maxon": False,
            "name": "Plygon ZBrush MCP",
            "addon_version": [int(part) for part in __version__.split(".")],
            "protocol_version": ADDON_PROTOCOL_VERSION,
            "zbrush_version": version,
            "edition": edition_id,
            "edition_name": EDITION_NAMES.get(edition_id, "unknown"),
            "operating_system": OS_NAMES.get(os_id, "unknown"),
            "system_info": _safe_call(zbc.system_info, default=""),
            "python": sys.version,
            "active_tool_path": _safe_call(zbc.get_active_tool_path, default=""),
            "active_tool_index": _safe_call(zbc.get_active_tool_index, default=None),
            "active_subtool_index": _safe_call(zbc.get_active_subtool_index, default=None),
            "subtool_count": _safe_call(zbc.get_subtool_count, default=None),
            "pump": self.pump_mode,
            "host": self.host,
            "port": self.port,
            "minimum_version": MINIMUM_VERSION,
            "capabilities": list(COMMANDS),
        }

    def list_subtools(self, limit: int = 64, read_labels: bool = True):
        zbc = self._require_zbc()
        count = int(zbc.get_subtool_count())
        active = int(zbc.get_active_subtool_index())
        shown = max(0, min(int(limit), count))
        items = []
        for index in range(shown):
            status = int(_safe_call(zbc.get_subtool_status, index, default=0) or 0)
            items.append(
                {
                    "index": index,
                    "id": _safe_call(zbc.get_subtool_id, -1, index),
                    "folder": _safe_call(zbc.get_subtool_folder_name, index, default=""),
                    "visible": bool(status & SUBTOOL_VISIBLE),
                    "folder_visible": bool(status & SUBTOOL_FOLDER_VISIBLE),
                    "status": status,
                    "active": index == active,
                }
            )
        note = None
        if read_labels and items:
            saved = active
            try:
                for item in items:
                    selected = int(zbc.select_subtool(item["index"]))
                    if selected != 0:
                        item["label"] = None
                        item["tool_path"] = None
                        continue
                    tool_path = str(zbc.get_active_tool_path())
                    item["tool_path"] = tool_path
                    normalized = tool_path.replace("\\", "/").rstrip("/")
                    item["label"] = normalized.rsplit("/", 1)[-1]
            finally:
                if saved >= 0:
                    zbc.select_subtool(saved)
            note = LABEL_NOTE
        return {
            "count": count,
            "returned": len(items),
            "active_index": active,
            "subtools": items,
            "label_note": note,
        }

    def select_subtool(self, index=None, name: str = ""):
        zbc = self._require_zbc()
        if isinstance(name, str) and name.strip():
            found = int(zbc.locate_subtool_by_name(name))
            if found < 0:
                raise RuntimeError(f"No subtool named {name!r}.")
            index = found
        if index is None:
            raise ValueError("Pass index or name.")
        index = int(index)
        if index < 0:
            raise ValueError("index must be zero or greater.")
        result = int(zbc.select_subtool(index))
        if result != 0:
            raise RuntimeError(f"select_subtool({index}) returned {result}.")
        return {
            "index": index,
            "active_index": int(zbc.get_active_subtool_index()),
        }

    def get_mesh_info(self):
        zbc = self._require_zbc()
        try:
            point_count = int(zbc.query_mesh3d(MESH_POINT_COUNT)[0])
            face_count = int(zbc.query_mesh3d(MESH_FACE_COUNT)[0])
            raw_box = list(zbc.query_mesh3d(MESH_BBOX, BBOX_VISIBLE_SUBTOOL))
        except Exception as exc:
            raise RuntimeError(
                "Could not read mesh counts. The active tool is probably not a polymesh. "
                f"ZBrush said: {exc}"
            ) from exc
        if len(raw_box) < 6:
            raise RuntimeError(f"query_mesh3d bounding box returned {raw_box!r}.")
        box = [float(value) for value in raw_box[:6]]
        mesh_area = _safe_call(zbc.query_mesh3d, MESH_AREA)
        if isinstance(mesh_area, (list, tuple)) and mesh_area:
            mesh_area = float(mesh_area[0])
        elif mesh_area is not None:
            mesh_area = float(mesh_area)
        return {
            "point_count": point_count,
            "face_count": face_count,
            "bounding_box": {
                "x_min": box[0],
                "y_min": box[1],
                "z_min": box[2],
                "x_max": box[3],
                "y_max": box[4],
                "z_max": box[5],
                "mode": "visible_current_subtool",
            },
            "mesh_area": mesh_area,
            "subtool_area": _safe_call(zbc.get_polymesh3d_area),
            "subtool_volume": _safe_call(zbc.get_polymesh3d_volume),
            "solid": _safe_call(zbc.is_polymesh3d_solid),
            "limits": (
                "Counts, bounding box, area, and volume only. "
                "Vertex positions, normals, UVs, and polypaint cannot be read."
            ),
        }

    def set_transform(
        self,
        x_position=None,
        y_position=None,
        z_position=None,
        x_scale=None,
        y_scale=None,
        z_scale=None,
        x_rotate=None,
        y_rotate=None,
        z_rotate=None,
        fit_view: bool = False,
    ):
        zbc = self._require_zbc()
        fields = {
            "x_position": x_position,
            "y_position": y_position,
            "z_position": z_position,
            "x_scale": x_scale,
            "y_scale": y_scale,
            "z_scale": z_scale,
            "x_rotate": x_rotate,
            "y_rotate": y_rotate,
            "z_rotate": z_rotate,
        }
        values = {
            key: _finite_number(value, key) for key, value in fields.items() if value is not None
        }
        if not values and not fit_view:
            raise ValueError("Pass a transform value or set fit_view true.")
        if values:
            zbc.set_transform(**values)
        fitted = False
        if fit_view:
            self._require_item(FIT_VIEW_BUTTON)
            zbc.press(FIT_VIEW_BUTTON)
            fitted = True
        return {"transform": values, "fit_view": fitted, "fit_button": FIT_VIEW_BUTTON if fitted else ""}

    def press_button(self, item_path: str):
        zbc = self._require_zbc()
        path = self._require_item(item_path)
        zbc.press(path)
        return {"item_path": path}

    def get_value(self, item_path: str):
        zbc = self._require_zbc()
        path = self._require_item(item_path)
        payload = {"item_path": path, "value": zbc.get(path)}
        minimum = _safe_call(zbc.get_min, path)
        maximum = _safe_call(zbc.get_max, path)
        enabled = _safe_call(zbc.is_enabled, path)
        if minimum is not None:
            payload["min"] = minimum
        if maximum is not None:
            payload["max"] = maximum
        if enabled is not None:
            payload["enabled"] = bool(enabled)
        return payload

    def set_value(self, item_path: str, value, vertical=None):
        zbc = self._require_zbc()
        path = self._require_item(item_path)
        if isinstance(value, bool) or value is None:
            numeric = value
        elif isinstance(value, (int, float)):
            numeric = _finite_number(value, "value")
        else:
            raise ValueError("value must be a number or a boolean")
        if vertical is None:
            zbc.set(path, numeric)
        else:
            zbc.set(path, numeric, _finite_number(vertical, "vertical"))
        return {"item_path": path, "value": _safe_call(zbc.get, path, default=numeric)}

    def dynamesh(self, resolution=None):
        zbc = self._require_zbc()
        resolution_path = None
        if resolution is not None:
            number = _finite_number(resolution, "resolution")
            resolution_path = self._first_existing(DYNAMESH_RESOLUTION)
            if resolution_path:
                zbc.set(resolution_path, number)
        button = self._first_existing(DYNAMESH_BUTTONS)
        if not button:
            raise RuntimeError(
                "None of the DynaMesh button paths exist in this ZBrush UI: "
                + ", ".join(DYNAMESH_BUTTONS)
                + ". Use press_button with the label you see. Item paths can change between versions."
            )
        zbc.press(button)
        return {
            "button": button,
            "resolution_path": resolution_path,
            "resolution_set": resolution_path is not None,
        }

    def zremesh(self, target_polygons=None):
        zbc = self._require_zbc()
        target_path = None
        if target_polygons is not None:
            number = _finite_number(target_polygons, "target_polygons")
            target_path = self._first_existing(ZREMESH_TARGET)
            if target_path:
                zbc.set(target_path, number)
        button = self._first_existing(ZREMESH_BUTTONS)
        if not button:
            raise RuntimeError(
                "None of the ZRemesher button paths exist in this ZBrush UI: "
                + ", ".join(ZREMESH_BUTTONS)
                + ". Use press_button with the label you see. Item paths can change between versions."
            )
        zbc.press(button)
        return {
            "button": button,
            "target_path": target_path,
            "target_set": target_path is not None,
        }

    def subdivide(self, levels: int = 1):
        zbc = self._require_zbc()
        count = int(levels)
        if count < 1 or count > MAX_SUBDIVIDE_LEVELS:
            raise ValueError(f"levels must be from 1 to {MAX_SUBDIVIDE_LEVELS}")
        self._require_item(SUBDIVIDE_BUTTON)
        for _ in range(count):
            zbc.press(SUBDIVIDE_BUTTON)
        return {"button": SUBDIVIDE_BUTTON, "levels": count}

    def import_mesh(self, filepath: str):
        zbc = self._require_zbc()
        if not isinstance(filepath, str) or not filepath.strip():
            raise ValueError("filepath is required")
        path = os.path.abspath(filepath)
        if not os.path.isfile(path):
            raise RuntimeError(f"Import file does not exist: {path}")
        self._require_item(IMPORT_BUTTON)
        zbc.set_next_filename(path)
        zbc.press(IMPORT_BUTTON)
        return {"filepath": path, "button": IMPORT_BUTTON}

    def export_mesh(self, filepath: str):
        zbc = self._require_zbc()
        if not isinstance(filepath, str) or not filepath.strip():
            raise ValueError("filepath is required")
        path = os.path.abspath(filepath)
        directory = os.path.dirname(path)
        if directory and not os.path.isdir(directory):
            raise RuntimeError(f"Export directory does not exist: {directory}")
        self._require_item(EXPORT_BUTTON)
        zbc.set_next_filename(path)
        zbc.press(EXPORT_BUTTON)
        return {"filepath": path, "button": EXPORT_BUTTON, "written": os.path.isfile(path)}

    def get_canvas_screenshot(self, filepath: str):
        zbc = self._require_zbc()
        if not isinstance(filepath, str) or not filepath.strip():
            raise ValueError("filepath is required")
        path = os.path.abspath(filepath)
        root, ext = os.path.splitext(path)
        if ext.lower() != ".bmp":
            path = root + ".bmp"
        directory = os.path.dirname(path)
        if directory and not os.path.isdir(directory):
            raise RuntimeError(f"Screenshot directory does not exist: {directory}")
        self._require_item(CANVAS_EXPORT_BUTTON)
        zbc.set_next_filename(path)
        zbc.press(CANVAS_EXPORT_BUTTON)
        if not os.path.isfile(path):
            raise RuntimeError(
                "Document:Export did not write the canvas file. "
                "A modal note or popup may be blocking ZBrush, "
                "or this ZBrush build did not accept a BMP path."
            )
        return {"filepath": path, "bytes": os.path.getsize(path)}

    def undo(self):
        zbc = self._require_zbc()
        shortcut = "CTRL+z" if sys.platform == "win32" else "CMD+z"
        zbc.press_key(shortcut)
        return {"shortcut": shortcut}

    def execute_python(self, code: str):
        zbc = self._require_zbc()
        if not isinstance(code, str) or not code.strip():
            raise ValueError("code is required")
        capture = io.StringIO()

        def _print(*args, sep=" ", end="\n", file=None, flush=False):
            del flush
            text = sep.join(str(arg) for arg in args) + end
            if file is None:
                capture.write(text)
            else:
                file.write(text)

        namespace = {"zbc": zbc, "print": _print}
        with redirect_stdout(capture):
            exec(code, namespace)
        return {"executed": True, "stdout": _truncate_stdout(capture.getvalue())}


def _set_windows_timer(on_tick, interval_ms: int) -> int:
    """Register a Win32 timer. The callback must stay referenced or it is collected."""
    global _TIMER_CALLBACK, _TIMER_ID
    import ctypes

    def on_timer(_window, _message, _timer_id, _tick):
        try:
            on_tick()
        except Exception:
            traceback.print_exc()

    callback_type = ctypes.WINFUNCTYPE(
        None,
        ctypes.c_void_p,
        ctypes.c_uint,
        ctypes.c_size_t,
        ctypes.c_uint32,
    )
    callback = callback_type(on_timer)
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    timer_id = int(user32.SetTimer(None, 0, max(1, int(interval_ms)), callback) or 0)
    if not timer_id:
        try:
            error = ctypes.get_last_error()
        except Exception:
            error = 0
        print(f"PlygonMCP: SetTimer failed (Windows error {error}).")
        return 0
    _TIMER_CALLBACK = callback
    _TIMER_ID = timer_id
    return timer_id


def install_ui_timer(on_tick, interval_ms: int = UI_TIMER_MS) -> int:
    """Start the undocumented UI-thread timer. Returns 0 when it cannot be used."""
    if _TIMER_ID:
        return _TIMER_ID
    if sys.platform != "win32":
        return 0
    try:
        return _set_windows_timer(on_tick, interval_ms)
    except Exception as exc:
        print(f"PlygonMCP: SetTimer could not be installed: {exc}")
        return 0


def uninstall_ui_timer() -> None:
    global _TIMER_CALLBACK, _TIMER_ID
    timer_id = _TIMER_ID
    _TIMER_ID = 0
    _TIMER_CALLBACK = None
    if not timer_id or sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.WinDLL("user32", use_last_error=True).KillTimer(None, timer_id)
    except Exception:
        pass


def _on_serve(*_args) -> None:
    """Fallback pump. Blocks the UI thread in update() until Stop."""
    server = _server
    if server is None or not server.running:
        print("PlygonMCP: Serve did nothing because the listener is not running.")
        return
    if server.pump_mode == "timer":
        print(
            "PlygonMCP: the Windows timer is already draining requests. "
            "Serve was not started."
        )
        return
    if server.serving:
        print("PlygonMCP: Serve is already running.")
        return
    _serve_stop.clear()
    server.serving = True
    server.pump_mode = "serve_button"
    print("PlygonMCP: Serve loop running. Click ZScript > Plygon MCP > Stop to return.")
    try:
        while server.running and not _serve_stop.is_set():
            server.drain_one()
            server.zbc.update(redraw_ui=True)
    finally:
        server.serving = False
        print("PlygonMCP: Serve loop stopped.")


def _on_stop(*_args) -> None:
    _serve_stop.set()
    print("PlygonMCP: Stop requested.")


def register_controls(zbc) -> None:
    """Add the Serve and Stop buttons. Failure here does not stop the timer."""
    if not zbc.exists("ZScript:Plygon MCP"):
        created = zbc.add_subpalette("ZScript:Plygon MCP")
        if created is False:
            print("PlygonMCP: could not add the ZScript:Plygon MCP subpalette.")
    serve_help = (
        "Run the request loop with zbrush.commands.update. "
        "Use this when the Windows timer did not start."
    )
    stop_help = "Stop the Serve loop and return control to ZBrush."
    if not zbc.exists("ZScript:Plygon MCP:Serve"):
        zbc.add_button("ZScript:Plygon MCP:Serve", serve_help, _on_serve)
    if not zbc.exists("ZScript:Plygon MCP:Stop"):
        zbc.add_button("ZScript:Plygon MCP:Stop", stop_help, _on_stop)


def main() -> int:
    """Start the listener. ZBrush runs this file with __name__ == '__main__'."""
    global _server
    try:
        import zbrush.commands as zbc
    except ImportError:
        print(
            "PlygonMCP: this script must run inside full ZBrush 2026.0 or newer. "
            "zbrush.commands was not found."
        )
        return 1

    if _server and _server.running:
        print(f"PlygonMCP: server already running on {_server.host}:{_server.port}")
        return 0

    host = os.environ.get("ZBRUSH_HOST", DEFAULT_HOST)
    try:
        port = int(os.environ.get("ZBRUSH_PORT", str(DEFAULT_PORT)))
    except ValueError:
        print("PlygonMCP: ZBRUSH_PORT must be an integer.")
        return 1

    server = ZBrushMCPServer(host=host, port=port, zbc=zbc)
    if not server.start():
        return 1
    _server = server

    timer_id = install_ui_timer(server.drain_one, UI_TIMER_MS)
    if timer_id:
        server.pump_mode = "timer"
        print(
            "PlygonMCP: experimental Windows timer is draining requests on the ZBrush UI thread. "
            "Maxon does not document or support SetTimer."
        )
    else:
        server.pump_mode = "serve_button"
        print(
            "PlygonMCP: Windows timer was not installed. "
            "Open ZScript, open Plygon MCP, and click Serve."
        )
    try:
        register_controls(zbc)
    except Exception as exc:
        print(f"PlygonMCP: could not add the Serve button: {exc}")
    return 0


def stop_server() -> None:
    """Stop the listener and the timer."""
    global _server
    uninstall_ui_timer()
    if _server:
        _server.stop()
        _server = None


if __name__ == "__main__":
    raise SystemExit(main())

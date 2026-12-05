# SPDX-License-Identifier: MIT
"""Plygon Blender MCP addon. TCP command bridge for Cursor and other MCP clients.

Blender 4.2 and newer: Edit > Preferences > Add-ons, then the dropdown arrow
at the top right, Install from Disk..., and select this file. Enable on Install
is ticked by default. The row is named "Plygon Blender MCP".

Blender 3.0 through 4.1: Edit > Preferences > Add-ons > Install..., select this
file, then enable "Interface: Plygon Blender MCP".

In the 3D Viewport press N. PlygonMCP is a vertical tab in the sidebar, below
Item, Tool, and View. Click Start MCP Server.
"""

from __future__ import annotations

import bpy
import errno
import inspect
import io
import json
import mathutils
import os
import queue
import re
import socket
import sys
import tempfile
import threading
import time
import traceback
import uuid
from contextlib import redirect_stdout
from bpy.props import IntProperty, BoolProperty, StringProperty

bl_info = {
    "name": "Plygon Blender MCP",
    "author": "Plygon",
    "version": (1, 1, 0),
    "blender": (3, 0, 0),
    "location": "View3D > Sidebar > PlygonMCP",
    "description": "Local MCP bridge so Cursor agents can drive Blender via bpy",
    "category": "Interface",
}

ADDON_PROTOCOL_VERSION = 1
DEFAULT_PORT = 9876
MAX_BUFFER_BYTES = 4 * 1024 * 1024
MAX_EXECUTE_STDOUT_BYTES = 256 * 1024
MAX_PENDING_COMMANDS = 128
MAX_COMMANDS_PER_TICK = 1
MAX_AGENT_UNDO_STEPS = 32
_DIFF_LIMIT = 32
MUTATING_COMMANDS = frozenset(
    {
        "execute_code",
        "create_primitive",
        "delete_object",
        "set_object_transform",
        "set_material",
        "select_objects",
        "export_scene",
    }
)
_DATABLOCK_COLLECTIONS = (
    "meshes",
    "materials",
    "lights",
    "cameras",
    "curves",
    "metaballs",
    "images",
    "node_groups",
    "worlds",
    "textures",
)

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
# An undecided prefix longer than this is closed. A request line is one short
# line; a JSON command stops looking like a method on the first byte.
_HTTP_GUARD_BYTES = 8192
_HTTP_WS = b" \t\n\r\f\v"
_NO_VIEW3D_MESSAGE = (
    "No 3D viewport found, and this window has no editor area that can be "
    "temporarily switched to a 3D Viewport. Open a workspace that contains one, "
    "such as Layout, then retry get_viewport_screenshot. From execute_blender_code: "
    "bpy.context.window.workspace = bpy.data.workspaces['Layout']"
)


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


# Socket option helpers match plygon_houdini_mcp/listener.py. Each DCC ships
# its own copy. The port-in-use sentence below is Blender-specific.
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
        "Another add-on may be using it, such as Blender Lab's MCP extension. "
        "Turn that add-on off, or pick another port and set BLENDER_PORT to the same value."
    )


def _report_start_failure(server, exc: BaseException) -> None:
    if _address_in_use(exc):
        server.start_failure = _port_in_use_message(server.host, server.port)
        print(f"PlygonMCP: {server.start_failure}")
        return
    print(f"PlygonMCP: failed to start: {exc}")


def _find_view3d_context():
    """Return one coherent window/scene/view-layer context for bpy.ops."""
    window_manager = getattr(bpy.context, "window_manager", None)
    for window in getattr(window_manager, "windows", ()):
        screen = window.screen
        for area in screen.areas:
            if area.type != "VIEW_3D":
                continue
            region = next((item for item in area.regions if item.type == "WINDOW"), None)
            if region is not None:
                return {
                    "window": window,
                    "workspace": getattr(window, "workspace", None),
                    "screen": screen,
                    "scene": getattr(window, "scene", None),
                    "view_layer": getattr(window, "view_layer", None),
                    "area": area,
                    "region": region,
                }
    return None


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


def _noop() -> None:
    return None


def _iter_windows():
    window_manager = getattr(bpy.context, "window_manager", None)
    windows = getattr(window_manager, "windows", None)
    if windows:
        return list(windows)
    window = getattr(bpy.context, "window", None)
    return [window] if window is not None else []


def _largest_area():
    """Return the biggest editor area in any open window."""
    best = None
    best_score = -1
    for window in _iter_windows():
        screen = getattr(window, "screen", None)
        if screen is None:
            continue
        for area in getattr(screen, "areas", ()) or ():
            width = int(getattr(area, "width", 0) or 0)
            height = int(getattr(area, "height", 0) or 0)
            score = width * height
            if score > best_score:
                best = area
                best_score = score
    return best


def _restore_area_type(area, previous_type):
    try:
        if getattr(area, "type", None) != previous_type:
            area.type = previous_type
    except Exception as exc:
        print(f"PlygonMCP: failed to restore editor type after screenshot: {exc}")


def _borrow_view3d_context():
    """Return ``(view3d_context, restore)`` for a screenshot.

    A visible 3D Viewport is used as-is and ``restore`` is a no-op. Otherwise
    the largest editor area is temporarily set to ``VIEW_3D`` (this updates
    inside the current timer tick; assigning ``window.workspace`` does not)
    and ``restore`` puts the previous editor type back.
    """
    current = _find_view3d_context()
    if current is not None:
        return current, _noop

    area = _largest_area()
    if area is None:
        raise ValueError(_NO_VIEW3D_MESSAGE)

    previous_type = getattr(area, "type", None)
    try:
        area.type = "VIEW_3D"
    except Exception as exc:
        raise ValueError(
            "No 3D viewport is visible, and temporarily switching an editor to "
            f"the 3D Viewport failed ({exc}). Switch to the Layout workspace and "
            "retry get_viewport_screenshot."
        ) from exc

    found = _find_view3d_context()
    if found is None:
        _restore_area_type(area, previous_type)
        raise ValueError(_NO_VIEW3D_MESSAGE)

    def restore(area=area, previous_type=previous_type):
        _restore_area_type(area, previous_type)

    return found, restore


def _run_operator(operator, *, view3d_context=None, **kwargs):
    """Run an operator with a stable 3D-view context on Blender 3.x and 4.x."""
    context_parts = view3d_context or _find_view3d_context()
    if context_parts is None:
        return operator(**kwargs)

    override = {key: value for key, value in context_parts.items() if value is not None}
    if hasattr(bpy.context, "temp_override"):
        with bpy.context.temp_override(**override):
            return operator(**kwargs)

    # Blender 3.0/3.1 used a positional override dictionary.
    legacy_override = bpy.context.copy()
    legacy_override.update(override)
    return operator(legacy_override, **kwargs)


def _ensure_object_mode(view3d_context=None):
    context_parts = view3d_context or _find_view3d_context()
    view_layer = context_parts.get("view_layer") if context_parts else None
    objects = getattr(view_layer, "objects", None)
    active = getattr(objects, "active", None)
    mode = getattr(active, "mode", getattr(bpy.context, "mode", "OBJECT"))
    if mode != "OBJECT":
        _run_operator(
            bpy.ops.object.mode_set,
            view3d_context=context_parts,
            mode="OBJECT",
        )


def _parse_undo_steps(steps) -> int:
    try:
        count = int(steps)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"steps must be an integer from 1 to {MAX_AGENT_UNDO_STEPS}"
        ) from exc
    if count < 1 or count > MAX_AGENT_UNDO_STEPS:
        raise ValueError(f"steps must be an integer from 1 to {MAX_AGENT_UNDO_STEPS}")
    return count


def _identity(item):
    pointer = getattr(item, "as_pointer", None)
    if callable(pointer):
        try:
            return ("ptr", int(pointer()))
        except (TypeError, ValueError):
            pass
    return ("py", id(item))


def _coords(value):
    if value is None:
        return None
    try:
        return tuple(round(float(component), 5) for component in list(value))
    except (TypeError, ValueError):
        return repr(value)


def _object_record(obj):
    data = getattr(obj, "data", None)
    data_name = getattr(data, "name", None) if data is not None else None
    return {
        "name": str(getattr(obj, "name", "")),
        "signature": (
            str(getattr(obj, "type", "")),
            _coords(getattr(obj, "location", None)),
            _coords(getattr(obj, "rotation_euler", None)),
            _coords(getattr(obj, "scale", None)),
            data_name,
        ),
    }


def _block_signature(item):
    counts = []
    for attr in ("vertices", "edges", "polygons", "splines"):
        value = getattr(item, attr, None)
        if value is None:
            continue
        try:
            counts.append((attr, len(value)))
        except TypeError:
            continue
    return tuple(counts)


def _cap(items):
    ordered = list(items)
    if len(ordered) <= _DIFF_LIMIT:
        return ordered, False
    return ordered[:_DIFF_LIMIT], True


def _diff_maps(before, after):
    added = []
    removed = []
    renamed = []
    modified = []
    for ident in after.keys() - before.keys():
        added.append(after[ident]["name"])
    for ident in before.keys() - after.keys():
        removed.append(before[ident]["name"])
    for ident in before.keys() & after.keys():
        old = before[ident]
        new = after[ident]
        if old["name"] != new["name"]:
            renamed.append({"from": old["name"], "to": new["name"]})
        elif old["signature"] != new["signature"]:
            modified.append(new["name"])
    added, add_cut = _cap(sorted(added, key=str))
    removed, rem_cut = _cap(sorted(removed, key=str))
    renamed, ren_cut = _cap(sorted(renamed, key=lambda item: (str(item["from"]), str(item["to"]))))
    modified, mod_cut = _cap(sorted(modified, key=str))
    return {
        "added": added,
        "removed": removed,
        "renamed": renamed,
        "modified": modified,
        "truncated": add_cut or rem_cut or ren_cut or mod_cut,
    }


def _snapshot_scene():
    try:
        data = bpy.data
        objects = list(data.objects)
    except Exception:
        return None
    obj_map = {}
    for obj in objects:
        obj_map[_identity(obj)] = _object_record(obj)
    blocks = {}
    for coll_name in _DATABLOCK_COLLECTIONS:
        coll = getattr(data, coll_name, None)
        if coll is None:
            continue
        try:
            items = list(coll)
        except TypeError:
            continue
        for item in items:
            name = str(getattr(item, "name", ""))
            blocks[(coll_name, _identity(item))] = {
                "name": f"{coll_name}:{name}",
                "signature": _block_signature(item),
            }
    return {"objects": obj_map, "datablocks": blocks}


def _scene_diff(before, after):
    if not before or not after:
        return None
    objects = _diff_maps(before["objects"], after["objects"])
    blocks = _diff_maps(before["datablocks"], after["datablocks"])
    diff = {
        "scope": "objects_and_datablocks",
        "objects_added": objects["added"],
        "objects_removed": objects["removed"],
        "objects_renamed": objects["renamed"],
        "objects_modified": objects["modified"],
        "datablocks_added": blocks["added"],
        "datablocks_removed": blocks["removed"],
        "datablocks_renamed": blocks["renamed"],
        "datablocks_modified": blocks["modified"],
    }
    if objects["truncated"] or blocks["truncated"]:
        diff["truncated"] = True
    return diff


class BlenderMCPServer:
    """Accept JSON commands over TCP and run them on Blender's main thread."""

    def __init__(self, host: str = "127.0.0.1", port: int = DEFAULT_PORT):
        self.host = "127.0.0.1" if host in {"localhost", "::1", ""} else host
        self.port = port
        self.running = False
        self.socket = None
        self.server_thread = None
        self.start_failure: str | None = None
        self.command_queue: queue.Queue = queue.Queue(maxsize=MAX_PENDING_COMMANDS)
        self._clients = set()
        self._clients_lock = threading.Lock()
        # Each attribute access builds a new bound method. The timer API must
        # see this same object for register, is_registered, and unregister.
        self._drain_fn = self._drain_command_queue
        self._agent_undo_steps = 0

    def start(self) -> bool:
        self.start_failure = None
        if bpy.app.background:
            print(
                "PlygonMCP: cannot start in background mode (blender -b). "
                "Run Blender with a GUI, or: xvfb-run -a blender"
            )
            return False

        if self.running:
            print("PlygonMCP: server already running")
            return True

        try:
            self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            _configure_listener_socket(self.socket)
            self.socket.bind((self.host, self.port))
            self.socket.listen(5)
            self.running = True

            self.server_thread = threading.Thread(target=self._server_loop, daemon=True)
            self.server_thread.start()

            if not bpy.app.timers.is_registered(self._drain_fn):
                bpy.app.timers.register(self._drain_fn, persistent=True)

            print(f"PlygonMCP: listening on {self.host}:{self.port}")
            return True
        except Exception as exc:
            _report_start_failure(self, exc)
            self.stop()
            return False

    def stop(self):
        self.running = False

        try:
            if bpy.app.timers.is_registered(self._drain_fn):
                bpy.app.timers.unregister(self._drain_fn)
        except Exception:
            pass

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
                    t = threading.Thread(target=self._handle_client, args=(client,), daemon=True)
                    t.start()
                except socket.timeout:
                    continue
                except Exception as e:
                    print(f"PlygonMCP: accept error: {e}")
                    time.sleep(0.5)
            except Exception as e:
                print(f"PlygonMCP: server loop error: {e}")
                if not self.running:
                    break
                time.sleep(0.5)

    def _drain_command_queue(self):
        if not self.running:
            return None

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
            except Exception as e:
                traceback.print_exc()
                payload = _encode_message({"status": "error", "message": str(e)})

            try:
                client.sendall(payload)
            except Exception:
                print("PlygonMCP: failed to send response (client gone)")
            processed += 1

        return 0.05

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
                        # POSTing to 127.0.0.1:9876). The MCP client always sends a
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
                except Exception as e:
                    print(f"PlygonMCP: recv error: {e}")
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
        except Exception as e:
            traceback.print_exc()
            return {"status": "error", "message": str(e)}

    def _execute_command_internal(self, command):
        cmd_type = command.get("type")
        params = command.get("params") or {}

        handlers = {
            "ping": lambda: {"pong": True},
            "get_addon_info": self.get_addon_info,
            "get_scene_info": self.get_scene_info,
            "get_object_info": self.get_object_info,
            "get_viewport_screenshot": self.get_viewport_screenshot,
            "execute_code": self.execute_code,
            "list_objects": self.list_objects,
            "create_primitive": self.create_primitive,
            "delete_object": self.delete_object,
            "set_object_transform": self.set_object_transform,
            "set_material": self.set_material,
            "select_objects": self.select_objects,
            "export_scene": self.export_scene,
            "undo": self.undo,
        }

        handler = handlers.get(cmd_type)
        if not handler:
            return {"status": "error", "message": f"Unknown command type: {cmd_type}"}

        if cmd_type not in MUTATING_COMMANDS:
            result = self._invoke_handler(handler, cmd_type, params)
            return {"status": "success", "result": result}
        return self._run_mutating(handler, cmd_type, params)

    def _push_blender_undo(self, message: str) -> None:
        ed = getattr(getattr(bpy, "ops", None), "ed", None)
        push = getattr(ed, "undo_push", None)
        if not callable(push):
            raise RuntimeError(
                "bpy.ops.ed.undo_push is not available. "
                "Mutating tools need Blender's undo stack. Background mode does not provide it."
            )
        push(message=message)

    def _perform_blender_undo(self) -> None:
        ed = getattr(getattr(bpy, "ops", None), "ed", None)
        undo = getattr(ed, "undo", None)
        if not callable(undo):
            raise RuntimeError("bpy.ops.ed.undo is not available.")
        undo()

    def _run_mutating(self, handler, cmd_type, params):
        message = f"Plygon: {cmd_type}"
        before = _snapshot_scene()
        self._push_blender_undo(message)
        try:
            result = self._invoke_handler(handler, cmd_type, params)
        except Exception as exc:
            try:
                self._perform_blender_undo()
            except Exception as undo_exc:
                raise RuntimeError(
                    f"{exc}; rollback with bpy.ops.ed.undo failed: {undo_exc}"
                ) from exc
            raise
        self._agent_undo_steps += 1
        response = {"status": "success", "result": result, "undo_step": message}
        try:
            diff = _scene_diff(before, _snapshot_scene())
        except Exception:
            diff = None
        if diff is not None:
            response["scene_diff"] = diff
        return response

    def undo(self, steps: int = 1):
        count = _parse_undo_steps(steps)
        if count > self._agent_undo_steps:
            raise ValueError(
                f"This listener has {self._agent_undo_steps} Plygon undo step(s) "
                f"that have not been undone. Refusing to call bpy.ops.ed.undo {count} time(s). "
                "Blender's undo stack is global, so this limit avoids walking edits made outside the bridge."
            )
        for _ in range(count):
            self._perform_blender_undo()
            self._agent_undo_steps -= 1
        return {"undone": count, "remaining_agent_steps": self._agent_undo_steps}

    def _invoke_handler(self, handler, cmd_type, params):
        if cmd_type == "ping":
            return handler()
        params = params or {}
        try:
            sig = inspect.signature(handler)
        except (TypeError, ValueError):
            return handler(**params)
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
            return handler(**params)
        allowed = {
            name
            for name, p in sig.parameters.items()
            if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        }
        return handler(**{k: v for k, v in params.items() if k in allowed})

    def get_addon_info(self):
        return {
            "name": bl_info["name"],
            "addon_version": list(bl_info["version"]),
            "protocol_version": ADDON_PROTOCOL_VERSION,
            "blender_version": bpy.app.version_string,
            "capabilities": sorted(
                [
                    "ping",
                    "get_addon_info",
                    "get_scene_info",
                    "get_object_info",
                    "get_viewport_screenshot",
                    "execute_code",
                    "list_objects",
                    "create_primitive",
                    "delete_object",
                    "set_object_transform",
                    "set_material",
                    "select_objects",
                    "export_scene",
                    "undo",
                ]
            ),
            "undo": (
                "Mutating commands call bpy.ops.ed.undo_push with a Plygon: message "
                "before the change. The undo command calls bpy.ops.ed.undo. "
                "Blender's undo stack is global. Mesh operators also record their own step."
            ),
        }

    def get_scene_info(self, limit: int = 50):
        scene = bpy.context.scene
        objects = []
        for i, obj in enumerate(scene.objects):
            if i >= limit:
                break
            objects.append(
                {
                    "name": obj.name,
                    "type": obj.type,
                    "location": [round(float(c), 4) for c in obj.location],
                    "rotation_euler": [round(float(c), 4) for c in obj.rotation_euler],
                    "scale": [round(float(c), 4) for c in obj.scale],
                    "visible": bool(obj.visible_get()),
                    "parent": obj.parent.name if obj.parent else None,
                }
            )

        cameras = [o.name for o in scene.objects if o.type == "CAMERA"]
        lights = [o.name for o in scene.objects if o.type == "LIGHT"]
        materials = [m.name for m in bpy.data.materials]

        return {
            "name": scene.name,
            "frame_current": scene.frame_current,
            "frame_start": scene.frame_start,
            "frame_end": scene.frame_end,
            "unit_system": scene.unit_settings.system,
            "render_engine": scene.render.engine,
            "resolution": [scene.render.resolution_x, scene.render.resolution_y],
            "object_count": len(scene.objects),
            "objects": objects,
            "cameras": cameras,
            "lights": lights,
            "materials": materials[:100],
            "active_object": bpy.context.view_layer.objects.active.name
            if bpy.context.view_layer.objects.active
            else None,
            "selected": [o.name for o in bpy.context.selected_objects],
        }

    def list_objects(self, object_type: str = ""):
        objs = []
        for obj in bpy.context.scene.objects:
            if object_type and obj.type != object_type.upper():
                continue
            objs.append({"name": obj.name, "type": obj.type})
        return {"objects": objs, "count": len(objs)}

    def _aabb(self, obj):
        bbox_corners = [obj.matrix_world @ mathutils.Vector(corner) for corner in obj.bound_box]
        min_c = [min(c[i] for c in bbox_corners) for i in range(3)]
        max_c = [max(c[i] for c in bbox_corners) for i in range(3)]
        return {"min": min_c, "max": max_c}

    def get_object_info(self, name: str):
        obj = bpy.data.objects.get(name)
        if not obj:
            raise ValueError(f"Object not found: {name}")

        info = {
            "name": obj.name,
            "type": obj.type,
            "location": list(obj.location),
            "rotation_euler": list(obj.rotation_euler),
            "scale": list(obj.scale),
            "visible": bool(obj.visible_get()),
            "materials": [s.material.name for s in obj.material_slots if s.material],
            "modifiers": [m.name for m in obj.modifiers],
            "parent": obj.parent.name if obj.parent else None,
            "children": [c.name for c in obj.children],
        }

        if obj.type == "MESH" and obj.data:
            mesh = obj.data
            info["mesh"] = {
                "vertices": len(mesh.vertices),
                "edges": len(mesh.edges),
                "polygons": len(mesh.polygons),
            }
            info["world_bounding_box"] = self._aabb(obj)
        elif obj.type == "LIGHT" and obj.data:
            info["light"] = {
                "type": obj.data.type,
                "energy": float(obj.data.energy),
                "color": list(obj.data.color),
            }
        elif obj.type == "CAMERA" and obj.data:
            info["camera"] = {
                "lens": float(obj.data.lens),
                "type": obj.data.type,
            }

        return info

    def get_viewport_screenshot(self, max_size: int = 1000, filepath: str = "", format: str = "png"):
        """Capture a 3D Viewport, borrowing an editor area when none is visible.

        The window is left untouched when a VIEW_3D is already visible.
        Compositing, Shading, and Geometry Nodes often have none: the largest
        editor is temporarily switched to a 3D Viewport, captured, and restored.
        """
        max_size = int(max_size)
        if max_size < 2:
            raise ValueError("max_size must be at least 2 pixels")
        if not filepath:
            filepath = os.path.join(
                tempfile.gettempdir(),
                f"plygon_mcp_viewport_{os.getpid()}_{uuid.uuid4().hex}.png",
            )

        view3d_context, restore_workspace = _borrow_view3d_context()
        try:
            return self._capture_viewport_to_file(view3d_context, filepath, max_size, format)
        finally:
            restore_workspace()

    def _capture_viewport_to_file(self, view3d_context, filepath, max_size, format):
        area = view3d_context["area"]
        region = view3d_context["region"]
        space = area.spaces.active

        method = "offscreen"
        width = height = 0
        try:
            import gpu
            import numpy as np

            r3d = space.region_3d
            src_w, src_h = region.width, region.height
            if src_w < 1 or src_h < 1:
                raise ValueError("The 3D Viewport has no drawable pixel area")
            if max(src_w, src_h) > max_size:
                s = max_size / max(src_w, src_h)
                width, height = max(1, int(src_w * s)), max(1, int(src_h * s))
            else:
                width, height = src_w, src_h

            offscreen = gpu.types.GPUOffScreen(width, height)
            try:
                offscreen.draw_view3d(
                    view3d_context["scene"],
                    view3d_context["view_layer"],
                    space,
                    region,
                    r3d.view_matrix,
                    r3d.window_matrix,
                    do_color_management=True,
                )
                buf = offscreen.texture_color.read()
            finally:
                offscreen.free()

            buf.dimensions = width * height * 4
            pixels = np.asarray(buf, dtype=np.float32) / 255.0

            image = bpy.data.images.new("plygon_mcp_viewport", width, height, alpha=True)
            try:
                image.pixels.foreach_set(pixels.ravel())
                image.filepath_raw = filepath
                image.file_format = format.upper()
                image.save()
            finally:
                bpy.data.images.remove(image)
        except Exception as offscreen_err:
            print(f"PlygonMCP: offscreen capture failed ({offscreen_err}); using window grab")
            method = "window_grab"
            _run_operator(
                bpy.ops.screen.screenshot_area,
                view3d_context=view3d_context,
                filepath=filepath,
            )
            img = bpy.data.images.load(filepath)
            try:
                width, height = img.size
                if width < 1 or height < 1:
                    raise ValueError("Blender captured an empty screenshot")
                if max(width, height) > max_size:
                    s = max_size / max(width, height)
                    width, height = max(1, int(width * s)), max(1, int(height * s))
                    img.scale(width, height)
                    img.file_format = format.upper()
                    img.save()
            finally:
                bpy.data.images.remove(img)

        return {
            "success": True,
            "width": width,
            "height": height,
            "filepath": filepath,
            "method": method,
        }

    def execute_code(self, code: str):
        namespace = {"bpy": bpy, "mathutils": mathutils}
        capture = io.StringIO()
        with redirect_stdout(capture):
            exec(code, namespace)
        return {"executed": True, "result": _truncate_stdout(capture.getvalue())}

    def create_primitive(
        self,
        shape: str = "CUBE",
        name: str = "",
        location=(0.0, 0.0, 0.0),
        rotation=(0.0, 0.0, 0.0),
        scale=(1.0, 1.0, 1.0),
        size: float = 2.0,
    ):
        shape = shape.upper()
        ops = {
            "CUBE": bpy.ops.mesh.primitive_cube_add,
            "SPHERE": bpy.ops.mesh.primitive_uv_sphere_add,
            "CYLINDER": bpy.ops.mesh.primitive_cylinder_add,
            "CONE": bpy.ops.mesh.primitive_cone_add,
            "TORUS": bpy.ops.mesh.primitive_torus_add,
            "PLANE": bpy.ops.mesh.primitive_plane_add,
            "MONKEY": bpy.ops.mesh.primitive_monkey_add,
            "ICO_SPHERE": bpy.ops.mesh.primitive_ico_sphere_add,
        }
        op = ops.get(shape)
        if not op:
            raise ValueError(f"Unknown shape: {shape}. Use one of {sorted(ops)}")

        # Do not pass ``scale`` to the operator: primitive_torus_add has no
        # ``scale`` property (TypeError), and the others bake it into the mesh
        # while leaving object.scale at 1. Apply it to the object afterwards so
        # it matches set_object_transform on every shape.
        kwargs = {
            "location": tuple(location),
            "rotation": tuple(rotation),
        }
        # Blender ops use different size/radius parameter names per primitive.
        if shape in {"CUBE", "PLANE", "MONKEY"}:
            kwargs["size"] = size
        elif shape in {"SPHERE", "ICO_SPHERE"}:
            kwargs["radius"] = size / 2.0
        elif shape == "CYLINDER":
            kwargs["radius"] = size / 2.0
            kwargs["depth"] = size
        elif shape == "CONE":
            kwargs["radius1"] = size / 2.0
            kwargs["depth"] = size
        elif shape == "TORUS":
            kwargs["major_radius"] = size / 2.0
            kwargs["minor_radius"] = size / 8.0

        view3d_context = _find_view3d_context()
        _ensure_object_mode(view3d_context)
        _run_operator(op, view3d_context=view3d_context, **kwargs)
        view_layer = view3d_context.get("view_layer") if view3d_context else bpy.context.view_layer
        obj = view_layer.objects.active
        if obj is None:
            raise RuntimeError(f"Blender created no active object for {shape}")
        if name:
            obj.name = name
            if obj.data:
                obj.data.name = name
        obj.scale = mathutils.Vector(scale)
        return {"name": obj.name, "type": obj.type, "shape": shape}

    def delete_object(self, name: str):
        obj = bpy.data.objects.get(name)
        if not obj:
            raise ValueError(f"Object not found: {name}")
        bpy.data.objects.remove(obj, do_unlink=True)
        return {"deleted": name}

    def set_object_transform(
        self,
        name: str,
        location=None,
        rotation=None,
        scale=None,
    ):
        obj = bpy.data.objects.get(name)
        if not obj:
            raise ValueError(f"Object not found: {name}")
        if location is not None:
            obj.location = mathutils.Vector(location)
        if rotation is not None:
            obj.rotation_euler = mathutils.Euler(rotation)
        if scale is not None:
            obj.scale = mathutils.Vector(scale)
        return {
            "name": obj.name,
            "location": list(obj.location),
            "rotation_euler": list(obj.rotation_euler),
            "scale": list(obj.scale),
        }

    def set_material(
        self,
        object_name: str,
        material_name: str = "",
        color=(0.8, 0.8, 0.8, 1.0),
        metallic: float = 0.0,
        roughness: float = 0.5,
        create_new: bool = True,
    ):
        obj = bpy.data.objects.get(object_name)
        if not obj:
            raise ValueError(f"Object not found: {object_name}")

        mat_name = material_name or f"{object_name}_Material"
        if create_new:
            mat = bpy.data.materials.new(name=mat_name)
        else:
            mat = bpy.data.materials.get(mat_name)
            if mat is None:
                raise ValueError(
                    f"Material not found: {mat_name}. Set create_new=true to create it."
                )
        mat.use_nodes = True
        nodes = mat.node_tree.nodes
        bsdf = nodes.get("Principled BSDF")
        if bsdf:
            bsdf.inputs["Base Color"].default_value = tuple(color)
            if "Metallic" in bsdf.inputs:
                bsdf.inputs["Metallic"].default_value = float(metallic)
            if "Roughness" in bsdf.inputs:
                bsdf.inputs["Roughness"].default_value = float(roughness)

        if obj.data and hasattr(obj.data, "materials"):
            if obj.data.materials:
                obj.data.materials[0] = mat
            else:
                obj.data.materials.append(mat)

        return {
            "object": object_name,
            "material": mat.name,
            "color": list(color),
            "metallic": metallic,
            "roughness": roughness,
        }

    def select_objects(self, names=None, mode: str = "REPLACE"):
        names = names or []
        mode = mode.upper()
        if mode not in {"REPLACE", "ADD"}:
            raise ValueError("mode must be REPLACE or ADD")
        view3d_context = _find_view3d_context()
        _ensure_object_mode(view3d_context)
        if mode == "REPLACE":
            _run_operator(
                bpy.ops.object.select_all,
                view3d_context=view3d_context,
                action="DESELECT",
            )

        selected = []
        not_found = []
        view_layer = view3d_context.get("view_layer") if view3d_context else bpy.context.view_layer
        for name in names:
            obj = bpy.data.objects.get(name)
            if not obj:
                not_found.append(name)
                continue
            obj.select_set(True)
            selected.append(name)
            view_layer.objects.active = obj

        return {
            "selected": selected,
            "not_found": not_found,
            "active": view_layer.objects.active.name
            if view_layer.objects.active
            else None,
        }

    def export_scene(self, filepath: str, format: str = "GLB"):
        format = format.upper()
        os.makedirs(os.path.dirname(filepath) or ".", exist_ok=True)
        view3d_context = _find_view3d_context()

        if format in {"GLB", "GLTF"}:
            export_format = "GLB" if format == "GLB" else "GLTF_SEPARATE"
            _run_operator(
                bpy.ops.export_scene.gltf,
                view3d_context=view3d_context,
                filepath=filepath,
                export_format=export_format,
            )
        elif format == "FBX":
            _run_operator(
                bpy.ops.export_scene.fbx,
                view3d_context=view3d_context,
                filepath=filepath,
            )
        elif format == "OBJ":
            if hasattr(bpy.ops.wm, "obj_export"):
                _run_operator(
                    bpy.ops.wm.obj_export,
                    view3d_context=view3d_context,
                    filepath=filepath,
                )
            else:
                _run_operator(
                    bpy.ops.export_scene.obj,
                    view3d_context=view3d_context,
                    filepath=filepath,
                )
        elif format == "BLEND":
            _run_operator(
                bpy.ops.wm.save_as_mainfile,
                view3d_context=view3d_context,
                filepath=filepath,
            )
        else:
            raise ValueError(f"Unsupported export format: {format}")

        return {"filepath": filepath, "format": format, "exists": os.path.exists(filepath)}


# --- UI / operators ---------------------------------------------------------

class PLYGONMCP_OT_StartServer(bpy.types.Operator):
    bl_idname = "plygonmcp.start_server"
    bl_label = "Start MCP Server"
    bl_description = "Start the local TCP server so Cursor can connect"

    def execute(self, context):
        global _server
        scene = context.scene
        if _server and _server.running:
            scene.plygonmcp_server_running = True
            self.report({"INFO"}, "MCP server already running")
            return {"FINISHED"}

        _server = BlenderMCPServer(host="127.0.0.1", port=scene.plygonmcp_port)
        if not _server.start():
            failure = getattr(_server, "start_failure", None)
            _server = None
            scene.plygonmcp_server_running = False
            self.report(
                {"ERROR"},
                failure
                or (
                    f"Could not start PlygonMCP on port {scene.plygonmcp_port}. "
                    "Check the system console; the port may already be in use."
                ),
            )
            return {"CANCELLED"}
        scene.plygonmcp_server_running = True
        self.report({"INFO"}, f"PlygonMCP listening on port {scene.plygonmcp_port}")
        return {"FINISHED"}


class PLYGONMCP_OT_StopServer(bpy.types.Operator):
    bl_idname = "plygonmcp.stop_server"
    bl_label = "Stop MCP Server"

    def execute(self, context):
        global _server
        if _server:
            _server.stop()
            _server = None
        context.scene.plygonmcp_server_running = False
        self.report({"INFO"}, "PlygonMCP stopped")
        return {"FINISHED"}


class PLYGONMCP_PT_Panel(bpy.types.Panel):
    bl_label = "Plygon Blender MCP"
    bl_idname = "PLYGONMCP_PT_Panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "PlygonMCP"

    def draw(self, context):
        layout = self.layout
        scene = context.scene

        layout.label(text="Local Cursor bridge", icon="LINKED")
        running = bool(_server and _server.running)
        port_row = layout.row()
        port_row.enabled = not running
        port_row.prop(scene, "plygonmcp_port")

        if not running:
            layout.operator("plygonmcp.start_server", text="Start MCP Server", icon="PLAY")
        else:
            layout.operator("plygonmcp.stop_server", text="Stop MCP Server", icon="PAUSE")
            layout.label(text=f"Online · port {_server.port}", icon="CHECKMARK")

        box = layout.box()
        box.label(text="Setup")
        col = box.column(align=True)
        col.label(text="1. This panel must say Online")
        col.label(text="2. Cursor green is not enough")
        col.label(text="3. Ping from a local Agent chat")


classes = (
    PLYGONMCP_OT_StartServer,
    PLYGONMCP_OT_StopServer,
    PLYGONMCP_PT_Panel,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)

    bpy.types.Scene.plygonmcp_port = IntProperty(
        name="Port",
        description="TCP port for the MCP bridge",
        default=DEFAULT_PORT,
        min=1024,
        max=65535,
    )
    bpy.types.Scene.plygonmcp_server_running = BoolProperty(
        default=False,
        options={"SKIP_SAVE"},
    )
    bpy.types.Scene.plygonmcp_host = StringProperty(default="127.0.0.1")


def unregister():
    global _server
    if _server:
        _server.stop()
        _server = None

    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)

    for attr in ("plygonmcp_port", "plygonmcp_server_running", "plygonmcp_host"):
        if hasattr(bpy.types.Scene, attr):
            delattr(bpy.types.Scene, attr)


if __name__ == "__main__":
    register()

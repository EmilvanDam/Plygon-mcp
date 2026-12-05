# SPDX-License-Identifier: MIT
"""Plygon Houdini MCP listener — TCP command bridge for Cursor / MCP clients.

Install via scripts/install_package.py, then in Houdini use the
PlygonMCP shelf tab → Start MCP Server.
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
import tempfile
import threading
import time
import traceback
import uuid
from contextlib import redirect_stdout

from . import __version__

try:
    import hou
except ImportError:
    raise ImportError(
        "plygon_houdini_mcp.listener must run inside Houdini (hou module required)."
    )

ADDON_PROTOCOL_VERSION = 1
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9877
MAX_BUFFER_BYTES = 4 * 1024 * 1024
MAX_PENDING_COMMANDS = 128
MAX_COMMANDS_PER_TICK = 1
MAX_AGENT_UNDO_STEPS = 32
_DIFF_LIMIT = 32
MUTATING_COMMANDS = frozenset(
    {
        "create_node",
        "delete_node",
        "set_node_parm",
        "connect_nodes",
        "layout_nodes",
        "cook_node",
        "execute_code",
        "execute_hscript",
        "save_hip",
        "create_primitive",
    }
)

_server = None
_event_loop_callback_registered = False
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
            # Messages are newline terminated. Recover after a malformed
            # frame instead of letting it block every later request.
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
# copy. The port-in-use sentence below stays generic for Houdini.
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
        "Stop the other listener or choose a free port."
    )


def _report_start_failure(server, exc: BaseException) -> None:
    if _address_in_use(exc):
        server.start_failure = _port_in_use_message(server.host, server.port)
        print(f"PlygonMCP: {server.start_failure}")
        return
    print(f"PlygonMCP: failed to start: {exc}")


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


def _node_identity(node):
    session = getattr(node, "sessionId", None)
    if callable(session):
        try:
            return ("session", int(session()))
        except (TypeError, ValueError):
            pass
    path = node.path() if hasattr(node, "path") and callable(node.path) else id(node)
    return ("path", path)


def _node_type_name(node) -> str:
    node_type = getattr(node, "type", None)
    if not callable(node_type):
        return ""
    try:
        typed = node_type()
    except Exception:
        return ""
    name = getattr(typed, "name", None)
    if callable(name):
        try:
            return str(name())
        except Exception:
            return ""
    return str(name or "")


def _parm_digest(node):
    parms = getattr(node, "parms", None)
    if not callable(parms):
        return ()
    try:
        found = list(parms())
    except Exception:
        return ()
    digest = []
    for parm in found[:32]:
        name_fn = getattr(parm, "name", None)
        try:
            name = str(name_fn()) if callable(name_fn) else ""
        except Exception:
            name = ""
        eval_fn = getattr(parm, "eval", None)
        try:
            value = eval_fn() if callable(eval_fn) else None
        except Exception:
            value = None
        digest.append((name, repr(value)))
    return tuple(digest)


def _iter_nodes():
    root_fn = getattr(hou, "node", None)
    if not callable(root_fn):
        return None
    try:
        root = root_fn("/")
    except Exception:
        return None
    if root is None:
        return None
    walker = getattr(root, "allSubChildren", None)
    if callable(walker):
        try:
            return list(walker())
        except Exception:
            return None
    nodes = []

    def walk(node):
        children = getattr(node, "children", None)
        if not callable(children):
            return
        try:
            kids = list(children())
        except Exception:
            return
        for child in kids:
            nodes.append(child)
            walk(child)

    walk(root)
    return nodes


def _snapshot_nodes():
    nodes = _iter_nodes()
    if nodes is None:
        return None
    mapped = {}
    for node in nodes:
        path = node.path() if hasattr(node, "path") and callable(node.path) else ""
        mapped[_node_identity(node)] = {
            "name": str(path),
            "signature": (_node_type_name(node), _parm_digest(node)),
        }
    return mapped


def _node_diff(before, after):
    if before is None or after is None:
        return None
    changed = _diff_maps(before, after)
    diff = {
        "scope": "nodes",
        "nodes_added": changed["added"],
        "nodes_removed": changed["removed"],
        "nodes_renamed": changed["renamed"],
        "nodes_modified": changed["modified"],
    }
    if changed["truncated"]:
        diff["truncated"] = True
    return diff


class HoudiniMCPServer:
    """Accept JSON commands over TCP and run them on Houdini's main thread."""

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
        self._agent_undo_steps = 0

    def start(self) -> bool:
        global _event_loop_callback_registered

        self.start_failure = None
        if not hou.isUIAvailable():
            print(
                "PlygonMCP: cannot start without the Houdini UI. "
                "Open the normal Houdini GUI, not hython or a batch session."
            )
            return False

        if hou.applicationVersion()[0] < 19:
            print("PlygonMCP: Houdini 19.5+ recommended")

        if self.running:
            print(f"PlygonMCP: server already running on {self.host}:{self.port}")
            if not _event_loop_callback_registered:
                hou.ui.addEventLoopCallback(self._drain_command_queue)
                _event_loop_callback_registered = True
            return True

        try:
            self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            _configure_listener_socket(self.socket)
            self.socket.bind((self.host, self.port))
            self.socket.listen(5)
            self.running = True

            self.server_thread = threading.Thread(target=self._server_loop, daemon=True)
            self.server_thread.start()

            if not _event_loop_callback_registered:
                hou.ui.addEventLoopCallback(self._drain_command_queue)
                _event_loop_callback_registered = True

            print(f"PlygonMCP: listening on {self.host}:{self.port}")
            return True
        except Exception as exc:
            _report_start_failure(self, exc)
            self.stop()
            return False

    def stop(self):
        global _event_loop_callback_registered

        self.running = False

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
        try:
            hou.ui.removeEventLoopCallback(self._drain_command_queue)
        except Exception:
            pass
        _event_loop_callback_registered = False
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
            return False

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
                    # hou.ui.addEventLoopCallback already runs this on the UI
                    # thread. Re-deferring and waiting for the main thread from
                    # here freezes Houdini (queued ping, no reply, Cursor timeout).
                    response = self.execute_command(command)
                payload = _encode_message(response)
            except Exception as e:
                traceback.print_exc()
                payload = _encode_message({"status": "error", "message": str(e)})

            try:
                client.sendall(payload)
                command_name = command.get("type") if isinstance(command, dict) else "protocol_error"
                print(f"PlygonMCP: replied {command_name}")
            except Exception:
                print("PlygonMCP: failed to send response (client gone)")
            processed += 1

        return True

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
                        # POSTing to 127.0.0.1:9877). The MCP client always sends a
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
            "list_nodes": self.list_nodes,
            "get_node_info": self.get_node_info,
            "create_node": self.create_node,
            "delete_node": self.delete_node,
            "set_node_parm": self.set_node_parm,
            "connect_nodes": self.connect_nodes,
            "layout_nodes": self.layout_nodes,
            "cook_node": self.cook_node,
            "execute_code": self.execute_code,
            "execute_hscript": self.execute_hscript,
            "get_viewport_screenshot": self.get_viewport_screenshot,
            "save_hip": self.save_hip,
            "create_primitive": self.create_primitive,
            "undo": self.undo,
        }

        handler = handlers.get(cmd_type)
        if not handler:
            return {"status": "error", "message": f"Unknown command type: {cmd_type}"}

        if cmd_type not in MUTATING_COMMANDS:
            result = self._invoke_handler(handler, cmd_type, params)
            return {"status": "success", "result": result}
        return self._run_mutating(handler, cmd_type, params)

    def _undo_api(self):
        return getattr(hou, "undos", None)

    def _undo_group(self, label: str):
        group = getattr(self._undo_api(), "group", None)
        if not callable(group):
            raise RuntimeError(
                "hou.undos.group is not available. Mutating tools need Houdini's undo stack."
            )
        return group(label)

    def _undo_labels(self):
        labels = getattr(self._undo_api(), "undoLabels", None)
        if not callable(labels):
            return None
        try:
            return list(labels())
        except Exception:
            return None

    def _perform_houdini_undo(self) -> None:
        perform = getattr(self._undo_api(), "performUndo", None)
        if not callable(perform):
            raise RuntimeError("hou.undos.performUndo is not available.")
        perform()

    def _group_landed(self, before, label: str) -> bool:
        after = self._undo_labels()
        if after is None or not after or after[0] != label:
            return False
        if before is None:
            return True
        return list(after) != list(before)

    def _run_mutating(self, handler, cmd_type, params):
        label = f"Plygon: {cmd_type}"
        before_scene = _snapshot_nodes()
        labels_before = self._undo_labels()
        entered = False
        try:
            with self._undo_group(label):
                entered = True
                result = self._invoke_handler(handler, cmd_type, params)
        except Exception as exc:
            if entered and self._group_landed(labels_before, label):
                try:
                    self._perform_houdini_undo()
                except Exception as undo_exc:
                    raise RuntimeError(
                        f"{exc}; rollback with hou.undos.performUndo failed: {undo_exc}"
                    ) from exc
            raise
        response = {"status": "success", "result": result}
        if self._group_landed(labels_before, label) or self._undo_labels() is None:
            self._agent_undo_steps += 1
            response["undo_step"] = label
        try:
            diff = _node_diff(before_scene, _snapshot_nodes())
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
                f"that have not been undone. Refusing to call hou.undos.performUndo {count} time(s)."
            )
        labels_seen = []
        label_check = "undoLabels" if self._undo_labels() is not None else "unavailable"
        for _ in range(count):
            labels = self._undo_labels()
            if labels is not None and (not labels or not str(labels[0]).startswith("Plygon:")):
                raise ValueError(
                    "The next Houdini undo label does not start with 'Plygon:'. "
                    f"Remaining recorded Plygon steps: {self._agent_undo_steps}. "
                    "A newer edit in Houdini is still on the stack."
                )
            if labels:
                labels_seen.append(str(labels[0]))
            self._perform_houdini_undo()
            self._agent_undo_steps -= 1
        return {
            "undone": count,
            "labels": labels_seen,
            "label_check": label_check,
            "remaining_agent_steps": self._agent_undo_steps,
        }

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
            "name": "Plygon Houdini MCP",
            "addon_version": [int(part) for part in __version__.split(".")],
            "protocol_version": ADDON_PROTOCOL_VERSION,
            "houdini_version": hou.applicationVersionString(),
            "hip_file": hou.hipFile.path() or "(unsaved)",
            "capabilities": sorted(
                [
                    "ping",
                    "get_addon_info",
                    "get_scene_info",
                    "list_nodes",
                    "get_node_info",
                    "create_node",
                    "delete_node",
                    "set_node_parm",
                    "connect_nodes",
                    "layout_nodes",
                    "cook_node",
                    "execute_code",
                    "execute_hscript",
                    "get_viewport_screenshot",
                    "save_hip",
                    "create_primitive",
                    "undo",
                ]
            ),
            "undo": (
                "Mutating commands run inside hou.undos.group. The undo command calls "
                "hou.undos.performUndo. When undoLabels() is available, the next label "
                "must start with 'Plygon:'."
            ),
        }

    def get_scene_info(self, limit: int = 50):
        hip_path = hou.hipFile.path()
        obj = hou.node("/obj")
        top_level = []
        if obj:
            for i, child in enumerate(obj.children()):
                if i >= limit:
                    break
                top_level.append(
                    {
                        "path": child.path(),
                        "name": child.name(),
                        "type": child.type().name(),
                        "color": list(child.color()),
                    }
                )

        frame_range = {
            "start": hou.playbar.frameRange()[0],
            "end": hou.playbar.frameRange()[1],
            "current": hou.frame(),
        }

        selected = [n.path() for n in hou.selectedNodes()]

        return {
            "hip_file": hip_path or "(unsaved)",
            "houdini_version": hou.applicationVersionString(),
            "frame_range": frame_range,
            "fps": hou.fps(),
            "obj_count": len(obj.children()) if obj else 0,
            "top_level_objects": top_level,
            "selected_nodes": selected,
            "current_node": hou.pwd().path() if hou.pwd() else None,
        }

    def list_nodes(self, parent_path: str = "/obj", node_type: str = "", recursive: bool = False):
        parent = hou.node(parent_path)
        if not parent:
            raise ValueError(f"Node not found: {parent_path}")

        nodes = []

        def collect(node):
            for child in node.children():
                if node_type and child.type().name() != node_type:
                    if recursive:
                        collect(child)
                    continue
                nodes.append(
                    {
                        "path": child.path(),
                        "name": child.name(),
                        "type": child.type().name(),
                        "inputs": [i.path() if i else None for i in child.inputs()],
                    }
                )
                if recursive:
                    collect(child)

        collect(parent)
        return {"parent": parent_path, "nodes": nodes, "count": len(nodes)}

    def get_node_info(self, node_path: str):
        node = hou.node(node_path)
        if not node:
            raise ValueError(f"Node not found: {node_path}")

        all_parms = node.parms()
        parms = []
        for parm in all_parms[:100]:
            try:
                val = parm.eval()
                if hasattr(val, "__iter__") and not isinstance(val, (str, bytes)):
                    val = list(val)
                parms.append({"name": parm.name(), "value": val, "label": parm.description()})
            except Exception:
                parms.append({"name": parm.name(), "value": None, "label": parm.description()})

        info = {
            "path": node.path(),
            "name": node.name(),
            "type": node.type().name(),
            "category": node.type().category().name(),
            "color": list(node.color()),
            "inputs": [{"index": i, "path": inp.path()} for i, inp in enumerate(node.inputs()) if inp],
            "outputs": [out.path() for out in node.outputs()],
            "display": node.isDisplayFlagSet() if hasattr(node, "isDisplayFlagSet") else None,
            "render": node.isRenderFlagSet() if hasattr(node, "isRenderFlagSet") else None,
            "parms": parms,
            "parm_count": len(all_parms),
            "children": [c.path() for c in node.children()],
        }

        if node.type().category() == hou.sopNodeTypeCategory():
            try:
                geo = node.geometry()
                if geo:
                    info["geometry"] = {
                        "points": len(geo.points()),
                        "prims": len(geo.prims()),
                        "vertices": sum(prim.numVertices() for prim in geo.prims()),
                    }
            except hou.GeometryPermissionError:
                info["geometry"] = {"error": "Geometry not accessible (may need cook)"}

        return info

    def create_node(self, parent_path: str, node_type: str, name: str = ""):
        parent = hou.node(parent_path)
        if not parent:
            raise ValueError(f"Parent node not found: {parent_path}")

        node = parent.createNode(node_type, node_name=name or node_type)
        return {"path": node.path(), "name": node.name(), "type": node.type().name()}

    def delete_node(self, node_path: str):
        node = hou.node(node_path)
        if not node:
            raise ValueError(f"Node not found: {node_path}")
        name = node.path()
        node.destroy()
        return {"deleted": name}

    def set_node_parm(self, node_path: str, parm_name: str, value):
        node = hou.node(node_path)
        if not node:
            raise ValueError(f"Node not found: {node_path}")
        parm = node.parm(parm_name)
        if parm:
            parm.set(value)
            result = parm.eval()
        else:
            parm_tuple = node.parmTuple(parm_name)
            if not parm_tuple:
                raise ValueError(f"Parameter not found: {parm_name} on {node_path}")
            if not isinstance(value, (list, tuple)):
                raise ValueError(f"Tuple parameter {parm_name} requires a list of values")
            parm_tuple.set(value)
            result = list(parm_tuple.eval())
        return {"node": node_path, "parm": parm_name, "value": result}

    def connect_nodes(self, output_node_path: str, input_node_path: str, input_index: int = 0):
        out_node = hou.node(output_node_path)
        in_node = hou.node(input_node_path)
        if not out_node:
            raise ValueError(f"Output node not found: {output_node_path}")
        if not in_node:
            raise ValueError(f"Input node not found: {input_node_path}")
        in_node.setInput(input_index, out_node)
        return {
            "output": output_node_path,
            "input": input_node_path,
            "input_index": input_index,
        }

    def layout_nodes(self, parent_path: str):
        parent = hou.node(parent_path)
        if not parent:
            raise ValueError(f"Node not found: {parent_path}")
        parent.layoutChildren()
        return {"layout": parent_path}

    def cook_node(self, node_path: str, block: bool = True):
        node = hou.node(node_path)
        if not node:
            raise ValueError(f"Node not found: {node_path}")
        node.cook(force=True, block=block)
        return {"cooked": node_path}

    def execute_code(self, code: str):
        namespace = {"hou": hou}
        capture = io.StringIO()
        with redirect_stdout(capture):
            exec(code, namespace)
        return {"executed": True, "result": capture.getvalue()}

    def execute_hscript(self, command: str):
        result = hou.hscript(command)
        return {"executed": True, "result": result}

    def get_viewport_screenshot(self, max_size: int = 1000, filepath: str = ""):
        max_size = int(max_size)
        if max_size < 2:
            raise ValueError("max_size must be at least 2 pixels")
        if not filepath:
            filepath = os.path.join(
                tempfile.gettempdir(),
                f"plygon_mcp_viewport_{os.getpid()}_{uuid.uuid4().hex}.png",
            )

        desktop = hou.ui.curDesktop()
        scene_viewer = desktop.paneTabOfType(hou.paneTabType.SceneViewer)
        if not scene_viewer:
            return {"error": "No Scene Viewer pane found. Open a Scene Viewer in Houdini."}

        viewport = scene_viewer.curViewport()
        src_w, src_h = viewport.resolutionInPixels()
        if src_w < 2 or src_h < 2:
            raise ValueError("The Scene Viewer has no drawable pixel area")
        if max(src_w, src_h) > max_size:
            scale = max_size / max(src_w, src_h)
            width = max(2, int(src_w * scale))
            height = max(2, int(src_h * scale))
        else:
            width, height = src_w, src_h

        settings = scene_viewer.flipbookSettings().stash()
        frame = hou.frame()
        settings.frameRange((frame, frame))
        settings.output(filepath)
        settings.outputToMPlay(False)
        settings.useResolution(True)
        settings.resolution((width, height))
        scene_viewer.flipbook(viewport, settings)
        if not os.path.exists(filepath):
            raise RuntimeError(f"Houdini did not create viewport screenshot: {filepath}")

        return {
            "success": True,
            "width": width,
            "height": height,
            "filepath": filepath,
        }

    def save_hip(self, filepath: str = ""):
        path = filepath or hou.hipFile.path()
        if not path:
            raise ValueError("No filepath provided and hip is unsaved")
        hou.hipFile.save(path, save_to_recent_files=True)
        return {"saved": path}

    def create_primitive(
        self,
        shape: str = "box",
        name: str = "",
        parent_path: str = "/obj",
        size: float = 1.0,
        location=(0.0, 0.0, 0.0),
    ):
        shape = shape.lower()
        sop_map = {
            "box": "box",
            "sphere": "sphere",
            "grid": "grid",
            "tube": "tube",
            "torus": "torus",
            "circle": "circle",
            "line": "line",
        }
        sop_type = sop_map.get(shape)
        if not sop_type:
            raise ValueError(f"Unknown shape: {shape}. Use one of {sorted(sop_map)}")
        size = float(size)
        if not math.isfinite(size) or size <= 0:
            raise ValueError("size must be a finite number greater than zero")
        if len(location) != 3:
            raise ValueError("location must contain exactly three values")
        location = tuple(float(component) for component in location)
        if not all(math.isfinite(component) for component in location):
            raise ValueError("location values must be finite numbers")

        parent = hou.node(parent_path)
        if not parent:
            raise ValueError(f"Parent node not found: {parent_path}")

        geo_name = name or f"{shape}_geo"
        geo = parent.createNode("geo", node_name=geo_name)

        sop = geo.createNode(sop_type, node_name=shape)
        if shape == "box":
            sop.parmTuple("size").set((size, size, size))
        elif shape == "sphere":
            sop.parmTuple("rad").set((size / 2.0,) * 3)
        elif shape == "grid":
            sop.parmTuple("size").set((size, size))
        elif shape == "tube":
            sop.parmTuple("rad").set((size / 2.0, size / 2.0))
            sop.parm("height").set(size)
        elif shape == "torus":
            sop.parmTuple("rad").set((size / 2.0, size / 8.0))
        elif shape == "circle":
            sop.parmTuple("rad").set((size / 2.0, size / 2.0))
        elif shape == "line":
            sop.parm("dist").set(size)

        sop.setDisplayFlag(True)
        sop.setRenderFlag(True)
        geo.layoutChildren()

        if any(location):
            geo.parmTuple("t").set(location)

        return {
            "geo_path": geo.path(),
            "sop_path": sop.path(),
            "shape": shape,
            "location": list(location),
        }


def start_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT):
    """Start the MCP listener (called from shelf tool or Python Shell)."""
    global _server
    if _server and _server.running:
        print(f"PlygonMCP: server already running on {_server.host}:{_server.port}")
        return _server
    _server = HoudiniMCPServer(host=host, port=port)
    if not _server.start():
        _server = None
        return None
    return _server


def stop_server():
    """Stop the MCP listener."""
    global _server
    if _server:
        _server.stop()
        _server = None
    else:
        print("PlygonMCP: server not running")


def server_status():
    """Return whether the listener is running."""
    running = bool(_server and _server.running)
    return {
        "running": running,
        "host": _server.host if _server else None,
        "port": _server.port if _server else None,
    }

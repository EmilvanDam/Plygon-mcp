from __future__ import annotations

import ast
import errno
import importlib.util
import json
import socket
import sys
import threading
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LISTENER_PATH = ROOT / "listener" / "plygon_zbrush_mcp.py"
_EXCLUSIVE_SENTINEL = 45123
_SHARED_BIND_HELPERS = (
    "_configure_listener_socket",
    "_address_in_use",
    "_report_start_failure",
)


def _function_ast(path: Path, name: str) -> str:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.dump(node, include_attributes=False)
    raise AssertionError(f"{name} missing from {path}")


def load_listener(monkeypatch, module_name="plygon_zbrush_listener_under_test"):
    spec = importlib.util.spec_from_file_location(module_name, LISTENER_PATH)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, module_name, module)
    spec.loader.exec_module(module)
    return module


class FakeZBrush:
    def __init__(self):
        self.version = 2026.1
        self.edition = 2.0
        self.calls = []
        self.values = {}
        self.next_filename = ""
        self.buttons = {
            "Tool:Geometry:Divide",
            "Tool:Geometry:DynaMesh",
            "Tool:Geometry:DynaMesh:Resolution",
            "Tool:Geometry:ZRemesher",
            "Tool:Geometry:ZRemesher:Target Polygons Count",
            "Tool:Import",
            "Tool:Export",
            "Document:Export",
            "Transform:Fit Mesh To View",
            "ZScript:Plygon MCP",
        }
        self.subtools = ["Head", "Body"]
        self.active = 0
        self.updates = 0

    def zbrush_info(self, info):
        if info == 0:
            return self.version
        if info == 1:
            return self.edition
        if info == 6:
            return 0.0
        return 0.0

    def system_info(self):
        return "Test CPU"

    def exists(self, path):
        return path in self.buttons

    def press(self, path):
        self.calls.append(("press", path))
        if path == "Document:Export" and self.next_filename:
            Path(self.next_filename).write_bytes(b"BM")
        if path == "Tool:Export" and self.next_filename:
            Path(self.next_filename).write_bytes(b"mesh")

    def set_next_filename(self, path=""):
        self.next_filename = path
        self.calls.append(("set_next_filename", path))

    def get(self, path):
        return self.values.get(path, 1.0)

    def set(self, path, value, vertical=None):
        self.values[path] = value
        self.calls.append(("set", path, value, vertical))

    def get_min(self, path):
        return 0.0

    def get_max(self, path):
        return 100.0

    def is_enabled(self, path):
        return True

    def get_subtool_count(self, index=-1):
        del index
        return len(self.subtools)

    def get_active_subtool_index(self):
        return self.active

    def get_active_tool_index(self):
        return 1

    def get_active_tool_path(self):
        return f"C:/tools/Demo.ztl/{self.subtools[self.active]}"

    def get_subtool_status(self, index=-1):
        if index < 0:
            index = self.active
        return 0x0001 if index == 0 else 0x0002

    def get_subtool_id(self, index=-1, subToolIndex=-1):
        del index
        if subToolIndex < 0:
            subToolIndex = self.active
        return 1000 + subToolIndex

    def get_subtool_folder_name(self, index=-1):
        del index
        return "Folder"

    def select_subtool(self, index=-1):
        self.calls.append(("select", index))
        if index < 0 or index >= len(self.subtools):
            return -1
        self.active = index
        return 0

    def locate_subtool_by_name(self, name):
        try:
            return self.subtools.index(name)
        except ValueError:
            return -1

    def query_mesh3d(self, prop, index=None):
        del index
        if prop == 0:
            return [8.0]
        if prop == 1:
            return [6.0]
        if prop == 2:
            return [-1.0, -2.0, -3.0, 4.0, 5.0, 6.0]
        if prop == 8:
            return [12.5]
        raise RuntimeError(f"unexpected property {prop}")

    def get_polymesh3d_area(self):
        return 3.5

    def get_polymesh3d_volume(self):
        return 9.0

    def is_polymesh3d_solid(self):
        return True

    def set_transform(self, **kwargs):
        self.calls.append(("set_transform", kwargs))

    def press_key(self, shortcut, fn=None):
        del fn
        self.calls.append(("press_key", shortcut))

    def update(self, repeat_count=1, redraw_ui=False):
        del repeat_count
        self.updates += 1
        self.calls.append(("update", redraw_ui))

    def add_subpalette(self, path):
        self.buttons.add(path)
        return True

    def add_button(self, path, info="", fn=None, **kwargs):
        del info, fn, kwargs
        self.buttons.add(path)
        self.calls.append(("add_button", path))
        return True


def _commands_module(fake: FakeZBrush):
    commands = types.ModuleType("zbrush.commands")
    for name in dir(fake):
        if name.startswith("_"):
            continue
        setattr(commands, name, getattr(fake, name))
    zbrush = types.ModuleType("zbrush")
    zbrush.commands = commands
    return zbrush, commands


class _ProbeSocket:
    def __init__(self, bind_error=None):
        self.events = []
        self.bind_error = bind_error

    def setsockopt(self, level, option, value):
        self.events.append(("setsockopt", level, option, value))

    def bind(self, address):
        self.events.append(("bind", address))
        if self.bind_error is not None:
            raise self.bind_error

    def listen(self, backlog):
        self.events.append(("listen", backlog))
        raise RuntimeError("stop-after-configure")

    def close(self):
        self.events.append(("close",))

    def getsockname(self):
        return ("127.0.0.1", 9880)


def _windows_addr_in_use():
    exc = OSError(
        0,
        "Only one usage of each socket address (protocol/network address/port) is normally permitted",
    )
    exc.winerror = 10048
    return exc


class FakeClient:
    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.closed = False
        self.sent = []

    def settimeout(self, value):
        del value

    def recv(self, _size):
        if not self._chunks:
            return b""
        return self._chunks.pop(0)

    def sendall(self, data):
        self.sent.append(data)

    def close(self):
        self.closed = True


def _http_request(method: str, body: dict) -> bytes:
    payload = json.dumps(body).encode("utf-8")
    head = (
        f"{method} / HTTP/1.1\r\n"
        "Host: 127.0.0.1:9880\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(payload)}\r\n"
        "\r\n"
    ).encode("utf-8")
    return head + payload


def _byte_chunks(payload: bytes, size: int) -> list[bytes]:
    return [payload[index : index + size] for index in range(0, len(payload), size)]


def test_listener_file_is_our_bridge():
    text = LISTENER_PATH.read_text(encoding="utf-8")
    assert "DEFAULT_PORT = 9880" in text
    assert "9876" not in text
    assert "dcc_mcp" not in text
    assert "dcc-mcp" not in text
    assert "SetTimer" in text
    assert "Maxon does not document or support SetTimer" in text
    assert "zbc.update" in text or "update(redraw_ui=True)" in text
    assert "\u2014" not in text


def test_listener_socket_policy_matches_blender():
    blender = ROOT.parent / "blender-mcp" / "addon" / "blender_mcp_addon.py"
    for name in _SHARED_BIND_HELPERS:
        assert _function_ast(LISTENER_PATH, name) == _function_ast(blender, name)


def test_listener_coerces_loopback_aliases(monkeypatch):
    listener = load_listener(monkeypatch)
    assert listener.ZBrushMCPServer(host="localhost").host == "127.0.0.1"
    assert listener.ZBrushMCPServer(host="::1").host == "127.0.0.1"
    assert listener.ZBrushMCPServer(host="").host == "127.0.0.1"


def test_listener_refuses_non_loopback(monkeypatch, capsys):
    listener = load_listener(monkeypatch)
    server = listener.ZBrushMCPServer(host="10.0.0.5", port=9880)
    assert server.start() is False
    assert "refusing to bind 10.0.0.5" in capsys.readouterr().out


def test_listener_rejects_old_zbrush(monkeypatch, capsys):
    listener = load_listener(monkeypatch)
    fake = FakeZBrush()
    fake.version = 2025.0
    server = listener.ZBrushMCPServer(zbc=fake)
    assert server.start() is False
    assert "2026.0" in capsys.readouterr().out


def test_listener_rejects_demo_edition(monkeypatch, capsys):
    listener = load_listener(monkeypatch)
    fake = FakeZBrush()
    fake.edition = 0
    server = listener.ZBrushMCPServer(zbc=fake)
    assert server.start() is False
    assert "demo" in capsys.readouterr().out.lower()


@pytest.mark.parametrize(
    ("platform_name", "exclusive"),
    [("win32", True), ("linux", False), ("darwin", False)],
)
def test_listener_socket_option_follows_platform(monkeypatch, platform_name, exclusive):
    listener = load_listener(monkeypatch)
    monkeypatch.setattr(listener.sys, "platform", platform_name)
    if exclusive:
        monkeypatch.setattr(listener.socket, "SO_EXCLUSIVEADDRUSE", _EXCLUSIVE_SENTINEL, raising=False)
    probe = _ProbeSocket()
    monkeypatch.setattr(listener.socket, "socket", lambda *args, **kwargs: probe)
    server = listener.ZBrushMCPServer()

    assert server.start() is False
    assert server.start_failure is None
    expected = _EXCLUSIVE_SENTINEL if exclusive else socket.SO_REUSEADDR
    assert probe.events[0] == ("setsockopt", socket.SOL_SOCKET, expected, 1)
    assert probe.events[1] == ("bind", ("127.0.0.1", server.port))


@pytest.mark.parametrize(
    ("platform_name", "bind_error"),
    [
        ("linux", OSError(errno.EADDRINUSE, "Address already in use")),
        ("darwin", OSError(errno.EADDRINUSE, "Address already in use")),
        ("win32", _windows_addr_in_use()),
    ],
)
def test_address_in_use_reports_a_clear_message(monkeypatch, capsys, platform_name, bind_error):
    listener = load_listener(monkeypatch)
    monkeypatch.setattr(listener.sys, "platform", platform_name)
    if platform_name == "win32":
        monkeypatch.setattr(listener.socket, "SO_EXCLUSIVEADDRUSE", _EXCLUSIVE_SENTINEL, raising=False)
    probe = _ProbeSocket(bind_error=bind_error)
    monkeypatch.setattr(listener.socket, "socket", lambda *args, **kwargs: probe)
    server = listener.ZBrushMCPServer(port=9880)

    assert server.start() is False
    message = listener._port_in_use_message("127.0.0.1", 9880)
    assert server.start_failure == message
    assert "ZBRUSH_PORT" in message
    assert f"PlygonMCP: {message}" in capsys.readouterr().out


def test_ping_waits_for_the_ui_pump(monkeypatch):
    listener = load_listener(monkeypatch)
    fake = FakeZBrush()
    server = listener.ZBrushMCPServer(port=0, zbc=fake)
    assert server.start() is True
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        client.connect(("127.0.0.1", server.port))
        client.sendall(b'{"type":"ping","params":{}}\n')
        deadline = time.time() + 2
        while server.command_queue.empty() and time.time() < deadline:
            time.sleep(0.01)
        assert not server.command_queue.empty()
        client.settimeout(0.2)
        with pytest.raises(socket.timeout):
            client.recv(4096)
        server.drain_one()
        client.settimeout(2)
        payload = json.loads(client.recv(4096).decode("utf-8"))
        assert payload["status"] == "success"
        assert payload["result"]["pong"] is True
        assert payload["result"]["zbrush_version"] == 2026.1
    finally:
        client.close()
        server.stop()


def test_zbc_is_called_on_the_drain_thread(monkeypatch):
    listener = load_listener(monkeypatch)
    fake = FakeZBrush()
    seen = {}
    original = fake.press

    def press(path):
        seen["ident"] = threading.get_ident()
        return original(path)

    fake.press = press
    server = listener.ZBrushMCPServer(port=0, zbc=fake)
    assert server.start() is True
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        client.connect(("127.0.0.1", server.port))
        client.sendall(
            json.dumps(
                {"type": "press_button", "params": {"item_path": "Tool:Geometry:Divide"}}
            ).encode("utf-8")
            + b"\n"
        )
        deadline = time.time() + 2
        while server.command_queue.empty() and time.time() < deadline:
            time.sleep(0.01)
        assert "ident" not in seen
        server.drain_one()
        assert seen["ident"] == threading.get_ident()
    finally:
        client.close()
        server.stop()


def test_commands_match_the_documented_api(monkeypatch, tmp_path):
    listener = load_listener(monkeypatch)
    fake = FakeZBrush()
    server = listener.ZBrushMCPServer(zbc=fake)

    info = server.execute_command({"type": "get_zbrush_info"})
    assert info["result"]["zbrush_version"] == 2026.1
    assert info["result"]["edition_name"] == "full"
    assert info["result"]["timer_documented_by_maxon"] is False

    listed = server.execute_command({"type": "list_subtools", "params": {"read_labels": True}})
    assert listed["result"]["count"] == 2
    assert [item["label"] for item in listed["result"]["subtools"]] == ["Head", "Body"]
    assert fake.active == 0
    assert ("select", 0) in fake.calls
    assert ("select", 1) in fake.calls

    fake.calls.clear()
    quiet = server.execute_command({"type": "list_subtools", "params": {"read_labels": False}})
    assert "label" not in quiet["result"]["subtools"][0]
    assert fake.calls == []

    selected = server.execute_command({"type": "select_subtool", "params": {"name": "Body"}})
    assert selected["result"]["index"] == 1

    mesh = server.execute_command({"type": "get_mesh_info"})["result"]
    assert mesh["point_count"] == 8
    assert mesh["face_count"] == 6
    assert mesh["bounding_box"]["x_min"] == -1.0
    assert mesh["bounding_box"]["z_max"] == 6.0
    assert mesh["mesh_area"] == 12.5
    assert mesh["subtool_area"] == 3.5
    assert mesh["subtool_volume"] == 9.0
    assert mesh["solid"] is True

    view = server.execute_command(
        {"type": "set_transform", "params": {"y_rotate": 45, "fit_view": True}}
    )
    assert view["status"] == "success"
    assert ("set_transform", {"y_rotate": 45.0}) in fake.calls
    assert ("press", "Transform:Fit Mesh To View") in fake.calls

    empty = server.execute_command({"type": "set_transform", "params": {}})
    assert empty["status"] == "error"

    value = server.execute_command(
        {"type": "set_value", "params": {"item_path": "Tool:Geometry:DynaMesh:Resolution", "value": 128}}
    )
    assert value["result"]["value"] == 128.0
    assert fake.values["Tool:Geometry:DynaMesh:Resolution"] == 128.0

    dynamesh = server.execute_command({"type": "dynamesh", "params": {"resolution": 256}})
    assert dynamesh["result"]["button"] == "Tool:Geometry:DynaMesh"
    assert dynamesh["result"]["resolution_set"] is True

    zremesh = server.execute_command({"type": "zremesh", "params": {"target_polygons": 40000}})
    assert zremesh["result"]["button"] == "Tool:Geometry:ZRemesher"
    assert fake.values["Tool:Geometry:ZRemesher:Target Polygons Count"] == 40000.0

    divided = server.execute_command({"type": "subdivide", "params": {"levels": 2}})
    assert divided["result"] == {"button": "Tool:Geometry:Divide", "levels": 2}
    assert server.execute_command({"type": "subdivide", "params": {"levels": 7}})["status"] == "error"

    source = tmp_path / "in.obj"
    source.write_text("o demo\n", encoding="utf-8")
    imported = server.execute_command({"type": "import_mesh", "params": {"filepath": str(source)}})
    assert imported["result"]["button"] == "Tool:Import"
    assert ("press", "Tool:Import") in fake.calls

    exported = tmp_path / "out.obj"
    export = server.execute_command({"type": "export_mesh", "params": {"filepath": str(exported)}})
    assert export["result"]["button"] == "Tool:Export"
    assert export["result"]["written"] is True

    shot = tmp_path / "shot.bmp"
    canvas = server.execute_command(
        {"type": "get_canvas_screenshot", "params": {"filepath": str(shot)}}
    )
    assert canvas["result"]["filepath"] == str(shot)
    assert shot.read_bytes().startswith(b"BM")

    undo = server.execute_command({"type": "undo"})
    shortcut = "CTRL+z" if sys.platform == "win32" else "CMD+z"
    assert undo["result"]["shortcut"] == shortcut

    ran = server.execute_command({"type": "execute_python", "params": {"code": "print(1 + 1)"}})
    assert ran["result"]["stdout"] == "2\n"

    missing = server.execute_command({"type": "press_button", "params": {"item_path": "Tool:NotARealButton"}})
    assert missing["status"] == "error"
    assert "UI labels" in missing["message"]


def test_execute_python_truncates_stdout(monkeypatch):
    listener = load_listener(monkeypatch)
    text = "x" * 20
    assert listener._truncate_stdout(text, limit=8).endswith("...[truncated 12 bytes]")


def test_mesh_query_failure_is_an_error(monkeypatch):
    listener = load_listener(monkeypatch)
    fake = FakeZBrush()

    def fail(*_args, **_kwargs):
        raise RuntimeError("not a mesh")

    fake.query_mesh3d = fail
    server = listener.ZBrushMCPServer(zbc=fake)
    result = server.execute_command({"type": "get_mesh_info"})
    assert result["status"] == "error"
    assert "polymesh" in result["message"]


def test_install_ui_timer_is_windows_only(monkeypatch):
    listener = load_listener(monkeypatch)
    monkeypatch.setattr(listener.sys, "platform", "linux")
    called = []
    monkeypatch.setattr(listener, "_set_windows_timer", lambda *args: called.append(args) or 9)
    assert listener.install_ui_timer(lambda: None) == 0
    assert called == []


def test_set_windows_timer_keeps_the_callback(monkeypatch):
    listener = load_listener(monkeypatch)
    ticks = []
    stored = {}

    def win_func(*_args, **_kwargs):
        def wrap(fn):
            stored["fn"] = fn
            return fn

        return wrap

    user32 = types.SimpleNamespace(
        SetTimer=lambda hwnd, ident, elapse, callback: stored.update(elapse=elapse, callback=callback) or 7,
        KillTimer=lambda hwnd, ident: stored.update(killed=ident) or True,
    )
    fake_ctypes = types.ModuleType("ctypes")
    fake_ctypes.WINFUNCTYPE = win_func
    fake_ctypes.c_void_p = object()
    fake_ctypes.c_uint = object()
    fake_ctypes.c_size_t = object()
    fake_ctypes.c_uint32 = object()
    fake_ctypes.WinDLL = lambda name, use_last_error=False: user32
    fake_ctypes.get_last_error = lambda: 0
    monkeypatch.setitem(sys.modules, "ctypes", fake_ctypes)
    monkeypatch.setattr(listener.sys, "platform", "win32")

    timer_id = listener._set_windows_timer(lambda: ticks.append("tick"), 50)
    assert timer_id == 7
    assert stored["elapse"] == 50
    stored["callback"](None, 0, 7, 0)
    assert ticks == ["tick"]
    assert listener._TIMER_CALLBACK is stored["callback"]
    listener.uninstall_ui_timer()
    assert stored["killed"] == 7
    assert listener._TIMER_CALLBACK is None


def test_serve_loop_uses_update_and_stops(monkeypatch):
    listener = load_listener(monkeypatch)
    fake = FakeZBrush()

    def update(repeat_count=1, redraw_ui=False):
        del repeat_count
        fake.updates += 1
        listener._serve_stop.set()

    fake.update = update
    server = listener.ZBrushMCPServer(port=0, zbc=fake)
    server.running = True
    server.pump_mode = "serve_button"
    listener._server = server
    listener._serve_stop.clear()
    try:
        listener._on_serve("ZScript:Plygon MCP:Serve")
        assert fake.updates == 1
        assert server.serving is False
    finally:
        listener._server = None


def test_serve_does_not_start_when_the_timer_is_active(monkeypatch, capsys):
    listener = load_listener(monkeypatch)
    fake = FakeZBrush()
    server = listener.ZBrushMCPServer(zbc=fake)
    server.running = True
    server.pump_mode = "timer"
    listener._server = server
    try:
        listener._on_serve()
        assert fake.updates == 0
        assert "already draining" in capsys.readouterr().out
    finally:
        listener._server = None


def test_main_starts_without_a_timer_off_windows(monkeypatch, capsys):
    listener = load_listener(monkeypatch)
    fake = FakeZBrush()
    zbrush, commands = _commands_module(fake)
    monkeypatch.setitem(sys.modules, "zbrush", zbrush)
    monkeypatch.setitem(sys.modules, "zbrush.commands", commands)
    monkeypatch.setenv("ZBRUSH_HOST", "127.0.0.1")
    monkeypatch.setenv("ZBRUSH_PORT", "0")
    monkeypatch.setattr(listener.sys, "platform", "linux")
    try:
        assert listener.main() == 0
        output = capsys.readouterr().out
        assert "listening on 127.0.0.1:" in output
        assert "Windows timer was not installed" in output
        assert ("add_button", "ZScript:Plygon MCP:Serve") in fake.calls
        assert listener._server is not None
        assert listener._server.pump_mode == "serve_button"
    finally:
        listener.stop_server()


def test_main_refuses_when_zbrush_is_missing(monkeypatch, capsys):
    listener = load_listener(monkeypatch)
    monkeypatch.delitem(sys.modules, "zbrush", raising=False)
    monkeypatch.delitem(sys.modules, "zbrush.commands", raising=False)
    real_import = __import__

    def blocked(name, *args, **kwargs):
        if name == "zbrush.commands" or name == "zbrush":
            raise ImportError("no zbrush")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", blocked)
    assert listener.main() == 1
    assert "zbrush.commands was not found" in capsys.readouterr().out


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS", "PATCH", "CONNECT", "TRACE"])
def test_http_request_is_rejected_before_execute_python(monkeypatch, method, capsys):
    listener = load_listener(monkeypatch)
    attack = {"type": "execute_python", "params": {"code": "print('MARKER')"}}
    server = listener.ZBrushMCPServer()
    server.running = True
    client = FakeClient([_http_request(method, attack)])

    server._handle_client(client)

    assert server.command_queue.empty()
    assert client.sent == []
    assert client.closed is True
    assert "rejected HTTP request" in capsys.readouterr().out


@pytest.mark.parametrize("chunk_size", [1, 2])
def test_split_http_request_line_is_rejected(monkeypatch, chunk_size, capsys):
    listener = load_listener(monkeypatch)
    attack = {"type": "execute_python", "params": {"code": "print('MARKER')"}}
    server = listener.ZBrushMCPServer()
    server.running = True
    client = FakeClient(_byte_chunks(_http_request("POST", attack), chunk_size))

    server._handle_client(client)

    captured = capsys.readouterr()
    assert server.command_queue.empty()
    assert "rejected HTTP request" in captured.out
    assert "MARKER" not in captured.out


@pytest.mark.parametrize("chunk_size", [1, 4])
def test_split_protocol_message_is_queued(monkeypatch, chunk_size):
    listener = load_listener(monkeypatch)
    ping = {"type": "ping", "params": {}}
    server = listener.ZBrushMCPServer()
    server.running = True
    raw = json.dumps(ping).encode("utf-8") + b"\n"
    client = FakeClient(_byte_chunks(raw, chunk_size))

    server._handle_client(client)

    command, _client, _closed, protocol_error = server.command_queue.get_nowait()
    assert command == ping
    assert protocol_error is None


def test_malformed_newline_frame_does_not_block_the_next(monkeypatch):
    listener = load_listener(monkeypatch)
    ping = {"type": "ping", "params": {}}
    commands, leftover = listener._extract_json_objects(
        b'{"type":]\n' + json.dumps(ping).encode("utf-8") + b"\n"
    )
    assert commands == [listener._MALFORMED_JSON, ping]
    assert leftover == b""

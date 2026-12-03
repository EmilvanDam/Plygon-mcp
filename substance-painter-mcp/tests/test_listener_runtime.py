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
LISTENER_PATH = ROOT / "listener" / "plygon_substance_painter_mcp.py"


class _Name:
    def __init__(self, name):
        self.name = name


class _Enum:
    def __init__(self, names):
        for name in names:
            setattr(self, name, _Name(name))


class ScopedModification:
    def __init__(self, name):
        self.name = name
        self.entered = False

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class FakeNode:
    def __init__(self, uid, name):
        self._uid = uid
        self._name = name
        self.blend = None

    def uid(self):
        return self._uid

    def get_name(self):
        return self._name

    def set_blending_mode(self, mode, channel=None):
        self.blend = (mode, channel)

    def sub_layers(self):
        return []


class FakeStack:
    def name(self):
        return "default"


class FakeTextureSet:
    def __init__(self, name):
        self.name = name
        self.stack = FakeStack()

    def all_stacks(self):
        return [self.stack]

    def get_stack(self, stack_name=""):
        del stack_name
        return self.stack

    def resolution(self):
        return (10, 10)


class FakeCamera:
    position = [0.0, 0.0, 0.0]
    rotation = [0.0, 0.0, 0.0]
    field_of_view = 50.0
    projection_type = _Name("Perspective")

    @staticmethod
    def get_default_camera():
        return FakeCamera.instance


class FakePixmap:
    def __init__(self):
        self._null = False

    def isNull(self):
        return self._null

    def width(self):
        return 32

    def height(self):
        return 16

    def save(self, path, fmt):
        del fmt
        with open(path, "wb") as handle:
            handle.write(b"\x89PNG\r\n\x1a\nfake")
        return True


class FakeWindow:
    def grab(self):
        return FakePixmap()


class FakeTimer:
    def __init__(self, parent=None):
        self.parent = parent
        self.timeout = types.SimpleNamespace(connect=self._connect)
        self.interval = 0
        self.started = False
        self.stopped = False
        self.slot = None

    def _connect(self, slot):
        self.slot = slot

    def setInterval(self, interval):
        self.interval = interval

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


def build_painter(version=(10, 1, 0)):
    painter = types.ModuleType("substance_painter")
    painter.calls = []
    painter.version_value = version
    painter.opened = True
    painter.path = "C:/work/hero.spp"
    painter.scopes = []
    painter.bakes = []
    painter.exports = []
    painter.imports = []
    painter.logs = []
    painter.events = []

    def _touch(name):
        painter.calls.append((name, threading.current_thread().name))

    def version():
        _touch("version")
        return ".".join(str(part) for part in painter.version_value)

    application = types.SimpleNamespace(
        version_info=lambda: tuple(painter.version_value),
        version=version,
    )

    def is_open():
        _touch("is_open")
        return painter.opened

    def project_open(path):
        painter.opened = True
        painter.path = path

    def save():
        if not painter.path:
            raise RuntimeError("unsaved")

    def save_as(path):
        painter.path = path

    project = types.SimpleNamespace(
        is_open=is_open,
        open=project_open,
        save=save,
        save_as=save_as,
        name=lambda: "hero",
        file_path=lambda: painter.path,
        needs_saving=lambda: False,
        is_busy=lambda: False,
        is_in_edition_state=lambda: True,
        get_uuid=lambda: "abc",
    )

    head = FakeTextureSet("Head")
    textureset = types.SimpleNamespace(
        all_texture_sets=lambda: [head],
        get_active_stack=lambda: head.stack,
        TextureSet=types.SimpleNamespace(from_name=lambda name: head if name == "Head" else None),
        ChannelType=_Enum(["BaseColor"]),
    )
    painter.head = head
    painter.node = FakeNode(7, "Fill")

    def insert_fill(position):
        painter.fill_position = position
        return painter.node

    def scope(name):
        item = ScopedModification(name)
        painter.scopes.append(item)
        return item

    layerstack = types.SimpleNamespace(
        get_root_layer_nodes=lambda stack: [painter.node],
        get_node_by_uid=lambda uid: painter.node if int(uid) == 7 else None,
        insert_fill=insert_fill,
        delete_node=lambda node: painter.__dict__.__setitem__("deleted", node.uid()),
        InsertPosition=types.SimpleNamespace(from_textureset_stack=lambda stack: ("stack", stack)),
        ScopedModification=scope,
        BlendingMode=_Enum(["Normal", "Multiply"]),
    )

    class ExportResult:
        status = _Name("Success")
        message = "ok"
        textures = {("Head", "default"): ["C:/out/Head_BaseColor.png"]}

    export = types.SimpleNamespace(
        export_project_textures=lambda config: painter.exports.append(config) or ExportResult()
    )
    baking = types.SimpleNamespace(
        bake_async=lambda target: painter.bakes.append(target),
        bake_selected_textures_async=lambda: painter.bakes.append("selected"),
    )

    class Resource:
        def identifier(self):
            return types.SimpleNamespace(url=lambda: "project://tex")

    resource = types.SimpleNamespace(
        Usage=_Enum(["TEXTURE"]),
        import_project_resource=lambda path, usage, name=None: painter.imports.append((path, usage, name))
        or Resource(),
    )
    FakeCamera.instance = FakeCamera()
    display = types.SimpleNamespace(
        Camera=FakeCamera,
        CameraProjectionType=_Enum(["Perspective", "Orthographic"]),
    )
    ui = types.SimpleNamespace(
        get_main_window=lambda: painter.window,
        show_main_window=lambda: painter.calls.append(("show", threading.current_thread().name)),
    )
    painter.window = FakeWindow()

    def connect(event, callback):
        painter.events.append((event, callback))

    event = types.SimpleNamespace(
        DISPATCHER=types.SimpleNamespace(connect=connect),
        ProjectOpened="ProjectOpened",
        ProjectSaved="ProjectSaved",
        ExportTexturesEnded="ExportTexturesEnded",
        BakingProcessEnded="BakingProcessEnded",
        ProjectCreated="ProjectCreated",
    )
    logging_mod = types.SimpleNamespace(info=lambda message: painter.logs.append(message))

    painter.application = application
    painter.project = project
    painter.textureset = textureset
    painter.layerstack = layerstack
    painter.export = export
    painter.baking = baking
    painter.resource = resource
    painter.display = display
    painter.ui = ui
    painter.event = event
    painter.logging = logging_mod
    painter.version = application.version
    return painter


def install_qt(monkeypatch, module_name="PySide6"):
    qt = types.ModuleType(module_name)
    core = types.ModuleType(f"{module_name}.QtCore")
    core.QTimer = FakeTimer
    core.created = []

    def timer_factory(parent=None):
        timer = FakeTimer(parent)
        core.created.append(timer)
        return timer

    core.QTimer = timer_factory
    qt.QtCore = core
    monkeypatch.setitem(sys.modules, module_name, qt)
    monkeypatch.setitem(sys.modules, f"{module_name}.QtCore", core)
    return core


def load_listener(monkeypatch, painter=None, qt_module="PySide6"):
    painter = painter or build_painter()
    monkeypatch.setitem(sys.modules, "substance_painter", painter)
    install_qt(monkeypatch, qt_module)
    module_name = "plygon_painter_listener_under_test"
    spec = importlib.util.spec_from_file_location(module_name, LISTENER_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, module_name, module)
    spec.loader.exec_module(module)
    return module, painter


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
        self.closed = True

    def getsockname(self):
        return ("127.0.0.1", 0)


def _function_ast(path: Path, name: str) -> str:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.dump(node, include_attributes=False)
    raise AssertionError(f"{name} missing from {path}")


def test_listener_socket_policy_matches_blender():
    blender = ROOT.parent / "blender-mcp" / "addon" / "blender_mcp_addon.py"
    for name in ("_configure_listener_socket", "_address_in_use", "_report_start_failure"):
        assert _function_ast(LISTENER_PATH, name) == _function_ast(blender, name)


@pytest.mark.parametrize("host", ["", "localhost", "::1"])
def test_listener_coerces_loopback_aliases_to_ipv4(monkeypatch, host):
    listener, _painter = load_listener(monkeypatch)
    assert listener.PainterMCPServer(host=host).host == "127.0.0.1"


def test_listener_refuses_non_loopback_bind(monkeypatch, capsys):
    listener, _painter = load_listener(monkeypatch)
    server = listener.PainterMCPServer(host="10.0.0.5", port=9881)
    assert server.start() is False
    assert "refusing to bind 10.0.0.5" in capsys.readouterr().out


def test_listener_rejects_old_painter(monkeypatch, capsys):
    painter = build_painter(version=(9, 1, 0))
    listener, _painter = load_listener(monkeypatch, painter)
    assert listener.PainterMCPServer().start() is False
    assert "10.0 or newer" in capsys.readouterr().out


def test_painter_10_0_uses_pyside2(monkeypatch):
    painter = build_painter(version=(10, 0, 5))
    listener, _painter = load_listener(monkeypatch, painter, qt_module="PySide2")
    monkeypatch.delitem(sys.modules, "PySide6", raising=False)
    server = listener.PainterMCPServer(port=0)
    assert server.start() is True
    try:
        assert server._timer.started is True
        assert server._timer.slot == server._drain_command_queue
    finally:
        server.stop()


def test_ping_waits_for_the_ui_timer(monkeypatch):
    listener, painter = load_listener(monkeypatch)
    server = listener.PainterMCPServer(port=0)
    assert server.start() is True
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        client.connect(("127.0.0.1", server.port))
        client.sendall(b'{"type":"ping","params":{}}\n')
        deadline = time.time() + 2
        while server.command_queue.empty() and time.time() < deadline:
            time.sleep(0.01)
        assert not server.command_queue.empty()
        assert painter.calls == []
        client.settimeout(0.2)
        with pytest.raises(socket.timeout):
            client.recv(4096)
        server._drain_command_queue()
        client.settimeout(2)
        payload = json.loads(client.recv(4096).decode("utf-8"))
        assert payload["status"] == "success"
        assert payload["result"]["pong"] is True
        assert painter.calls
        assert painter.calls[0][1] == threading.current_thread().name
        assert server._timer.started is True
    finally:
        client.close()
        server.stop()


def test_fill_layer_is_one_scoped_modification(monkeypatch):
    listener, painter = load_listener(monkeypatch)
    server = listener.PainterMCPServer()
    result = server.execute_command({"type": "insert_fill_layer", "params": {"texture_set": "Head"}})
    assert result["status"] == "success"
    assert result["result"]["uid"] == 7
    assert painter.scopes[-1].name == "Plygon insert fill"
    assert painter.scopes[-1].entered is True


def test_execute_python_truncates_stdout(monkeypatch):
    listener, _painter = load_listener(monkeypatch)
    server = listener.PainterMCPServer()
    result = server.execute_command(
        {"type": "execute_python", "params": {"code": "print('x' * 300000)"}}
    )
    text = result["result"]["result"]
    assert "…[truncated " in text
    assert len(text.encode("utf-8")) < listener.MAX_EXECUTE_STDOUT_BYTES + 64


def test_export_and_bake_use_documented_calls(monkeypatch):
    listener, painter = load_listener(monkeypatch)
    server = listener.PainterMCPServer()
    exported = server.execute_command(
        {
            "type": "export_textures",
            "params": {"export_path": "C:/out", "texture_set": "Head", "file_format": "png"},
        }
    )
    assert exported["result"]["status"] == "Success"
    assert painter.exports[0]["exportPath"] == "C:/out"
    baked = server.execute_command({"type": "start_bake", "params": {"texture_set": "Head"}})
    assert baked["result"]["async"] is True
    assert painter.bakes


def test_capture_writes_a_png(monkeypatch, tmp_path):
    listener, _painter = load_listener(monkeypatch)
    server = listener.PainterMCPServer()
    path = tmp_path / "grab.png"
    result = server.execute_command(
        {"type": "capture_main_window", "params": {"filepath": str(path)}}
    )
    assert result["status"] == "success"
    assert path.read_bytes().startswith(b"\x89PNG")
    assert "Qt grab" in result["result"]["note"]


def test_http_request_is_rejected(monkeypatch):
    listener, _painter = load_listener(monkeypatch)
    server = listener.PainterMCPServer(port=0)
    assert server.start() is True
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        client.connect(("127.0.0.1", server.port))
        client.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        client.settimeout(2)
        data = client.recv(4096)
        assert data == b""
    finally:
        client.close()
        server.stop()


def test_address_in_use_message(monkeypatch, capsys):
    listener, _painter = load_listener(monkeypatch)
    monkeypatch.setattr(listener.sys, "platform", "linux")
    probe = _ProbeSocket(bind_error=OSError(errno.EADDRINUSE, "Address already in use"))
    monkeypatch.setattr(listener.socket, "socket", lambda *args, **kwargs: probe)
    server = listener.PainterMCPServer(port=9881)
    assert server.start() is False
    assert "SUBSTANCE_PAINTER_PORT" in server.start_failure
    assert "9881" in capsys.readouterr().out

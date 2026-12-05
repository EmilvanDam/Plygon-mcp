from __future__ import annotations

import ast
import errno
import importlib.util
import json
import socket
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LISTENER_PATH = (
    ROOT
    / "package"
    / "scripts"
    / "python"
    / "plygon_houdini_mcp"
    / "listener.py"
)


class FakeParm:
    def __init__(self, value=0):
        self.value = value

    def set(self, value):
        self.value = value

    def eval(self):
        return self.value


class FakeParmTuple:
    def __init__(self, value=()):
        self.value = tuple(value)

    def set(self, value):
        self.value = tuple(value)

    def eval(self):
        return self.value


def load_listener(monkeypatch, **hou_overrides):
    hou = types.ModuleType("hou")
    hou.GeometryPermissionError = type("GeometryPermissionError", (Exception,), {})
    hou.isUIAvailable = lambda: True
    hou.applicationVersion = lambda: (21, 0, 0)
    hou.applicationVersionString = lambda: "21.0"
    hou.frame = lambda: 1.0
    hou.ui = types.SimpleNamespace()
    for name, value in hou_overrides.items():
        setattr(hou, name, value)
    monkeypatch.setitem(sys.modules, "hou", hou)

    module_name = "plygon_houdini_mcp._listener_runtime_test"
    spec = importlib.util.spec_from_file_location(module_name, LISTENER_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, module_name, module)
    spec.loader.exec_module(module)
    return module, hou


def test_start_rejects_headless_houdini(monkeypatch):
    listener, _hou = load_listener(monkeypatch, isUIAvailable=lambda: False)

    server = listener.HoudiniMCPServer()

    assert server.start() is False
    assert server.running is False
    assert server.socket is None


@pytest.mark.parametrize("host", ["", "localhost", "::1"])
def test_listener_coerces_loopback_aliases_to_ipv4(monkeypatch, host):
    listener, _hou = load_listener(monkeypatch)

    assert listener.HoudiniMCPServer(host=host).host == "127.0.0.1"


_EXCLUSIVE_SENTINEL = 45123
_SHARED_BIND_HELPERS = (
    "_configure_listener_socket",
    "_address_in_use",
    "_report_start_failure",
)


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


def _windows_addr_in_use():
    exc = OSError(
        0,
        "Only one usage of each socket address (protocol/network address/port) is normally permitted",
    )
    exc.winerror = 10048
    return exc


def _function_ast(path: Path, name: str) -> str:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.dump(node, include_attributes=False)
    raise AssertionError(f"{name} missing from {path}")


def test_listener_socket_policy_matches_blender():
    repo = ROOT.parent
    blender = repo / "blender-mcp" / "addon" / "blender_mcp_addon.py"
    for name in _SHARED_BIND_HELPERS:
        assert _function_ast(LISTENER_PATH, name) == _function_ast(blender, name)


@pytest.mark.parametrize(
    ("platform_name", "exclusive"),
    [("win32", True), ("linux", False), ("darwin", False)],
)
def test_listener_socket_option_follows_platform(monkeypatch, platform_name, exclusive):
    listener, _hou = load_listener(monkeypatch)
    monkeypatch.setattr(listener.sys, "platform", platform_name)
    if exclusive:
        monkeypatch.setattr(
            listener.socket, "SO_EXCLUSIVEADDRUSE", _EXCLUSIVE_SENTINEL, raising=False
        )
    probe = _ProbeSocket()
    monkeypatch.setattr(listener.socket, "socket", lambda *args, **kwargs: probe)
    server = listener.HoudiniMCPServer()

    assert server.start() is False
    assert server.start_failure is None

    expected = _EXCLUSIVE_SENTINEL if exclusive else socket.SO_REUSEADDR
    assert probe.events[0] == ("setsockopt", socket.SOL_SOCKET, expected, 1)
    assert probe.events[1] == ("bind", ("127.0.0.1", server.port))
    assert probe.events[2][0] == "listen"
    chosen = [event[2] for event in probe.events if event[0] == "setsockopt"]
    if exclusive:
        assert socket.SO_REUSEADDR not in chosen
    else:
        assert _EXCLUSIVE_SENTINEL not in chosen


@pytest.mark.parametrize(
    ("platform_name", "bind_error"),
    [
        ("linux", OSError(errno.EADDRINUSE, "Address already in use")),
        ("darwin", OSError(errno.EADDRINUSE, "Address already in use")),
        ("win32", _windows_addr_in_use()),
    ],
)
def test_address_in_use_reports_a_clear_message(monkeypatch, capsys, platform_name, bind_error):
    listener, _hou = load_listener(monkeypatch)
    monkeypatch.setattr(listener.sys, "platform", platform_name)
    if platform_name == "win32":
        monkeypatch.setattr(
            listener.socket, "SO_EXCLUSIVEADDRUSE", _EXCLUSIVE_SENTINEL, raising=False
        )
    probe = _ProbeSocket(bind_error=bind_error)
    monkeypatch.setattr(listener.socket, "socket", lambda *args, **kwargs: probe)
    server = listener.HoudiniMCPServer(port=9877)

    assert server.start() is False
    assert server.running is False
    assert server.socket is None
    message = listener._port_in_use_message("127.0.0.1", 9877)
    assert "Blender Lab" not in message
    assert server.start_failure == message
    assert f"PlygonMCP: {message}" in capsys.readouterr().out
    expected = _EXCLUSIVE_SENTINEL if platform_name == "win32" else socket.SO_REUSEADDR
    assert probe.events[0] == ("setsockopt", socket.SOL_SOCKET, expected, 1)
    if platform_name == "win32":
        assert probe.events[0][2] != socket.SO_REUSEADDR


def test_busy_port_reports_that_it_is_already_in_use(monkeypatch, capsys):
    listener, _hou = load_listener(monkeypatch)
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    port = holder.getsockname()[1]
    server = listener.HoudiniMCPServer(port=port)
    try:
        assert server.start() is False
        message = listener._port_in_use_message("127.0.0.1", port)
        assert server.start_failure == message
        assert server.running is False
        assert server.socket is None
        assert f"PlygonMCP: {message}" in capsys.readouterr().out
    finally:
        if server.running:
            server.stop()
        holder.close()


def test_other_bind_errors_stay_generic(monkeypatch, capsys):
    listener, _hou = load_listener(monkeypatch)
    probe = _ProbeSocket(bind_error=OSError("network is down"))
    monkeypatch.setattr(listener.socket, "socket", lambda *args, **kwargs: probe)
    server = listener.HoudiniMCPServer()

    assert server.start() is False
    assert server.start_failure is None
    assert "failed to start: network is down" in capsys.readouterr().out


def test_real_socket_option_matches_this_platform(monkeypatch):
    listener, _hou = load_listener(monkeypatch)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener._configure_listener_socket(sock)
        if sys.platform == "win32":
            assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE) == 1
            assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR) == 0
        else:
            assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR) == 1
    finally:
        sock.close()


def test_listener_extracts_concatenated_commands(monkeypatch):
    listener, _hou = load_listener(monkeypatch)
    ping = {"type": "ping", "params": {}}
    scene = {"type": "get_scene_info", "params": {"limit": 5}}

    commands, leftover = listener._extract_json_objects(
        (json.dumps(ping) + json.dumps(scene)).encode("utf-8")
    )

    assert commands == [ping, scene]
    assert leftover == b""
    assert listener._encode_message(ping).endswith(b"\n")


def test_listener_recovers_after_malformed_newline_frame(monkeypatch):
    listener, _hou = load_listener(monkeypatch)
    ping = {"type": "ping", "params": {}}

    commands, leftover = listener._extract_json_objects(
        b'{"type":]\n' + json.dumps(ping).encode("utf-8") + b"\n"
    )

    assert commands == [listener._MALFORMED_JSON, ping]
    assert leftover == b""


def test_listener_protocol_work_is_bounded(monkeypatch):
    listener, _hou = load_listener(monkeypatch)
    server = listener.HoudiniMCPServer()

    assert listener.MAX_BUFFER_BYTES == 4 * 1024 * 1024
    assert listener.MAX_PENDING_COMMANDS == 128
    assert server.command_queue.maxsize == listener.MAX_PENDING_COMMANDS
    assert listener.MAX_COMMANDS_PER_TICK == 1


def test_disconnected_client_work_is_discarded(monkeypatch):
    listener, _hou = load_listener(monkeypatch)
    server = listener.HoudiniMCPServer()
    server.running = True
    executed = []
    server.execute_command = executed.append
    closed = types.SimpleNamespace(is_set=lambda: True)
    server.command_queue.put_nowait(({"type": "ping"}, object(), closed, None))

    server._drain_command_queue()

    assert executed == []
    assert server.command_queue.empty()


def test_set_node_parm_supports_tuple_names(monkeypatch):
    tuple_parm = FakeParmTuple((0.0, 0.0, 0.0))
    node = types.SimpleNamespace(
        parm=lambda name: None,
        parmTuple=lambda name: tuple_parm if name == "t" else None,
    )
    listener, _hou = load_listener(
        monkeypatch,
        node=lambda path: node if path == "/obj/geo1" else None,
    )

    result = listener.HoudiniMCPServer().set_node_parm(
        "/obj/geo1", "t", [1.0, 2.0, 3.0]
    )

    assert tuple_parm.value == (1.0, 2.0, 3.0)
    assert result["value"] == [1.0, 2.0, 3.0]


def test_list_nodes_keeps_disconnected_input_slots(monkeypatch):
    upstream = types.SimpleNamespace(path=lambda: "/obj/geo1/upstream")
    child_type = types.SimpleNamespace(name=lambda: "merge")
    child = types.SimpleNamespace(
        path=lambda: "/obj/geo1/merge1",
        name=lambda: "merge1",
        type=lambda: child_type,
        inputs=lambda: (None, upstream),
    )
    parent = types.SimpleNamespace(children=lambda: (child,))
    listener, _hou = load_listener(
        monkeypatch,
        node=lambda path: parent if path == "/obj/geo1" else None,
    )

    result = listener.HoudiniMCPServer().list_nodes("/obj/geo1")

    assert result["nodes"][0]["inputs"] == [None, "/obj/geo1/upstream"]


def test_get_node_info_limits_parm_evaluation_and_counts_vertices(monkeypatch):
    category = types.SimpleNamespace(name=lambda: "Sop")
    eval_count = 0

    class InfoParm:
        def __init__(self, index):
            self.index = index

        def eval(self):
            nonlocal eval_count
            eval_count += 1
            return self.index

        def name(self):
            return f"parm{self.index}"

        def description(self):
            return f"Parameter {self.index}"

    prims = (
        types.SimpleNamespace(numVertices=lambda: 3),
        types.SimpleNamespace(numVertices=lambda: 4),
    )
    geometry = types.SimpleNamespace(
        points=lambda: (object(), object()),
        prims=lambda: prims,
    )
    node_type = types.SimpleNamespace(
        name=lambda: "box",
        category=lambda: category,
    )
    node = types.SimpleNamespace(
        path=lambda: "/obj/geo1/box1",
        name=lambda: "box1",
        type=lambda: node_type,
        color=lambda: (1.0, 1.0, 1.0),
        inputs=lambda: (),
        outputs=lambda: (),
        isDisplayFlagSet=lambda: True,
        isRenderFlagSet=lambda: True,
        parms=lambda: tuple(InfoParm(index) for index in range(150)),
        children=lambda: (),
        geometry=lambda: geometry,
    )
    listener, _hou = load_listener(
        monkeypatch,
        node=lambda path: node if path == "/obj/geo1/box1" else None,
        sopNodeTypeCategory=lambda: category,
    )

    result = listener.HoudiniMCPServer().get_node_info("/obj/geo1/box1")

    assert eval_count == 100
    assert result["parm_count"] == 150
    assert result["geometry"] == {"points": 2, "prims": 2, "vertices": 7}


class FakeCreatedNode:
    def __init__(self, path: str):
        self._path = path
        self.created = []
        self.parms = {}
        self.parm_tuples = {}
        self.display = False
        self.render = False
        self.laid_out = False

    def path(self):
        return self._path

    def createNode(self, node_type, node_name):
        child = FakeCreatedNode(f"{self._path}/{node_name}")
        child.node_type = node_type
        self.created.append(child)
        return child

    def parm(self, name):
        return self.parms.setdefault(name, FakeParm())

    def parmTuple(self, name):
        return self.parm_tuples.setdefault(name, FakeParmTuple())

    def setDisplayFlag(self, value):
        self.display = value

    def setRenderFlag(self, value):
        self.render = value

    def layoutChildren(self):
        self.laid_out = True


def test_create_primitive_validates_before_mutation_and_honors_parent(monkeypatch):
    parent = FakeCreatedNode("/obj/subnet1")
    listener, _hou = load_listener(
        monkeypatch,
        node=lambda path: parent if path == "/obj/subnet1" else None,
    )
    server = listener.HoudiniMCPServer()

    with pytest.raises(ValueError, match="Unknown shape"):
        server.create_primitive("invalid", parent_path="/obj/subnet1")
    assert parent.created == []

    result = server.create_primitive(
        "box",
        name="agent_box",
        parent_path="/obj/subnet1",
        size=2.5,
        location=[1.0, 2.0, 3.0],
    )

    geo = parent.created[0]
    sop = geo.created[0]
    assert result["geo_path"] == "/obj/subnet1/agent_box"
    assert sop.parm_tuples["size"].value == (2.5, 2.5, 2.5)
    assert geo.parm_tuples["t"].value == (1.0, 2.0, 3.0)


@pytest.mark.parametrize(
    ("size", "location", "message"),
    [
        (float("nan"), [0.0, 0.0, 0.0], "size must be a finite"),
        (float("inf"), [0.0, 0.0, 0.0], "size must be a finite"),
        (1.0, [0.0, float("nan"), 0.0], "location values must be finite"),
        (1.0, [0.0, float("inf"), 0.0], "location values must be finite"),
    ],
)
def test_create_primitive_rejects_non_finite_values_before_mutation(
    monkeypatch, size, location, message
):
    parent = FakeCreatedNode("/obj")
    listener, _hou = load_listener(
        monkeypatch,
        node=lambda path: parent if path == "/obj" else None,
    )

    with pytest.raises(ValueError, match=message):
        listener.HoudiniMCPServer().create_primitive(
            "box", parent_path="/obj", size=size, location=location
        )

    assert parent.created == []


@pytest.mark.parametrize(
    ("shape", "parm_name", "expected"),
    [
        ("sphere", "rad", (2.0, 2.0, 2.0)),
        ("grid", "size", (4.0, 4.0)),
        ("tube", "rad", (2.0, 2.0)),
        ("torus", "rad", (2.0, 0.5)),
        ("circle", "rad", (2.0, 2.0)),
    ],
)
def test_create_primitive_applies_size_to_tuple_shapes(
    monkeypatch, shape, parm_name, expected
):
    parent = FakeCreatedNode("/obj")
    listener, _hou = load_listener(
        monkeypatch,
        node=lambda path: parent if path == "/obj" else None,
    )

    listener.HoudiniMCPServer().create_primitive(
        shape, parent_path="/obj", size=4.0
    )

    sop = parent.created[0].created[0]
    assert sop.parm_tuples[parm_name].value == expected
    if shape == "tube":
        assert sop.parms["height"].value == 4.0


def test_create_line_applies_size(monkeypatch):
    parent = FakeCreatedNode("/obj")
    listener, _hou = load_listener(
        monkeypatch,
        node=lambda path: parent if path == "/obj" else None,
    )

    listener.HoudiniMCPServer().create_primitive(
        "line", parent_path="/obj", size=4.0
    )

    sop = parent.created[0].created[0]
    assert sop.parms["dist"].value == 4.0


def test_viewport_screenshot_uses_supported_flipbook_api(monkeypatch, tmp_path):
    output_calls = {}

    class Settings:
        def stash(self):
            return self

        def frameRange(self, value):
            output_calls["frame_range"] = value

        def output(self, value):
            output_calls["path"] = value

        def outputToMPlay(self, value):
            output_calls["mplay"] = value

        def useResolution(self, value):
            output_calls["use_resolution"] = value

        def resolution(self, value):
            output_calls["resolution"] = value

    viewport = types.SimpleNamespace(resolutionInPixels=lambda: (1920, 1080))
    settings = Settings()

    class SceneViewer:
        def curViewport(self):
            return viewport

        def flipbookSettings(self):
            return settings

        def flipbook(self, selected_viewport, selected_settings):
            assert selected_viewport is viewport
            assert selected_settings is settings
            Path(output_calls["path"]).write_bytes(b"png")

    scene_viewer = SceneViewer()
    desktop = types.SimpleNamespace(
        paneTabOfType=lambda pane_type: scene_viewer,
    )
    ui = types.SimpleNamespace(curDesktop=lambda: desktop)
    pane_tab_type = types.SimpleNamespace(SceneViewer=object())
    listener, _hou = load_listener(
        monkeypatch,
        ui=ui,
        paneTabType=pane_tab_type,
    )
    output = tmp_path / "viewport.png"

    result = listener.HoudiniMCPServer().get_viewport_screenshot(
        max_size=1000, filepath=str(output)
    )

    assert result["success"] is True
    assert output.read_bytes() == b"png"
    assert output_calls["resolution"] == (1000, 562)
    assert output_calls["mplay"] is False


def test_viewport_screenshot_rejects_too_small_max_size(monkeypatch):
    listener, _hou = load_listener(monkeypatch)

    with pytest.raises(ValueError, match="at least 2"):
        listener.HoudiniMCPServer().get_viewport_screenshot(max_size=1)


class FakeClient:
    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.closed = False
        self.sent = []
        self.timeout = None

    def settimeout(self, value):
        self.timeout = value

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
        "Host: 127.0.0.1:9877\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(payload)}\r\n"
        "\r\n"
    ).encode("utf-8")
    return head + payload


def test_framer_extracts_execute_code_hidden_in_http_body(monkeypatch):
    listener, _hou = load_listener(monkeypatch)
    attack = {"type": "execute_code", "params": {"code": "print('MARKER')"}}

    commands, leftover = listener._extract_json_objects(_http_request("POST", attack))

    assert attack in commands
    assert leftover == b""


@pytest.mark.parametrize(
    "method",
    ["GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS", "PATCH", "CONNECT", "TRACE"],
)
def test_http_request_is_rejected_before_execute_code(monkeypatch, method, capsys):
    listener, _hou = load_listener(monkeypatch)
    attack = {"type": "execute_code", "params": {"code": "print('MARKER')"}}
    server = listener.HoudiniMCPServer()
    server.running = True
    client = FakeClient([_http_request(method, attack)])

    server._handle_client(client)

    assert server.command_queue.empty()
    assert client.sent == []
    assert client.closed is True
    assert "rejected HTTP request" in capsys.readouterr().out


def _byte_chunks(payload: bytes, size: int) -> list[bytes]:
    return [payload[index : index + size] for index in range(0, len(payload), size)]


@pytest.mark.parametrize(
    "method",
    ["GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS", "PATCH", "CONNECT", "TRACE"],
)
@pytest.mark.parametrize("chunk_size", [1, 2])
def test_split_http_request_line_is_rejected(monkeypatch, method, chunk_size, capsys):
    listener, _hou = load_listener(monkeypatch)
    attack = {"type": "execute_code", "params": {"code": "print('MARKER')"}}
    server = listener.HoudiniMCPServer()
    server.running = True
    client = FakeClient(_byte_chunks(_http_request(method, attack), chunk_size))

    server._handle_client(client)

    captured = capsys.readouterr()
    assert server.command_queue.empty()
    assert client.sent == []
    assert client.closed is True
    assert "rejected HTTP request" in captured.out
    assert "MARKER" not in captured.out


@pytest.mark.parametrize("prefix", [b"  ", b"\n", b"\r\n"])
def test_split_http_request_after_whitespace_is_rejected(monkeypatch, prefix, capsys):
    listener, _hou = load_listener(monkeypatch)
    attack = {"type": "execute_code", "params": {"code": "print('MARKER')"}}
    server = listener.HoudiniMCPServer()
    server.running = True
    raw = prefix + _http_request("GET", attack)
    client = FakeClient(_byte_chunks(raw, 1))

    server._handle_client(client)

    captured = capsys.readouterr()
    assert server.command_queue.empty()
    assert client.sent == []
    assert client.closed is True
    assert "rejected HTTP request" in captured.out
    assert "MARKER" not in captured.out


def test_long_ambiguous_http_prefix_is_rejected(monkeypatch, capsys):
    listener, _hou = load_listener(monkeypatch)
    attack = {"type": "execute_code", "params": {"code": "print('MARKER')"}}
    server = listener.HoudiniMCPServer()
    server.running = True
    filler = b"GET /" + (b"a" * listener._HTTP_GUARD_BYTES)
    raw = filler + b" HTTP/1.1\r\n\r\n" + json.dumps(attack).encode("utf-8") + b"\n"
    client = FakeClient(
        [raw[: listener._HTTP_GUARD_BYTES], raw[listener._HTTP_GUARD_BYTES :]]
    )

    server._handle_client(client)

    captured = capsys.readouterr()
    assert server.command_queue.empty()
    assert client.sent == []
    assert client.closed is True
    assert "rejected HTTP request" in captured.out
    assert "MARKER" not in captured.out


@pytest.mark.parametrize("chunk_size", [1, 4])
def test_split_protocol_message_is_queued(monkeypatch, chunk_size):
    listener, _hou = load_listener(monkeypatch)
    ping = {"type": "ping", "params": {}}
    server = listener.HoudiniMCPServer()
    server.running = True
    raw = json.dumps(ping).encode("utf-8") + b"\n"
    client = FakeClient(_byte_chunks(raw, chunk_size))

    server._handle_client(client)

    command, _client, _closed, protocol_error = server.command_queue.get_nowait()
    assert command == ping
    assert protocol_error is None
    assert server.command_queue.empty()


def test_json_command_is_still_queued_after_http_guard(monkeypatch):
    listener, _hou = load_listener(monkeypatch)
    ping = {"type": "ping", "params": {}}
    server = listener.HoudiniMCPServer()
    server.running = True
    raw = json.dumps(ping).encode("utf-8") + b"\n"
    client = FakeClient([raw[:1], raw[1:]])

    server._handle_client(client)

    command, _client, _closed, protocol_error = server.command_queue.get_nowait()
    assert command == ping
    assert protocol_error is None
    assert server.command_queue.empty()


class _HipNode:
    def __init__(self, path, session):
        self._path = path
        self._session = session
        self._children = []
        self._type_name = "obj"

    def path(self):
        return self._path

    def name(self):
        return self._path.rsplit("/", 1)[-1]

    def sessionId(self):
        return self._session

    def type(self):
        name = self._type_name
        return types.SimpleNamespace(name=lambda: name)

    def children(self):
        return list(self._children)

    def allSubChildren(self):
        found = []
        for child in self._children:
            found.append(child)
            found.extend(child.allSubChildren())
        return found

    def parms(self):
        return []

    def createNode(self, node_type, node_name):
        child = _HipNode(f"{self._path}/{node_name}", self._session * 10 + len(self._children) + 3)
        child._type_name = node_type
        self._children.append(child)
        return child


class _FakeUndos:
    def __init__(self, push=True):
        self.stack = []
        self.calls = []
        self.push = push

    def group(self, label):
        stack = self.stack
        push = self.push

        class _Group:
            def __enter__(self_inner):
                if push:
                    stack.insert(0, label)
                return self_inner

            def __exit__(self_inner, exc_type, exc, tb):
                del self_inner, exc_type, exc, tb
                return False

        return _Group()

    def undoLabels(self):
        return tuple(self.stack)

    def performUndo(self):
        self.calls.append("undo")
        if not self.stack:
            raise RuntimeError("nothing to undo")
        self.stack.pop(0)


def test_mutation_groups_one_undo_and_reports_added_nodes(monkeypatch):
    root = _HipNode("", 1)
    obj = _HipNode("/obj", 2)
    root._children.append(obj)
    undos = _FakeUndos()

    def node(path):
        if path in {"", "/"}:
            return root
        if path == "/obj":
            return obj
        for item in root.allSubChildren():
            if item.path() == path:
                return item
        return None

    listener, _hou = load_listener(monkeypatch, node=node, undos=undos)
    server = listener.HoudiniMCPServer()
    created = server.execute_command(
        {
            "type": "create_node",
            "params": {"parent_path": "/obj", "node_type": "null", "name": "agent"},
        }
    )

    assert created["status"] == "success"
    assert created["undo_step"] == "Plygon: create_node"
    assert created["scene_diff"]["nodes_added"] == ["/obj/agent"]
    assert created["scene_diff"]["nodes_removed"] == []
    assert undos.stack == ["Plygon: create_node"]
    assert server._agent_undo_steps == 1

    undos.stack.insert(0, "User edit")
    blocked = server.execute_command({"type": "undo", "params": {"steps": 1}})
    assert blocked["status"] == "error"
    assert "Plygon:" in blocked["message"]
    assert server._agent_undo_steps == 1
    assert undos.calls == []

    undos.stack.pop(0)
    reverted = server.execute_command({"type": "undo", "params": {"steps": 1}})
    assert reverted["status"] == "success"
    assert reverted["result"]["undone"] == 1
    assert reverted["result"]["labels"] == ["Plygon: create_node"]
    assert reverted["result"]["remaining_agent_steps"] == 0
    assert undos.stack == []


def test_failed_mutation_rolls_back_only_when_the_undo_group_lands(monkeypatch):
    undos = _FakeUndos(push=True)
    listener, _hou = load_listener(monkeypatch, node=lambda path: None, undos=undos)
    failed = listener.HoudiniMCPServer().execute_command(
        {"type": "create_node", "params": {"parent_path": "/obj", "node_type": "null"}}
    )
    assert failed["status"] == "error"
    assert "Parent node not found" in failed["message"]
    assert undos.calls == ["undo"]
    assert undos.stack == []

    quiet = _FakeUndos(push=False)
    listener, _hou = load_listener(monkeypatch, node=lambda path: None, undos=quiet)
    server = listener.HoudiniMCPServer()
    failed = server.execute_command(
        {"type": "create_node", "params": {"parent_path": "/obj", "node_type": "null"}}
    )
    assert failed["status"] == "error"
    assert quiet.calls == []
    assert server._agent_undo_steps == 0

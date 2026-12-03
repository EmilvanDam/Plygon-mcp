from __future__ import annotations

import ast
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
LISTENER_PATH = ROOT / "listener" / "plygon_substance_designer_mcp.py"


class UndoGroup:
    def __init__(self, name):
        self.name = name

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class Prop:
    def __init__(self, prop_id):
        self._id = prop_id

    def getId(self):
        return self._id


class Definition:
    def __init__(self, label, inputs=None, outputs=None):
        self.label = label
        self.inputs = inputs or []
        self.outputs = outputs or []

    def getLabel(self):
        return self.label

    def getProperties(self, category):
        if getattr(category, "name", "") == "Input":
            return self.inputs
        return self.outputs


class Vec:
    def __init__(self, x, y):
        self.x = x
        self.y = y


class Node:
    def __init__(self, identifier, label="Uniform"):
        self.identifier = identifier
        self.definition = Definition(label, [Prop("outputcolor")], [Prop("output")])
        self.position = Vec(0, 0)
        self.values = {}
        self.connections = []

    def getIdentifier(self):
        return self.identifier

    def getDefinition(self):
        return self.definition

    def getPosition(self):
        return self.position

    def setPosition(self, value):
        self.position = value

    def setInputPropertyValueFromId(self, prop_id, value):
        self.values[prop_id] = value

    def newPropertyConnection(self, output_prop, dest, input_prop):
        self.connections.append((output_prop.getId(), dest.getIdentifier(), input_prop.getId()))


class Graph:
    def __init__(self):
        self.identifier = "pkg:///wood"
        self.nodes = []
        self.computed = 0
        self.deleted = []

    def getIdentifier(self):
        return self.identifier

    def getNodes(self):
        return list(self.nodes)

    def newNode(self, definition_id):
        node = Node(f"node-{len(self.nodes)}", definition_id)
        self.nodes.append(node)
        return node

    def getNodeFromId(self, node_id):
        for node in self.nodes:
            if node.identifier == node_id:
                return node
        return None

    def deleteNode(self, node):
        self.deleted.append(node.identifier)
        self.nodes = [item for item in self.nodes if item is not node]

    def compute(self):
        self.computed += 1

    def getOutputNodes(self):
        return list(self.nodes)


class Package:
    def __init__(self, path):
        self.path = path
        self.graph = Graph()

    def getIdentifier(self):
        return "package"

    def getFilePath(self):
        return self.path

    def getChildrenResources(self, recursive=False):
        del recursive
        return [self.graph]


class Category:
    def __init__(self, name):
        self.name = name


class SDValue:
    def __init__(self, kind, payload):
        self.kind = kind
        self.payload = payload

    @classmethod
    def sNew(cls, payload):
        return cls(cls.__name__, payload)


def build_sd(version="14.1.0"):
    sd = types.ModuleType("sd")
    sd.version = version
    sd.calls = []
    sd.groups = []
    graph = Graph()
    package = Package("C:/work/wood.sbs")
    sd.graph = graph
    sd.package = package

    class App:
        def getVersion(self):
            sd.calls.append(("getVersion", threading.current_thread().name))
            return sd.version

        def getPackageMgr(self):
            return types.SimpleNamespace(
                getUserPackages=lambda: [package],
                getPackages=lambda: [package],
                loadUserPackage=lambda path: package,
                savePackage=lambda pkg: sd.__dict__.__setitem__("saved", pkg),
                savePackageAs=lambda pkg, path: sd.__dict__.__setitem__("saved_as", path),
            )

        def getQtForPythonUIMgr(self):
            return types.SimpleNamespace(
                getCurrentGraph=lambda: graph,
                getCurrentGraphSelectedNodes=lambda: list(graph.nodes[:1]),
                getMainWindow=lambda: sd.window,
            )

    sd.getContext = lambda: types.SimpleNamespace(getSDApplication=lambda: App())
    sd.window = types.SimpleNamespace()

    class Pixmap:
        def isNull(self):
            return False

        def width(self):
            return 8

        def height(self):
            return 8

        def save(self, path, fmt):
            del fmt
            with open(path, "wb") as handle:
                handle.write(b"\x89PNG\r\n\x1a\nfake")
            return True

    sd.window.grab = lambda: Pixmap()

    def undo(name):
        group = UndoGroup(name)
        sd.groups.append(group)
        return group

    api = types.SimpleNamespace()
    api.sdhistoryutils = types.SimpleNamespace(
        SDHistoryUtils=types.SimpleNamespace(UndoGroup=undo)
    )
    api.sdproperty = types.SimpleNamespace(
        SDPropertyCategory=types.SimpleNamespace(Input=Category("Input"), Output=Category("Output"))
    )
    api.sdbasetypes = types.SimpleNamespace(
        float2=lambda x, y: Vec(x, y),
        int2=lambda x, y: (x, y),
        float3=lambda x, y, z: (x, y, z),
        float4=lambda x, y, z, w: (x, y, z, w),
    )
    api.sdvaluebool = types.SimpleNamespace(SDValueBool=type("SDValueBool", (SDValue,), {}))
    api.sdvalueint = types.SimpleNamespace(SDValueInt=type("SDValueInt", (SDValue,), {}))
    api.sdvaluefloat = types.SimpleNamespace(SDValueFloat=type("SDValueFloat", (SDValue,), {}))
    api.sdvaluestring = types.SimpleNamespace(SDValueString=type("SDValueString", (SDValue,), {}))
    api.sdvalueint2 = types.SimpleNamespace(SDValueInt2=type("SDValueInt2", (SDValue,), {}))
    api.sdvaluefloat3 = types.SimpleNamespace(SDValueFloat3=type("SDValueFloat3", (SDValue,), {}))
    api.sdvaluefloat4 = types.SimpleNamespace(SDValueFloat4=type("SDValueFloat4", (SDValue,), {}))
    sd.api = api
    sd.tools = types.SimpleNamespace(export=types.SimpleNamespace())
    return sd


class FakeTimer:
    def __init__(self, parent=None):
        self.parent = parent
        self.slot = None
        self.started = False
        self.timeout = types.SimpleNamespace(connect=self._connect)

    def _connect(self, slot):
        self.slot = slot

    def setInterval(self, interval):
        self.interval = interval

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


def load_listener(monkeypatch, sd_module=None):
    sd_module = sd_module or build_sd()
    monkeypatch.setitem(sys.modules, "sd", sd_module)
    qt = types.ModuleType("PySide2")
    core = types.ModuleType("PySide2.QtCore")

    def timer_factory(parent=None):
        return FakeTimer(parent)

    core.QTimer = timer_factory
    qt.QtCore = core
    monkeypatch.setitem(sys.modules, "PySide2", qt)
    monkeypatch.setitem(sys.modules, "PySide2.QtCore", core)
    module_name = "plygon_designer_listener_under_test"
    spec = importlib.util.spec_from_file_location(module_name, LISTENER_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, module_name, module)
    spec.loader.exec_module(module)
    return module, sd_module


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


def test_listener_rejects_old_designer(monkeypatch, capsys):
    listener, _sd = load_listener(monkeypatch, build_sd("11.2.0"))
    assert listener.DesignerMCPServer().start() is False
    assert "11.2.1" in capsys.readouterr().out


def test_ping_waits_for_the_ui_timer(monkeypatch):
    listener, sd_module = load_listener(monkeypatch)
    server = listener.DesignerMCPServer(port=0)
    assert server.start() is True
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        client.connect(("127.0.0.1", server.port))
        before = len(sd_module.calls)
        client.sendall(b'{"type":"ping","params":{}}\n')
        deadline = time.time() + 2
        while server.command_queue.empty() and time.time() < deadline:
            time.sleep(0.01)
        assert len(sd_module.calls) == before
        client.settimeout(0.2)
        with pytest.raises(socket.timeout):
            client.recv(4096)
        server._drain_command_queue()
        client.settimeout(2)
        payload = json.loads(client.recv(4096).decode("utf-8"))
        assert payload["result"]["pong"] is True
        assert sd_module.calls[-1][1] == threading.current_thread().name
        assert server._timer.started is True
        assert server._timer.slot == server._drain_command_queue
    finally:
        client.close()
        server.stop()


def test_create_and_connect_are_undo_groups(monkeypatch):
    listener, sd_module = load_listener(monkeypatch)
    server = listener.DesignerMCPServer()
    created = server.execute_command(
        {"type": "create_node", "params": {"definition_id": "sbs::compositing::uniform", "x": 4, "y": 8}}
    )
    assert created["status"] == "success"
    node_id = created["result"]["id"]
    assert sd_module.groups[-1].name == "Plygon create node"
    second = server.execute_command(
        {"type": "create_node", "params": {"definition_id": "sbs::compositing::blend"}}
    )
    linked = server.execute_command(
        {
            "type": "connect_nodes",
            "params": {
                "src_id": node_id,
                "src_output": "output",
                "dst_id": second["result"]["id"],
                "dst_input": "outputcolor",
            },
        }
    )
    assert linked["status"] == "success"
    source = sd_module.graph.getNodeFromId(node_id)
    assert source.connections
    colored = server.execute_command(
        {
            "type": "set_node_input",
            "params": {
                "node_id": node_id,
                "prop_id": "outputcolor",
                "value": [1, 1, 0, 1],
            },
        }
    )
    assert colored["status"] == "success"
    assert source.values["outputcolor"].kind == "SDValueFloat4"


def test_export_without_adobe_helper_writes_a_file(monkeypatch, tmp_path):
    listener, sd_module = load_listener(monkeypatch)
    server = listener.DesignerMCPServer()
    created = server.execute_command(
        {"type": "create_node", "params": {"definition_id": "sbs::compositing::output"}}
    )
    node = sd_module.graph.getNodeFromId(created["result"]["id"])

    class Texture:
        def __init__(self):
            self.path = ""

        def save(self, path):
            self.path = path
            Path(path).write_bytes(b"img")

    class Value:
        def get(self):
            return Texture()

    node.getPropertyValue = lambda prop: Value()
    result = server.execute_command(
        {"type": "export_graph_outputs", "params": {"directory": str(tmp_path), "extension": "png"}}
    )
    assert result["status"] == "success"
    assert result["result"]["used_adobe_helper"] is False
    assert result["result"]["files"]
    assert sd_module.graph.computed >= 1


def test_execute_python_is_one_undo_group(monkeypatch):
    listener, sd_module = load_listener(monkeypatch)
    server = listener.DesignerMCPServer()
    result = server.execute_command({"type": "execute_python", "params": {"code": "print(1)"}})
    assert result["result"]["result"].strip() == "1"
    assert sd_module.groups[-1].name == "Plygon execute_python"


def test_listener_refuses_non_loopback(monkeypatch, capsys):
    listener, _sd = load_listener(monkeypatch)
    assert listener.DesignerMCPServer(host="10.1.2.3").start() is False
    assert "refusing to bind" in capsys.readouterr().out

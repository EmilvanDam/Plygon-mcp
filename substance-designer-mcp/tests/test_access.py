from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "src" / "plygon_substance_designer_mcp" / "server.py"

_WRITE_PREFIXES = (
    "execute",
    "create_",
    "delete_",
    "set_",
    "export_",
    "import_",
    "save_",
    "open_",
    "undo",
    "spawn_",
    "connect_",
    "insert_",
    "press_",
    "dynamesh",
    "zremesh",
    "subdivide",
    "layout_",
    "cook_",
    "generate_",
    "start_",
    "new_",
    "select_",
    "compute_",
)


@pytest.fixture(autouse=True)
def _reset_read_only_flag():
    from plygon_substance_designer_mcp.access import set_read_only

    set_read_only(False)
    yield
    set_read_only(False)


def _decorator_names(node: ast.FunctionDef) -> list[str]:
    names = []
    for deco in node.decorator_list:
        func = deco.func if isinstance(deco, ast.Call) else deco
        if isinstance(func, ast.Name):
            names.append(func.id)
        elif isinstance(func, ast.Attribute):
            names.append(func.attr)
    return names


def _tool_names(tree: ast.AST) -> set[str]:
    names = set()
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        decorators = _decorator_names(node)
        if "tool" in decorators or "guarded_tool" in decorators:
            assert "guarded_tool" in decorators, node.name
            names.add(node.name)
    return names


def _assigned_dict(tree: ast.AST, name: str) -> dict:
    for node in tree.body:
        value = None
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == name:
            value = node.value
        elif isinstance(node, ast.Assign):
            targets = [getattr(target, "id", None) for target in node.targets]
            if name in targets:
                value = node.value
        if value is not None:
            return ast.literal_eval(value)
    raise AssertionError(f"{name} is missing")


def _expected_kind(name: str) -> str | None:
    if name.startswith(("get_", "list_", "ping_", "capture_")):
        return "read"
    if name == "rebuild" or name.startswith(_WRITE_PREFIXES):
        return "write"
    return None


def test_every_tool_is_classified_read_or_write():
    tree = ast.parse(SERVER.read_text(encoding="utf-8"))
    names = _tool_names(tree)
    access = _assigned_dict(tree, "TOOL_ACCESS")
    assert names
    assert names == set(access)
    for tool_name, kind in access.items():
        assert kind in {"read", "write"}
        expected = _expected_kind(tool_name)
        if expected is not None:
            assert kind == expected, tool_name


def test_registered_tools_match_classification_and_keep_parameters():
    pytest.importorskip("mcp")
    from plygon_substance_designer_mcp.server import TOOL_ACCESS, mcp

    manager = getattr(mcp, "_tool_manager", None)
    if manager is None or not hasattr(manager, "list_tools"):
        pytest.skip("FastMCP tool manager API unavailable")
    tools = list(manager.list_tools())
    by_name = {tool.name: tool for tool in tools}
    assert set(by_name) == set(TOOL_ACCESS)
    schema = json.dumps(getattr(by_name["create_node"], "parameters", {}))
    assert "definition_id" in schema


def test_read_only_blocks_writes_before_any_connection(monkeypatch):
    pytest.importorskip("mcp")
    from plygon_substance_designer_mcp import server

    monkeypatch.setenv("PLYGON_READ_ONLY", "1")

    def boom():
        raise AssertionError("read-only mode connected to the DCC")

    monkeypatch.setattr(server, "get_designer_connection", boom)
    with pytest.raises(server.ReadOnlyError, match="create_node"):
        server.create_node("sbs::compositing::uniform")
    with pytest.raises(server.ReadOnlyError, match="execute_python"):
        server.execute_python("print(1)")

    class Conn:
        def send_command(self, command, params=None):
            assert command == "ping"
            assert params is None or params == {} or isinstance(params, dict)
            return {"pong": True}

    monkeypatch.setattr(server, "get_designer_connection", lambda: Conn())
    assert "pong" in server.ping_designer()


@pytest.mark.parametrize("value", ["1", "true", "YES", "on"])
def test_read_only_env_accepts_common_truthy_values(monkeypatch, value):
    from plygon_substance_designer_mcp.access import read_only_enabled

    monkeypatch.setenv("PLYGON_READ_ONLY", value)
    assert read_only_enabled() is True


@pytest.mark.parametrize("value", ["", "0", "false", "no", "off"])
def test_read_only_env_rejects_other_values(monkeypatch, value):
    from plygon_substance_designer_mcp.access import read_only_enabled

    monkeypatch.setenv("PLYGON_READ_ONLY", value)
    assert read_only_enabled() is False


def test_read_only_flag_is_removed_before_the_mcp_parser():
    from plygon_substance_designer_mcp.access import consume_read_only_arg, read_only_enabled

    argv = ["plygon", "--read-only", "--transport", "stdio"]
    assert consume_read_only_arg(argv) is True
    assert argv == ["plygon", "--transport", "stdio"]
    assert read_only_enabled() is True

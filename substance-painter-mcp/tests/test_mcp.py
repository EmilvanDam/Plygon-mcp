from __future__ import annotations

import json
import socket
import threading

import pytest

from plygon_substance_painter_mcp.connection import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    PainterConnection,
    extract_one_json,
    resolve_loopback_host,
)


def test_package_defaults():
    assert DEFAULT_HOST == "127.0.0.1"
    assert DEFAULT_PORT == 9881


def test_resolve_loopback_host():
    assert resolve_loopback_host("localhost") == "127.0.0.1"
    assert resolve_loopback_host("::1") == "127.0.0.1"
    assert resolve_loopback_host("") == "127.0.0.1"
    assert resolve_loopback_host("10.0.0.5") == "10.0.0.5"


def test_extract_one_json_concatenated_payloads():
    ping = json.dumps({"status": "success", "result": {"pong": True}})
    info = json.dumps({"status": "success", "result": {"painter_version": "10.1.0"}})
    blob = (ping + info).encode("utf-8")

    with pytest.raises(json.JSONDecodeError, match="Extra data"):
        json.loads(blob.decode("utf-8"))

    first, rest = extract_one_json(blob)
    assert first == {"status": "success", "result": {"pong": True}}
    second, leftover = extract_one_json(rest)
    assert second == {"status": "success", "result": {"painter_version": "10.1.0"}}
    assert leftover.strip() == b""


def test_connection_receive_complete_json():
    payload = json.dumps({"status": "success", "result": {"pong": True}}).encode("utf-8")
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    host, port = server.getsockname()

    def serve():
        client, _address = server.accept()
        with client:
            data = client.recv(65536)
            assert b"ping" in data
            client.sendall(payload[:10])
            client.sendall(payload[10:])

    worker = threading.Thread(target=serve, daemon=True)
    worker.start()
    conn = PainterConnection(host=host, port=port)
    assert conn.connect()
    assert conn.send_command("ping") == {"pong": True}
    conn.disconnect()
    server.close()
    worker.join(timeout=2)


def test_painter_error_keeps_connection():
    err = (json.dumps({"status": "error", "message": "nope"}) + "\n").encode("utf-8")
    ok = (json.dumps({"status": "success", "result": {"pong": True}}) + "\n").encode("utf-8")
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    host, port = server.getsockname()

    def serve():
        client, _address = server.accept()
        with client:
            client.recv(65536)
            client.sendall(err)
            client.recv(65536)
            client.sendall(ok)

    worker = threading.Thread(target=serve, daemon=True)
    worker.start()
    conn = PainterConnection(host=host, port=port)
    assert conn.connect()
    with pytest.raises(RuntimeError, match="nope"):
        conn.send_command("ping")
    assert conn.sock is not None
    assert conn.send_command("ping") == {"pong": True}
    conn.disconnect()
    server.close()
    worker.join(timeout=2)


def test_painter_preserves_falsy_result():
    payload = (json.dumps({"status": "success", "result": False}) + "\n").encode("utf-8")
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    host, port = server.getsockname()

    def serve():
        client, _address = server.accept()
        with client:
            client.recv(65536)
            client.sendall(payload)

    worker = threading.Thread(target=serve, daemon=True)
    worker.start()
    conn = PainterConnection(host=host, port=port)
    assert conn.send_command("ping") is False
    conn.disconnect()
    server.close()
    worker.join(timeout=2)


def test_painter_malformed_status_keeps_aligned_connection():
    malformed = (json.dumps({"status": "unexpected"}) + "\n").encode("utf-8")
    ok = (json.dumps({"status": "success", "result": 0}) + "\n").encode("utf-8")
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    host, port = server.getsockname()

    def serve():
        client, _address = server.accept()
        with client:
            client.recv(65536)
            client.sendall(malformed)
            client.recv(65536)
            client.sendall(ok)

    worker = threading.Thread(target=serve, daemon=True)
    worker.start()
    conn = PainterConnection(host=host, port=port)
    with pytest.raises(ValueError, match="Malformed response"):
        conn.send_command("ping")
    assert conn.sock is not None
    assert conn.send_command("ping") == 0
    conn.disconnect()
    server.close()
    worker.join(timeout=2)


def test_package_version_matches_pyproject():
    import re
    from pathlib import Path

    import plygon_substance_painter_mcp

    root = Path(__file__).resolve().parents[1]
    pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^version = "([^"]+)"', pyproject, re.MULTILINE)
    assert match
    assert plygon_substance_painter_mcp.__version__ == match.group(1) == "0.2.4"
    listener = (root / "listener" / "plygon_substance_painter_mcp.py").read_text(encoding="utf-8")
    assert '__version__ = "0.2.4"' in listener


def test_blender_addon_version_stays_1_1_0():
    from pathlib import Path

    addon = Path(__file__).resolve().parents[2] / "blender-mcp" / "addon" / "blender_mcp_addon.py"
    text = addon.read_text(encoding="utf-8")
    assert '"version": (1, 1, 0)' in text


def test_registered_tools():
    from plygon_substance_painter_mcp.server import mcp

    tools = mcp._tool_manager.list_tools()
    names = {tool.name for tool in tools}
    required = {
        "ping_painter",
        "get_painter_info",
        "get_project_info",
        "open_project",
        "save_project",
        "list_texture_sets",
        "list_layers",
        "insert_fill_layer",
        "set_layer_blending",
        "delete_layer",
        "export_textures",
        "start_bake",
        "import_resource",
        "get_camera",
        "set_camera",
        "capture_main_window",
        "list_events",
        "execute_python",
    }
    assert required <= names
    execute = next(tool for tool in tools if tool.name == "execute_python")
    assert "256 KiB" in (execute.description or "")
    assert "full local code execution" in (execute.description or "")

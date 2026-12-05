from __future__ import annotations

import json
import socket
import struct
import threading

import pytest

from plygon_zbrush_mcp.connection import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    ZBrushConnection,
    extract_one_json,
    resolve_loopback_host,
)
from plygon_zbrush_mcp.server import canvas_file_to_image, decode_bmp_rgb, encode_png_rgb


def _bmp(width: int, height: int, rgb_pixel: bytes) -> bytes:
    channels = 3
    row_stride = ((channels * 8 * width + 31) // 32) * 4
    pixels = bytearray()
    for _row in range(height):
        row = bytearray()
        for _col in range(width):
            row.extend((rgb_pixel[2], rgb_pixel[1], rgb_pixel[0]))
        row.extend(b"\x00" * (row_stride - width * channels))
        pixels.extend(row)
    header = struct.pack("<2sIHHI", b"BM", 54 + len(pixels), 0, 0, 54)
    info = struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, len(pixels), 0, 0, 0, 0)
    return header + info + bytes(pixels)


def test_package_defaults():
    assert DEFAULT_HOST == "127.0.0.1"
    assert DEFAULT_PORT == 9880


def test_resolve_loopback_host():
    assert resolve_loopback_host("localhost") == "127.0.0.1"
    assert resolve_loopback_host("::1") == "127.0.0.1"
    assert resolve_loopback_host("") == "127.0.0.1"
    assert resolve_loopback_host("10.0.0.5") == "10.0.0.5"


def test_extract_one_json_concatenated_payloads():
    ping = json.dumps({"status": "success", "result": {"pong": True}})
    info = json.dumps({"status": "success", "result": {"zbrush_version": 2026.1}})
    blob = (ping + info).encode("utf-8")

    with pytest.raises(json.JSONDecodeError, match="Extra data"):
        json.loads(blob.decode("utf-8"))

    first, rest = extract_one_json(blob)
    assert first == {"status": "success", "result": {"pong": True}}
    second, leftover = extract_one_json(rest)
    assert second == {"status": "success", "result": {"zbrush_version": 2026.1}}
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
    conn = ZBrushConnection(host=host, port=port)
    assert conn.connect()
    assert conn.send_command("ping") == {"pong": True}
    conn.disconnect()
    server.close()
    worker.join(timeout=2)


def test_connection_receive_concatenated_json():
    ping = json.dumps({"status": "success", "result": {"pong": True}})
    info = json.dumps({"status": "success", "result": {"zbrush_version": 2026.1}})
    blob = (ping + info).encode("utf-8")
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    host, port = server.getsockname()

    def serve():
        client, _address = server.accept()
        with client:
            client.recv(65536)
            client.sendall(blob)
            try:
                client.recv(65536)
            except Exception:
                pass

    worker = threading.Thread(target=serve, daemon=True)
    worker.start()
    conn = ZBrushConnection(host=host, port=port)
    assert conn.connect()
    assert conn.send_command("ping") == {"pong": True}
    assert conn.send_command("get_zbrush_info") == {"zbrush_version": 2026.1}
    conn.disconnect()
    server.close()
    worker.join(timeout=2)


def test_zbrush_error_keeps_connection():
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
    conn = ZBrushConnection(host=host, port=port)
    assert conn.connect()
    with pytest.raises(RuntimeError, match="nope"):
        conn.send_command("ping")
    assert conn.sock is not None
    assert conn.send_command("ping") == {"pong": True}
    conn.disconnect()
    server.close()
    worker.join(timeout=2)


def test_zbrush_preserves_falsy_result():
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
    conn = ZBrushConnection(host=host, port=port)
    assert conn.send_command("ping") is False
    conn.disconnect()
    server.close()
    worker.join(timeout=2)


def test_zbrush_malformed_status_keeps_aligned_connection():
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
    conn = ZBrushConnection(host=host, port=port)
    with pytest.raises(ValueError, match="Malformed response"):
        conn.send_command("ping")
    assert conn.sock is not None
    assert conn.send_command("ping") == 0
    conn.disconnect()
    server.close()
    worker.join(timeout=2)


def test_bmp_round_trip_to_png():
    data = _bmp(2, 1, b"\xff\x00\x00")
    width, height, rgb = decode_bmp_rgb(data)
    assert (width, height, rgb) == (2, 1, b"\xff\x00\x00\xff\x00\x00")
    png = encode_png_rgb(width, height, rgb)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert struct.unpack(">I", png[16:20])[0] == 2
    assert struct.unpack(">I", png[20:24])[0] == 1


def test_canvas_file_to_image_converts_bmp(tmp_path):
    path = tmp_path / "canvas.bmp"
    path.write_bytes(_bmp(1, 1, b"\x00\xff\x00"))
    image = canvas_file_to_image(str(path))
    assert image._format == "png"
    assert image.data.startswith(b"\x89PNG\r\n\x1a\n")
    assert image._mime_type == "image/png"


def test_server_tools_registered():
    pytest.importorskip("mcp")
    from plygon_zbrush_mcp.server import mcp

    manager = getattr(mcp, "_tool_manager", None)
    if manager is None or not hasattr(manager, "list_tools"):
        pytest.skip("FastMCP tool manager API unavailable")
    names = {tool.name for tool in manager.list_tools()}
    for required in (
        "ping_zbrush",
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
    ):
        assert required in names


def test_package_version_matches_pyproject():
    import re
    from pathlib import Path

    import plygon_zbrush_mcp

    root = Path(__file__).resolve().parents[1]
    pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^version = "([^"]+)"', pyproject, re.MULTILINE)
    assert match
    assert plygon_zbrush_mcp.__version__ == match.group(1) == "0.2.5"
    listener = (root / "listener" / "plygon_zbrush_mcp.py").read_text(encoding="utf-8")
    assert '__version__ = "0.2.5"' in listener


def test_blender_addon_version_stays_1_1_0():
    from pathlib import Path

    addon = Path(__file__).resolve().parents[2] / "blender-mcp" / "addon" / "blender_mcp_addon.py"
    text = addon.read_text(encoding="utf-8")
    assert '"version": (1, 1, 0)' in text

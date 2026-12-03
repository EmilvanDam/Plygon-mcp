#!/usr/bin/env python3
"""Smoke-test the MCP package imports and optional live Painter ping.

  # Offline (Painter is not required). Run from substance-painter-mcp.
  python scripts/smoke_test.py

  # Live (the Painter listener must already be running)
  python scripts/smoke_test.py --live
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def check_imports() -> None:
    from plygon_substance_painter_mcp import __version__
    from plygon_substance_painter_mcp.connection import (
        DEFAULT_HOST,
        DEFAULT_PORT,
        PainterConnection,
    )
    from plygon_substance_painter_mcp.server import main, mcp

    assert __version__
    assert DEFAULT_HOST == "127.0.0.1"
    assert DEFAULT_PORT == 9881
    assert callable(main)
    assert mcp is not None
    assert PainterConnection is not None
    print(f"OK imports (version {__version__})")


def check_tool_registration() -> None:
    from plygon_substance_painter_mcp.server import mcp

    tools = getattr(mcp, "_tool_manager", None)
    if tools is not None and hasattr(tools, "list_tools"):
        names = sorted(tool.name for tool in tools.list_tools())
        print(f"OK tools registered ({len(names)}): {', '.join(names)}")
        required = {
            "ping_painter",
            "get_painter_info",
            "get_project_info",
            "list_texture_sets",
            "insert_fill_layer",
            "export_textures",
            "capture_main_window",
            "execute_python",
        }
        missing = required - set(names)
        assert not missing, f"Missing tools: {missing}"
    else:
        print("OK server module loaded (tool manager introspection unavailable)")


def check_listener_parses() -> None:
    path = ROOT / "listener" / "plygon_substance_painter_mcp.py"
    spec = importlib.util.spec_from_file_location("plygon_painter_listener_smoke", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.DEFAULT_PORT == 9881
    assert module.MINIMUM_VERSION == (10, 0, 0)
    print("OK listener module (Substance 3D Painter was not started)")


def run_live_ping(host: str, port: int) -> None:
    from plygon_substance_painter_mcp.connection import PainterConnection

    conn = PainterConnection(host=host, port=port)
    if not conn.connect():
        raise SystemExit(
            f"FAIL: could not connect to {host}:{port}. Start the listener in Painter first."
        )
    result = conn.send_command("ping")
    print("OK live ping:", json.dumps(result))
    info = conn.send_command("get_painter_info")
    print("OK painter info:", json.dumps(info, indent=2))
    conn.disconnect()


def port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", help="Ping a running Painter listener")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9881)
    args = parser.parse_args()

    check_imports()
    check_tool_registration()
    check_listener_parses()

    if args.live:
        if not port_open(args.host, args.port):
            print(
                f"FAIL: nothing listening on {args.host}:{args.port} (connection refused). "
                "Start the Painter listener."
            )
            return 1
        run_live_ping(args.host, args.port)
    else:
        print("Skip live ping (pass --live when the Painter listener is running)")

    print("All smoke checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

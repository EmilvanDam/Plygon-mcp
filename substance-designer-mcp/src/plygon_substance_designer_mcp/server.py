"""FastMCP server exposing Substance 3D Designer tools to Cursor and other MCP clients."""

from __future__ import annotations

import functools
import json
import logging
import os
import sys
import tempfile
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List, Optional

from mcp.server.fastmcp import FastMCP, Image

from .access import ReadOnlyError, consume_read_only_arg, read_only_enabled
from .connection import get_designer_connection, reset_connection

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("PlygonSubstanceDesignerMCP")

MAX_IMAGE_BYTES = 8 * 1024 * 1024


@asynccontextmanager
async def server_lifespan(server: FastMCP) -> AsyncIterator[Dict[str, Any]]:
    logger.info(
        "Plygon Substance Designer MCP starting "
        "(SUBSTANCE_DESIGNER_HOST=%s SUBSTANCE_DESIGNER_PORT=%s read_only=%s)",
        os.getenv("SUBSTANCE_DESIGNER_HOST", "127.0.0.1"),
        os.getenv("SUBSTANCE_DESIGNER_PORT", "9882"),
        read_only_enabled(),
    )
    try:
        yield {}
    finally:
        reset_connection()
        logger.info("Plygon Substance Designer MCP shut down")


mcp = FastMCP(
    "plygon-substance-designer-mcp",
    lifespan=server_lifespan,
    instructions=(
        "You are connected to a local Adobe Substance 3D Designer 11.2.1 or newer through "
        "the experimental Plygon Designer MCP. Prefer the structured tools. "
        "Graph edits are one SDHistoryUtils.UndoGroup. The public API does not document "
        "a scripted undo call, so the user undoes that group with Edit > Undo. "
        "capture_main_window is a Qt grab of the whole main window, not a 2D view render. "
        "Use execute_python only for what the other tools do not cover, in small steps. "
        "It runs inside Designer and is full local code execution. "
        "This bridge is experimental. Read-only mode (PLYGON_READ_ONLY=1 or --read-only) blocks every write tool, including execute_python. Graph edits stay one UndoGroup."
    ),
)


def _json(result: Any) -> str:
    return json.dumps(result, indent=2, default=str)


def _read_image(path: str) -> Image:
    size = os.path.getsize(path)
    if size > MAX_IMAGE_BYTES:
        raise RuntimeError(
            f"Image file is {size} bytes, above the {MAX_IMAGE_BYTES} byte limit."
        )
    with open(path, "rb") as handle:
        data = handle.read()
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise RuntimeError("Main window grab was not a PNG file.")
    return Image(data=data, format="png")


# Explicit read/write classification for every MCP tool. A test fails when a
# new tool is missing from this map. "write" includes scene edits, file writes,
# and arbitrary code execution.
TOOL_ACCESS: Dict[str, str] = {
    "ping_designer": "read",
    "get_designer_info": "read",
    "list_packages": "read",
    "get_graph_info": "read",
    "list_nodes": "read",
    "capture_main_window": "read",
    "open_package": "write",
    "save_package": "write",
    "create_node": "write",
    "set_node_input": "write",
    "connect_nodes": "write",
    "delete_node": "write",
    "compute_graph": "write",
    "export_graph_outputs": "write",
    "execute_python": "write",
}

def require_write(tool_name: str) -> None:
    kind = TOOL_ACCESS.get(tool_name)
    if kind not in ("read", "write"):
        raise RuntimeError(
            f"{tool_name} has no read/write classification. Add it to TOOL_ACCESS."
        )
    if kind == "write" and read_only_enabled():
        raise ReadOnlyError(
            f"{tool_name} is blocked. This MCP server is in read-only mode "
            "(PLYGON_READ_ONLY=1 or --read-only). "
            "Inspect, list, and screenshot tools still run. "
            "Code execution and other scene or file changes are blocked. "
            "Restart the MCP server without that variable and without --read-only to allow edits."
        )


def guarded_tool():
    """Register a FastMCP tool that checks TOOL_ACCESS before the body runs."""

    def decorate(fn):
        @functools.wraps(fn)
        def wrapped(*args, **kwargs):
            require_write(fn.__name__)
            return fn(*args, **kwargs)

        return mcp.tool()(wrapped)

    return decorate


@guarded_tool()
def ping_designer() -> str:
    """Check that the Designer listener is reachable and that the UI-thread timer answered.

    The reply includes the Designer version from SDApplication.getVersion().
    A timeout means the port is closed or a dialog is blocking Designer.
    """
    designer = get_designer_connection()
    return _json(designer.send_command("ping"))


@guarded_tool()
def get_designer_info() -> str:
    """Return the listener version, Designer version, package count, and current graph id.

    This call does not change a package. The undo and screenshot fields describe
    the limits of this bridge.
    """
    designer = get_designer_connection()
    return _json(designer.send_command("get_designer_info"))


@guarded_tool()
def list_packages(limit: int = 64) -> str:
    """List open packages and the graph identifiers inside each one."""
    designer = get_designer_connection()
    return _json(designer.send_command("list_packages", {"limit": limit}))


@guarded_tool()
def open_package(path: str) -> str:
    """Load a .sbs package with SDPackageMgr.loadUserPackage.

    path is an absolute path on this machine. The load is one undo group.
    """
    designer = get_designer_connection()
    return _json(designer.send_command("open_package", {"path": path}))


@guarded_tool()
def save_package(identifier: str = "", path: str = "", save_as: str = "") -> str:
    """Save one open package. Pass identifier or path. save_as writes a new file.

    When only one package is open, identifier and path can both be empty.
    The save is one undo group.
    """
    designer = get_designer_connection()
    return _json(
        designer.send_command(
            "save_package",
            {"identifier": identifier, "path": path, "save_as": save_as},
        )
    )


@guarded_tool()
def get_graph_info(graph_id: str = "") -> str:
    """Return the current graph identifier, node count, and selected node ids.

    Pass graph_id to read a graph that is not the active one. graph_id is the
    resource identifier.
    """
    designer = get_designer_connection()
    return _json(designer.send_command("get_graph_info", {"graph_id": graph_id}))


@guarded_tool()
def list_nodes(graph_id: str = "", limit: int = 100) -> str:
    """List nodes on a graph. Each row has an id, label, and position when available."""
    designer = get_designer_connection()
    return _json(designer.send_command("list_nodes", {"graph_id": graph_id, "limit": limit}))


@guarded_tool()
def create_node(definition_id: str, graph_id: str = "", x: float = 0.0, y: float = 0.0) -> str:
    """Create a node with SDGraph.newNode.

    definition_id is a definition string such as sbs::compositing::uniform.
    x and y are the graph position. The create is one undo group.
    """
    designer = get_designer_connection()
    return _json(
        designer.send_command(
            "create_node",
            {"definition_id": definition_id, "graph_id": graph_id, "x": x, "y": y},
        )
    )


@guarded_tool()
def set_node_input(
    node_id: str,
    prop_id: str,
    value: Any,
    value_type: str = "",
    graph_id: str = "",
) -> str:
    """Set one input property with setInputPropertyValueFromId.

    value_type is bool, int, float, string, int2, float3, or float4.
    When value_type is empty, the Python type of value selects the SDValue class.
    The change is one undo group.
    """
    designer = get_designer_connection()
    return _json(
        designer.send_command(
            "set_node_input",
            {
                "node_id": node_id,
                "prop_id": prop_id,
                "value": value,
                "value_type": value_type,
                "graph_id": graph_id,
            },
        )
    )


@guarded_tool()
def connect_nodes(
    src_id: str,
    src_output: str,
    dst_id: str,
    dst_input: str,
    graph_id: str = "",
) -> str:
    """Connect two nodes with SDNode.newPropertyConnection.

    src_output and dst_input are property ids. The connection is one undo group.
    """
    designer = get_designer_connection()
    return _json(
        designer.send_command(
            "connect_nodes",
            {
                "src_id": src_id,
                "src_output": src_output,
                "dst_id": dst_id,
                "dst_input": dst_input,
                "graph_id": graph_id,
            },
        )
    )


@guarded_tool()
def delete_node(node_id: str, graph_id: str = "") -> str:
    """Delete one node with SDGraph.deleteNode when that method exists.

    The delete is one undo group. If this Designer build has no deleteNode, the
    tool returns that error instead of guessing another removal call.
    """
    designer = get_designer_connection()
    return _json(designer.send_command("delete_node", {"node_id": node_id, "graph_id": graph_id}))


@guarded_tool()
def compute_graph(graph_id: str = "") -> str:
    """Compute a compositing graph with graph.compute().

    This is the call Adobe's output exporter makes before it reads textures.
    It can take a long time on a large graph.
    """
    designer = get_designer_connection()
    return _json(designer.send_command("compute_graph", {"graph_id": graph_id}))


@guarded_tool()
def export_graph_outputs(directory: str, extension: str = "png", graph_id: str = "") -> str:
    """Export graph output textures into directory.

    When Designer ships sd.tools.export.exportSDGraphOutputs, that function is called.
    Otherwise this bridge computes the graph and saves each output texture itself.
    extension is a file suffix such as png. The result lists files created during the call.
    """
    designer = get_designer_connection()
    return _json(
        designer.send_command(
            "export_graph_outputs",
            {"directory": directory, "extension": extension, "graph_id": graph_id},
        )
    )


@guarded_tool()
def capture_main_window() -> Image:
    """Grab the Designer main window with Qt and return a PNG.

    Designer has no documented 2D-view screenshot in the public Python pages.
    This is a Qt grab of the whole main window, so the image includes the UI.
    The window must be visible.
    """
    designer = get_designer_connection()
    temp_path = os.path.join(
        tempfile.gettempdir(), f"plygon_designer_{os.getpid()}_{uuid.uuid4().hex}.png"
    )
    written = temp_path
    try:
        result = designer.send_command("capture_main_window", {"filepath": temp_path})
        written = result.get("filepath", temp_path) if isinstance(result, dict) else temp_path
        if not os.path.exists(written):
            raise RuntimeError("Main window grab file was not created")
        return _read_image(written)
    finally:
        for candidate in {temp_path, written}:
            try:
                os.remove(candidate)
            except OSError:
                pass


@guarded_tool()
def execute_python(code: str) -> str:
    """Execute Python inside Substance 3D Designer with the sd module available.

    Break complex tasks into small steps. print() is captured and returned,
    truncated to 256 KiB with a `…[truncated N bytes]` note when the print is
    larger. This is full local code execution for any process that can open
    a TCP connection to the Designer port. The port is unauthenticated and must
    stay on loopback. Prefer the structured tools. The code runs on the
    Designer UI thread inside one undo group named Plygon execute_python.
    A long script can make Designer show as not responding.
    """
    designer = get_designer_connection()
    return _json(designer.send_command("execute_python", {"code": code}))


@mcp.prompt()
def designer_agent_strategy() -> str:
    """Recommended workflow when driving Substance 3D Designer from Cursor."""
    return """# Substance 3D Designer agent strategy (Plygon MCP, experimental)

1. Orient. Call get_designer_info, list_packages, and get_graph_info before editing.
2. Read list_nodes before connecting or deleting.
3. Prefer create_node, set_node_input, connect_nodes, and delete_node.
4. compute_graph before export_graph_outputs on a graph you just changed. Export also computes.
5. capture_main_window is a Qt grab of the whole window, not a clean 2D view.
6. There is no scripted undo. Edits are one named undo group. The user undoes it with Edit > Undo.
7. Use execute_python only for a gap in the tools above. One small step per call.
"""


def main() -> None:
    """Entry point used by Cursor / `uv run` / console script."""
    consume_read_only_arg()
    try:
        interactive = sys.stdin.isatty()
    except (AttributeError, OSError):
        interactive = False

    if interactive:
        logger.info(
            "Plygon Substance Designer MCP is waiting for an MCP client on stdin "
            "(Cursor launches this automatically. Ctrl-C to exit)."
        )
    mcp.run()


if __name__ == "__main__":
    main()

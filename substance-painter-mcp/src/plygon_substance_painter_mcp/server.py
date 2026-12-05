"""FastMCP server exposing Substance 3D Painter tools to Cursor and other MCP clients."""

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
from .connection import get_painter_connection, reset_connection

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("PlygonSubstancePainterMCP")

MAX_IMAGE_BYTES = 8 * 1024 * 1024


@asynccontextmanager
async def server_lifespan(server: FastMCP) -> AsyncIterator[Dict[str, Any]]:
    logger.info(
        "Plygon Substance Painter MCP starting (SUBSTANCE_PAINTER_HOST=%s SUBSTANCE_PAINTER_PORT=%s read_only=%s)",
        os.getenv("SUBSTANCE_PAINTER_HOST", "127.0.0.1"),
        os.getenv("SUBSTANCE_PAINTER_PORT", "9881"),
        read_only_enabled(),
    )
    try:
        yield {}
    finally:
        reset_connection()
        logger.info("Plygon Substance Painter MCP shut down")


mcp = FastMCP(
    "plygon-substance-painter-mcp",
    lifespan=server_lifespan,
    instructions=(
        "You are connected to a local Adobe Substance 3D Painter 10.1 or newer through "
        "the experimental Plygon Painter MCP. Prefer the structured tools. "
        "Layer edits are one ScopedModification. Painter has no scripted undo call, "
        "so the user undoes that group in the Painter history. "
        "capture_main_window is a Qt grab of the whole main window, not a viewport render. "
        "start_bake returns before baking finishes. "
        "Use execute_python only for what the other tools do not cover, in small steps. "
        "It runs inside Painter and is full local code execution. "
        "This bridge is not Adobe's --enable-remote-scripting HTTP port. "
        "This bridge is experimental. Read-only mode (PLYGON_READ_ONLY=1 or --read-only) blocks every write tool, including execute_python. Layer edits stay one ScopedModification group."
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
    "ping_painter": "read",
    "get_painter_info": "read",
    "get_project_info": "read",
    "list_texture_sets": "read",
    "list_layers": "read",
    "get_camera": "read",
    "capture_main_window": "read",
    "list_events": "read",
    "open_project": "write",
    "save_project": "write",
    "insert_fill_layer": "write",
    "set_layer_blending": "write",
    "delete_layer": "write",
    "export_textures": "write",
    "start_bake": "write",
    "import_resource": "write",
    "set_camera": "write",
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
def ping_painter() -> str:
    """Check that the Painter listener is reachable and that the UI-thread timer answered.

    The reply includes the Painter version string. A timeout means the port is
    closed, a dialog is blocking Painter, or the plugin was not enabled.
    """
    painter = get_painter_connection()
    return _json(painter.send_command("ping"))


@guarded_tool()
def get_painter_info() -> str:
    """Return the listener version, Painter version, and whether a project is open.

    This call does not change the project. The undo and screenshot fields describe
    the limits of this bridge.
    """
    painter = get_painter_connection()
    return _json(painter.send_command("get_painter_info"))


@guarded_tool()
def get_project_info() -> str:
    """Return the open project name, path, save state, busy flag, and texture set count.

    When no project is open the result is open false. This call does not save or export.
    """
    painter = get_painter_connection()
    return _json(painter.send_command("get_project_info"))


@guarded_tool()
def open_project(path: str) -> str:
    """Open a .spp project. path is an absolute path on this machine.

    Painter raises if another project is already open. Close that project in the UI first.
    """
    painter = get_painter_connection()
    return _json(painter.send_command("open_project", {"path": path}))


@guarded_tool()
def save_project(path: str = "") -> str:
    """Save the open project. Pass path to save a copy with Save As.

    An empty path calls project.save() and fails when the project has never been saved.
    """
    painter = get_painter_connection()
    return _json(painter.send_command("save_project", {"path": path}))


@guarded_tool()
def list_texture_sets(limit: int = 64) -> str:
    """List texture sets in the open project, with stack names and resolution when available."""
    painter = get_painter_connection()
    return _json(painter.send_command("list_texture_sets", {"limit": limit}))


@guarded_tool()
def list_layers(texture_set: str = "", limit: int = 64) -> str:
    """List layer-stack nodes on one texture set, or on the active stack when texture_set is empty.

    Each row has a uid, name, type, and depth. uid is the integer Painter uses for that node.
    """
    painter = get_painter_connection()
    return _json(
        painter.send_command(
            "list_layers",
            {"texture_set": texture_set, "limit": limit},
        )
    )


@guarded_tool()
def insert_fill_layer(texture_set: str = "") -> str:
    """Insert a fill layer at the top of a texture set stack.

    The insert is one ScopedModification named Plygon insert fill. Undo it in Painter.
    Leave texture_set empty to use the active stack.
    """
    painter = get_painter_connection()
    return _json(painter.send_command("insert_fill_layer", {"texture_set": texture_set}))


@guarded_tool()
def set_layer_blending(uid: int, mode: str, channel: str = "") -> str:
    """Set the blending mode of one layer by uid.

    mode is a BlendingMode name such as Normal or Multiply. channel is optional and
    is a ChannelType name. The change is one ScopedModification.
    """
    painter = get_painter_connection()
    return _json(
        painter.send_command(
            "set_layer_blending",
            {"uid": uid, "mode": mode, "channel": channel},
        )
    )


@guarded_tool()
def delete_layer(uid: int) -> str:
    """Delete one layer-stack node by uid. The delete is one ScopedModification."""
    painter = get_painter_connection()
    return _json(painter.send_command("delete_layer", {"uid": uid}))


@guarded_tool()
def export_textures(
    export_path: str,
    texture_set: str = "",
    preset: str = "",
    file_format: str = "png",
    bit_depth: str = "8",
) -> str:
    """Export textures with export_project_textures.

    export_path is a directory on this machine. Leave texture_set empty to export every
    texture set. preset is an export preset URL such as a starter_assets preset URL.
    file_format and bit_depth override the preset for every exported map.
    """
    painter = get_painter_connection()
    return _json(
        painter.send_command(
            "export_textures",
            {
                "export_path": export_path,
                "texture_set": texture_set,
                "preset": preset,
                "file_format": file_format,
                "bit_depth": bit_depth,
            },
        )
    )


@guarded_tool()
def start_bake(texture_set: str = "") -> str:
    """Start an asynchronous mesh-map bake.

    Pass texture_set to bake that set. Leave it empty to bake the sets selected in
    the UI. The call returns before baking finishes. get_project_info reports busy
    while Painter is still baking.
    """
    painter = get_painter_connection()
    return _json(painter.send_command("start_bake", {"texture_set": texture_set}))


@guarded_tool()
def import_resource(path: str, usage: str = "TEXTURE", name: str = "") -> str:
    """Import one file into the open project shelf with import_project_resource.

    path is an absolute file path. usage is a Usage name such as TEXTURE, COLOR_LUT,
    or ENVIRONMENT. name is optional.
    """
    painter = get_painter_connection()
    return _json(
        painter.send_command(
            "import_resource",
            {"path": path, "usage": usage, "name": name},
        )
    )


@guarded_tool()
def get_camera() -> str:
    """Read the default camera position, rotation, field of view, and projection.

    Position is x, y, z in scene space. Rotation is Euler degrees. This call does
    not move the camera. The camera API arrived in Painter 9.1.0.
    """
    painter = get_painter_connection()
    return _json(painter.send_command("get_camera"))


@guarded_tool()
def set_camera(
    position: Optional[List[float]] = None,
    rotation: Optional[List[float]] = None,
    field_of_view: Optional[float] = None,
    projection: str = "",
) -> str:
    """Set fields on the default camera. Omit a field to leave it unchanged.

    projection is Perspective or Orthographic. Field of view is degrees.
    """
    painter = get_painter_connection()
    params: Dict[str, Any] = {}
    if position is not None:
        params["position"] = position
    if rotation is not None:
        params["rotation"] = rotation
    if field_of_view is not None:
        params["field_of_view"] = field_of_view
    if projection:
        params["projection"] = projection
    return _json(painter.send_command("set_camera", params))


@guarded_tool()
def capture_main_window() -> Image:
    """Grab the Painter main window with Qt and return a PNG.

    Painter has no documented viewport screenshot function. This is a Qt grab of
    the whole main window, so the image includes the UI around the viewport.
    The window must be visible. A hidden or minimized window can produce an empty grab.
    """
    painter = get_painter_connection()
    temp_path = os.path.join(
        tempfile.gettempdir(), f"plygon_painter_{os.getpid()}_{uuid.uuid4().hex}.png"
    )
    written = temp_path
    try:
        result = painter.send_command("capture_main_window", {"filepath": temp_path})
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
def list_events(limit: int = 32) -> str:
    """Return recent Painter events the listener subscribed to.

    The listener records ProjectOpened, ProjectCreated, ProjectSaved,
    ExportTexturesEnded, and BakingProcessEnded when those event types exist.
    """
    painter = get_painter_connection()
    return _json(painter.send_command("list_events", {"limit": limit}))


@guarded_tool()
def execute_python(code: str) -> str:
    """Execute Python inside Substance 3D Painter with substance_painter available.

    Break complex tasks into small steps. print() is captured and returned,
    truncated to 256 KiB with a `…[truncated N bytes]` note when the print is
    larger. This is full local code execution for any process that can open
    a TCP connection to the Painter port. The port is unauthenticated and must
    stay on loopback. Prefer the structured tools. The code runs on the
    Painter UI thread. A long script can make Painter show as not responding.
    """
    painter = get_painter_connection()
    return _json(painter.send_command("execute_python", {"code": code}))


@mcp.prompt()
def painter_agent_strategy() -> str:
    """Recommended workflow when driving Substance 3D Painter from Cursor."""
    return """# Substance 3D Painter agent strategy (Plygon MCP, experimental)

1. Orient. Call get_painter_info and get_project_info before editing.
2. Read list_texture_sets and list_layers before inserting or deleting layers.
3. Prefer insert_fill_layer, set_layer_blending, delete_layer, import_resource, and export_textures.
4. start_bake returns immediately. Poll get_project_info until busy is false.
5. capture_main_window is a Qt grab of the whole window, not a clean viewport render.
6. There is no scripted undo. Layer tools are one history group the user can undo in Painter.
7. Use execute_python only for a gap in the tools above. One small step per call.
8. This bridge is not Adobe remote scripting on port 60041.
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
            "Plygon Substance Painter MCP is waiting for an MCP client on stdin "
            "(Cursor launches this automatically. Ctrl-C to exit)."
        )
    mcp.run()


if __name__ == "__main__":
    main()

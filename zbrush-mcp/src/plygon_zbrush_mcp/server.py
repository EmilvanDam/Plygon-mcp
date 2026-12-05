"""FastMCP server exposing ZBrush tools to Cursor and other MCP clients."""

from __future__ import annotations

import functools
import json
import logging
import os
import struct
import sys
import tempfile
import uuid
import zlib
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, Optional

from mcp.server.fastmcp import FastMCP, Image

from .access import ReadOnlyError, consume_read_only_arg, read_only_enabled
from .connection import get_zbrush_connection, reset_connection

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("PlygonZBrushMCP")

# The canvas file is read in this process, not pushed through the 4 MiB TCP frame.
MAX_CANVAS_FILE_BYTES = 8 * 1024 * 1024


@asynccontextmanager
async def server_lifespan(server: FastMCP) -> AsyncIterator[Dict[str, Any]]:
    logger.info(
        "Plygon ZBrush MCP starting (ZBRUSH_HOST=%s ZBRUSH_PORT=%s read_only=%s)",
        os.getenv("ZBRUSH_HOST", "127.0.0.1"),
        os.getenv("ZBRUSH_PORT", "9880"),
        read_only_enabled(),
    )
    try:
        yield {}
    finally:
        reset_connection()
        logger.info("Plygon ZBrush MCP shut down")


mcp = FastMCP(
    "plygon-zbrush-mcp",
    lifespan=server_lifespan,
    instructions=(
        "You are connected to a local full ZBrush 2026 or newer through the experimental "
        "Plygon ZBrush MCP. The API is GUI centered. Prefer the structured tools. "
        "Item paths are UI labels and can change between ZBrush versions. "
        "You cannot read vertex positions, normals, UVs, or polypaint. "
        "You cannot create brush strokes. Brushes have no API. "
        "Modal notes and popups block the bridge until the user dismisses them. "
        "Use execute_python only for what the other tools do not cover, in small steps. "
        "It runs inside ZBrush and is full local code execution. "
        "Save the user's tool before destructive operations. "
        "This bridge is experimental. Read-only mode (PLYGON_READ_ONLY=1 or --read-only) blocks every write tool, including execute_python and undo. The undo tool sends one shortcut."
    ),
)


def _json(result: Any) -> str:
    return json.dumps(result, indent=2, default=str)


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def encode_png_rgb(width: int, height: int, rgb: bytes) -> bytes:
    """Encode tightly packed RGB bytes as an 8-bit PNG. No dependency beyond zlib."""
    if width < 1 or height < 1:
        raise ValueError("PNG size must be positive")
    if len(rgb) != width * height * 3:
        raise ValueError("RGB buffer does not match the image size")
    rows = []
    stride = width * 3
    for y in range(height):
        rows.append(b"\x00" + rgb[y * stride : (y + 1) * stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"".join(
        (
            b"\x89PNG\r\n\x1a\n",
            _png_chunk(b"IHDR", ihdr),
            _png_chunk(b"IDAT", zlib.compress(b"".join(rows))),
            _png_chunk(b"IEND", b""),
        )
    )


def decode_bmp_rgb(data: bytes) -> tuple[int, int, bytes]:
    """Read an uncompressed 24-bit or 32-bit BMP into top-down RGB bytes."""
    if len(data) < 54 or data[:2] != b"BM":
        raise ValueError("Document export did not return a BMP file")
    pixel_offset = struct.unpack_from("<I", data, 10)[0]
    header_size = struct.unpack_from("<I", data, 14)[0]
    if header_size < 40:
        raise ValueError(f"Unsupported BMP header size {header_size}")
    width, height = struct.unpack_from("<ii", data, 18)
    _planes, bit_count = struct.unpack_from("<HH", data, 26)
    compression = struct.unpack_from("<I", data, 30)[0]
    if compression != 0:
        raise ValueError(
            "ZBrush wrote a compressed BMP. This bridge reads uncompressed BMP only."
        )
    if bit_count not in (24, 32):
        raise ValueError(f"ZBrush wrote a {bit_count}-bit BMP. 24-bit or 32-bit is required.")
    top_down = height < 0
    height = abs(height)
    width = abs(width)
    if width < 1 or height < 1:
        raise ValueError("BMP size is empty")
    row_stride = ((bit_count * width + 31) // 32) * 4
    channels = bit_count // 8
    needed = pixel_offset + row_stride * height
    if needed > len(data):
        raise ValueError("BMP pixel data is shorter than the header claims")
    rgb = bytearray(width * height * 3)
    for row in range(height):
        src_row = row if top_down else height - 1 - row
        start = pixel_offset + src_row * row_stride
        for x in range(width):
            pixel = start + x * channels
            offset = (row * width + x) * 3
            rgb[offset] = data[pixel + 2]
            rgb[offset + 1] = data[pixel + 1]
            rgb[offset + 2] = data[pixel]
    return width, height, bytes(rgb)


def canvas_file_to_image(path: str) -> Image:
    """Turn a Document:Export file into an MCP image. BMP is converted to PNG."""
    size = os.path.getsize(path)
    if size > MAX_CANVAS_FILE_BYTES:
        raise RuntimeError(
            f"Canvas file is {size} bytes, above the {MAX_CANVAS_FILE_BYTES} byte limit. "
            "Lower Document:Width and Document:Height in ZBrush, then capture again. "
            "This bridge does not resize the document, because that can open a dialog."
        )
    with open(path, "rb") as handle:
        data = handle.read()
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return Image(data=data, format="png")
    if data.startswith(b"\xff\xd8\xff"):
        return Image(data=data, format="jpeg")
    if data.startswith(b"BM"):
        width, height, rgb = decode_bmp_rgb(data)
        return Image(data=encode_png_rgb(width, height, rgb), format="png")
    raise RuntimeError(
        "Document:Export wrote a file this bridge cannot read as an image. "
        "Expected BMP, PNG, or JPEG. PSD is not converted."
    )


# Explicit read/write classification for every MCP tool. A test fails when a
# new tool is missing from this map. "write" includes scene edits, file writes,
# and arbitrary code execution.
TOOL_ACCESS: Dict[str, str] = {
    "ping_zbrush": "read",
    "get_zbrush_info": "read",
    "list_subtools": "read",
    "get_mesh_info": "read",
    "get_value": "read",
    "get_canvas_screenshot": "read",
    "select_subtool": "write",
    "set_transform": "write",
    "press_button": "write",
    "set_value": "write",
    "dynamesh": "write",
    "zremesh": "write",
    "subdivide": "write",
    "import_mesh": "write",
    "export_mesh": "write",
    "undo": "write",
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
def ping_zbrush() -> str:
    """Check that the ZBrush listener is reachable and that a UI-thread pump answered.

    The reply includes the ZBrush version from zbrush.commands.zbrush_info(0).
    A timeout means the port is closed, a popup is blocking ZBrush, or the
    Windows timer is not installed and Serve is not running.
    """
    zbrush = get_zbrush_connection()
    return _json(zbrush.send_command("ping"))


@guarded_tool()
def get_zbrush_info() -> str:
    """Return the ZBrush version, edition, active tool, and listener pump mode.

    Edition comes from zbrush_info(1): 0 demo, 1 beta, 2 full. This call does
    not change the tool. ZBrushCore is unsupported. The API has no documented
    flag that identifies ZBrushCore.
    """
    zbrush = get_zbrush_connection()
    return _json(zbrush.send_command("get_zbrush_info"))


@guarded_tool()
def list_subtools(limit: int = 64, read_labels: bool = True) -> str:
    """List subtools on the active tool.

    Each entry has an index, id, folder name, and visibility flags from
    get_subtool_status. The API has no subtool-name getter. When read_labels
    is true, the listener selects each listed subtool, reads
    get_active_tool_path(), and selects the previous subtool again. Maxon's
    subtool export example uses that path's last segment as the name.
    get_active_tool_path() itself documents the tool path, so treat label as
    a hint. limit caps how many subtools are visited.
    """
    zbrush = get_zbrush_connection()
    return _json(
        zbrush.send_command(
            "list_subtools",
            {"limit": limit, "read_labels": read_labels},
        )
    )


@guarded_tool()
def select_subtool(index: Optional[int] = None, name: str = "") -> str:
    """Select one subtool by index or by name.

    index is zero-based. name uses locate_subtool_by_name, which is a
    documented lookup. Pass one of them. Index 0 is the first subtool.
    """
    zbrush = get_zbrush_connection()
    params: Dict[str, Any] = {"name": name}
    if index is not None:
        params["index"] = index
    return _json(zbrush.send_command("select_subtool", params))


@guarded_tool()
def get_mesh_info() -> str:
    """Read counts, bounding box, area, and volume for the active subtool.

    query_mesh3d supplies point count, face count, the visible bounding box,
    and full-mesh area. get_polymesh3d_area and get_polymesh3d_volume supply
    the active subtool area and volume. is_polymesh3d_solid reports whether
    the mesh is closed. Vertex positions, normals, UVs, and polypaint cannot
    be read. The call fails when the active tool is not a polymesh.
    """
    zbrush = get_zbrush_connection()
    return _json(zbrush.send_command("get_mesh_info"))


@guarded_tool()
def set_transform(
    x_position: Optional[float] = None,
    y_position: Optional[float] = None,
    z_position: Optional[float] = None,
    x_scale: Optional[float] = None,
    y_scale: Optional[float] = None,
    z_scale: Optional[float] = None,
    x_rotate: Optional[float] = None,
    y_rotate: Optional[float] = None,
    z_rotate: Optional[float] = None,
    fit_view: bool = False,
) -> str:
    """Set the tool transform and optionally frame it.

    set_transform moves the tool in canvas space. ZBrush treats that as the
    view: the camera stays fixed. Rotation is in degrees. Omitted fields stay
    unchanged. fit_view presses Transform:Fit Mesh To View, the button from
    Maxon's getting started example. Pass at least one value or set fit_view.
    Natural scale for a drawn tool is often near 100, not 1.
    """
    zbrush = get_zbrush_connection()
    params: Dict[str, Any] = {"fit_view": fit_view}
    for key, value in (
        ("x_position", x_position),
        ("y_position", y_position),
        ("z_position", z_position),
        ("x_scale", x_scale),
        ("y_scale", y_scale),
        ("z_scale", z_scale),
        ("x_rotate", x_rotate),
        ("y_rotate", y_rotate),
        ("z_rotate", z_rotate),
    ):
        if value is not None:
            params[key] = value
    return _json(zbrush.send_command("set_transform", params))


@guarded_tool()
def press_button(item_path: str) -> str:
    """Press one ZBrush button by item path.

    Example: Tool:Make PolyMesh3D. Paths are UI labels. They are case
    insensitive and ignore spaces. They can change between ZBrush versions.
    The call checks exists() first. press() is for buttons. Switches need
    set_value.
    """
    zbrush = get_zbrush_connection()
    return _json(zbrush.send_command("press_button", {"item_path": item_path}))


@guarded_tool()
def get_value(item_path: str) -> str:
    """Read one interface item with zbrush.commands.get.

    The documented return is a float. Sliders return their value. Switches
    return 0 or 1. Min, max, and enabled are included when those calls succeed.
    """
    zbrush = get_zbrush_connection()
    return _json(zbrush.send_command("get_value", {"item_path": item_path}))


@guarded_tool()
def set_value(item_path: str, value: Any, vertical: Optional[float] = None) -> str:
    """Set one interface item with zbrush.commands.set.

    Sliders take a number. Switches take 0 or 1. vertical is the optional
    second value in the documented set() signature. The path must exist.
    """
    zbrush = get_zbrush_connection()
    params: Dict[str, Any] = {"item_path": item_path, "value": value}
    if vertical is not None:
        params["vertical"] = vertical
    return _json(zbrush.send_command("set_value", params))


@guarded_tool()
def dynamesh(resolution: Optional[float] = None) -> str:
    """Press the DynaMesh button in the Geometry palette.

    The listener looks for Tool:Geometry:DynaMesh and
    Tool:Geometry:DynaMesh:DynaMesh and presses the first path that exists().
    Those strings are UI labels, not a dedicated API function. If resolution
    is set, Tool:Geometry:DynaMesh:Resolution is set first when that slider
    exists. DynaMesh can take long enough for Windows to show Not Responding.
    """
    zbrush = get_zbrush_connection()
    params: Dict[str, Any] = {}
    if resolution is not None:
        params["resolution"] = resolution
    return _json(zbrush.send_command("dynamesh", params))


@guarded_tool()
def zremesh(target_polygons: Optional[float] = None) -> str:
    """Press the ZRemesher button in the Geometry palette.

    The listener looks for Tool:Geometry:ZRemesher and
    Tool:Geometry:ZRemesher:ZRemesher and presses the first path that exists().
    Those strings are UI labels. If target_polygons is set,
    Tool:Geometry:ZRemesher:Target Polygons Count is set first when that
    slider exists. ZRemesher can take long enough for Windows to show
    Not Responding.
    """
    zbrush = get_zbrush_connection()
    params: Dict[str, Any] = {}
    if target_polygons is not None:
        params["target_polygons"] = target_polygons
    return _json(zbrush.send_command("zremesh", params))


@guarded_tool()
def subdivide(levels: int = 1) -> str:
    """Press Tool:Geometry:Divide, the button in Maxon's freeze example.

    levels is how many times to press it, from 1 to 6. Higher counts are
    rejected so one call cannot lock ZBrush in a long subdivision. Use
    press_button if you need a different control.
    """
    zbrush = get_zbrush_connection()
    return _json(zbrush.send_command("subdivide", {"levels": levels}))


@guarded_tool()
def import_mesh(filepath: str) -> str:
    """Import a mesh with set_next_filename and Tool:Import.

    filepath is an absolute path on this machine. The file must already
    exist. Tool:Import is the Tool palette button next to the documented
    Tool:Export control. The listener checks exists() before pressing it.
    A format ZBrush does not import can open a dialog and block the bridge.
    """
    zbrush = get_zbrush_connection()
    return _json(zbrush.send_command("import_mesh", {"filepath": filepath}))


@guarded_tool()
def export_mesh(filepath: str) -> str:
    """Export the active tool with set_next_filename and Tool:Export.

    This is the sequence in Maxon's subtool export example, for one file.
    filepath is an absolute path. The parent directory must exist. The
    extension selects the format ZBrush will write, commonly .obj or .ma.
    Export can open a dialog and block the bridge.
    """
    zbrush = get_zbrush_connection()
    return _json(zbrush.send_command("export_mesh", {"filepath": filepath}))


@guarded_tool()
def get_canvas_screenshot() -> Image:
    """Export the current ZBrush document and return it as an image.

    The listener calls set_next_filename with a BMP path, then presses
    Document:Export. BMP is converted to PNG here. This is the canvas, which
    is what ZBrush shows. It is not a read of mesh vertices. A very large
    document is rejected instead of resized, because changing Document:Width
    can open a dialog. Lower those sliders in ZBrush if the capture is too big.
    """
    zbrush = get_zbrush_connection()
    temp_path = os.path.join(
        tempfile.gettempdir(), f"plygon_zbrush_{os.getpid()}_{uuid.uuid4().hex}.bmp"
    )
    written = temp_path
    try:
        result = zbrush.send_command("get_canvas_screenshot", {"filepath": temp_path})
        if isinstance(result, dict) and result.get("error"):
            raise RuntimeError(result["error"])
        written = result.get("filepath", temp_path) if isinstance(result, dict) else temp_path
        if not os.path.exists(written):
            raise RuntimeError("Canvas file was not created")
        return canvas_file_to_image(written)
    finally:
        for candidate in {temp_path, written}:
            try:
                os.remove(candidate)
            except OSError:
                pass


@guarded_tool()
def undo() -> str:
    """Send the undo shortcut with zbrush.commands.press_key.

    Maxon's press_key example uses CTRL+z on Windows and CMD+z on macOS.
    There is no separate undo function in the API. One call sends one shortcut.
    It does not group earlier bridge calls into a single undo step.
    """
    zbrush = get_zbrush_connection()
    return _json(zbrush.send_command("undo"))


@guarded_tool()
def execute_python(code: str) -> str:
    """Execute Python inside ZBrush with zbrush.commands available as zbc.

    Break complex tasks into small steps. print() is captured and returned,
    truncated to 256 KiB with a `...[truncated N bytes]` note when the print is
    larger. This is full local code execution for any process that can open
    a TCP connection to the ZBrush port. The port is unauthenticated and must
    stay on loopback. Prefer the structured tools. The code runs on the
    ZBrush UI thread. A long script can make ZBrush show Not Responding.
    """
    zbrush = get_zbrush_connection()
    return _json(zbrush.send_command("execute_python", {"code": code}))


@mcp.prompt()
def zbrush_agent_strategy() -> str:
    """Recommended workflow when driving ZBrush from Cursor."""
    return """# ZBrush agent strategy (Plygon MCP, experimental)

1. Orient. Call get_zbrush_info and list_subtools before changing the tool.
2. Prefer select_subtool, set_transform, subdivide, dynamesh, zremesh, import_mesh, and export_mesh.
3. Item paths passed to press_button, get_value, and set_value are UI labels. If a path is missing, read the label in the palette and try that string.
4. Do not ask for vertex positions, normals, UVs, or polypaint. The API cannot read them. Use export_mesh when another program must see the mesh.
5. Do not try to invent a brush stroke. Strokes can only be recorded and replayed.
6. Use execute_python for anything the other tools do not cover. One logical step per call.
7. After a meaningful change, call get_mesh_info or get_canvas_screenshot.
8. If a call times out, ask the user to dismiss any note or popup. Do not send the same mutation again until ZBrush answers a ping.
9. This bridge is experimental. ZBrush 2025 and older, and ZBrushCore, are unsupported.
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
            "Plygon ZBrush MCP is waiting for an MCP client on stdin "
            "(Cursor launches this automatically. Ctrl-C to exit)."
        )
    mcp.run()


if __name__ == "__main__":
    main()

"""FastMCP server exposing Blender tools to Cursor and other MCP clients."""

from __future__ import annotations

import functools
import json
import logging
import os
import sys
import tempfile
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional

from mcp.server.fastmcp import FastMCP, Image

from .access import ReadOnlyError, consume_read_only_arg, read_only_enabled
from .connection import get_blender_connection, reset_connection

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("PlygonBlenderMCP")


@asynccontextmanager
async def server_lifespan(server: FastMCP) -> AsyncIterator[Dict[str, Any]]:
    logger.info(
        "Plygon Blender MCP starting (BLENDER_HOST=%s BLENDER_PORT=%s read_only=%s)",
        os.getenv("BLENDER_HOST", "127.0.0.1"),
        os.getenv("BLENDER_PORT", "9876"),
        read_only_enabled(),
    )
    try:
        yield {}
    finally:
        reset_connection()
        logger.info("Plygon Blender MCP shut down")


mcp = FastMCP(
    "plygon-blender-mcp",
    lifespan=server_lifespan,
    instructions=(
        "You are connected to a local Blender instance through Plygon Blender MCP. "
        "Prefer structured tools (create_primitive, set_material, set_object_transform) "
        "for simple edits. Use execute_blender_code for anything more complex, in small "
        "steps. After meaningful changes, call get_scene_info and/or get_viewport_screenshot "
        "to verify results. Always save the user's .blend before destructive operations. "
        "Read-only mode (PLYGON_READ_ONLY=1 or --read-only) blocks every write tool, "
        "including execute_blender_code. undo_last reverts recent Plygon undo steps."
    ),
)


def _json(result: Any) -> str:
    return json.dumps(result, indent=2, default=str)


# Explicit read/write classification for every MCP tool. A test fails when a
# new tool is missing from this map. "write" includes scene edits, file writes,
# and arbitrary code execution.
TOOL_ACCESS: Dict[str, str] = {
    "ping_blender": "read",
    "get_addon_info": "read",
    "get_scene_info": "read",
    "list_objects": "read",
    "get_object_info": "read",
    "get_viewport_screenshot": "read",
    "execute_blender_code": "write",
    "create_primitive": "write",
    "delete_object": "write",
    "set_object_transform": "write",
    "set_material": "write",
    "select_objects": "write",
    "export_scene": "write",
    "undo_last": "write",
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
def ping_blender() -> str:
    """Check that the Blender addon TCP server is reachable and responding."""
    blender = get_blender_connection()
    return _json(blender.send_command("ping"))


@guarded_tool()
def get_addon_info() -> str:
    """Return addon version, Blender version, and supported command capabilities."""
    blender = get_blender_connection()
    return _json(blender.send_command("get_addon_info"))


@guarded_tool()
def get_scene_info(limit: int = 50) -> str:
    """Get structured information about the current Blender scene.

    Includes objects (up to `limit`), cameras, lights, materials, selection,
    frame range, and render settings.
    """
    blender = get_blender_connection()
    return _json(blender.send_command("get_scene_info", {"limit": limit}))


@guarded_tool()
def list_objects(object_type: str = "") -> str:
    """List objects in the scene. Optionally filter by type (MESH, LIGHT, CAMERA, …)."""
    blender = get_blender_connection()
    return _json(blender.send_command("list_objects", {"object_type": object_type}))


@guarded_tool()
def get_object_info(object_name: str) -> str:
    """Get detailed info for one object: transform, materials, mesh stats, etc."""
    blender = get_blender_connection()
    return _json(blender.send_command("get_object_info", {"name": object_name}))


@guarded_tool()
def get_viewport_screenshot(max_size: int = 1000) -> Image:
    """Capture the current 3D viewport and return it as an image for visual review.

    If the active workspace has no 3D Viewport (Compositing, Shading, Geometry
    Nodes), the add-on temporarily turns the largest editor into a 3D Viewport,
    captures, and restores that editor. If the window has no editor area to
    borrow, the call fails and tells you to open Layout.
    """
    blender = get_blender_connection()
    temp_path = os.path.join(
        tempfile.gettempdir(), f"plygon_mcp_{os.getpid()}_{uuid.uuid4().hex}.png"
    )
    try:
        result = blender.send_command(
            "get_viewport_screenshot",
            {"max_size": max_size, "filepath": temp_path, "format": "png"},
        )
        if isinstance(result, dict) and result.get("error"):
            raise RuntimeError(result["error"])

        path = result.get("filepath", temp_path) if isinstance(result, dict) else temp_path
        if not os.path.exists(path):
            raise RuntimeError("Screenshot file was not created")

        with open(path, "rb") as f:
            image_bytes = f.read()
        return Image(data=image_bytes, format="png")
    finally:
        try:
            os.remove(temp_path)
        except OSError:
            pass


@guarded_tool()
def execute_blender_code(code: str) -> str:
    """Execute Python code inside Blender with `bpy` and `mathutils` available.

    Break complex tasks into small steps. Capture prints with print() — stdout
    is returned, truncated to 256 KiB with a `…[truncated N bytes]` note when
    the print is larger, so the connection stays up. Prefer saving the user's
    file before destructive edits.
    """
    blender = get_blender_connection()
    result = blender.send_command("execute_code", {"code": code})
    return _json(result)


@guarded_tool()
def create_primitive(
    shape: str = "CUBE",
    name: str = "",
    location: Optional[List[float]] = None,
    rotation: Optional[List[float]] = None,
    scale: Optional[List[float]] = None,
    size: float = 2.0,
) -> str:
    """Create a mesh primitive.

    shape: CUBE, SPHERE, CYLINDER, CONE, TORUS, PLANE, MONKEY, ICO_SPHERE

    rotation is an XYZ Euler in radians.
    scale is applied to the object (object.scale), matching set_object_transform.
    It is not passed to the mesh operator and is not baked into the mesh.
    """
    blender = get_blender_connection()
    params: Dict[str, Any] = {
        "shape": shape,
        "name": name,
        "location": location or [0.0, 0.0, 0.0],
        "rotation": rotation or [0.0, 0.0, 0.0],
        "scale": scale or [1.0, 1.0, 1.0],
        "size": size,
    }
    return _json(blender.send_command("create_primitive", params))


@guarded_tool()
def delete_object(object_name: str) -> str:
    """Delete an object by name."""
    blender = get_blender_connection()
    return _json(blender.send_command("delete_object", {"name": object_name}))


@guarded_tool()
def set_object_transform(
    object_name: str,
    location: Optional[List[float]] = None,
    rotation: Optional[List[float]] = None,
    scale: Optional[List[float]] = None,
) -> str:
    """Set location / rotation_euler / scale on an object. rotation is an XYZ Euler in radians. Omit fields you don't want to change."""
    blender = get_blender_connection()
    params: Dict[str, Any] = {"name": object_name}
    if location is not None:
        params["location"] = location
    if rotation is not None:
        params["rotation"] = rotation
    if scale is not None:
        params["scale"] = scale
    return _json(blender.send_command("set_object_transform", params))


@guarded_tool()
def set_material(
    object_name: str,
    material_name: str = "",
    color: Optional[List[float]] = None,
    metallic: float = 0.0,
    roughness: float = 0.5,
    create_new: bool = True,
) -> str:
    """Assign a Principled BSDF material. color is RGBA in 0–1 (default light gray)."""
    blender = get_blender_connection()
    params: Dict[str, Any] = {
        "object_name": object_name,
        "material_name": material_name,
        "color": color or [0.8, 0.8, 0.8, 1.0],
        "metallic": metallic,
        "roughness": roughness,
        "create_new": create_new,
    }
    return _json(blender.send_command("set_material", params))


@guarded_tool()
def select_objects(names: List[str], mode: str = "REPLACE") -> str:
    """Select objects by name. mode: REPLACE (default) or ADD."""
    blender = get_blender_connection()
    return _json(blender.send_command("select_objects", {"names": names, "mode": mode}))


@guarded_tool()
def export_scene(filepath: str, format: str = "GLB") -> str:
    """Export the scene. format: GLB, GLTF, FBX, OBJ, or BLEND."""
    blender = get_blender_connection()
    return _json(blender.send_command("export_scene", {"filepath": filepath, "format": format}))


@guarded_tool()
def undo_last(steps: int = 1) -> str:
    """Undo the last N Plygon steps in Blender.

    Each mutating tool pushes one named step with bpy.ops.ed.undo_push before
    the change. This calls bpy.ops.ed.undo once per step. It stops at the number
    of steps this listener pushed and has not yet undone.

    Blender's undo stack is global. A user edit made after an agent edit is the
    newest step, so the first call reverts that user edit. Mesh operators also
    record their own undo step after the named Plygon step. One call reverts
    the newest step, which is usually that operator step. Exported files stay
    on disk.
    """
    blender = get_blender_connection()
    return _json(blender.send_command("undo", {"steps": steps}))


@mcp.prompt()
def blender_agent_strategy() -> str:
    """Recommended workflow when driving Blender from Cursor."""
    return """# Blender agent strategy (Plygon MCP)

1. **Orient** — `get_scene_info` (and optionally `get_viewport_screenshot`) before changing anything.
2. **Plan small** — Prefer `create_primitive`, `set_material`, `set_object_transform` for simple edits.
3. **Code carefully** — Use `execute_blender_code` for topology, modifiers, animation, nodes. One logical step per call; print() useful state.
4. **Verify** — After each meaningful change, re-check with scene info and/or a viewport screenshot.
5. **Don't destroy silently** — Ask before deleting large amounts of work; prefer renaming/hiding when unsure.
6. **Coordinates** — Blender is Z-up, right-handed. Location/rotation/scale are world-space unless parenting says otherwise.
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
            "Plygon Blender MCP is waiting for an MCP client on stdin "
            "(Cursor launches this automatically — Ctrl-C to exit)."
        )
    mcp.run()


if __name__ == "__main__":
    main()

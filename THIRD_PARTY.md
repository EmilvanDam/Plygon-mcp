# Third-party notices

Plygon Blender MCP follows the localhost-TCP + FastMCP pattern published as
[ahujasid/blender-mcp](https://github.com/ahujasid/blender-mcp) by Siddharth Ahuja (MIT).

This repo is a **local, no-telemetry fork** for Cursor and studio pipelines.
It is not a from-zero protocol.

Houdini MCP is Plygon work that reuses that same bridge shape
(stdio MCP ↔ localhost TCP ↔ DCC listener).

SOLIDWORKS MCP is Plygon work on that same shape. The listener calls
Dassault Systèmes' SOLIDWORKS COM API. Dassault does not publish this server.

Unreal MCP is Plygon work on that same shape. The listener calls Epic's
`unreal` Python module inside the editor. Epic's Unreal MCP plugin is a
separate HTTP server and is not this package.

ZBrush MCP is Plygon work on that same shape. The listener calls Maxon's
`zbrush.commands` inside ZBrush 2026. The Windows UI-thread timer is an
experimental use of `SetTimer`. Draining a queue from that timer is also
used by the MIT project [dcc-mcp/dcc-mcp-zbrush](https://github.com/dcc-mcp/dcc-mcp-zbrush).
This repository does not copy that project's bridge and does not depend on
`dcc-mcp-core`. Maxon does not document `SetTimer`.

Substance 3D Painter MCP and Substance 3D Designer MCP are Plygon work on that same shape. The listeners call Adobe's `substance_painter` and `sd` modules inside the applications. No Substance bridge was copied. Adobe's public scripting pages were read for API names. When Designer ships `sd.tools.export.exportSDGraphOutputs`, the listener calls that installed function. That function is not vendored here.

Read-only mode, one undo step per agent edit, and a short scene diff in the reply follow the design of [EL4CTEO/rust-blender-mcp](https://github.com/EL4CTEO/rust-blender-mcp). No code from that project is included.

Upstream license: MIT. Copyright (c) 2025 Siddharth Ahuja — reproduced in `LICENSE`.

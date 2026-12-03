# Prompts for Plygon ZBrush MCP

Copy these into a local Cursor Agent chat after the MCP row is green and the ZBrush console says `PlygonMCP: listening on 127.0.0.1:9880`. A Cloud Agent cannot reach ZBrush. The same prompts are in `zbrush-mcp/README.md`.

## Ping

> Ping ZBrush. Do not change the tool and do not call any other tool.

## Info

> Get ZBrush info. Do not change the tool.

## Subtools

> List the subtools on the active ZBrush tool. Do not change the tool except for the temporary selection the list tool restores.

## Select

> Select the ZBrush subtool named Body. Do not call any other tool.

## Mesh info

> Get mesh info for the active ZBrush subtool. Do not change the tool.

## Fit view

> Fit the active ZBrush tool to the view. Do not change subdivision or geometry.

## Press a button

> In ZBrush, press the button Transform:Edit. Do not press any other button.

## Read a value

> In ZBrush, get the value of Document:Width. Do not change it.

## DynaMesh

> DynaMesh the active ZBrush subtool at resolution 256. Do not subdivide and do not ZRemesh.

## ZRemesher

> ZRemesh the active ZBrush subtool toward 20000 polygons. Do not DynaMesh.

## Subdivide

> Subdivide the active ZBrush subtool by 1 level. Do not divide more than once.

## Import

> Import the mesh C:\Users\YourName\Documents\PlygonMCP\in.obj into ZBrush. Do not export.

## Export

> Export the active ZBrush tool to C:\Users\YourName\Documents\PlygonMCP\out.obj. Do not import.

## Screenshot

> Take one ZBrush canvas screenshot. Do not change the tool.

## Undo

> Undo once in ZBrush. Do not press any other control.

## Python

> In ZBrush, execute Python that only prints the active tool path via zbc.get_active_tool_path(). Do not import, export, or press buttons.

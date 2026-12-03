# Steal this

Plygon is a public MIT workshop. Forks are expected.

- Public slug is [`Plygonality/Plygon-mcp`](https://github.com/Plygonality/Plygon-mcp). Keep clone, `uvx`, and badge URLs on that owner/repo.
- Blender MCP lives in `blender-mcp/`
- Houdini MCP lives in `houdini-mcp/`
- SOLIDWORKS MCP lives in `solidworks-mcp/` (Windows listener; the package still tests without a seat)
- Unreal MCP lives in `unreal-mcp/` (editor listener under `editor/`; the package tests without Unreal)
- ZBrush MCP lives in `zbrush-mcp/` (one listener script under `listener/`; the package tests without ZBrush). It is experimental and targets full ZBrush 2026.0 or newer on Windows.
- Substance 3D Painter MCP lives in `substance-painter-mcp/` (one listener script under `listener/`; the package tests without Painter). It is experimental and targets Painter 10.1 or newer. The listener binds `127.0.0.1:9881`.
- Substance 3D Designer MCP lives in `substance-designer-mcp/` (one listener script under `listener/`; the package tests without Designer). It is experimental and targets Designer 11.2.1 or newer. The listener binds `127.0.0.1:9882`.
- Keep the TCP protocol small; add tools when a real shot needs them
- No bridge telemetry. Don't add any. Do not claim Cursor/model traffic stays local: tool results may be sent to the user's configured model provider.

## Windows Houdini prefs

Installers must find `Documents\houdini21.0` and `OneDrive\Documenten\houdini21.0`, not `Documents\houdini\21.0`. Houdini only loads `packages/*.json` at the top level — always write `packages/plygon_houdini_mcp.json` next to the copied folder.

OneDrive may lock `rmtree` with Access is denied. Overlay-copy in that case, and do not abort a multi-folder install if another prefs folder already succeeded. Windows docs should use `scripts/install-houdini.cmd` so PowerShell execution policy cannot block the first run. Check `uvx --version` before reinstalling uv: Cursor often locks `uv.exe`. Treat a Houdini Console error about `.cursor/houdini-mcp` / `fxhoudinimcp` / `help_menu` as a different MCP (port 8100), not Plygon (9877).

Paste one command per line. Never concatenate `cd` with the next installer.

## Listener threading

`hou.ui.addEventLoopCallback` already runs on the UI thread. Never wait on `hdefereval.executeInMainThreadWithResult` from that callback: Houdini freezes after `queued ping` and Cursor times out.

Process bounded work per DCC UI tick. Keep receive buffers and pending-command queues bounded, preserve request order, discard queued work after its client disconnects, and return a response for every complete JSON value—even malformed command shapes. Newline-terminated malformed JSON must not block the next valid frame.

## Cursor vs DCC

Green MCP + tools listed only means stdio/`uvx` spawned. The DCC still has to listen on 9876/9877/9878/9879/9880/9881/9882. Document Cloud Agents as unable to reach a local DCC.

## Unreal

The listener runs inside the Unreal Editor. Accept may use a background thread. Command handlers run only from the Slate post-tick callback, on the game thread. Do not call the `unreal` module from the accept thread. Wrap editor mutations in `ScopedEditorTransaction`. Target UE 5.4 or newer and guard newer calls with `hasattr` or a version check. Unreal Editor is not in CI: mock `unreal` and the socket. The listener binds `127.0.0.1` only.

## ZBrush

The listener is one script ZBrush runs from `ZBRUSH_PLUGIN_PATH`. Accept may use a background thread. `zbrush.commands` runs only on the UI thread. ZBrush has no per-tick callback. The Windows `SetTimer` drain is undocumented by Maxon and must stay described that way. If the timer cannot be installed, the Serve button loops on `zbrush.commands.update()`. Do not bind port 9876. The listener binds `127.0.0.1:9880`. ZBrush is not in CI: mock `zbrush.commands` and the socket. Do not depend on `dcc-mcp-core`.

## Substance 3D Painter

The listener is one script Painter runs from the user `python/plugins` folder, or from `python/startup`. `start_plugin()` and `close_plugin()` are required. Accept may use a background thread. `substance_painter` calls run only from a `QTimer` callback on the UI thread. Do not call the API from the accept thread. Layer edits use `ScopedModification`. There is no documented scripted undo. The listener binds `127.0.0.1:9881`. Painter is not in CI: mock `substance_painter` and PySide. Do not use Adobe's remote-scripting HTTP port as this bridge.

## Substance 3D Designer

The listener is one script loaded by the Plugin Manager. `initializeSDPlugin()` and `uninitializeSDPlugin()` are required. Accept may use a background thread. `sd` calls run only from a `QTimer` callback on the UI thread. Adobe's thread page says most API methods are main-thread only. Edits use `SDHistoryUtils.UndoGroup`. The public docs do not show a scripted undo call. The listener binds `127.0.0.1:9882`. Designer is not in CI: mock `sd` and PySide. Call `sd.tools.export.exportSDGraphOutputs` when that function is present. Do not vendor Adobe's exporter source.

## SOLIDWORKS

The listener is a companion process, not an in-process add-in. SOLIDWORKS has no embedded Python. Attach with `GetActiveObject` on one STA thread. Do not call COM from the accept thread, and do not `Dispatch` a second SOLIDWORKS session. `pywin32` stays out of the MCP dependency list so Linux CI can import the package. Mock the COM object. Length tool arguments are document units. The API call is meters.

## Test each package

```bash
cd blender-mcp && uv sync --extra dev --locked && uv run pytest -q
cd ../houdini-mcp && uv sync --extra dev --locked && uv run pytest -q
cd ../solidworks-mcp && uv sync --extra dev --locked && uv run pytest -q
cd ../unreal-mcp && uv sync --extra dev --locked && uv run pytest -q
cd ../zbrush-mcp && uv sync --extra dev --locked && uv run pytest -q
cd ../substance-painter-mcp && uv sync --extra dev --locked && uv run pytest -q
cd ../substance-designer-mcp && uv sync --extra dev --locked && uv run pytest -q
```

Mocked tests must cover DCC-side framing and handlers that can run without Blender, Houdini, SOLIDWORKS, Unreal Editor, ZBrush, Substance 3D Painter, or Substance 3D Designer. Use each `scripts/smoke_test.py --live` before release when the GUI applications are available. Keep each lockfile current with its `pyproject.toml`.

Installer tests must include fresh Blender profiles, Windows Houdini preference paths, macOS `~/Library/Preferences/houdini/<version>`, and Linux `~/houdini<version>`. Cover OneDrive `rmtree` denial (overlay copy) and a dual prefs install where one folder is locked. User-facing Windows install commands should be `.cmd` wrappers plus uv's managed Python rather than assuming `python` is globally installed or that `.ps1` files can run.

Open a PR if your change would help another tech artist on the first clone.

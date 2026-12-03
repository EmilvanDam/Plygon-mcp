# Changelog

## Unreleased

## 0.2.4 - 2026-12-03

### Added

- Substance 3D Painter is a sixth local bridge, `substance-painter-mcp/`, on `127.0.0.1:9881`. It is experimental. One Python file runs inside Painter 10.1 or newer from the user `python/plugins` folder. `start_plugin()` and `close_plugin()` are the entry points. A background thread accepts newline JSON. A `QTimer` on the Qt UI thread runs `substance_painter` calls. Layer edits use `ScopedModification`. Painter documents no scripted undo call and no viewport screenshot function. `capture_main_window` is a Qt grab of the main window. Baking is asynchronous. This is not Adobe's `--enable-remote-scripting` HTTP port. v0.2.3 and earlier have no Painter support.
- Substance 3D Designer is a seventh local bridge, `substance-designer-mcp/`, on `127.0.0.1:9882`. It is experimental. One Python file is loaded by the Plugin Manager. `initializeSDPlugin()` and `uninitializeSDPlugin()` are the entry points. A background thread accepts newline JSON. A `QTimer` on the Qt UI thread runs `sd` calls, which Adobe says must stay on the main thread. Graph edits use `SDHistoryUtils.UndoGroup`. The public undo page does not document a scripted undo call. Output export calls `sd.tools.export.exportSDGraphOutputs` when Designer ships it. `capture_main_window` is a Qt grab of the main window. v0.2.3 and earlier have no Designer support.
- Package versions for Blender, Houdini, SOLIDWORKS, Unreal, ZBrush, Painter, and Designer are 0.2.4. The Blender add-on `bl_info` version stays `(1, 1, 0)`.

## 0.2.3 - 2026-12-01

### Added

- ZBrush is a fifth local bridge, `zbrush-mcp/`, on `127.0.0.1:9880`. It is experimental. One Python file runs inside full ZBrush 2026.0 or newer, started from `ZBRUSH_PLUGIN_PATH`, and speaks the same newline JSON protocol. On Windows it drains requests with an undocumented `SetTimer` callback on the UI thread. If that timer cannot be installed, **ZScript > Plygon MCP > Serve** runs a loop that calls `zbrush.commands.update()`. ZBrushCore, ZBrush 2025 and older, and demo sessions are unsupported. v0.2.2 and earlier have no ZBrush support.
- Package versions for Blender, Houdini, SOLIDWORKS, Unreal, and ZBrush are 0.2.3. The Blender add-on `bl_info` version stays `(1, 1, 0)`.

## 0.2.2 - 2026-11-10

### Added

- Unreal Engine is a fourth local bridge, `unreal-mcp/`, on `127.0.0.1:9879`. A Python listener runs inside the Unreal Editor on the game thread, through a Slate post-tick callback, and exposes level inspection, actor edits, assets, a viewport screenshot, `execute_python`, and basic PCG. Editor mutations are wrapped in `ScopedEditorTransaction`. v0.2.1 and earlier have no Unreal support.
- `get_actor_info` returns one actor's label, class, path, transform, and components. `spawn_actor` accepts `rect_light`.
- Package versions for Blender, Houdini, SOLIDWORKS, and Unreal are 0.2.2. The Blender add-on `bl_info` version stays `(1, 1, 0)`.

## 0.2.1 - 2026-11-02

### Added

- SOLIDWORKS is a third local bridge, `solidworks-mcp/`, on `127.0.0.1:9878`. A Windows listener attaches to the SOLIDWORKS window you already opened and exposes the same inspect, edit, screenshot, and export loop as Blender and Houdini. Cursor configs list `plygon-solidworks` beside the other two servers.

## 0.2.0 - 2026-10-28

### Security

- Reject an HTTP request line on a Blender (`127.0.0.1:9876`) or Houdini (`127.0.0.1:9877`) bridge connection, including when those bytes arrive in more than one read. A browser `fetch` can no longer smuggle `execute_code` through the JSON framer. MCP clients send bare newline-delimited JSON and are unchanged. The ports stay unauthenticated for other local processes and must remain on loopback.
- The Houdini change is only that request-line guard. Tool names, input schemas, the port, and Cursor config keys are unchanged.

### Reliability

- Bind Blender and Houdini listeners exclusively on Windows with `SO_EXCLUSIVEADDRUSE` and without `SO_REUSEADDR`, so a second process cannot share the port. POSIX still sets `SO_REUSEADDR`. When Blender's port is busy, the error says another add-on such as Blender Lab's MCP extension may be using it.
- Unregister the Blender command timer with the same callback object that was registered. A fresh attribute access builds a new bound method, so `is_registered` was always false and `stop()` left the timer running.
- Apply Blender `create_primitive` scale on the object after the operator returns. `TORUS` no longer crashes on the missing `scale` property, and every shape leaves `object.scale` equal to the argument instead of baking it into the mesh.
- When the active Blender workspace has no 3D Viewport, temporarily turn the largest editor into a 3D Viewport, capture `get_viewport_screenshot`, and restore the editor. Assigning `window.workspace` does not update the screen inside the listener's timer tick, so the workspace is left alone.
- Truncate Blender `execute_code` stdout to 256 KiB and append `…[truncated N bytes]` so a huge `print` stays under the 4 MiB frame limit. The client buffer limit is unchanged.
- Fix Houdini Scene Viewer screenshots by using the supported one-frame flipbook API.
- Honor Houdini `create_primitive.parent_path`, validate before mutation, and apply `size` to every supported primitive.
- Support Houdini tuple parameters such as `t: [1, 2, 3]`.
- Preserve disconnected Houdini input slots and report real geometry vertex counts.
- Limit DCC command processing to one request per UI tick, bound pending queues and TCP buffers, discard disconnected work, and recover after malformed newline frames.
- Make Blender server startup report failure instead of falsely showing **Online**.
- Run Blender operators with a stable 3D View context across Blender 3.x and 4.x.
- Use unique screenshot paths for concurrent requests and preserve legitimate falsy protocol results.

### Setup and maintenance

- Teach the Windows Houdini install path from a real first-run: `.cmd` wrappers when PowerShell blocks `.ps1` files, skip uv reinstall when `uvx --version` already works, overlay OneDrive-locked package folders, and keep going if only one of two prefs dirs succeeds.
- Document the leftover `fxhoudinimcp` / `.cursor/houdini-mcp` Houdini Console error as a different MCP (close it; Plygon is port 9877).
- Add a real Cursor + Houdini chess-set screenshot and the prompts that built it to the Houdini install guides, including the root README and `houdini-mcp/README.md` hero images.
- Add one combined Cursor MCP config for each operating-system family.
- Standardize server names on `plygon-blender` and `plygon-houdini`.
- Add a complete click-by-click installation and verification guide for both DCCs.
- Expand the Blender install guide for 4.2+ Install from Disk, Quick Setup, Enable on Install, and corrections from a Blender 4.5 Linux run.
- Ignore Python and tooling caches with a root `.gitignore`.
- Make installers work without a global Python command; detect fresh Blender profiles and macOS Houdini preference folders.
- Document Cursor's same-name user/project precedence and use explicit uv paths in desktop configs.
- Correct privacy language: the bridge has no telemetry, while Cursor may send tool results to its configured model provider.
- Add mocked DCC runtime regression tests, normal pytest discovery, lockfile refreshes, and GitHub Actions CI.

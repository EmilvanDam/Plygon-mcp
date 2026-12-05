# Plygon Substance 3D Painter MCP

Experimental local bridge. Cursor talks to Substance 3D Painter on your PC. Nothing in this package phones home. The TCP port is `127.0.0.1:9881` only.

Two programs are involved. The plugin runs inside Painter and prints `listening on 127.0.0.1:9881`. The MCP server is a separate process named `plygon-substance-painter-mcp`. Cursor starts that process with `uvx`. A green row in Cursor does not mean Painter is listening.

This guide is for Windows 11 and Cursor. Painter 10.1 or newer is the version these steps target. The Python API exists from Painter 6.1.0 (2020.1). Layer stack editing exists from 10.0.0. Painter 10.1 moved plugins from PySide2 to PySide6. Older Painter builds are not part of this guide.

The `@v0.2.4` download and the `@v0.2.4` pin in `mcp.json` work after the `v0.2.4` tag exists on GitHub. This guide uses that tag. v0.2.3 and earlier have no Painter bridge.

## Read-only mode and undo

The MCP server can refuse edits. Set `PLYGON_READ_ONLY` to `1`, or pass `--read-only` after `plygon-substance-painter-mcp` in `args`. `ping_painter`, `get_painter_info`, `get_project_info`, `list_texture_sets`, `list_layers`, `get_camera`, `list_events`, and `capture_main_window` still run when Painter is listening. `open_project`, `save_project`, `insert_fill_layer`, `set_layer_blending`, `delete_layer`, `export_textures`, `start_bake`, `import_resource`, `set_camera`, and `execute_python` return an error that names the tool and says read-only mode is on. Restart the MCP server without that variable and without `--read-only` to allow edits.

```json
{
  "mcpServers": {
    "plygon-substance-painter": {
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/Plygonality/Plygon-mcp.git#subdirectory=substance-painter-mcp",
        "plygon-substance-painter-mcp"
      ],
      "env": {
        "SUBSTANCE_PAINTER_HOST": "127.0.0.1",
        "SUBSTANCE_PAINTER_PORT": "9881",
        "PLYGON_READ_ONLY": "1"
      }
    }
  }
}
```

On Windows, keep the `cmd` and `uvx.exe` command from the install section and add `PLYGON_READ_ONLY` to that server's `env` object.

Layer edits stay one `substance_painter.layerstack.ScopedModification` group. Painter's public API does not document a scripted undo call, so this server has no `undo_last` tool. Undo that group in the Painter history. Saved and exported files stay on disk.

This read-only switch follows the design of [EL4CTEO/rust-blender-mcp](https://github.com/EL4CTEO/rust-blender-mcp). No code from that project is included.

## 1. What you need

- Windows 11.
- Adobe Substance 3D Painter 10.1 or newer, already installed, and a license that opens the full app.
- Cursor installed for your Windows user.
- About 15 minutes. You will use PowerShell, File Explorer, Painter, and Cursor.

You do not need a separate Python install. `uv` brings one for the MCP process. Painter uses its own Python. Do not `pip install` anything into Painter.

## 2. Install uv and uvx

`uvx` is the program Cursor runs. It is not installed inside Painter.

1. Click the Start button.
2. Type `PowerShell`.
3. Click **Windows PowerShell**. Leave this window open. This is the terminal for every PowerShell block below. Do not paste these blocks into Command Prompt, into Painter, or into Cursor's chat.
4. Paste this command and press Enter:

```powershell
& "$env:USERPROFILE\.local\bin\uvx.exe" --version
```

Expected when uv is already installed: one line with a version number, such as `uvx 0.13.12`. If you see that, do not run the installer. Continue with the zip download.

Expected when uv is missing: an error that the path does not exist, or that `uvx.exe` is not recognized. Continue with the installer.

5. Paste this command and press Enter:

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Expected: text that says uv was installed, and a path ending in `.local\bin`. If Windows asks about execution policy, this command already bypasses it for this one process.

6. If the installer says `uv.exe` is in use, right-click the Cursor icon in the taskbar, click **Quit**, and run the installer again. If step 4 already printed a version, skip the installer.
7. Paste this command and press Enter:

```powershell
& "$env:USERPROFILE\.local\bin\uvx.exe" --version
```

Expected: a version number. Do not continue until you see one.

## 3. Download v0.2.4 and copy the plugin

Painter loads Python plugins from this folder:

`C:\Users\YourName\Documents\Adobe\Adobe Substance 3D Painter\python\plugins`

`YourName` is your Windows user name. The `plugins` folder directly under `Adobe Substance 3D Painter` is for JavaScript. The Python plugin must go in `python\plugins`. Adobe documents this layout for Painter 7.2 and newer. Older installs used `Documents\Allegorithmic\Substance Painter`. This guide uses the Adobe path.

### 3a. PowerShell download

In the same PowerShell window, paste this block and press Enter. It downloads the v0.2.4 source zip, extracts it, creates the plugins folder if needed, and copies one file.

```powershell
$zip = "$env:TEMP\Plygon-mcp-v0.2.4.zip"
$dest = "$env:USERPROFILE\Plygon-mcp-0.2.4"
$plugins = "$env:USERPROFILE\Documents\Adobe\Adobe Substance 3D Painter\python\plugins"
Invoke-WebRequest -Uri "https://github.com/Plygonality/Plygon-mcp/archive/refs/tags/v0.2.4.zip" -OutFile $zip
if (Test-Path $dest) { Remove-Item $dest -Recurse -Force }
Expand-Archive -Path $zip -DestinationPath $dest -Force
$extracted = Get-ChildItem $dest -Directory | Select-Object -First 1
New-Item -ItemType Directory -Force -Path $plugins | Out-Null
Copy-Item -Force (Join-Path $extracted.FullName "substance-painter-mcp\listener\plygon_substance_painter_mcp.py") $plugins
Get-Item (Join-Path $plugins "plygon_substance_painter_mcp.py") | Format-List Name, Length, FullName
```

Expected: `Name` is `plygon_substance_painter_mcp.py`, `Length` is greater than 0, and `FullName` ends with `\Documents\Adobe\Adobe Substance 3D Painter\python\plugins\plygon_substance_painter_mcp.py`.

The zip's top folder is `Plygon-mcp-0.2.4`. `$dest` is `%USERPROFILE%\Plygon-mcp-0.2.4`. If `Copy-Item` says the source path does not exist, open `%USERPROFILE%` in File Explorer, find the folder whose name starts with `Plygon-mcp-0.2.4`, and set `$dest` to that folder before you run the `Copy-Item` line again.

If `Invoke-WebRequest` returns 404, the `v0.2.4` tag is not on GitHub yet. The `mcp.json` pin fails the same way. Wait until the tag exists.

### 3b. Browser download

Use this when PowerShell cannot download the zip.

1. Open https://github.com/Plygonality/Plygon-mcp/releases in your browser.
2. Find **v0.2.4**.
3. Under Assets, click **Source code (zip)**. If there is no Assets list, open https://github.com/Plygonality/Plygon-mcp/archive/refs/tags/v0.2.4.zip directly.
4. When the download finishes, open File Explorer.
5. Open **Downloads**.
6. Right-click `Plygon-mcp-0.2.4.zip`. The browser may name it `Plygon-mcp-0.2.4.zip` or a similar name.
7. Click **Extract All**, then **Extract**.
8. Open `Plygon-mcp-0.2.4\substance-painter-mcp\listener`.
9. Copy `plygon_substance_painter_mcp.py`.
10. Open `Documents\Adobe\Adobe Substance 3D Painter\python\plugins`. Create `python` and `plugins` if they are missing. Do not put the file in the JavaScript `plugins` folder.
11. Paste the file there. If Windows asks to replace a file, click **Replace**.

Expected: File Explorer shows `plygon_substance_painter_mcp.py` in that `python\plugins` folder.

## 4. Enable the plugin inside Painter

1. Start **Adobe Substance 3D Painter** the way you normally do. Do not add `--enable-remote-scripting`. That flag opens Adobe's separate HTTP remote scripting port. This bridge does not use it.
2. Wait until the main window is open.
3. Click the **Python** menu.
4. Click **plygon_substance_painter_mcp**. That calls `start_plugin()`.
5. Open the log window. In current Painter builds that is **Window**, then **Log**. The same line is also printed for the Python console.

Expected line, exactly this host and port when you did not set a custom port:

```text
PlygonMCP: listening on 127.0.0.1:9881
```

If the Python menu does not list the file, quit Painter and start it again so it scans `python\plugins`. Then click the Python menu again.

Leave Painter open. Quitting Painter stops the listener.

### Start the listener every time Painter opens

Adobe also loads modules from `python\startup` at launch, without a click in the Python menu. That is a different folder from `python\plugins`.

In PowerShell, paste this and press Enter:

```powershell
$startup = "$env:USERPROFILE\Documents\Adobe\Adobe Substance 3D Painter\python\startup"
$plugins = "$env:USERPROFILE\Documents\Adobe\Adobe Substance 3D Painter\python\plugins"
New-Item -ItemType Directory -Force -Path $startup | Out-Null
Copy-Item -Force (Join-Path $plugins "plygon_substance_painter_mcp.py") $startup
Get-Item (Join-Path $startup "plygon_substance_painter_mcp.py") | Format-List FullName, Length
```

Expected: `Length` greater than 0 and a path ending in `\python\startup\plygon_substance_painter_mcp.py`.

Quit Painter and start it again. Do not click the Python menu. The log should still show `PlygonMCP: listening on 127.0.0.1:9881`. If both folders contain the file, enable it from only one place. Two copies will fight over port 9881.

## 5. Put the server in Cursor

1. In File Explorer, paste this into the address bar and press Enter:

```text
%USERPROFILE%\.cursor
```

2. If you do not see `mcp.json`, open Notepad, paste the JSON from step 4 below, and save it as `mcp.json` in that folder. Notepad's **Save as type** must be **All Files**, or the file becomes `mcp.json.txt`.
3. If `mcp.json` already exists, open it in Notepad. You will add one object. Do not delete `plygon-blender` or any other server.
4. The Painter entry is this object. The command is `cmd /c` running `%USERPROFILE%\.local\bin\uvx.exe`.

```json
"plygon-substance-painter": {
  "command": "cmd",
  "args": [
    "/c",
    "%USERPROFILE%\\.local\\bin\\uvx.exe",
    "--from",
    "git+https://github.com/Plygonality/Plygon-mcp.git@v0.2.4#subdirectory=substance-painter-mcp",
    "plygon-substance-painter-mcp"
  ],
  "env": {
    "SUBSTANCE_PAINTER_HOST": "127.0.0.1",
    "SUBSTANCE_PAINTER_PORT": "9881",
    "PYTHONUTF8": "1"
  }
}
```

A complete file, when Painter is the only server, looks like this. Save it as `%USERPROFILE%\.cursor\mcp.json`.

```json
{
  "mcpServers": {
    "plygon-substance-painter": {
      "command": "cmd",
      "args": [
        "/c",
        "%USERPROFILE%\\.local\\bin\\uvx.exe",
        "--from",
        "git+https://github.com/Plygonality/Plygon-mcp.git@v0.2.4#subdirectory=substance-painter-mcp",
        "plygon-substance-painter-mcp"
      ],
      "env": {
        "SUBSTANCE_PAINTER_HOST": "127.0.0.1",
        "SUBSTANCE_PAINTER_PORT": "9881",
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

If other servers are already in the file, paste the `plygon-substance-painter` object inside the same `"mcpServers"` object. Put a comma between objects. Do not add a second `"mcpServers"` key.

5. Save the file.
6. Quit Cursor completely. Right-click the Cursor icon in the taskbar and click **Quit**. Closing the window is not always enough.
7. Start Cursor again.
8. Open **Cursor Settings**, then **MCP** (the label may be **Customize**, then **MCPs**).
9. Find `plygon-substance-painter`.

Expected: the row can turn green and list tools such as `ping_painter`. The first start downloads the package and can take a minute. A red row that says the git reference was not found means the `v0.2.4` tag is not on GitHub yet.

A green row only means Cursor started `uvx`. It does not mean Painter is listening.

## 6. Ping from a local Agent

1. Painter is still open, and the log still shows `listening on 127.0.0.1:9881`.
2. In Cursor, open a local **Agent** chat. Do not use a Cloud Agent. A Cloud Agent's `127.0.0.1` is not your PC.
3. Send this prompt:

```text
Call ping_painter and then get_painter_info. Do not edit the project.
```

Expected: a JSON result with `"pong": true` and a Painter version string such as `10.1.0` or newer. `get_painter_info` includes `"pump": "QTimer"` and `"port": 9881`.

If the tool says connection refused, Painter is not listening. In Painter, click the **Python** menu, click `plygon_substance_painter_mcp`, and read the log for `listening on 127.0.0.1:9881`.

## 7. Example prompts

Use these only after the ping worked. Keep a project open in Painter for every prompt except the first.

```text
Call get_project_info. If no project is open, say so and stop.
```

```text
Call list_texture_sets and list_layers. Do not insert or delete anything. Summarize the texture set names and the layer names.
```

```text
Insert one fill layer on the active stack with insert_fill_layer. Then call list_layers and tell me the new uid.
```

```text
Export the Head texture set to C:\Users\YourName\painter-export as png. Use export_textures. Tell me the files Painter wrote. Do not change layers.
```

Replace `Head` and `YourName` with a real texture set name and your user name. Create the folder in File Explorer first.

```text
Read the default camera with get_camera. Then set the field of view to 45 with set_camera. Read the camera again.
```

```text
Call capture_main_window. This is a picture of the whole Painter window, including menus, not a clean viewport render.
```

## 8. Update, stop, and remove

### Update

1. Quit Painter.
2. Quit Cursor from the taskbar.
3. In PowerShell, run the download and copy block again. It is the block that sets `$zip` to `$env:TEMP\Plygon-mcp-v0.2.4.zip`. For a later tag, change `v0.2.4` in the zip URL and change `$dest` to `%USERPROFILE%\Plygon-mcp-` plus the version without the leading `v`.
4. If you also copied the file into `python\startup`, copy the new file there too.
5. In `%USERPROFILE%\.cursor\mcp.json`, change `@v0.2.4` in the Painter URL to the same tag. Save.
6. Start Painter, enable the plugin, and confirm `listening on 127.0.0.1:9881`.
7. Start Cursor.

### Stop

In Painter, click the **Python** menu and click `plygon_substance_painter_mcp` again if that item disables the plugin. Otherwise quit Painter. Quitting Painter closes port 9881. Quitting Cursor does not.

### Remove

1. Quit Painter and Cursor.
2. Delete `plygon_substance_painter_mcp.py` from `Documents\Adobe\Adobe Substance 3D Painter\python\plugins` and from `python\startup` if you copied it there.
3. Delete the `plygon-substance-painter` object from `%USERPROFILE%\.cursor\mcp.json`. Keep the rest of the file. If it was the only server, you can delete the whole file.
4. Optional: in PowerShell, paste `uv cache clean plygon-substance-painter-mcp` and press Enter. Expected: a short confirmation, or no error.

## 9. Troubleshooting

| What you see | What it means | What to do |
|---|---|---|
| `uvx.exe` is not recognized | uv is not installed for this user | In PowerShell, run `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`, then `& "$env:USERPROFILE\.local\bin\uvx.exe" --version`. Expected: a version number |
| Python menu has no `plygon_substance_painter_mcp` | The file is in the wrong folder, or Painter was not restarted | Confirm the file is in `Documents\Adobe\Adobe Substance 3D Painter\python\plugins`, not the JavaScript `plugins` folder. Quit Painter and start it again |
| No `listening on 127.0.0.1:9881` line | The plugin did not start | Click the Python menu item. Open Window > Log. If the log says port 9881 is already in use, quit every Painter window and start once |
| Log says Painter 10.0 or newer is required, and shows an older version | The app is too old for this plugin | Install Painter 10.1 or newer. This guide does not support 9.x or 6.x |
| Cursor MCP row is red and mentions git or 404 | The `v0.2.4` tag is missing, or there is no network | Open https://github.com/Plygonality/Plygon-mcp/releases and confirm `v0.2.4` exists. The `--from` URL in `mcp.json` must be `git+https://github.com/Plygonality/Plygon-mcp.git@v0.2.4#subdirectory=substance-painter-mcp` |
| Cursor row is green, ping says connection refused | Cursor started, Painter did not | Enable the plugin and read the log for `listening on 127.0.0.1:9881` |
| Ping times out | A dialog is open, or a bake or export is still running | Close the dialog. Wait until Painter is idle. Call `get_project_info` and read `busy` |
| `capture_main_window` is blank | The main window was minimized or covered | Restore Painter, then grab again. This tool grabs the whole window with Qt. Painter has no viewport screenshot API |
| Ping works in a local Agent and fails in a Cloud Agent | The cloud machine is not your PC | Use a local Agent chat on this Windows PC |
| You set `SUBSTANCE_PAINTER_PORT` only in `mcp.json` | That variable applies to the Cursor process, not to Painter | Leave the port at 9881. If you must change it, set the same `SUBSTANCE_PAINTER_PORT` for the Painter process before Painter starts, and set the same value in `mcp.json` |

Port check, in PowerShell:

```powershell
Get-NetTCPConnection -LocalPort 9881 -State Listen -ErrorAction SilentlyContinue | Format-Table LocalAddress, LocalPort, OwningProcess
```

Expected while the plugin is running: `LocalAddress` is `127.0.0.1` and `LocalPort` is `9881`. Expected when Painter is quit: no rows.

## 10. Limits

- Localhost only. The listener refuses any bind that is not `127.0.0.1`. The port has no password. Any program on this PC can connect. Do not forward the port.
- Commands run on the UI thread from a Qt `QTimer`. A long export, bake, or `execute_python` script can make Painter look frozen until it returns.
- There is no scripted undo tool. `insert_fill_layer`, `set_layer_blending`, and `delete_layer` each create one `ScopedModification`. Undo that group in Painter's history.
- `capture_main_window` is a Qt grab of the main window. It includes toolbars and panels. It is not a render of the viewport.
- `start_bake` returns before baking finishes. `get_project_info` reports `busy` while Painter is baking.
- `execute_python` runs arbitrary Python inside Painter. `print()` output is capped at 256 KiB. Prefer the other tools.
- The bridge does not paint strokes, and it does not drive Iray as a separate batch renderer. Use the structured tools for project, texture sets, layers, export, camera, and resource import.
- Adobe's `--enable-remote-scripting` HTTP server is a different feature, usually port 60041. Do not point this MCP client at it.
- A Cloud Agent cannot reach Painter on your PC.

## Smoke test in the real app

Run this on Windows 11 after `plygon_substance_painter_mcp.py` is in the Painter `python\plugins` folder (or in `python\startup`) and **plygon-substance-painter** is turned on in Cursor. This checklist does not install `uv` and does not edit `mcp.json`. Use the Cursor desktop app. A Cloud Agent cannot reach Painter on this PC.

A green MCP row only means `uvx` started. The port check and the `ping_painter` result are what show that Painter is answering.

1. Start **Adobe Substance 3D Painter**. Do not add `--enable-remote-scripting`. That flag opens Adobe's HTTP remote scripting port. This bridge does not use it.
2. Wait until the main window is open. Click the **Python** menu, then click **plygon_substance_painter_mcp**. If you copied the same file into `python\startup` and the log already shows the listening line, do not click the menu item. Two copies fight over port 9881.
3. Open the log. Click **Window**, then **Log**.

Expected line:

```text
PlygonMCP: listening on 127.0.0.1:9881
```

4. Open a project that contains a mesh. Click **File**, then **Open**, and choose an existing `.spp`, or click **File**, then **New**, and pick a mesh. Leave the main window restored, not minimized. Dismiss every dialog. A dialog blocks the bridge.
5. Leave Painter open. In Windows PowerShell, paste this and press Enter:

```powershell
Test-NetConnection 127.0.0.1 -Port 9881
```

Expected: `RemoteAddress` is `127.0.0.1`, `RemotePort` is `9881`, and `TcpTestSucceeded` is `True`. Other lines, such as `InterfaceAlias`, `SourceAddress`, and `PingSucceeded`, may also print. `TcpTestSucceeded : False` means nothing is accepting connections on 9881.

6. In the Cursor desktop app, open a new **Agent** chat. Do not use Ask mode. Do not use a Cloud Agent. Paste one prompt at a time. Approve the tool call if Cursor asks. Each prompt is a chat message, not a PowerShell command and not a line in the Painter log.

Ping:

```text
Call ping_painter. Do not edit the project and do not call any other tool.
```

Expected: JSON with `"pong": true` and a Painter version string such as `10.1.0` or newer.

7. Read the project. Paste:

```text
Call get_project_info and list_layers. Do not insert, delete, export, or bake, and do not call any other tool.
```

Expected: `get_project_info` has `"open": true`, a project name, and `"busy": false` when Painter is idle. `list_layers` returns rows with `uid`, `name`, `type`, and `depth`. If `"open"` is false, go back to step 4 and open a project, then send this prompt again.

8. Read the texture sets. You need one name for the bake later. Paste:

```text
Call list_texture_sets. Do not insert, delete, export, or bake, and do not call any other tool.
```

Expected: one or more texture set names. Write down the first name. If the list is empty, the later bake cannot run. Open a project that has a mesh and a texture set, then send this prompt again.

9. Edit. Paste:

```text
Call insert_fill_layer with an empty texture_set so it uses the active stack. Do not delete the layer, do not bake, and do not call any other tool.
```

Expected: one layer row with a `uid`. In Painter's history, one entry is named `Plygon insert fill`. That name is the `ScopedModification` this tool opens. There is no scripted undo tool.

10. Undo-group check. Click the Painter window. Click **Edit**, then **Undo**, or press Ctrl+Z.

Expected: the fill layer from step 9 is gone. That one undo removes the group named `Plygon insert fill`. It does not undo `get_project_info`, `list_layers`, or `list_texture_sets`. Then paste:

```text
Call list_layers. Do not insert, delete, or bake, and do not call any other tool.
```

Expected: the `uid` from step 9 is not in the list.

11. Screenshot. The main window must be visible, not minimized. Paste:

```text
Call capture_main_window. Do not edit the project and do not call any other tool.
```

Expected: one PNG in the chat. It is a Qt grab of the whole main window, including menus and panels. It is not a clean viewport render. A blank image means the window was minimized or covered. Restore Painter and send the same prompt again.

12. Async bake. Replace `NAME` with the texture set name you wrote down in step 8. Paste:

```text
Call start_bake with texture_set set to NAME. Do not call export_textures and do not call any other tool.
```

Expected: the tool returns before baking finishes. The JSON has `"started": true`, `"async": true`, and `"texture_set"` equal to that name. If the tool returns an error instead, the project has no mesh or Painter rejected the bake. Copy the error text. Open a project that has a mesh and send this prompt again.

13. While Painter may still be baking, paste:

```text
Call get_project_info. Do not edit the project and do not call any other tool.
```

Expected while the bake is running: `"busy": true`. Send the same prompt again after the bake progress has finished. Expected then: `"busy": false`. If a dialog is open, dismiss it before you send the prompt. Then paste:

```text
Call list_events. Do not edit the project and do not call any other tool.
```

Expected: one event whose `"event"` is `BakingProcessEnded`, if Painter emitted that event. The listener records `BakingProcessEnded` when that event type exists. `"count"` is the number of recorded events.

### If it fails, collect this

- The **Window > Log** text, including every line that starts with `PlygonMCP`. The listener prints there.
- The log file. Click **Help**, then **Export log**, and keep the file that action writes. On disk, Painter 7.2 and newer also keeps `log.txt` in `%LOCALAPPDATA%\Adobe\Adobe Substance 3D Painter`. If that file is missing, look in `%APPDATA%\Adobe\Adobe Substance 3D Painter`.
- The PowerShell output of `Test-NetConnection 127.0.0.1 -Port 9881`.
- The Cursor tool error text, and the **plygon-substance-painter** MCP output (**Cursor Settings**, **MCP**, or **Customize**, then **MCPs**, the server row, **Show Output**).
- Whether a dialog was open, and the `busy` value from the last `get_project_info`.

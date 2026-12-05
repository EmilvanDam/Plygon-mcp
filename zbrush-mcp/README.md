# Plygon ZBrush MCP

Experimental bridge. This page is the whole install for Windows 11, full ZBrush 2026.0 or newer, and Cursor. Every command is written here. Paste each block only in the app and window named above that block.

The bridge is two programs. Cursor starts `plygon-zbrush-mcp` with `uvx`. That process talks to one Python file inside ZBrush on `127.0.0.1:9880`. A green row in Cursor only means `uvx` started. ZBrush is ready when its console shows `PlygonMCP: listening on 127.0.0.1:9880` and a ping returns `"pong": true`.

Use a local Cursor Agent chat. A Cloud Agent cannot reach ZBrush on your PC.

ZBrushCore is unsupported. ZBrush 2025 and older are unsupported. The listener refuses a version below 2026.0 and a session whose `zbrush_info(1)` value is 0 (demo). The API does not document a flag that identifies ZBrushCore, so a Core install is not detected by name.

The `@v0.2.4` download and the `@v0.2.4` pin in `mcp.json` work after the `v0.2.4` tag exists on GitHub. This guide uses that tag.

## Read-only mode and undo

The MCP server can refuse edits. Set `PLYGON_READ_ONLY` to `1`, or pass `--read-only` after `plygon-zbrush-mcp` in `args`. `ping_zbrush`, `get_zbrush_info`, `list_subtools`, `get_mesh_info`, `get_value`, and `get_canvas_screenshot` still run when ZBrush is listening. `select_subtool`, `set_transform`, `press_button`, `set_value`, `dynamesh`, `zremesh`, `subdivide`, `import_mesh`, `export_mesh`, `undo`, and `execute_python` return an error that names the tool and says read-only mode is on. Restart the MCP server without that variable and without `--read-only` to allow edits.

```json
{
  "mcpServers": {
    "plygon-zbrush": {
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/Plygonality/Plygon-mcp.git#subdirectory=zbrush-mcp",
        "plygon-zbrush-mcp"
      ],
      "env": {
        "ZBRUSH_HOST": "127.0.0.1",
        "ZBRUSH_PORT": "9880",
        "PLYGON_READ_ONLY": "1"
      }
    }
  }
}
```

On Windows, keep the `cmd` and `uvx.exe` command from the install section and add `PLYGON_READ_ONLY` to that server's `env` object.

This bridge has read-only mode and no transaction log. The existing `undo` tool sends one Ctrl+Z on Windows or Cmd+Z on macOS through `zbrush.commands.press_key`. It does not group earlier bridge calls into one step. Maxon's API has no separate undo function that records each tool call. Read-only mode blocks that shortcut along with the other write tools. Exported files stay on disk.

This read-only switch follows the design of [EL4CTEO/rust-blender-mcp](https://github.com/EL4CTEO/rust-blender-mcp). No code from that project is included.

## 1. What you need

- Windows 11.
- Full ZBrush 2026.0 or newer, installed and able to open a tool. ZBrush ships Python 3.11.9. You do not install a second Python for ZBrush.
- The Cursor desktop app, installed and signed in.
- An internet connection the first time, for the `uv` installer and for the first `uvx` download.

You do not need Git.

## 2. Install uv and uvx

`uvx` is the program Cursor uses to start the bridge. It does not install anything inside ZBrush.

1. If Cursor is open, close it first. Right-click the Cursor icon in the system tray by the clock, then click **Quit**. Cursor can lock `uv.exe`. If you skip this, the installer may say `uv.exe` is being used by another process.
2. Open the Start menu. Type `PowerShell`. Click **Windows PowerShell**. Leave this window open. Every PowerShell block on this page is pasted into this window.
3. Check whether `uvx` is already installed. Paste this into Windows PowerShell and press Enter:

```powershell
& "$env:USERPROFILE\.local\bin\uvx.exe" --version
```

Expected when it is already installed: one line with a version, such as `uvx 0.9.2` (the numbers will differ). If you see a version, skip the installer and go to section 3.

Expected when it is missing: PowerShell reports that the path is not recognized, or that the file cannot be found. Then run the installer.

4. Paste this into the same Windows PowerShell window and press Enter:

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Expected: the installer downloads `uv` and prints that it installed `uv` and `uvx` under your user folder, then returns to the prompt. If it says `uv.exe` is being used by another process, quit Cursor from the tray and run the installer again.

5. Paste the version check again:

```powershell
& "$env:USERPROFILE\.local\bin\uvx.exe" --version
```

Expected: one version line. Do not continue until you see it.

## 3. Put the listener where ZBrush will run it

ZBrush runs every `*.py` file in each folder listed by the user environment variable `ZBRUSH_PLUGIN_PATH`. One file is enough. The file is `plygon_zbrush_mcp.py`.

### 3a. Download v0.2.4

Stay in the same Windows PowerShell window.

Paste this block and press Enter. It downloads the v0.2.4 source zip, extracts it, and copies the listener into `Documents\PlygonMCP`.

```powershell
$zip = "$env:TEMP\Plygon-mcp-v0.2.4.zip"
$dest = "$env:USERPROFILE\Plygon-mcp-0.2.4"
Invoke-WebRequest -Uri "https://github.com/Plygonality/Plygon-mcp/archive/refs/tags/v0.2.4.zip" -OutFile $zip
if (Test-Path $dest) { Remove-Item $dest -Recurse -Force }
Expand-Archive -Path $zip -DestinationPath "$env:USERPROFILE" -Force
New-Item -ItemType Directory -Force -Path "$env:USERPROFILE\Documents\PlygonMCP" | Out-Null
Copy-Item "$dest\zbrush-mcp\listener\plygon_zbrush_mcp.py" "$env:USERPROFILE\Documents\PlygonMCP\plygon_zbrush_mcp.py" -Force
Get-Item "$env:USERPROFILE\Documents\PlygonMCP\plygon_zbrush_mcp.py"
```

The zip's top folder is `Plygon-mcp-0.2.4`, so `$dest` is `%USERPROFILE%\Plygon-mcp-0.2.4`.

Expected: one file listing. `Name` is `plygon_zbrush_mcp.py` and `Length` is greater than 0. If `Copy-Item` says the source path does not exist, the tag download did not extract where `$dest` points. Look in `%USERPROFILE%` for a folder whose name starts with `Plygon-mcp-0.2.4` and set `$dest` to that folder, then run the `Copy-Item` line and the `Get-Item` line again.

Expected when the tag does not exist yet: `Invoke-WebRequest` reports a 404. Wait until the tag exists, then run the block again.

Clicks, if you prefer not to download from PowerShell:

1. Open https://github.com/Plygonality/Plygon-mcp in the browser.
2. Click the branch control that shows `main`.
3. Click **Tags**.
4. Click **v0.2.4**.
5. Click the green **Code** button.
6. Click **Download ZIP**.
7. In File Explorer, open Downloads, right-click `Plygon-mcp-0.2.4.zip`, click **Extract All**, then **Extract**.
8. Open `Plygon-mcp-0.2.4\zbrush-mcp\listener`.
9. Copy `plygon_zbrush_mcp.py`.
10. In File Explorer, open `Documents`. Create a folder named `PlygonMCP` if it is not there. Paste the file into that folder.
11. You should see `C:\Users\YourName\Documents\PlygonMCP\plygon_zbrush_mcp.py`.

Do not put other `.py` files in that folder. ZBrush runs all of them at startup.

### 3b. Set ZBRUSH_PLUGIN_PATH

This is a user environment variable. ZBrush reads it when it starts. A ZBrush window that is already open does not see the change.

1. Open the Start menu.
2. Type `environment variables`.
3. Click **Edit environment variables for your account**.
4. Under **User variables**, look for `ZBRUSH_PLUGIN_PATH`.
5. If it is not in the list, click **New**.
6. Variable name:

```text
ZBRUSH_PLUGIN_PATH
```

7. Variable value. Use your own user name. The value is the folder, not the `.py` file:

```text
C:\Users\YourName\Documents\PlygonMCP
```

8. Click **OK**. Click **OK** again to close the environment window.

If `ZBRUSH_PLUGIN_PATH` is already there, click it, click **Edit**, go to the end of the value, and add a semicolon and the folder. Do not delete the existing text. Example of a value that already had one folder:

```text
C:\Users\YourName\Documents\OtherPlugins;C:\Users\YourName\Documents\PlygonMCP
```

Maxon's page says the variable lists directories. On Windows, separate directories with a semicolon. One folder needs no semicolon.

Confirm the variable from the same Windows PowerShell window. This reads the saved user value, so you do not need a new window:

```powershell
[Environment]::GetEnvironmentVariable("ZBRUSH_PLUGIN_PATH", "User")
```

Expected: the folder path you typed, or that folder at the end of a longer list. If the command prints nothing, the variable was not saved. Repeat the clicks.

### 3c. Restart ZBrush and confirm the listener

1. If ZBrush is open, quit it with **File**, then the item that quits the application. Closing the tool is not enough. The process must exit so it reads the new variable.
2. Start ZBrush again. Open or create a tool so the window is idle. Dismiss any note or popup. A modal note blocks the bridge.
3. Open the console. It is the text area in the tutorial view along the bottom of the ZBrush window. If that area is collapsed, drag it open from the bottom edge.

Expected, timer started (this is the normal Windows result):

```text
PlygonMCP: listening on 127.0.0.1:9880
PlygonMCP: experimental Windows timer is draining requests on the ZBrush UI thread. Maxon does not document or support SetTimer.
```

Expected, timer not installed:

```text
PlygonMCP: listening on 127.0.0.1:9880
PlygonMCP: Windows timer was not installed. Open ZScript, open Plygon MCP, and click Serve.
```

If you see the second pair of lines, start the fallback loop:

1. Click **ZScript** in the top menu bar.
2. Find the subpalette **Plygon MCP**.
3. Click **Serve**.

Expected in the console:

```text
PlygonMCP: Serve loop running. Click ZScript > Plygon MCP > Stop to return.
```

Leave that loop running while you use Cursor. ZBrush can show **Not Responding** during the loop and during long tools. Click **Stop** in that same subpalette when you want the loop to return. **Stop** ends the fallback loop. It does not apply when the timer line was printed. Quitting ZBrush stops the listener in both cases.

The port check, in the same Windows PowerShell window:

```powershell
Get-NetTCPConnection -LocalPort 9880 -State Listen -ErrorAction SilentlyContinue | Select-Object LocalAddress, LocalPort, OwningProcess
```

Expected: one row. `LocalAddress` is `127.0.0.1` and `LocalPort` is `9880`. `OwningProcess` is the ZBrush process id. If the command prints nothing, ZBrush did not bind the port. Use the troubleshooting table.

If the console never prints the listening line, the startup script did not run. Paste this in the ZBrush console. Change the path if your folder is different. Press Enter.

```python
import runpy
runpy.run_path(r"C:\Users\YourName\Documents\PlygonMCP\plygon_zbrush_mcp.py", run_name="__main__")
```

Expected: the same listening line as above, then either the timer line or the Serve line. If Python reports that the file does not exist, the path is wrong.

Leave ZBrush open.

## 4. Put the server in Cursor

1. Quit Cursor from the system tray if it is open: right-click the Cursor icon, then **Quit**.
2. Open the Cursor desktop app.
3. Open the local project where you want to use ZBrush.
4. Click **Customize**.
5. Click **MCPs**.
6. Click **+ New MCP Server** or **Add a Custom MCP Server**.
7. Cursor opens `%USERPROFILE%\.cursor\mcp.json`. That file is `C:\Users\YourName\.cursor\mcp.json`.

The block below is a complete file. The ZBrush URL is pinned to `v0.2.4`. The other four URLs track the default branch. If your file already has `plygon-blender`, `plygon-houdini`, `plygon-solidworks`, or `plygon-unreal`, keep those entries as they are and add only the `plygon-zbrush` object inside the same `"mcpServers"` object. Put a comma between objects. Do not add a second `"mcpServers"` object.

If the file is empty, or it only contains `"mcpServers": {}`, replace the whole file with this block.

Where to paste: `%USERPROFILE%\.cursor\mcp.json`, in the editor Cursor just opened.

```json
{
  "mcpServers": {
    "plygon-houdini": {
      "command": "cmd",
      "args": [
        "/c",
        "%USERPROFILE%\\.local\\bin\\uvx.exe",
        "--from",
        "git+https://github.com/Plygonality/Plygon-mcp.git#subdirectory=houdini-mcp",
        "plygon-houdini-mcp"
      ],
      "env": {
        "HOUDINI_HOST": "127.0.0.1",
        "HOUDINI_PORT": "9877",
        "PYTHONUTF8": "1"
      }
    },
    "plygon-blender": {
      "command": "cmd",
      "args": [
        "/c",
        "%USERPROFILE%\\.local\\bin\\uvx.exe",
        "--from",
        "git+https://github.com/Plygonality/Plygon-mcp.git#subdirectory=blender-mcp",
        "plygon-blender-mcp"
      ],
      "env": {
        "BLENDER_HOST": "127.0.0.1",
        "BLENDER_PORT": "9876",
        "PYTHONUTF8": "1"
      }
    },
    "plygon-solidworks": {
      "command": "cmd",
      "args": [
        "/c",
        "%USERPROFILE%\\.local\\bin\\uvx.exe",
        "--from",
        "git+https://github.com/Plygonality/Plygon-mcp.git#subdirectory=solidworks-mcp",
        "plygon-solidworks-mcp"
      ],
      "env": {
        "SOLIDWORKS_HOST": "127.0.0.1",
        "SOLIDWORKS_PORT": "9878",
        "PYTHONUTF8": "1"
      }
    },
    "plygon-unreal": {
      "command": "cmd",
      "args": [
        "/c",
        "%USERPROFILE%\\.local\\bin\\uvx.exe",
        "--from",
        "git+https://github.com/Plygonality/Plygon-mcp.git#subdirectory=unreal-mcp",
        "plygon-unreal-mcp"
      ],
      "env": {
        "UNREAL_HOST": "127.0.0.1",
        "UNREAL_PORT": "9879",
        "PYTHONUTF8": "1"
      }
    },
    "plygon-zbrush": {
      "command": "cmd",
      "args": [
        "/c",
        "%USERPROFILE%\\.local\\bin\\uvx.exe",
        "--from",
        "git+https://github.com/Plygonality/Plygon-mcp.git@v0.2.4#subdirectory=zbrush-mcp",
        "plygon-zbrush-mcp"
      ],
      "env": {
        "ZBRUSH_HOST": "127.0.0.1",
        "ZBRUSH_PORT": "9880",
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

ZBrush only, if this PC will not use the other bridges. Paste this as the whole file:

```json
{
  "mcpServers": {
    "plygon-zbrush": {
      "command": "cmd",
      "args": [
        "/c",
        "%USERPROFILE%\\.local\\bin\\uvx.exe",
        "--from",
        "git+https://github.com/Plygonality/Plygon-mcp.git@v0.2.4#subdirectory=zbrush-mcp",
        "plygon-zbrush-mcp"
      ],
      "env": {
        "ZBRUSH_HOST": "127.0.0.1",
        "ZBRUSH_PORT": "9880",
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

8. Press **Ctrl+S**.
9. If every MCP disappears, the JSON is invalid. Press **Ctrl+Z**, check commas and braces, and save again.
10. Click **Customize**.
11. Click **MCPs**.
12. Turn on **plygon-zbrush**.
13. Wait until the row is green and lists tools.

Expected tool names include `ping_zbrush`, `get_zbrush_info`, `list_subtools`, `select_subtool`, `get_mesh_info`, `set_transform`, `press_button`, `get_value`, `set_value`, `dynamesh`, `zremesh`, `subdivide`, `import_mesh`, `export_mesh`, `get_canvas_screenshot`, `undo`, and `execute_python`.

The first start downloads the package. That can take a minute. A red row that says the git reference was not found means the `v0.2.4` tag is not on GitHub yet.

`ZBRUSH_HOST` and `ZBRUSH_PORT` in this file are for the Cursor-side process. The listener inside ZBrush uses the same names if you set them in the user environment. Leave both at `127.0.0.1` and `9880` unless you set both sides to the same other port. Do not use port 9876. That port is the Blender bridge.

## 5. Ping from a local Agent

1. ZBrush is still open.
2. The console still shows `PlygonMCP: listening on 127.0.0.1:9880`.
3. Either the timer line is present, or **Serve** is running.
4. No note or popup is open.
5. In the Cursor desktop app, open a new **Agent** chat. Do not use Ask mode or a Cloud Agent.
6. Paste:

```text
Ping ZBrush. Do not change the tool and do not call any other tool.
```

7. Approve the tool call if Cursor asks.

Expected: a JSON result that contains `"pong": true` and a `zbrush_version` of 2026 or higher. `pump` is `timer` when the Windows timer is draining, or `serve_button` when **Serve** is running.

## 6. Example prompts

Paste these one at a time into a local Agent chat after the ping works. Approve tool calls when Cursor asks. Save the tool in ZBrush before a prompt that imports, subdivides, runs DynaMesh, or runs ZRemesher.

Ping:

```text
Ping ZBrush. Do not change the tool and do not call any other tool.
```

Expected: `"pong": true`.

Version and the active tool:

```text
Get ZBrush info. Do not change the tool.
```

Expected: version, edition name, active tool path, subtool count, and `pump`.

List subtools:

```text
List the subtools on the active ZBrush tool. Do not change the tool except for the temporary selection the list tool restores.
```

Expected: one entry per subtool with `index`, `id`, `visible`, and, when labels are read, a `label`. The label is a hint. The API has no subtool name field.

Select a subtool. Replace `Body` with a label from the list:

```text
Select the ZBrush subtool named Body. Do not call any other tool.
```

Expected: `"index"` of that subtool and `"active_index"` equal to it.

Mesh info:

```text
Get mesh info for the active ZBrush subtool. Do not change the tool.
```

Expected: `point_count`, `face_count`, a bounding box, area, and volume. It will not contain vertex positions.

Frame the view:

```text
Fit the active ZBrush tool to the view. Do not change subdivision or geometry.
```

Expected: `set_transform` with `fit_view` true. The tool should fill the canvas.

Press one button. This example enters Edit mode when that button exists:

```text
In ZBrush, press the button Transform:Edit. Do not press any other button.
```

Expected: `"item_path": "Transform:Edit"`, or an error that says the item does not exist.

Read a slider:

```text
In ZBrush, get the value of Document:Width. Do not change it.
```

Expected: a numeric `value`.

Set a slider, only if you mean to change the document width:

```text
In ZBrush, set Document:Width to 800. Do not press any button.
```

Expected: the returned `value` is 800 or the nearest value ZBrush accepted. This can open a dialog. If it does, the call waits until you dismiss the dialog.

DynaMesh. This rebuilds the active mesh:

```text
DynaMesh the active ZBrush subtool at resolution 256. Do not subdivide and do not ZRemesh.
```

Expected: `"button"` is a DynaMesh path and `"resolution_set": true` when that slider exists. ZBrush may show **Not Responding** until it finishes.

ZRemesher. This replaces the topology:

```text
ZRemesh the active ZBrush subtool toward 20000 polygons. Do not DynaMesh.
```

Expected: `"button"` is a ZRemesher path. If the target slider exists, `"target_set": true`.

Subdivide once:

```text
Subdivide the active ZBrush subtool by 1 level. Do not divide more than once.
```

Expected: `"button": "Tool:Geometry:Divide"` and `"levels": 1`.

Import. Change the path to a real OBJ on this PC:

```text
Import the mesh C:\Users\YourName\Documents\PlygonMCP\in.obj into ZBrush. Do not export.
```

Expected: `"button": "Tool:Import"` and the absolute path. If ZBrush opens a dialog, dismiss it. The file must exist before you send the prompt.

Export:

```text
Export the active ZBrush tool to C:\Users\YourName\Documents\PlygonMCP\out.obj. Do not import.
```

Expected: `"button": "Tool:Export"`. Then check that `out.obj` exists in that folder. The parent folder must exist before the call.

Canvas screenshot:

```text
Take one ZBrush canvas screenshot. Do not change the tool.
```

Expected: an image in the chat. It is the document canvas, not a mesh-vertex render. If the tool says the file is too large, lower **Document:Width** and **Document:Height** in ZBrush and try again.

Undo once:

```text
Undo once in ZBrush. Do not press any other control.
```

Expected: `"shortcut": "CTRL+z"`. One call is one shortcut. It does not group earlier bridge calls into one undo step.

`execute_python`. This runs arbitrary Python inside ZBrush. Any local program that can connect to port 9880 can do the same. The port has no password and must stay on this PC.

```text
In ZBrush, execute Python that only prints the active tool path via zbc.get_active_tool_path(). Do not import, export, or press buttons.
```

Expected: `"executed": true` and the tool path in `stdout`. A very long print ends with `...[truncated N bytes]`.

## 7. Update, stop, and remove

### Update

1. Quit ZBrush.
2. Quit Cursor from the tray.
3. In Windows PowerShell, run the download and copy block from section 3 again. For a later tag, change `v0.2.4` in the zip URL and change `$dest` to `%USERPROFILE%\Plygon-mcp-` plus the version without the leading `v`.
4. In `%USERPROFILE%\.cursor\mcp.json`, change `@v0.2.4` in the ZBrush URL to the same tag. Save.
5. Paste this in Windows PowerShell and press Enter:

```powershell
& "$env:USERPROFILE\.local\bin\uv.exe" cache clean plygon-zbrush-mcp
```

Expected: the prompt returns. If it says the package is not in the cache, that is fine.

6. Start ZBrush. Confirm the listening line.
7. Open Cursor. Confirm **plygon-zbrush** is green. Ping again.

### Stop

Quit ZBrush. The listener is inside that process. The port closes when ZBrush exits.

If **Serve** is running and you only want the fallback loop to end, click **ZScript**, **Plygon MCP**, **Stop**. Expected console line: `PlygonMCP: Serve loop stopped.` The port stays open when the timer is not in use only until you quit, or until you click **Serve** again. When the timer line was printed, **Stop** does not unbind the port. Quit ZBrush to unbind it.

### Remove

1. Quit ZBrush and quit Cursor from the tray.
2. Delete `C:\Users\YourName\Documents\PlygonMCP\plygon_zbrush_mcp.py`. You can delete the `PlygonMCP` folder if it is empty of anything you need.
3. Open **Edit environment variables for your account**. Remove `ZBRUSH_PLUGIN_PATH`, or edit it and delete only the `PlygonMCP` folder and the extra semicolon. Click **OK**.
4. Open `%USERPROFILE%\.cursor\mcp.json`. Delete the `plygon-zbrush` object and the comma that would otherwise leave a trailing comma. Save.
5. In Windows PowerShell:

```powershell
& "$env:USERPROFILE\.local\bin\uv.exe" cache clean plygon-zbrush-mcp
```

6. Start Cursor. **plygon-zbrush** should be gone. Start ZBrush. The console should not print `PlygonMCP: listening on 127.0.0.1:9880`.

## 8. Troubleshooting

| What you see | What to do |
|---|---|
| `Invoke-WebRequest` returns 404 for the v0.2.4 zip | The tag is not on GitHub yet. The pin in `mcp.json` fails the same way. Use the tag after it exists. |
| `uvx` is not recognized, or the MCP row is red with that text | The command in `mcp.json` must be `cmd`, `/c`, and `%USERPROFILE%\.local\bin\uvx.exe`. Quit Cursor from the tray and open it again. |
| Installer says `uv.exe` is being used by another process | Quit Cursor from the tray. If `& "$env:USERPROFILE\.local\bin\uvx.exe" --version` already prints a version, skip the installer. |
| Console has no listening line after restart | Confirm `ZBRUSH_PLUGIN_PATH` with the PowerShell line in section 3b. Confirm the folder contains only `plygon_zbrush_mcp.py` and that ZBrush was fully quit after the variable was set. Then paste the `runpy.run_path` block in the ZBrush console. |
| `ZBrush 2025.0 is unsupported` or another version below 2026 | This bridge does not run there. Install full ZBrush 2026.0 or newer. |
| `demo edition` | `zbrush_info(1)` is 0. A demo session is refused. Use a full license. |
| Listening line is present, ping says connection refused, and the MCP row is green | The green row is only `uvx`. Confirm port 9880 with `Get-NetTCPConnection`. If nothing is listening, the script did not stay running. Restart ZBrush and read the console. |
| Listening line is present, ping times out | A note or popup is open. Dismiss it. Or the timer line is missing and **Serve** is not running. Click **Serve**. Or ZBrush is inside a long DynaMesh, ZRemesh, import, or export and Windows shows **Not Responding**. Wait for that call to finish. Do not send the same mutation again until a ping works. |
| `Port 9880 is already in use` | Another program is bound to 9880. Quit the extra ZBrush, or pick one free port and set `ZBRUSH_PORT` to that same number in the user environment and in `mcp.json`. Restart both ZBrush and Cursor. |
| `ZBrush has no interface item` | The button label changed, or that tool has no such control. Read the label in the palette and pass that string to `press_button`. Paths ignore case and spaces. `Tool:Geometry:Divide` and `tool:geometry:divide` are the same path. |
| DynaMesh or ZRemesher says none of the paths exist | The Geometry palette in this build uses a different label. Use `press_button` with the label you see. |
| Import or export sits forever | ZBrush opened a dialog. Dismiss it or answer it. The bridge cannot click a modal dialog for you. |
| Screenshot says the file is too large | Lower **Document:Width** and **Document:Height**, then capture again. The bridge does not resize the document, because that can open a dialog. |
| Screenshot says the file was not written | **Document:Export** did not accept the BMP path, or a popup is open. Dismiss popups and try again. |
| `execute_python` changed more than you asked | That tool runs the script you approved, inside ZBrush, with the same rights as ZBrush. Prefer the other tools. |
| Works in a local Agent, fails in a Cloud Agent | Cloud `127.0.0.1` is not your PC. Use a desktop Agent chat. |
| Something is listening on 9876 | That is the Blender bridge, or another program. This ZBrush bridge uses 9880. |

There is no telemetry in this bridge. Cursor can still send the tool result, including a canvas image, to the model provider configured in Cursor.

## 9. Limits

These are properties of the ZBrush 2026 Python API, plus the way this experimental bridge calls it.

- The API is GUI centered. Most changes are `press`, `get`, and `set` on an item path. An item path is built from UI labels. A ZBrush update can rename a label and break a path that worked before.
- `query_mesh3d` can return point count, face count, a bounding box, and area. Volume comes from `get_polymesh3d_volume` for the active subtool. Vertex positions, normals, UV coordinates, and polypaint cannot be read. Export the mesh if another program needs the surface.
- Strokes can be recorded and replayed. They cannot be created as new point lists. This bridge does not record or replay strokes.
- Brushes have no API. A brush can only be chosen by pressing its UI item, the same way a person would.
- There is no subtool-name function. `list_subtools` can select each subtool, read `get_active_tool_path()`, and select the previous subtool again. Maxon's export example treats the last path segment as the name. The function itself documents the tool path, so the label can be a file name.
- Notes, message boxes, and file dialogs are modal. While one is open, the bridge does not get another answer. Dismiss it by hand.
- DynaMesh, ZRemesher, subdivision, import, and export run on the ZBrush UI thread. Windows can show **Not Responding** until they return. That is ZBrush inside the call, not a crashed listener.
- ZBrush has no per-tick callback, and `zbrush.commands` must not be called from a background thread. On Windows the listener tries `SetTimer` so the UI thread can drain one request at a time. Maxon does not document or support that call. Treat the timer as experimental. If it fails, **ZScript > Plygon MCP > Serve** runs a loop that calls `zbrush.commands.update()` until **Stop**.
- `execute_python` runs the string inside ZBrush. `print` output is kept up to 256 KiB. The TCP port is unauthenticated. Do not forward it, and do not bind it on a LAN address.
- Supported host: full ZBrush 2026.0 or newer on Windows, with Cursor as the MCP client. ZBrushCore, ZBrush 2025 and older, and a demo session (`zbrush_info(1)` equal to 0) are unsupported.

## Smoke test in the real app

Run this on Windows 11 after `plygon_zbrush_mcp.py` is in the `ZBRUSH_PLUGIN_PATH` folder and **plygon-zbrush** is turned on in Cursor. This checklist does not install `uv` and does not edit `mcp.json`. Use the Cursor desktop app. A Cloud Agent cannot reach ZBrush on this PC.

A green MCP row only means `uvx` started. The port check and the `ping_zbrush` result are what show that ZBrush is answering.

1. If ZBrush is open, quit it with **File**, then the item that quits the application. Closing the tool is not enough.
2. Start ZBrush. Drag a tool onto the canvas, or open a tool you can edit, so a tool is active. If that tool is not a polymesh, click **Tool**, then **Make PolyMesh3D**. Dismiss every note and popup. A modal note blocks the bridge.
3. Open the console. It is the text area in the tutorial view along the bottom of the ZBrush window. If that area is collapsed, drag it open from the bottom edge.

Expected, timer started (this is the normal Windows result):

```text
PlygonMCP: listening on 127.0.0.1:9880
PlygonMCP: experimental Windows timer is draining requests on the ZBrush UI thread. Maxon does not document or support SetTimer.
```

Expected, timer not installed:

```text
PlygonMCP: listening on 127.0.0.1:9880
PlygonMCP: Windows timer was not installed. Open ZScript, open Plygon MCP, and click Serve.
```

4. If you see the second pair of lines, click **ZScript** in the top menu bar, find the subpalette **Plygon MCP**, and click **Serve**. Expected console line: `PlygonMCP: Serve loop running. Click ZScript > Plygon MCP > Stop to return.` Leave that loop running. ZBrush can show **Not Responding** during the loop. **Stop** ends the fallback loop. It does not apply when the timer line was printed.
5. Leave ZBrush open. In Windows PowerShell, paste this and press Enter:

```powershell
Test-NetConnection 127.0.0.1 -Port 9880
```

Expected: `RemoteAddress` is `127.0.0.1`, `RemotePort` is `9880`, and `TcpTestSucceeded` is `True`. Other lines, such as `InterfaceAlias`, `SourceAddress`, and `PingSucceeded`, may also print. `TcpTestSucceeded : False` means nothing is accepting connections on 9880.

6. In the Cursor desktop app, open a new **Agent** chat. Do not use Ask mode. Do not use a Cloud Agent. Paste one prompt at a time. Approve the tool call if Cursor asks. Each prompt is a chat message, not a PowerShell command and not a line in the ZBrush console.

Ping:

```text
Call ping_zbrush. Do not change the tool and do not call any other tool.
```

Expected: JSON with `"pong": true` and a `zbrush_version` of 2026 or higher. `pump` is `timer` when the Windows timer is draining, or `serve_button` when **Serve** is running.

7. Read the session. Paste:

```text
Call get_zbrush_info. Do not change the tool and do not call any other tool.
```

Expected: version, edition name, active tool path, subtool count, and `pump`. The tool on the canvas does not change.

8. Read the mesh. Paste:

```text
Call get_mesh_info. Do not change the tool and do not call any other tool.
```

Expected: `point_count`, `face_count`, a bounding box, area, and volume. It will not contain vertex positions. Write down `point_count`. If the tool says the active tool is not a polymesh, click **Tool**, then **Make PolyMesh3D**, dismiss any note, and send the same prompt again.

9. Edit. Paste:

```text
Call subdivide with levels 1. Do not call dynamesh, zremesh, undo, or any other tool.
```

Expected: `"button": "Tool:Geometry:Divide"` and `"levels": 1`. In the Geometry palette, the subdivision level is one higher than it was. Windows can show **Not Responding** until the press returns. Wait for the tool result before the next prompt.

10. Undo check. ZBrush has no undo group. `undo` sends one shortcut. It does not bundle the earlier read calls and this subdivide into one history step. Paste:

```text
Call undo. Do not call any other tool.
```

Expected: `"shortcut": "CTRL+z"`. The subdivision level returns to the value it had before step 9. Then paste:

```text
Call get_mesh_info. Do not change the tool and do not call any other tool.
```

Expected: `point_count` equals the number you wrote down in step 8. In ZBrush, press Ctrl+Z once more. That second shortcut must not undo `get_zbrush_info` or `get_mesh_info`, because those calls did not change the tool. If it undoes an edit you made by hand before this checklist, that edit is yours. The bridge reads are not in the undo stack.

11. Screenshot. Leave the document at a size ZBrush can export. Paste:

```text
Call get_canvas_screenshot. Do not change the tool and do not call any other tool.
```

Expected: one image in the chat. It is the document canvas from **Document:Export**, not a read of mesh vertices. If the tool says the file is too large, lower **Document:Width** and **Document:Height** in ZBrush and send the same prompt again.

### If it fails, collect this

- The ZBrush console text, including every line that starts with `PlygonMCP`. The listener prints there. It does not write its own log file.
- On ZBrush 2026.1 or newer, click **Preferences**, **Asset Directory**, **Open Directory**. Copy the `Logs` folder if that folder is there. The directory is under `%APPDATA%\Maxon\` and the last path segment starts with `ZBrush_`.
- The PowerShell output of `Test-NetConnection 127.0.0.1 -Port 9880`.
- The Cursor tool error text, and the **plygon-zbrush** MCP output (**Customize**, **MCPs**, the server row, **Show Output**).
- Whether the console showed the timer line or the Serve line, and whether a note or popup was open.

# Plygon Substance 3D Designer MCP

Experimental local bridge. Cursor talks to Substance 3D Designer on your PC. Nothing in this package phones home. The TCP port is `127.0.0.1:9882` only.

Two programs are involved. The plugin runs inside Designer and prints `listening on 127.0.0.1:9882`. The MCP server is a separate process named `plygon-substance-designer-mcp`. Cursor starts that process with `uvx`. A green row in Cursor does not mean Designer is listening.

This guide is for Windows 11 and Cursor. Designer 11.2.1 or newer is the version these steps target. The Python API first appeared in Designer 8.2.0 (2018). The Plugin Manager, Python threads, and `SDHistoryUtils` arrived in 9.1.0. `SDApplication.getVersion()` arrived in 11.2.1. Older Designer builds are not part of this guide.

The `@v0.2.4` download and the `@v0.2.4` pin in `mcp.json` work after the `v0.2.4` tag exists on GitHub. This guide uses that tag. v0.2.3 and earlier have no Designer bridge.

## Read-only mode and undo

The MCP server can refuse edits. Set `PLYGON_READ_ONLY` to `1`, or pass `--read-only` after `plygon-substance-designer-mcp` in `args`. `ping_designer`, `get_designer_info`, `list_packages`, `get_graph_info`, `list_nodes`, and `capture_main_window` still run when Designer is listening. `open_package`, `save_package`, `create_node`, `set_node_input`, `connect_nodes`, `delete_node`, `compute_graph`, `export_graph_outputs`, and `execute_python` return an error that names the tool and says read-only mode is on. Restart the MCP server without that variable and without `--read-only` to allow edits.

```json
{
  "mcpServers": {
    "plygon-substance-designer": {
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/Plygonality/Plygon-mcp.git#subdirectory=substance-designer-mcp",
        "plygon-substance-designer-mcp"
      ],
      "env": {
        "SUBSTANCE_DESIGNER_HOST": "127.0.0.1",
        "SUBSTANCE_DESIGNER_PORT": "9882",
        "PLYGON_READ_ONLY": "1"
      }
    }
  }
}
```

On Windows, keep the `cmd` and `uvx.exe` command from the install section and add `PLYGON_READ_ONLY` to that server's `env` object.

Graph edits stay one `SDHistoryUtils.UndoGroup`. The public undo page shows that class and does not show a scripted undo call, so this server has no `undo_last` tool. Undo the named group with Edit > Undo. Saved and exported files stay on disk.

This read-only switch follows the design of [EL4CTEO/rust-blender-mcp](https://github.com/EL4CTEO/rust-blender-mcp). No code from that project is included.

## 1. What you need

- Windows 11.
- Adobe Substance 3D Designer 11.2.1 or newer, already installed, and a license that opens the full app.
- Cursor installed for your Windows user.
- About 15 minutes. You will use PowerShell, File Explorer, Designer, and Cursor.

You do not need a separate Python install. `uv` brings one for the MCP process. Designer uses its own Python. Do not install PySide2 or PySide6 for the system Python. Adobe documents that a system Qt for Python install can stop Designer's own modules from loading.

## 2. Install uv and uvx

`uvx` is the program Cursor runs. It is not installed inside Designer.

1. Click the Start button.
2. Type `PowerShell`.
3. Click **Windows PowerShell**. Leave this window open. This is the terminal for every PowerShell block below. Do not paste these blocks into Command Prompt, into Designer, or into Cursor's chat.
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

Expected: text that says uv was installed, and a path ending in `.local\bin`.

6. If the installer says `uv.exe` is in use, right-click the Cursor icon in the taskbar, click **Quit**, and run the installer again. If the version command already printed a version, skip the installer.
7. Paste this command and press Enter:

```powershell
& "$env:USERPROFILE\.local\bin\uvx.exe" --version
```

Expected: a version number. Do not continue until you see one.

## 3. Download v0.2.4 and copy the plugin

Adobe does not ship one fixed Documents folder for every Designer plugin. This guide copies the file to a folder you control, then you point Designer at that file.

The folder is:

`C:\Users\YourName\Documents\PlygonMCP\substance-designer`

The file inside it is `plygon_substance_designer_mcp.py`.

### 3a. PowerShell download

In the same PowerShell window, paste this block and press Enter.

```powershell
$zip = "$env:TEMP\Plygon-mcp-v0.2.4.zip"
$dest = "$env:USERPROFILE\Plygon-mcp-0.2.4"
$plugins = "$env:USERPROFILE\Documents\PlygonMCP\substance-designer"
Invoke-WebRequest -Uri "https://github.com/Plygonality/Plygon-mcp/archive/refs/tags/v0.2.4.zip" -OutFile $zip
if (Test-Path $dest) { Remove-Item $dest -Recurse -Force }
Expand-Archive -Path $zip -DestinationPath $dest -Force
$extracted = Get-ChildItem $dest -Directory | Select-Object -First 1
New-Item -ItemType Directory -Force -Path $plugins | Out-Null
Copy-Item -Force (Join-Path $extracted.FullName "substance-designer-mcp\listener\plygon_substance_designer_mcp.py") $plugins
Get-Item (Join-Path $plugins "plygon_substance_designer_mcp.py") | Format-List Name, Length, FullName
```

Expected: `Name` is `plygon_substance_designer_mcp.py`, `Length` is greater than 0, and `FullName` ends with `\Documents\PlygonMCP\substance-designer\plygon_substance_designer_mcp.py`.

The zip's top folder is `Plygon-mcp-0.2.4`. If `Copy-Item` says the source path does not exist, open `%USERPROFILE%` in File Explorer, find the folder whose name starts with `Plygon-mcp-0.2.4`, and set `$dest` to that folder before you run the `Copy-Item` line again.

If `Invoke-WebRequest` returns 404, the `v0.2.4` tag is not on GitHub yet. The `mcp.json` pin fails the same way. Wait until the tag exists.

### 3b. Browser download

1. Open https://github.com/Plygonality/Plygon-mcp/releases in your browser.
2. Find **v0.2.4**.
3. Under Assets, click **Source code (zip)**. If there is no Assets list, open https://github.com/Plygonality/Plygon-mcp/archive/refs/tags/v0.2.4.zip directly.
4. Open **Downloads** in File Explorer.
5. Right-click the zip, click **Extract All**, then **Extract**.
6. Open `Plygon-mcp-0.2.4\substance-designer-mcp\listener`.
7. Copy `plygon_substance_designer_mcp.py`.
8. Open `Documents`. Create `PlygonMCP`, then `substance-designer`, if those folders are missing.
9. Paste the file into `Documents\PlygonMCP\substance-designer`. If Windows asks to replace a file, click **Replace**.

Expected: File Explorer shows `plygon_substance_designer_mcp.py` in that folder.

## 4. Enable the plugin inside Designer

Designer loads a plugin when you pick the file in the Plugin Manager. Adobe also has a search-path list under Edit > Preferences > Projects > Python. A single `.py` file is loaded by choosing it in the Plugin Manager. If the plugin is a folder of modules, Adobe says to choose the `__init__.py` inside it. This plugin is one file, so you choose `plygon_substance_designer_mcp.py`.

1. Start **Adobe Substance 3D Designer** the way you normally do.
2. Wait until the main window is open.
3. Click **Tools**.
4. Click **Plugin Manager**.
5. Click **Browse**.
6. Go to `Documents\PlygonMCP\substance-designer`.
7. Click `plygon_substance_designer_mcp.py`, then click **Open**.

That calls `initializeSDPlugin()` immediately. You do not need to restart Designer for this first load.

8. Look at the console output. If you do not see a console, click **Tools**, then **Python Editor**. The plugin prints to the same output as a `print()` in that editor.

Expected line:

```text
PlygonMCP: listening on 127.0.0.1:9882
```

Leave Designer open. Quitting Designer stops the listener.

### Make Designer find the file after a restart

Adobe saves Plugin Manager state, and it also looks in folders you add on the Python project settings page. Add the folder so the file stays on the search path.

1. In Designer, click **Edit**, then **Preferences**.
2. Click **Projects**.
3. Select the project file you want to edit. If you have one project file, it is already selected.
4. Open the **Python** tab.
5. Click the **+** button.
6. Choose `C:\Users\YourName\Documents\PlygonMCP\substance-designer`. Use your real user name.
7. Click **OK**.
8. Quit Designer and start it again.
9. Click **Tools**, then **Plugin Manager**.

Expected: `plygon_substance_designer_mcp` is listed. If it is not loaded, click **Browse** and open `plygon_substance_designer_mcp.py` again. Adobe's project settings page says plugin packages still need the Plugin Manager, and that search-path changes apply after a restart. After it loads, the console shows `listening on 127.0.0.1:9882` again.

You can instead set the environment variable `SBS_DESIGNER_PYTHON_PATH` to that same folder before you start Designer. Adobe documents that variable as a plugin search path. The Plugin Manager Browse step is still the action that loads the file in this guide.

## 5. Put the server in Cursor

1. In File Explorer, paste this into the address bar and press Enter:

```text
%USERPROFILE%\.cursor
```

2. If you do not see `mcp.json`, open Notepad, paste the complete JSON below, and save it as `mcp.json` in that folder. Notepad's **Save as type** must be **All Files**, or the file becomes `mcp.json.txt`.
3. If `mcp.json` already exists, open it in Notepad. Add one object. Do not delete other servers.
4. The Designer entry uses `cmd /c` and `%USERPROFILE%\.local\bin\uvx.exe`.

```json
"plygon-substance-designer": {
  "command": "cmd",
  "args": [
    "/c",
    "%USERPROFILE%\\.local\\bin\\uvx.exe",
    "--from",
    "git+https://github.com/Plygonality/Plygon-mcp.git@v0.2.4#subdirectory=substance-designer-mcp",
    "plygon-substance-designer-mcp"
  ],
  "env": {
    "SUBSTANCE_DESIGNER_HOST": "127.0.0.1",
    "SUBSTANCE_DESIGNER_PORT": "9882",
    "PYTHONUTF8": "1"
  }
}
```

A complete file, when Designer is the only server:

```json
{
  "mcpServers": {
    "plygon-substance-designer": {
      "command": "cmd",
      "args": [
        "/c",
        "%USERPROFILE%\\.local\\bin\\uvx.exe",
        "--from",
        "git+https://github.com/Plygonality/Plygon-mcp.git@v0.2.4#subdirectory=substance-designer-mcp",
        "plygon-substance-designer-mcp"
      ],
      "env": {
        "SUBSTANCE_DESIGNER_HOST": "127.0.0.1",
        "SUBSTANCE_DESIGNER_PORT": "9882",
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

If other servers are already in the file, paste the `plygon-substance-designer` object inside the same `"mcpServers"` object. Put a comma between objects. Do not add a second `"mcpServers"` key.

5. Save the file.
6. Quit Cursor completely from the taskbar. Closing the window is not always enough.
7. Start Cursor again.
8. Open **Cursor Settings**, then **MCP** (the label may be **Customize**, then **MCPs**).
9. Find `plygon-substance-designer`.

Expected: the row can turn green and list tools such as `ping_designer`. The first start downloads the package and can take a minute. A red row that says the git reference was not found means the `v0.2.4` tag is not on GitHub yet.

A green row only means Cursor started `uvx`. It does not mean Designer is listening.

## 6. Ping from a local Agent

1. Designer is still open, and the console still shows `listening on 127.0.0.1:9882`.
2. In Cursor, open a local **Agent** chat. Do not use a Cloud Agent. A Cloud Agent's `127.0.0.1` is not your PC.
3. Send this prompt:

```text
Call ping_designer and then get_designer_info. Do not edit any graph.
```

Expected: a JSON result with `"pong": true` and a Designer version from `getVersion()`, such as `14.1.0` or newer. `get_designer_info` includes `"pump": "QTimer"` and `"port": 9882`.

If the tool says connection refused, Designer is not listening. In Designer, click **Tools**, click **Plugin Manager**, click **Browse**, and open `Documents\PlygonMCP\substance-designer\plygon_substance_designer_mcp.py` again. Read the console for `listening on 127.0.0.1:9882`.

## 7. Example prompts

Use these only after the ping worked. Open a Substance graph in Designer before the edit prompts.

```text
Call list_packages and get_graph_info. Do not create nodes. Tell me the current graph identifier and how many nodes it has.
```

```text
Call list_nodes with a limit of 20. Summarize each node's id and label. Do not change the graph.
```

```text
Create a Uniform Color node with create_node. The definition id is sbs::compositing::uniform. Put it at x 0, y 0. Then call list_nodes and tell me the new node id.
```

```text
Set the outputcolor input of that new node to 1, 1, 0, 1 with set_node_input. Then call list_nodes again.
```

```text
Compute the current graph with compute_graph. Then export its outputs to C:\Users\YourName\designer-export as png with export_graph_outputs. Tell me the file names that were created.
```

Replace `YourName` with your Windows user name. Create `C:\Users\YourName\designer-export` in File Explorer first.

```text
Call capture_main_window. This is a picture of the whole Designer window, including panels, not a clean 2D view.
```

## 8. Update, stop, and remove

### Update

1. Quit Designer.
2. Quit Cursor from the taskbar.
3. In PowerShell, run the download and copy block again. It is the block that sets `$zip` to `$env:TEMP\Plygon-mcp-v0.2.4.zip`. For a later tag, change `v0.2.4` in the zip URL and change `$dest` to `%USERPROFILE%\Plygon-mcp-` plus the version without the leading `v`.
4. In `%USERPROFILE%\.cursor\mcp.json`, change `@v0.2.4` in the Designer URL to the same tag. Save.
5. Start Designer. Click **Tools**, **Plugin Manager**, **Browse**, and open the new `plygon_substance_designer_mcp.py`. Confirm `listening on 127.0.0.1:9882`.
6. Start Cursor.

### Stop

In Designer, open **Tools** > **Plugin Manager**, select the Plygon plugin, and unload it if the dialog has an unload or remove action. Otherwise quit Designer. Quitting Designer closes port 9882. Quitting Cursor does not.

### Remove

1. Quit Designer and Cursor.
2. Delete `Documents\PlygonMCP\substance-designer\plygon_substance_designer_mcp.py`.
3. In Designer, if you added that folder under **Edit** > **Preferences** > **Projects** > **Python**, select that path and remove it. Click **OK**.
4. Delete the `plygon-substance-designer` object from `%USERPROFILE%\.cursor\mcp.json`. If it was the only server, you can delete the whole file.
5. Optional: in PowerShell, paste `uv cache clean plygon-substance-designer-mcp` and press Enter. Expected: a short confirmation, or no error.

## 9. Troubleshooting

| What you see | What it means | What to do |
|---|---|---|
| `uvx.exe` is not recognized | uv is not installed for this user | In PowerShell, run `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`, then `& "$env:USERPROFILE\.local\bin\uvx.exe" --version`. Expected: a version number |
| Plugin Manager does not list the file after Browse | The wrong file was selected, or the file has no `initializeSDPlugin` | Choose `plygon_substance_designer_mcp.py` itself, not the zip and not a folder |
| No `listening on 127.0.0.1:9882` line | The plugin did not start, or the console is hidden | Open **Tools** > **Python Editor** and read the output. If the log says port 9882 is already in use, quit every Designer window and load the plugin once |
| Console says 11.2.1 or newer is required | The app is too old for this plugin | Install Designer 11.2.1 or newer |
| Python features are missing and QtForPython failed to load | A system PySide install conflicts with Designer | Remove the system PySide2 or PySide6 install. Adobe documents that conflict. Do not install PySide into Designer's Python |
| Cursor MCP row is red and mentions git or 404 | The `v0.2.4` tag is missing, or there is no network | Open https://github.com/Plygonality/Plygon-mcp/releases and confirm `v0.2.4` exists. The `--from` URL must be `git+https://github.com/Plygonality/Plygon-mcp.git@v0.2.4#subdirectory=substance-designer-mcp` |
| Cursor row is green, ping says connection refused | Cursor started, Designer did not | Load the plugin from Plugin Manager and read the console for `listening on 127.0.0.1:9882` |
| Ping times out | A dialog is open, or a graph compute is still running | Close the dialog. Wait until Designer is idle |
| `capture_main_window` is blank | The main window was minimized | Restore Designer, then grab again. This tool grabs the whole window with Qt. The public Python pages do not document a 2D-view screenshot call |
| `export_graph_outputs` returns no files | The graph has no output nodes, or compute failed | Open a compositing graph that has output nodes. Read the error text. File names from this bridge replace characters that are illegal in Windows paths |
| Ping works in a local Agent and fails in a Cloud Agent | The cloud machine is not your PC | Use a local Agent chat on this Windows PC |
| You set `SUBSTANCE_DESIGNER_PORT` only in `mcp.json` | That variable applies to the Cursor process, not to Designer | Leave the port at 9882. If you must change it, set the same variable on the Designer process before Designer starts, and set the same value in `mcp.json` |

Port check, in PowerShell:

```powershell
Get-NetTCPConnection -LocalPort 9882 -State Listen -ErrorAction SilentlyContinue | Format-Table LocalAddress, LocalPort, OwningProcess
```

Expected while the plugin is running: `LocalAddress` is `127.0.0.1` and `LocalPort` is `9882`. Expected when Designer is quit: no rows.

## 10. Limits

- Localhost only. The listener refuses any bind that is not `127.0.0.1`. The port has no password. Any program on this PC can connect. Do not forward the port.
- `sd` calls run on the UI thread from a Qt `QTimer`. Adobe's thread page says most API methods can be called only from the main thread. A long compute or `execute_python` script can make Designer look frozen until it returns.
- There is no scripted undo tool. Creates, property edits, connections, deletes, saves, and `execute_python` each use one `SDHistoryUtils.UndoGroup`. Undo that named group with Edit > Undo or Ctrl+Z. The public undo page shows `UndoGroup` and does not show a function that presses undo.
- `capture_main_window` is a Qt grab of the main window. It includes panels. It is not a 2D-view render.
- `export_graph_outputs` calls `sd.tools.export.exportSDGraphOutputs` when that function is present in your Designer install. Otherwise it computes the graph and saves each output texture with the API. File names are sanitized so a graph id such as `pkg:///wood` does not create extra folders.
- `delete_node` calls `graph.deleteNode`. If a build does not have that method, the tool returns the error.
- `execute_python` runs arbitrary Python inside Designer. `print()` output is capped at 256 KiB. Prefer the other tools.
- The bridge does not publish SBSAR files, and it does not drive the 3D view as a separate renderer. Use the structured tools for packages, graphs, nodes, compute, and bitmap export.
- A Cloud Agent cannot reach Designer on your PC.

## Smoke test in the real app

Run this on Windows 11 after `plygon_substance_designer_mcp.py` is loaded in Designer and **plygon-substance-designer** is turned on in Cursor. This checklist does not install `uv` and does not edit `mcp.json`. Use the Cursor desktop app. A Cloud Agent cannot reach Designer on this PC.

A green MCP row only means `uvx` started. The port check and the `ping_designer` result are what show that Designer is answering.

1. Start **Adobe Substance 3D Designer**. Wait until the main window is open.
2. Click **Tools**, then **Plugin Manager**. If `plygon_substance_designer_mcp` is listed and not loaded, load it. If it is not listed, click **Browse**, go to `Documents\PlygonMCP\substance-designer`, click `plygon_substance_designer_mcp.py`, then click **Open**. That calls `initializeSDPlugin()`.
3. Open the console. Click **Tools**, then **Python Editor**. The plugin prints to the same output as a `print()` in that editor.

Expected line:

```text
PlygonMCP: listening on 127.0.0.1:9882
```

4. Open a compositing graph. Click **File**, then **New**. In the dialog, choose **Substance graph**, then click **OK**. Or click **File**, then **Open**, and choose an existing `.sbs` that contains a compositing graph. Leave the main window restored, not minimized. Dismiss every dialog.
5. Leave Designer open. In Windows PowerShell, paste this and press Enter:

```powershell
Test-NetConnection 127.0.0.1 -Port 9882
```

Expected: `RemoteAddress` is `127.0.0.1`, `RemotePort` is `9882`, and `TcpTestSucceeded` is `True`. Other lines, such as `InterfaceAlias`, `SourceAddress`, and `PingSucceeded`, may also print. `TcpTestSucceeded : False` means nothing is accepting connections on 9882.

6. In the Cursor desktop app, open a new **Agent** chat. Do not use Ask mode. Do not use a Cloud Agent. Paste one prompt at a time. Approve the tool call if Cursor asks. Each prompt is a chat message, not a PowerShell command and not a line in the Python Editor.

Ping:

```text
Call ping_designer. Do not edit any graph and do not call any other tool.
```

Expected: JSON with `"pong": true` and a Designer version from `getVersion()`, such as `14.1.0` or newer. The version must be 11.2.1 or newer.

7. Read the session. Paste:

```text
Call get_designer_info, list_packages, and get_graph_info. Do not create nodes and do not call any other tool.
```

Expected: `get_designer_info` includes `designer_version`, `package_count`, `current_graph`, `"pump": "QTimer"`, and `"port": 9882`. Its `undo` text says edits use `SDHistoryUtils.UndoGroup` and that there is no scripted undo call. `list_packages` lists open packages. `get_graph_info` includes an identifier and `node_count`. Write down `node_count`. If `current_graph` is empty, go back to step 4 and open a graph, then send this prompt again.

8. Edit. Paste:

```text
Call create_node with definition_id sbs::compositing::uniform, x 0, and y 0. Leave graph_id empty so it uses the current graph. Do not delete the node and do not call any other tool.
```

Expected: a node `id`, `definition_id` equal to `sbs::compositing::uniform`, and a position. The graph shows a new Uniform Color node. The create is one undo group named `Plygon create node`.

9. Undo-group check. There is no scripted undo tool. Click the Designer window. Click **Edit**, then **Undo**, or press Ctrl+Z.

Expected: the Uniform Color node from step 8 is gone. That one undo removes the group named `Plygon create node`. It does not undo `get_designer_info`, `list_packages`, or `get_graph_info`. Then paste:

```text
Call get_graph_info. Do not create or delete nodes and do not call any other tool.
```

Expected: `node_count` equals the number you wrote down in step 7.

10. Screenshot. The main window must be visible, not minimized. Paste:

```text
Call capture_main_window. Do not change the graph and do not call any other tool.
```

Expected: one PNG in the chat. It is a Qt grab of the whole main window, including panels. It is not a 2D-view render. A blank image means the window was minimized. Restore Designer and send the same prompt again.

### If it fails, collect this

- The **Tools > Python Editor** output, including every line that starts with `PlygonMCP`. The listener prints there.
- The log file. Click **Help**, then **Export log**, and keep the file that action writes. On disk, Designer also keeps `log.txt` at `%LOCALAPPDATA%\Adobe\Adobe Substance 3D Designer\log.txt`.
- The PowerShell output of `Test-NetConnection 127.0.0.1 -Port 9882`.
- The Cursor tool error text, and the **plygon-substance-designer** MCP output (**Cursor Settings**, **MCP**, or **Customize**, then **MCPs**, the server row, **Show Output**).
- Whether a dialog was open, and the graph identifier from `get_graph_info`.

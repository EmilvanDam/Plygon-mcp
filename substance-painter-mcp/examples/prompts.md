# Painter prompts

Send these from a local Cursor Agent chat after the log shows `listening on 127.0.0.1:9881`.

```text
Call ping_painter and get_painter_info. Do not edit the project.
```

```text
Call get_project_info, list_texture_sets, and list_layers. Summarize what is open. Do not change layers.
```

```text
Insert one fill layer on the active stack. Report the new uid from list_layers.
```

```text
Export every texture set to C:\Users\YourName\painter-export as 8-bit png. Report the written paths.
```

```text
Read the default camera, set the field of view to 40, and read it again.
```

```text
Grab the main window. Remember the image includes the whole Painter UI.
```

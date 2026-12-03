# Designer prompts

Send these from a local Cursor Agent chat after the console shows `listening on 127.0.0.1:9882`.

```text
Call ping_designer and get_designer_info. Do not edit a graph.
```

```text
Call list_packages, get_graph_info, and list_nodes. Summarize the current graph. Do not create nodes.
```

```text
Create a Uniform Color node with definition id sbs::compositing::uniform at x 0 y 0. Report the new node id.
```

```text
Set that node's outputcolor input to 1, 0, 0, 1.
```

```text
Compute the current graph and export png outputs to C:\Users\YourName\designer-export. Report the new file names.
```

```text
Grab the main window. Remember the image includes the whole Designer UI.
```

---
title: Blenderizer Studio
emoji: 🏗️
colorFrom: blue
colorTo: yellow
sdk: docker
app_port: 7860
pinned: false
license: gpl-3.0
short_description: Nemotrons build million-object X3D worlds in Blender
---

# Blenderizer Studio

A node graph editor for Blender 5.3 geometry nodes, in the browser. One agent builds a world, a second tries to break it, a referee
measures, and everything they do lands in a hash-chained log. The result is an X3D 4 world of streamed tiles.

| Secret or variable | What it does |
| --- | --- |
| `STUDIO_OWNER_TOKEN` (secret) | Only whoever types this token on the page can change anything. Everyone else watches. **Set it before you make the Space public.** |
| `NVIDIA_API_KEY` (secret) | Puts Nemotron models in the seats. Without it the seats run a labelled script; the saboteur's search and the referee are real either way. |
| `NIM_BUILDER`, `NIM_SABOTEUR`, `NIM_EYE` | Other model names from build.nvidia.com. |
| `NIM_PER_MINUTE` | Calls a minute, 20 unless you say otherwise. A run stops at 60 calls and a day at 600. |

The key stays in the server process. It is never sent to the page, the log or the exported files.

An MCP client can work at the same bench: `STUDIO_OWNER_TOKEN=… python -m studio.mcp --studio https://<your-space>.hf.space`

# x3d arsenal

Blender 5.3 at the service of X3D: a library, a Studio, an MCP server, a film studio and a film camera. It sits on top of
[x3d-blender-io](https://github.com/HagopJay/x3d-blender-io) and does not change it.

```bash
python3.13 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt                       # Blender 5.3.1 as a Python module, numpy, lxml
pip install -r requirements-film.txt                  # only for the darkroom and for buildings: OpenCV, OpenEXR, IfcOpenShell
python -m studio.hub --play galaxy                    # then open http://127.0.0.1:7860
python -m studio.mcp                                  # Blender tools for an MCP client, over stdin and stdout
```

## The library

| Module | Use it for |
| --- | --- |
| `graph` | Any node tree as data and back, rebuilt exactly; the graph itself as an X3D scene |
| `scaffold` | All 267 X3D 4.1 nodes as Blender nodes: read a file into the node editor, wire it, write it out |
| `scale` | Million-instance worlds as streamed tiles, or OpenUSD |
| `splats` | Gaussian splats: read, write, rotate with full harmonics, make them from any mesh |
| `volume` | OpenVDB, smoke and fire as VolumeData |
| `light` | Procedural materials and Cycles light baked down |
| `motion` | Cloth, physics, constraints and changing topology as interpolators and switches, with a stated error bound |
| `body` | Retopology, HAnim rig, a walk whose feet stay where they land |
| `strokes` | Grease Pencil and line art as ink that draws itself in 3D |
| `nurbs` | Blender's NURBS as exact X3D surfaces |
| `look` | Inspect a scene, mend what the exporter would lose, export in one call |
| `reel` | Skies, impostors, video screens, and films cut in the sequencer |
| `beat` | An original score or anthem, varispeed for any sound file, beats to cut on |
| `rhythm` | The beats, bars, drum hits, melody and sections of any song, the same bytes every time; drums as keyframes |
| `dance` | Clips measured in beats that any HAnim figure can perform; a rig and its skin as an HAnimHumanoid |
| `cloth` | Skirts and cloaks that follow a dancer's hips and legs, as a PC2 cache and as a CoordinateInterpolator |
| `gpu` | A Geometry Nodes graph running live in the browser, as an X3D Script or a WebGPU compute shader |
| `stage` | Mirrors that show another time, walls of screens on one film, a film's cameras as one Viewpoint |
| `farm` | Long renders by any number of workers that may be killed and restarted at any moment |
| `develop` | Light beams, lens blur, star filter and grade from a linear EXR, and calm frames from few samples |
| `critic` | What is wrong with a scene before it is rendered, and with a film after |
| `bim` | Buildings from IFC to X3D and back, every element with its GlobalId, papers and a hash of its shape |
| `ninja` | Small sharp tools; see [NINJA.md](NINJA.md) |

```python
from x3d_arsenal import beat, look, ninja, strokes
look.export("scene.x3d")                                             # the open scene, with everything mended that can be
beat.varispeed("song.wav", "slow.wav", 0.85)                         # like a turntable; tape=False keeps the pitch
with strokes.line_art(objects, camera, hidden_lines=True) as lines:  # a blueprint that draws itself
    fragment = strokes.ink(lines, seconds=8)
```

## From a song to a film, and the film live

```bash
python examples/dance_film.py out                     # the built-in anthem; add a sound file of your own after the folder
```

One command measures the beats, sets two HAnim figures dancing to them, hangs a skirt on one, cuts four cameras on the bar, asks the
critic, renders in Cycles with as many workers as you give it, develops the frames and checks the finished file. It also writes the same
four bars as `film.x3d`: the same steps on the same joints, the same skirt, the same cuts, playing live in a browser that can be stopped
and walked around in. The X3D file is under 2 MB; the figures in it are humanoids, not point clouds.

![Four moments of the film: in Cycles above, live in X_ITE below](docs/dance-film.jpg)

The same four moments, in Cycles above and live in a browser below.

A changed speed does not change whose song it is. Publish with your own music, the built-in anthem, or a licence.

## The Studio

A builder places nodes. A saboteur searches the parameters for settings that break the contract. A referee measures in Blender, so
neither has to be believed. The log is a hash chain (`ledger.jsonl`) and an OpenTelemetry trace, and the X3D file carries its own
provenance steps. With `NVIDIA_API_KEY` set, Nemotron models take the seats. Without it a labelled script plays the builder.

`space/` holds the Dockerfile and README for a Hugging Face Space. `python space/pack.py <folder>` puts the Space together.

## The film camera

`node tools/film.cjs <x_ite dist> shot.json out.mp4` films an X3D scene frame by frame in a browser, so motion is smooth on any
machine. `examples/heroes.py` builds the scenes of the sizzle reel, `examples/shots.py` writes its shot list, `examples/cut.py` scores and cuts it.
It needs Node with Playwright, ffmpeg, and the `x_ite` package.

## Tests

```bash
for t in tests/test_*.py; do python $t; done
```

Most tests put a mistake there and check that it is found, then take it away and check that nothing is said. The parts that need
something extra say so and are skipped without it: `ARSENAL_WEBGPU=1` runs the compute shaders in Chromium, `X3D_EXPORTER=<folder>` tries
the stock exporter on a rig, and the buildings need IfcOpenShell.

`X3D_EXPORTER=<x3d-blender-io>` turns on the tests that use the exporter, `X3D_CORPUS=<folders>` the round trip over your own scenes.

License: GPL-3.0-or-later, like Blender and the exporter.

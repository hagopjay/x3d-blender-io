# SPDX-License-Identifier: GPL-3.0-or-later
"""The shot list of the sizzle reel, in bars of the score.   python examples/shots.py <folder>

The folder holds the scenes of heroes.py and, as megacity/, galaxy/ and meadow/, three worlds the Studio delivered.
Then, for every shot: node tools/film.cjs <x_ite dist> a1.json a1.mp4      and last      python examples/cut.py <folder>
reel.mp4
"""

import json
import os
import sys

BPM = 132
DUSK = (
    "<Background skyColor='0.05 0.10 0.28 0.10 0.17 0.42 0.45 0.33 0.45 0.98 0.55 0.30' skyAngle='0.9 1.3 1.56' groundColor='0.98 0.55 0.30 0.98 0.55 0.30' groundAngle='1.57'/>"
    "<Fog color='0.86 0.50 0.34' visibilityRange='5200' fogType='LINEAR'/>"
    "<DirectionalLight direction='0.85 -0.22 0.25' color='1 0.62 0.36' intensity='3.2' global='true'/>"
    "<DirectionalLight direction='-0.5 -0.6 -0.6' color='0.35 0.5 1' intensity='1.3' global='true'/>"
)
DAY = (
    "<Background skyColor='0.10 0.30 0.72 0.35 0.62 0.93 0.90 0.94 0.95' skyAngle='1.0 1.55'/>"
    "<Fog color='0.86 0.92 0.92' visibilityRange='190' fogType='LINEAR'/>"
    "<DirectionalLight direction='-0.6 -0.45 -0.65' color='1 0.92 0.7' intensity='4' global='true'/>"
    "<DirectionalLight direction='0.5 -0.7 0.5' color='0.5 0.7 1' intensity='1' global='true'/>"
)
SHOTS = {
    "a1": (
        6,
        {
            "scene": "drawing.x3d",
            "warmup": 0.15,
            "title": {
                "text": "A drawing that becomes the world",
                "sub": "Blender 5.3 line art, hidden lines included, drawing itself in X3D",
                "from": 0.03,
                "to": 0.42,
            },
            "camera": [
                {"at": 0, "eye": [11, 6.2, 13.5], "look": [0, 4.6, 0], "fov": 0.78},
                {"at": 0.7, "eye": [13.5, 5.2, 11], "look": [0, 4.7, 0], "fov": 0.74},
                {"at": 1, "eye": [15.4, 4.2, 9.5], "look": [0, 4.5, 0], "fov": 0.76},
            ],
        },
    ),
    "a2": (
        2,
        {
            "scene": "collapse.x3d",
            "camera": [
                {"at": 0, "eye": [15.4, 4.2, 9.5], "look": [0, 4.5, 0], "fov": 0.76},
                {"at": 1, "eye": [17, 3.2, 6], "look": [0, 2.8, 0], "fov": 0.74},
            ],
            "title": {
                "text": "123 stones and one iron ball",
                "sub": "rigid bodies as interpolators, never more than 1 cm off",
            },
        },
    ),
    "b1": (
        2,
        {
            "scene": "graph.x3d",
            "camera": [
                {"at": 0, "eye": [-13, 1.5, 4], "look": [-8, 0, 0], "fov": 0.7},
                {"at": 1, "eye": [8, 0.6, 5.5], "look": [11, 0, 0], "fov": 0.7},
            ],
            "title": {"text": "33 nodes", "sub": "the graph behind the next city, itself an X3D scene"},
        },
    ),
    "b2": (
        2,
        {
            "scene": "megacity/world.x3d",
            "settle": 15000,
            "camera": [
                {"at": 0, "eye": [-760, 330, 900], "look": [60, 250, -60], "fov": 0.66},
                {"at": 1, "eye": [-470, 230, 590], "look": [90, 260, -60], "fov": 0.72},
            ],
            "title": {"text": "1,083,681 towers", "sub": "one mesh, 64 streamed tiles"},
            "dress": DUSK,
        },
    ),
    "c1": (
        1,
        {
            "scene": "broken/world.x3d",
            "settle": 8000,
            "camera": [
                {"at": 0, "eye": [330, 560, 420], "look": [270, 20, 300], "fov": 0.7},
                {"at": 1, "eye": [330, 470, 420], "look": [270, 20, 300], "fov": 0.7},
            ],
            "title": {
                "text": "The saboteur: Width 16",
                "sub": "every tower runs into its neighbour",
                "from": 0.02,
                "to": 1.2,
            },
            "dress": DUSK,
        },
    ),
    "c2": (
        1,
        {
            "scene": "repaired/world.x3d",
            "settle": 8000,
            "camera": [
                {"at": 0, "eye": [330, 470, 420], "look": [270, 20, 300], "fov": 0.7},
                {"at": 1, "eye": [330, 380, 420], "look": [270, 20, 300], "fov": 0.7},
            ],
            "title": {
                "text": "The builder ties width to the lot",
                "sub": "same setting, streets again",
                "from": 0.02,
                "to": 1.2,
            },
            "dress": DUSK,
        },
    ),
    "d1": (
        2,
        {
            "scene": "galaxy/world.x3d",
            "settle": 15000,
            "camera": [
                {"at": 0, "eye": [0, 1300, 2100], "look": [0, -60, 0], "fov": 0.75},
                {"at": 1, "eye": [500, 620, 1250], "look": [0, 0, 0], "fov": 0.75},
            ],
            "title": {"text": "1,000,000 stars", "sub": ""},
        },
    ),
    "d2": (
        2,
        {
            "scene": "meadow/world.x3d",
            "settle": 15000,
            "camera": [
                {"at": 0, "eye": [45, 24, 70], "look": [0, 8, 0], "fov": 0.7},
                {"at": 1, "eye": [24, 15, 34], "look": [-20, 9, -30], "fov": 0.75},
            ],
            "title": {"text": "403,579 blades of grass", "sub": ""},
            "dress": DAY,
        },
    ),
    "e1": (
        2,
        {
            "scene": "ghost.x3d",
            "camera": [
                {"at": 0, "eye": [2.6, 1.3, 3.9], "look": [0, 0.85, 0], "fov": 0.6},
                {"at": 1, "eye": [-1.8, 1.1, 4.1], "look": [0, 0.85, 0], "fov": 0.6},
            ],
            "title": {"text": "Joints, quads, skin", "sub": "retopology, rig and walk, all scripted"},
        },
    ),
    "e2": (
        1,
        {
            "scene": "splats.x3d",
            "camera": [
                {"at": 0, "eye": [1.6, 1.2, 2.4], "look": [0, 0.9, 0], "fov": 0.7},
                {"at": 1, "eye": [-1.2, 1.3, 2.5], "look": [0, 0.9, 0], "fov": 0.7},
            ],
            "title": {"text": "Gaussian splats without a camera", "sub": "", "from": 0.02, "to": 1.2},
        },
    ),
    "f1": (
        3,
        {
            "scene": "rebuild.x3d",
            "camera": [
                {"at": 0, "eye": [17, 3.2, 6], "look": [0, 2.8, 0], "fov": 0.74},
                {"at": 0.7, "eye": [12, 6, 15], "look": [0, 4.6, 0], "fov": 0.76},
                {"at": 1, "eye": [10, 7, 17], "look": [0, 4.6, 0], "fov": 0.78},
            ],
            "title": {
                "text": "Blender 5.3 → X3D 4.1",
                "sub": "every frame drawn by a browser",
                "from": 0.62,
                "to": 1.2,
            },
        },
    ),
}

if __name__ == "__main__":
    for name, (bars, shot) in SHOTS.items():
        with open(os.path.join(sys.argv[1], f"{name}.json"), "w", encoding="utf-8") as f:
            json.dump({**shot, "seconds": bars * 4 * 60 / BPM}, f)

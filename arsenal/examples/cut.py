# SPDX-License-Identifier: GPL-3.0-or-later
"""Score the reel and cut it on the bar.   python examples/cut.py <folder with the filmed shots> <out.mp4>"""

import os
import sys

import bpy

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from examples.shots import BPM, SHOTS  # noqa: E402
from x3d_arsenal import beat, reel  # noqa: E402

if __name__ == "__main__":
    folder, out = map(os.path.abspath, sys.argv[1:3])
    bpy.ops.wm.read_factory_settings(use_empty=True)
    length = sum(bars for bars, _ in SHOTS.values()) * 4 * 60 / BPM
    track = beat.anthem(os.path.join(folder, "anthem.wav"), length, bpm=BPM)
    print(
        track["parts"],
        reel.movie([os.path.join(folder, f"{s}.mp4") for s in SHOTS], out, 1280, 720, fps=30, audio=track["file"]),
    )

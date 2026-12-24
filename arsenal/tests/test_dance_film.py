# SPDX-License-Identifier: GPL-3.0-or-later
"""The whole example up to the renderer: song, beats, dance, skirt, cameras, critic, and the live X3D scene."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class DanceFilm(unittest.TestCase):
    def test_song_to_scene(self):
        out = tempfile.mkdtemp(prefix="arsenal_")
        command = [
            sys.executable,
            os.path.join(ROOT, "examples", "dance_film.py"),
            out,
            "--beats",
            "8",
            "--only",
            "live",
        ]
        run = subprocess.run(command, capture_output=True, text=True, timeout=600)
        self.assertEqual(run.returncode, 0, run.stderr[-2000:])
        report, live = (json.loads(line) for line in run.stdout.splitlines() if line.startswith("{"))
        self.assertAlmostEqual(report["bpm"], 124, delta=0.5)
        self.assertEqual(
            (report["critic"], report["skirt"]["frames_with_a_leg_outside"], len(report["shots"])), ([], [], 2)
        )
        scene = ET.parse(live["file"]).getroot()
        self.assertEqual({h.get("name") for h in scene.iter("HAnimHumanoid") if h.get("name")}, {"Ada", "Rex"})
        self.assertEqual(len(list(scene.iter("Viewpoint"))), 1)
        clocks = {t.get("DEF"): t.get("cycleInterval") for t in scene.iter("TimeSensor")}
        self.assertEqual(len(set(clocks.values())), 1, "everything loops together")
        self.assertLess(live["kB"], 3000)


if __name__ == "__main__":
    unittest.main(verbosity=2)

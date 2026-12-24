# SPDX-License-Identifier: GPL-3.0-or-later
"""Beams stay in their cones, blur stays off the subject, borrowing calms noise and stops at a cut, and Cycles' files
are read."""

import math
import os
import sys
import tempfile
import unittest

import bpy
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from x3d_arsenal import critic, develop, farm  # noqa: E402

OUT = os.environ.get("ARSENAL_OUT") or tempfile.mkdtemp(prefix="arsenal_")


@unittest.skipIf(develop.cv2 is None, "needs opencv-python-headless")
class Develop(unittest.TestCase):
    def test_beam_is_where_the_cone_is(self):
        eye, lens, w, h = critic.pov((0, -6, 2), (0, 0, 2)), 30, 160, 90
        lamp = [[0, 0, 5, 0, 0, -1, 500, 400, 300, math.cos(math.radians(12))]]
        deep = develop.beams(np.full((h, w), 50.0), eye, lens, lamp, smoke=0)
        bright = deep.sum(-1) > 0.05 * deep.sum(-1).max()
        for height in (4.0, 3.0, 1.5):  # the cone's half-width there, against the picture's
            half = (5 - height) * math.tan(math.radians(12))
            x, y, _ = critic.project([[half, 0, height]], [eye], lens, w / h)
            row = np.flatnonzero(bright[int((0.5 - y[0] / 2) * h)])
            self.assertAlmostEqual((row[-1] - row[0]) / 2, x[0] / 2 * w, delta=5)
        self.assertLess(develop.beams(np.full((h, w), 3.0), eye, lens, lamp).max(), 1e-9)  # a wall in front hides it
        inside = develop.beams(np.full((h, w), 50.0), critic.pov((0, 0.01, 2), (0, 5, 2)), lens, lamp)
        self.assertGreater(inside.min(), 0)  # standing in the light, there is light everywhere

    def test_bokeh_spares_the_subject(self):
        dice = np.random.default_rng(1)
        x, z = dice.random((90, 160, 3)).astype(np.float32), np.full((90, 160), 12.0, np.float32)
        z[20:70, 60:100] = 3
        x[20:70, 60:100] += 5
        y = develop.bokeh(x, z, 3.0, 1.4, lens=135)
        self.assertLess(np.abs(y[24:66, 64:96] - x[24:66, 64:96]).max(), 1e-3)
        self.assertLess(y[:, :40].std(), 0.4 * x[:, :40].std())
        self.assertLess(y[30:60, 104:110].mean(), 0.75)  # a bright subject does not leak into the wall behind it
        self.assertTrue(np.allclose(develop.bokeh(x, z, 3.0, 64), x, atol=1e-3))

    def test_star_and_curve(self):
        x = np.zeros((90, 160, 3), np.float32)
        x[45, 80] = 60
        s = develop.star(x).sum(-1)
        self.assertGreater(s[45 + 8, 80 + 10], 0)
        self.assertLess(s[45, 80 + 20], 1e-9)
        ramp = develop.film_curve(np.linspace(0, 20, 500))
        self.assertTrue((np.diff(ramp) >= 0).all() and ramp[-1] <= 1)

    def test_calm(self):
        dice = np.random.default_rng(2)
        clean = np.full((90, 160, 3), 110.0)
        clean[30:60, 50:110] = 170
        frames = [np.clip(clean + dice.normal(0, 7, clean.shape), 0, 255).astype(np.uint8) for _ in range(6)]
        frames += [255 - f for f in frames]
        done = list(develop.calm(frames, cuts=[6], sharpen=0, grain=0))
        self.assertEqual(len(done), 12)
        self.assertLess(np.std(done[2] - clean), 0.75 * np.std(frames[2] - clean))
        for f in (5, 6):  # either side of the cut, no ghost of the other shot
            self.assertLess(abs(done[f].mean() - frames[f].mean()), 1)
        path = os.path.join(OUT, "calm.mp4")
        develop.finish(frames, path, cuts=[6])
        self.assertEqual(critic.film(path, cuts=[6])["frames"], 12)

    def test_from_cycles(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        scene = bpy.context.scene
        bpy.ops.mesh.primitive_plane_add(size=40, location=(0, 8, 0), rotation=(math.pi / 2, 0, 0))
        lamp = bpy.data.objects.new("Beam", bpy.data.lights.new("Beam", "SPOT"))
        lamp.location, lamp.data.energy, lamp.data.spot_size = (0, 3, 5), 2000, 0.5
        camera = bpy.data.objects.new("C", bpy.data.cameras.new("C"))
        from mathutils import Matrix

        camera.matrix_world = Matrix(critic.pov((0, -4, 1.5), (0, 0, 1.5)).tolist())
        for o in (lamp, camera):
            scene.collection.objects.link(o)
        scene.camera = camera
        farm.exr(farm.fast(scene, 1, (128, 72), threads=1))
        scene.render.filepath = os.path.join(OUT, "one.exr")
        bpy.ops.render.render(write_still=True)
        x, z = develop.read(scene.render.filepath)
        self.assertEqual((x.shape, z.shape), ((72, 128, 3), (72, 128)))
        self.assertAlmostEqual(float(z[36, 64]), 12, delta=0.1)
        lamps = develop.spots(scene)
        self.assertEqual(len(lamps), 1)
        self.assertAlmostEqual(lamps[0, 5], -1, places=5)
        plain = develop.develop(x, develop.Look(haze=0), z, camera.matrix_world, 50, lamps)
        hazy = develop.develop(x, develop.Look(haze=40), z, camera.matrix_world, 50, lamps)
        self.assertEqual(hazy.dtype, np.uint8)
        self.assertGreater(hazy[20:40, 60:68].mean(), plain[20:40, 60:68].mean() + 5)
        self.assertLess(abs(float(hazy[60:, :10].mean()) - float(plain[60:, :10].mean())), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)

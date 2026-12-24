# SPDX-License-Identifier: GPL-3.0-or-later
"""A skirt keeps its length, keeps the legs inside, rises on a spin, and reaches X3D as a CoordinateInterpolator."""

import os
import sys
import tempfile
import unittest

import bpy
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from x3d_arsenal import body, cloth, motion  # noqa: E402
from x3d_arsenal.core import ArsenalError, World, evaluated_mesh  # noqa: E402

OUT = os.environ.get("ARSENAL_OUT") or tempfile.mkdtemp(prefix="arsenal_")


def hoop(frames, turns=0.0, around=32, radius=0.15, height=1.0):
    a = np.arange(around) * 2 * np.pi / around + (np.linspace(0, 1, frames) ** 2 * turns * 2 * np.pi)[:, None]
    return np.stack([radius * np.cos(a), radius * np.sin(a), np.full(a.shape, height)], -1)


class Cloth(unittest.TestCase):
    def test_hangs_and_spins(self):
        still, spun = cloth.solve(hoop(30), 0.6), cloth.solve(hoop(48, 4), 0.6)
        width = lambda c: np.linalg.norm(c[-1, -1, :, :2], axis=-1).mean()  # noqa: E731
        self.assertGreater(width(spun), 1.2 * width(still))
        rest = cloth.weave(hoop(1)[0], 0.6, 28)
        for c in (still, spun):
            down = np.linalg.norm(np.diff(c, axis=1), axis=-1) / np.linalg.norm(np.diff(rest, axis=0), axis=-1)
            self.assertLess(np.abs(down.mean() - 1), 0.03)
            self.assertLess(down.max(), 1.25)
        self.assertLess(np.linalg.norm(np.diff(still[-8:], axis=0), axis=-1).max(), 0.004)  # it comes to rest
        self.assertTrue(np.array_equal(still, cloth.solve(hoop(30), 0.6)))

    def test_escaped_leg(self):
        rings = hoop(20)
        a, b = np.tile([0.05, 0, 0.95], (20, 1)), np.tile([0.05, 0, 0.5], (20, 1))
        inside = [(a, b, 0.05, 0.05)]
        c = cloth.solve(rings, 0.6, capsules=inside)
        self.assertEqual(cloth.escaped(c, inside), [])
        self.assertEqual(len(cloth.escaped(c, [(a + [1, 0, 0], b + [1, 0, 0], 0.05, 0.05)])), 20)  # the check can fail
        gap = np.linalg.norm(c[-1, 3:9, :, :2] - [0.05, 0], axis=-1).min()
        self.assertGreater(gap, 0.047)

    def test_cut_is_refused(self):
        rings = hoop(20)
        rings[10:] += [3, 0, 0]
        with self.assertRaises(ArsenalError):
            cloth.solve(rings)

    def test_on_a_walker(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        low, _ = body.retopo(body.mannequin(), faces=1500)
        arm, _ = body.rig(low, "Walker")
        body.walk(arm)
        bpy.context.scene.frame_start, bpy.context.scene.frame_end = 1, 33
        dress, receipt = cloth.skirt(arm, low, OUT)
        print("\n", receipt)
        self.assertEqual(receipt["frames_with_a_leg_outside"], [])
        bpy.context.scene.frame_set(17)
        solved = evaluated_mesh(dress).points
        bpy.context.scene.frame_set(25)
        self.assertGreater(np.linalg.norm(solved - evaluated_mesh(dress).points, axis=1).max(), 0.02)  # the cache plays
        f = motion.deform(dress, range(1, 34), tolerance=0.004)
        self.assertLessEqual(f.receipt["max_error_m"], 0.004)
        World("Skirt").add(f).save(os.path.join(OUT, "skirt.x3d"))
        with self.assertRaises(ArsenalError):
            cloth.skirt(bpy.data.objects.new("X", bpy.data.armatures.new("X")), low, OUT)


if __name__ == "__main__":
    unittest.main(verbosity=2)

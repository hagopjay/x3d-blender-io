# SPDX-License-Identifier: GPL-3.0-or-later
"""A walk recorded, saved, loaded and danced again puts every joint back where it was, on this rig and on a turned
one."""

import os
import sys
import tempfile
import unittest

import bpy
import numpy as np
from mathutils import Quaternion

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from x3d_arsenal import body, critic, dance  # noqa: E402
from x3d_arsenal.core import ArsenalError, Fragment, World, el, evaluated_mesh, yup  # noqa: E402

OUT = os.environ.get("ARSENAL_OUT") or tempfile.mkdtemp(prefix="arsenal_")


class Dance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        cls.low, _ = body.retopo(body.mannequin(), faces=1200)
        cls.arm, _ = body.rig(cls.low, "Walker")
        body.walk(cls.arm)
        cls.before = critic.joints(cls.arm, range(1, 33))
        cls.clip = dance.record(cls.arm, 1, 32, beats=2)

    def test_there_and_back(self):
        path = self.clip.save(os.path.join(OUT, "walk.npz"))
        twin = bpy.data.objects.new("Twin", self.arm.data)
        bpy.context.scene.collection.objects.link(twin)
        receipt = dance.play(twin, dance.Clip.load(path), np.arange(32) / 16)
        self.assertEqual(receipt["left_out"], [])
        again = critic.joints(twin, range(1, 33))
        for joint, places in self.before.items():
            self.assertLess(np.abs(places - again[joint]).max(), 1e-4, joint)
        self.assertGreater(np.ptp(self.before["l_knee"], 0).max(), 0.1)  # there was something to compare

    def test_beats_not_frames(self):
        q, p = self.clip.at([0.25, 2.25, -1.75])
        np.testing.assert_allclose(q[0], q[1], atol=1e-9)
        np.testing.assert_allclose(p[0], p[2], atol=1e-9)
        there = self.clip.mirrored().mirrored()
        np.testing.assert_allclose(there.turns, self.clip.turns)
        half = self.clip.mirrored().at(np.arange(32) / 16)[0]  # a walk's mirror image is the walk, half a cycle on
        self.assertLess(np.abs(np.abs((half * self.clip.at(np.arange(32) / 16 + 1)[0]).sum(-1)) - 1).max(), 0.02)

    def test_phrase(self):
        still = dance.Clip(
            self.clip.joints, np.tile([1.0, 0, 0, 0], (4, len(self.clip.joints), 1)), np.zeros((4, 3)), 2
        )
        beats = np.arange(0, 6, 1 / 12)
        joints, turns, root = dance.phrase([(self.clip, 0), (still, 2), (self.clip, 4)], beats)
        step = 2 * np.degrees(np.arccos(np.clip(np.abs((turns[1:] * turns[:-1]).sum(-1)), 0, 1))).max(1)
        q, _ = self.clip.at(beats)
        usual = 2 * np.degrees(np.arccos(np.clip(np.abs((q[1:] * q[:-1]).sum(-1)), 0, 1))).max()
        self.assertLess(step.max(), 1.8 * usual)
        np.testing.assert_allclose(turns[30], still.at([0.5])[0][0], atol=1e-9)
        hard = dance.phrase([(self.clip, 0.3), (still, 2)], beats, blend=0)[1]
        self.assertGreater(
            2 * np.degrees(np.arccos(np.clip(np.abs((hard[1:] * hard[:-1]).sum(-1)), 0, 1))).max(), step.max()
        )
        with self.assertRaises(ArsenalError):
            dance.phrase([(still, 2), (still, 1)], beats)

    def test_perform(self):
        f = dance.perform(self.clip, np.arange(33) / 16, seconds=1.2, tolerance=0.6)
        print("\n", f.receipt)
        self.assertLessEqual(f.receipt["max_error_degrees"], 0.6)
        self.assertLess(f.receipt["keys"], 33 * len(self.clip.joints) / 2)
        stand_ins = Fragment("Figure", [el("Transform", DEF=j) for j in self.clip.joints])
        World("Dance").add(stand_ins, f).save(os.path.join(OUT, "dance.x3d"))

    def test_skin_in_the_browser(self):
        """Joints and weights read back from the X3D and applied as the HAnim standard says give the points Blender
        has."""
        low, turns = self.low, self.clip.turns
        figure = dance.humanoid(self.arm, low, "A_")
        World("Figure").add(figure, dance.perform(self.clip, np.arange(33) / 16, 1.2, "A_")).save(
            os.path.join(OUT, "figure.x3d")
        )
        human = next(figure.nodes[0].iter("HAnimHumanoid"))
        rest = np.array(human.find("Coordinate").get("point").split(), float).reshape(-1, 3)
        for sample in (0, 9, 20):
            moved, total = np.zeros_like(rest), np.zeros(len(rest))

            def visit(joint, above):
                k, c = self.clip.joints.index(joint.get("name")), np.array(joint.get("center").split(), float)
                m, r = np.eye(4), np.array(Quaternion(turns[sample, k]).to_matrix())
                m[:3, :3], m[:3, 3] = r, c - r @ c + (self.clip.root[sample] if joint.get("name") == dance.ROOT else 0)
                m = above @ m
                if joint.get("skinCoordIndex"):
                    i, w = (
                        np.array(joint.get("skinCoordIndex").split(), int),
                        np.array(joint.get("skinCoordWeight").split(), float),
                    )
                    moved[i] += w[:, None] * (rest[i] @ m[:3, :3].T + m[:3, 3])
                    total[i] += w
                for child in joint.findall("HAnimJoint"):
                    visit(child, m)

            visit(next(j for j in human.findall("HAnimJoint") if j.get("containerField") == "skeleton"), np.eye(4))
            np.testing.assert_allclose(total, 1, atol=5e-4)
            bpy.context.scene.frame_set(1 + sample)
            self.assertLess(np.linalg.norm(moved - yup(evaluated_mesh(low).points), axis=1).max(), 2e-3)

    def test_strangers(self):
        with self.assertRaises(ArsenalError):
            dance.play(bpy.data.objects.new("X", bpy.data.armatures.new("X")), self.clip, [0, 1])


if __name__ == "__main__":
    unittest.main(verbosity=2)

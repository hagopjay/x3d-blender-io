# SPDX-License-Identifier: GPL-3.0-or-later
"""Each check finds a mistake put there on purpose, and stays quiet about the same thing without it."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

import bpy
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from x3d_arsenal import body, critic  # noqa: E402
from x3d_arsenal.core import ArsenalError  # noqa: E402

OUT = os.environ.get("ARSENAL_OUT") or tempfile.mkdtemp(prefix="arsenal_")


def movie(name, change=lambda f, a: a, frames=72, fps=24, size=(160, 90)):
    """A bright disc crossing a grey picture, with something done to it."""
    path, (w, h) = os.path.join(OUT, name), size
    y, x = np.mgrid[0:h, 0:w]
    run = subprocess.Popen(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{w}x{h}",
            "-r",
            str(fps),
            "-i",
            "-",
            "-c:v",
            "libx264",
            "-qp",
            "8",
            "-pix_fmt",
            "yuv420p",
            path,
        ],
        stdin=subprocess.PIPE,
    )
    for f in range(frames):
        a = np.full((h, w), 90.0) + 120 * ((x - 20 - f * 1.6) ** 2 + (y - 45) ** 2 < 200)
        run.stdin.write(np.repeat(np.clip(change(f, a), 0, 255).astype(np.uint8)[..., None], 3, 2).tobytes())
    run.stdin.close()
    run.wait()
    return path


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
class Film(unittest.TestCase):
    def test_clean(self):
        r = critic.film(movie("clean.mp4"))
        self.assertTrue(r["ok"], r)
        self.assertTrue(json.dumps(r))
        self.assertEqual((r["frames"], r["seconds"]), (72, 3.0))

    def test_black_and_glitch(self):
        self.assertEqual(
            critic.film(movie("black.mp4", lambda f, a: a * 0 if 30 <= f < 36 else a))["black"], [[30, 36]]
        )
        r = critic.film(movie("glitch.mp4", lambda f, a: 255 - a if f == 40 else a))
        self.assertEqual(r["glitches"], [40])
        self.assertEqual(
            critic.film(movie("glitch.mp4", lambda f, a: 255 - a if f == 40 else a), cuts=[40, 41])["glitches"], []
        )

    def test_frozen(self):
        still = {}
        r = critic.film(movie("frozen.mp4", lambda f, a: still.setdefault("a", a) if f >= 40 else a))
        self.assertEqual(len(r["frozen"]), 1)
        self.assertAlmostEqual(r["frozen"][0][0], 40, delta=2)

    def test_flashes(self):
        for hertz, expected in ((2, 2), (6, 6)):
            r = critic.film(
                movie(f"flash{hertz}.mp4", lambda f, a: a + 110 * (np.sin(2 * np.pi * hertz * f / 24 + 0.1) > 0))
            )  # noqa: B023
            self.assertAlmostEqual(r["flashes_in_a_second"], expected, delta=1)
            self.assertEqual(r["ok"], hertz == 2)
        corner = movie(
            "corner.mp4", lambda f, a: a + 110 * (f // 2 % 2) * (np.arange(160)[None] < 24)
        )  # a small lamp may blink
        self.assertEqual(critic.film(corner)["flashes_in_a_second"], 0)


class Figures(unittest.TestCase):
    def test_hop_and_mend(self):
        t = np.arange(96) / 96 * 2 * np.pi
        good = np.stack([0.3 * np.sin(t), 0.1 * np.cos(2 * t)], 1)
        bad = good + np.where(np.arange(96)[:, None] < 40, 0, [0.35, 0])
        path = np.column_stack([bad, np.ones(96)])
        self.assertEqual(critic.hops(path), [39])
        self.assertGreater(critic.seam(path)["times"], 3)
        self.assertLess(critic.seam(np.column_stack([good, np.ones(96)]))["times"], 3)
        mended = critic.mend(bad)
        self.assertLess(np.linalg.norm(np.diff(np.concatenate([mended, mended[:1]]), axis=0), axis=1).max(), 0.05)
        self.assertLess(np.abs((mended - mended.mean(0)) - (good - good.mean(0))).max(), 0.04)
        self.assertTrue(np.array_equal(critic.mend(good), good))

    def test_framing(self):
        eye = np.stack([critic.pov((0, -4, 1.5), (0, 0, 1.5))] * 3)
        lens = critic.lens_for(1.0, 4)
        head = np.array([[0, 0, 1.5], [0, 0, 1.95], [5, 0, 1.5]])
        self.assertEqual(critic.framing(head, eye, lens, 16 / 9), {"cropped": [1], "lost": [2]})
        _, y, _ = critic.project([[0, 0, 2.0]] * 3, eye, lens, 16 / 9)
        self.assertAlmostEqual(y[0], 0.8, places=6)

    def test_projection_is_blenders(self):
        from bpy_extras.object_utils import world_to_camera_view

        scene = bpy.context.scene
        camera = bpy.data.objects.new("C", bpy.data.cameras.new("C"))
        scene.collection.objects.link(camera)
        camera.data.lens = 41
        from mathutils import Matrix, Vector

        camera.matrix_world = Matrix(critic.pov((2, -5, 2), (0.3, 0, 1)).tolist())
        for size in ((1920, 1080), (1080, 1920)):
            scene.render.resolution_x, scene.render.resolution_y = size
            bpy.context.view_layer.update()
            theirs = world_to_camera_view(scene, camera, Vector((0.5, 0.2, 1.4)))
            x, y, ahead = critic.project([[0.5, 0.2, 1.4]], [np.array(camera.matrix_world)], 41, size[0] / size[1])
            np.testing.assert_allclose([x[0] / 2 + 0.5, y[0] / 2 + 0.5, ahead[0]], theirs, atol=1e-5)

    def test_review(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        low, _ = body.retopo(body.mannequin(), faces=1500)
        arm, _ = body.rig(low, "Ada")
        body.walk(arm)
        other = bpy.data.objects.new("Rex", arm.data)
        other.location = (1.2, 0, 0)
        scene = bpy.context.scene
        scene.collection.objects.link(other)
        camera = bpy.data.objects.new("Cam", bpy.data.cameras.new("Cam"))
        scene.collection.objects.link(camera)
        from mathutils import Matrix

        camera.matrix_world = Matrix(critic.pov((0, -4, 1.0), (0, 0, 0.95)).tolist())
        camera.data.lens = critic.lens_for(1.8, 4)
        scene.camera = camera
        shot = [{"start": 1, "end": 24, "subject": "Ada"}]
        self.assertEqual(critic.review(shot), [])
        other.location = (0.05, 0.05, 0)
        camera.data.lens *= 2.2
        for f, x in ((10, 0), (11, 0.5)):
            arm.location.x = x
            arm.keyframe_insert("location", frame=f)
        kinds = {r["kind"] for r in critic.review(shot)}
        self.assertLessEqual({"hop", "collision"}, kinds)
        self.assertTrue(kinds & {"cropped", "lost"})
        with self.assertRaises(ArsenalError):
            critic.review([{"start": 1, "end": 2, "subject": "Nobody"}])


if __name__ == "__main__":
    unittest.main(verbosity=2)

# SPDX-License-Identifier: GPL-3.0-or-later
"""The mirror shows the other world and the camera does not; reflections are exact; one film feeds a wall; cuts are cuts
in X3D."""

import math
import os
import sys
import tempfile
import unittest

import bpy
import numpy as np
from mathutils import Matrix

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from x3d_arsenal import critic, stage  # noqa: E402
from x3d_arsenal.core import ArsenalError, Fragment, World, el, yup  # noqa: E402

OUT = os.environ.get("ARSENAL_OUT") or tempfile.mkdtemp(prefix="arsenal_")


def add(name, kind, at, color=None, **more):
    getattr(bpy.ops.mesh, f"primitive_{kind}_add")(location=at, **more)
    o = bpy.context.object
    o.name = name
    if color:
        m = bpy.data.materials.new(name)
        shader = m.node_tree.nodes["Principled BSDF"]
        shader.inputs["Base Color"].default_value = (*color, 1)
        shader.inputs["Metallic"].default_value, shader.inputs["Roughness"].default_value = (
            (1, 0) if name == "Glass" else (0, 1)
        )
        o.data.materials.append(m)
    return o


def lamp(name, at, energy):
    o = bpy.data.objects.new(name, bpy.data.lights.new(name, "POINT"))
    o.location, o.data.energy, o.data.shadow_soft_size = at, energy, 0.5
    bpy.context.scene.collection.objects.link(o)
    return o


class Stage(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)

    def test_two_worlds(self):
        scene = bpy.context.scene
        add("Glass", "plane", (0, 4, 0), (1, 1, 1), size=6, rotation=(math.pi / 2, 0, 0))
        now, then = (
            add(n, "uv_sphere", (0, 0, 0), c, radius=0.7) for n, c in (("Now", (1, 0, 0)), ("Then", (0, 0, 1)))
        )
        lights = lamp("NowLamp", (3, -3, 3), 600), lamp("ThenLamp", (3, 3, 3), 600)
        camera = bpy.data.objects.new("C", bpy.data.cameras.new("C"))
        camera.matrix_world = Matrix(critic.pov((2.5, -6, 0.0), (0.9, 2, 0)).tolist())
        scene.collection.objects.link(camera)
        scene.camera, scene.render.engine = camera, "CYCLES"
        (
            scene.cycles.samples,
            scene.render.resolution_x,
            scene.render.resolution_y,
            scene.view_settings.view_transform,
        ) = 8, 96, 54, "Raw"
        scene.render.threads_mode, scene.render.threads = "FIXED", 1

        def picture():
            scene.render.filepath = os.path.join(OUT, "worlds.png")
            bpy.ops.render.render(write_still=True)
            image = bpy.data.images.load(scene.render.filepath, check_existing=False)
            a = np.array(image.pixels[:]).reshape(54, 96, -1)[:, :, :3]
            bpy.data.images.remove(image)
            seen = lambda p: a[
                int(27 + critic.project([p], [camera.matrix_world], 50, 96 / 54)[1][0] * 27),  # noqa: E731
                int(48 + critic.project([p], [camera.matrix_world], 50, 96 / 54)[0][0] * 48),
            ]
            return seen((0, 0, 0)), seen((0, 8, 0))  # the ball itself, and its image behind the glass

        undo = stage.two_worlds([now, lights[0]], [then, lights[1]])
        ball, image = picture()
        self.assertGreater(ball[0], 5 * ball[2] + 0.02)  # red in the room
        self.assertGreater(image[2], 5 * image[0] + 0.02)  # blue in the glass
        undo()
        self.assertTrue(
            now.visible_glossy and then.visible_camera and lights[0].light_linking.receiver_collection is None
        )
        with self.assertRaises(ArsenalError):
            stage.two_worlds([now], [now])

    def test_reflected(self):
        box = Fragment("Box", [el("Transform", [el("Shape", [el("Box")])], translation="1 2 3")])
        for point, normal in (((0, 4, 0), (0, -1, 0)), ((1, 2, 3), (1, 2, -0.5)), ((0, 0, 0), (0, 1, 0))):
            f = stage.reflected(box, point, normal)
            m, node = np.eye(4), f.nodes[0]
            while node.tag == "Transform":  # the matrices exactly as a browser multiplies them
                t, r, s = (
                    np.array(node.get(k, d).split(), float)
                    for k, d in (("translation", "0 0 0"), ("rotation", "0 0 1 0"), ("scale", "1 1 1"))
                )
                m = m @ np.array(Matrix.Translation(t) @ Matrix.Rotation(r[3], 4, r[:3]) @ Matrix.Diagonal((*s, 1)))
                if node.get("translation") == "1 2 3":
                    break
                node = node[0]
            n, p, x = yup(np.array(normal, float)), yup(np.array(point, float)), np.array([1, 2, 3.0])
            n /= np.linalg.norm(n)
            np.testing.assert_allclose(m[:3, 3], x - 2 * ((x - p) @ n) * n, atol=1e-4)
            self.assertAlmostEqual(np.linalg.det(m[:3, :3]), -1, places=5)
        self.assertEqual(next(f.nodes[0].iter("Box")).get("solid"), "false")

    def test_wall(self):
        image = bpy.data.images.new("t", 8, 8)
        path = os.path.join(OUT, "tile.png")
        image.filepath_raw, image.file_format = path, "PNG"
        image.save()
        obj, f = stage.wall(path, 4, 3, bend=12)
        self.assertEqual((len(obj.data.polygons), f.receipt["draw_calls"]), (12, 1))
        c = np.array([tuple(p.center) for p in obj.data.polygons])
        self.assertTrue(
            (c[:4, 2] > c[4:8, 2]).all() and (c[0, 1] < c[1, 1])
        )  # rows from the top; the ends come forward
        edge = np.array([tuple(v.co) for v in obj.data.vertices]).reshape(3, 4, 4, 3)
        for k in range(3):  # no two neighbours touch
            self.assertGreater(np.linalg.norm(edge[0, k, 1] - edge[0, k + 1, 0]), 0.015)
        self.assertEqual(stage.tiles(2, 2)[0], (0, 0.5, 0.5, 1))
        self.assertEqual(set(stage.tiles(3, 2, ["all"])), {(0, 0, 1, 1)})
        World("Wall").add(f).save(os.path.join(OUT, "wall.x3d"))

    def test_cameras(self):
        scene = bpy.context.scene
        scene.render.resolution_x, scene.render.resolution_y, scene.render.fps = 1600, 900, 24
        made = []
        for k in range(2):
            c = bpy.data.objects.new(f"Cam{k}", bpy.data.cameras.new(f"Cam{k}"))
            scene.collection.objects.link(c)
            for f in (1, 20, 48):
                c.matrix_world = Matrix(
                    critic.pov(
                        (4 * math.cos(f / 60 + 2 * k), 4 * math.sin(f / 60 + 2 * k), 1 + f / 40), (0, 0, 1)
                    ).tolist()
                )
                c.rotation_mode = "QUATERNION"
                c.keyframe_insert("location", frame=f)
                c.keyframe_insert("rotation_quaternion", frame=f)
            made.append(c)
        f = stage.cameras([{"start": 1, "end": 24, "camera": made[0]}, {"start": 25, "end": 48, "camera": "Cam1"}])
        self.assertLess(f.receipt["max_error_m"], 0.004)
        self.assertLess(f.receipt["keys"], 48)
        World("Film").add(f).save(os.path.join(OUT, "film.x3d"))
        node = {n.get("DEF"): n for n in f.nodes}
        key = np.array(node["Film_position"].get("key").split(), float)
        value = np.array(node["Film_position"].get("keyValue").split(), float).reshape(-1, 3)
        self.assertTrue((np.diff(key) > 0).all())
        at = lambda t: np.array([np.interp(t, key, value[:, i]) for i in range(3)])  # noqa: E731
        for frame, camera in (
            (1, 0),
            (13, 0),
            (24, 0),
            (25, 1),
            (40, 1),
        ):  # what the browser shows at the start of each frame
            scene.frame_set(frame)
            np.testing.assert_allclose(
                at((frame - 1) / 48 + 1e-6), yup(np.array(made[camera].matrix_world)[:3, 3]), atol=0.006
            )
        self.assertAlmostEqual(
            float(node["Film_View"].get("fieldOfView")),
            2 * math.atan(math.tan(made[0].data.angle / 2) * 9 / 16),
            places=4,
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)

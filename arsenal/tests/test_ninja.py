# SPDX-License-Identifier: GPL-3.0-or-later
"""The sharp tools, each against a number that would show it failing."""

import math
import os
import sys
import tempfile
import unittest

import bpy  # isort: skip  (the bpy wheel makes bmesh and mathutils importable)
import bmesh
import numpy as np
from mathutils import Vector

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from x3d_arsenal import motion, ninja  # noqa: E402
from x3d_arsenal.core import World, drawn_mesh, evaluated_mesh  # noqa: E402

OUT = os.environ.get("ARSENAL_OUT") or tempfile.mkdtemp(prefix="arsenal_")


def solid(kind, name, color=None, at=(0, 0, 0), **k):
    getattr(bpy.ops.mesh, f"primitive_{kind}_add")(location=at, **k)
    o = bpy.context.object
    o.name = name
    if color:
        m = bpy.data.materials.new(name)
        m.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value = (*color, 1)
        o.data.materials.append(m)
    bpy.context.view_layer.update()
    return o


def volume_of(o):
    b = bmesh.new()
    b.from_mesh(o.data)
    b.transform(o.matrix_world)
    v, closed = b.calc_volume(), all(e.is_manifold for e in b.edges)
    b.free()
    return v, closed


class Ninja(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)

    def test_clean_room(self):
        count = lambda: sum(len(getattr(bpy.data, k)) for k in ninja._KINDS if hasattr(bpy.data, k))  # noqa: E731
        solid("cube", "Mine", (1, 0, 0))
        was, keep = count(), []
        with self.assertRaises(ZeroDivisionError), ninja.clean_room():
            solid("uv_sphere", "Scrap", (0, 1, 0))
            1 / 0
        self.assertEqual(count(), was)
        with ninja.clean_room(keep):
            solid("uv_sphere", "Scrap", (0, 1, 0))
            keep.append(solid("torus", "Keeper", (0, 0, 1)))
        self.assertEqual(count(), was + 3)  # object, mesh, material
        self.assertEqual(bpy.data.objects["Keeper"].data.materials[0].name, "Keeper")

    def test_ask(self):
        ball = solid("ico_sphere", "Ball", subdivisions=5, radius=1)
        p = np.random.default_rng(0).normal(size=(5000, 3)) * 2
        got = ninja.ask(
            p,
            [
                {"id": "ball", "type": "GeometryNodeObjectInfo"},
                {"id": "near", "type": "GeometryNodeProximity", "props": {"target_element": "FACES"}},
            ],
            [["ball", "Geometry", "near", 0]],
            ["near", "Distance"],
            ball=ball,
        )
        self.assertLess(np.abs(got - np.abs(np.linalg.norm(p, axis=1) - 1)).max(), 0.002)

    def test_fuse(self):
        a, b = (
            solid("uv_sphere", "A", (1, 0, 0), segments=64, ring_count=32),
            solid("uv_sphere", "B", at=(1, 0, 0), segments=64, ring_count=32),
        )
        one = ninja.fuse([a, b], voxel=0.03)
        v, closed = volume_of(one)
        true = 2 * 4 / 3 * math.pi - math.pi * (4 + 1) * (2 - 1) ** 2 / 12  # two unit balls minus their lens
        self.assertTrue(closed)
        self.assertAlmostEqual(v / true, 1, delta=0.01)
        middle = evaluated_mesh(one).points - np.array([0.5, 0, 0])
        self.assertGreater(np.linalg.norm(middle, axis=1).min(), 0.8)  # nothing left inside: the seam ring is at 0.866

    def test_peel(self):
        shell, core = (
            solid("ico_sphere", "Shell", (1, 1, 1), subdivisions=4, radius=1),
            solid("uv_sphere", "Engine", (1, 0, 0), radius=0.5, segments=48, ring_count=24),
        )
        out = ninja.peel([shell, core])
        self.assertEqual(len(out.data.polygons), 1280)  # the engine nobody can see is gone, the shell is whole
        bpy.ops.wm.read_factory_settings(use_empty=True)
        parts = [solid("cube", "Cup", size=2), solid("uv_sphere", "Pea", radius=0.3)]
        b = bmesh.new()
        b.from_mesh(parts[0].data)
        b.faces.ensure_lookup_table()
        bmesh.ops.delete(b, geom=[max(b.faces, key=lambda f: f.calc_center_median().z)], context="FACES_ONLY")
        b.to_mesh(parts[0].data)
        b.free()
        bpy.context.view_layer.update()
        out = ninja.peel(parts)
        self.assertGreater(
            out["x3d_arsenal"]["triangles_after"], 0.45 * (10 + 960 - 60)
        )  # control: through the open lid the pea is seen
        self.assertGreater(sum(p.center.length < 0.5 for p in out.data.polygons), 400)

    def test_lods(self):
        ball = solid("ico_sphere", "Planet", (0.2, 0.4, 0.9), subdivisions=6, radius=1)
        bpy.ops.object.shade_smooth()
        f = ninja.lods(ball)
        levels = f.receipt["levels"]
        print("\n", levels)
        self.assertGreaterEqual(len(levels), 3)
        for row in levels[1:]:  # at its switch distance the error is under one pixel of 1080
            self.assertLess(row["worst_error_m"] / (row["from_m"] - 1) * 1080 / (2 * math.tan(math.pi / 8)), 1.001)
        World("Lods").add(f).save(os.path.join(OUT, "lods.x3d"))

    def test_one_draw(self):
        parts = [
            solid("cube", f"P{i}", c, at=(i * 3, 0, 0))
            for i, c in enumerate([(1, 0, 0), (0, 1, 0), (0, 0, 1), (1, 1, 0)])
        ]
        out, receipt = ninja.one_draw(parts, os.path.join(OUT, "onedraw"), size=512, samples=1)
        self.assertEqual((len(out.data.materials), receipt["materials_before"]), (1, 4))
        image = bpy.data.images.load(os.path.join(OUT, "onedraw", "OneDraw_base.png"))
        pixels = np.array(image.pixels[:]).reshape(512, 512, 4)
        uv = out.data.uv_layers.active.data
        for p in out.data.polygons:  # every face finds its own colour in the shared picture
            u = np.mean([tuple(uv[i].uv) for i in p.loop_indices], 0)
            want = [(1, 0, 0), (0, 1, 0), (0, 0, 1), (1, 1, 0)][round(p.center.x / 3)]
            np.testing.assert_allclose(pixels[int(u[1] * 512), int(u[0] * 512), :3], want, atol=0.02)

    def test_shatter_and_fall(self):
        block = solid("cube", "Block", (0.6, 0.55, 0.5), at=(0, 0, 3), size=2)
        pieces = ninja.shatter(block, 24, seed=2)
        made = [volume_of(p) for p in pieces]
        self.assertEqual((len(pieces), all(c for _, c in made)), (24, True))
        self.assertAlmostEqual(sum(v for v, _ in made), 8, places=3)  # nothing lost, nothing twice
        floor = solid("plane", "Floor", size=40)
        bpy.data.objects.remove(block)
        ninja.fall(pieces, [floor], frames=70, push=lambda o: (o.location.x * 1.5, o.location.y * 1.5, 0))
        f = motion.rigid(pieces, range(1, 71), tolerance=0.004, name="Break")
        print("\n", f.receipt)
        self.assertLessEqual(f.receipt["max_error_m"], 0.004)
        self.assertLess(f.receipt["keys"], 0.7 * f.receipt["keys_unreduced"])
        bpy.context.scene.frame_set(70)
        dg = bpy.context.evaluated_depsgraph_get()
        low = [min((p.evaluated_get(dg).matrix_world @ v.co).z for v in p.data.vertices) for p in pieces]
        self.assertGreater(min(low), -0.03)  # they rest on the floor, not in it
        self.assertLess(max(p.evaluated_get(dg).matrix_world.translation.z for p in pieces), 2.2)  # and they did fall
        self.assertGreater(max(p.evaluated_get(dg).matrix_world.translation.xy.length for p in pieces), 1.6)
        World("Break").add(f).save(os.path.join(OUT, "shatter.x3d"))
        opened = solid("plane", "Open")
        with self.assertRaisesRegex(Exception, "not closed"):
            ninja.shatter(opened)

    def test_frame(self):
        things = [solid("cube", "L", at=(-4, 0, 0)), solid("cone", "R", at=(5, 2, 1))]
        camera, view = ninja.frame(things, margin=1.0)
        points = np.concatenate([evaluated_mesh(o).points for o in things])
        local = np.array([tuple(camera.matrix_world.inverted() @ Vector(p)) for p in points])
        t = math.tan(math.pi / 8)
        y, x = np.abs(local[:, 1] / -local[:, 2]) / t, np.abs(local[:, 0] / -local[:, 2]) / (t * 16 / 9)
        self.assertLess(max(x.max(), y.max()), 1.001)  # all inside
        self.assertGreater(max(x.max(), y.max()), 0.98)  # and touching the edge
        axis, angle = (
            np.array([float(v) for v in view.get("orientation").split()[:3]]),
            float(view.get("orientation").split()[3]),
        )
        forward = np.array([0, 0, -1.0])
        turned = (
            forward * math.cos(angle)
            + np.cross(axis, forward) * math.sin(angle)
            + axis * (axis @ forward) * (1 - math.cos(angle))
        )
        true = camera.matrix_world.to_quaternion() @ Vector((0, 0, -1))
        np.testing.assert_allclose(turned, [true.x, true.z, -true.y], atol=1e-4)

    def test_link(self):
        a, b = solid("cube", "Box", (1, 0, 0)), solid("cube", "Still")
        with ninja.Link() as link:
            self.assertEqual(link.changes(), [])
            a.location.x = 2
            self.assertEqual(link.changes(), [("Box", "translation", "2 0 0")])
            a.data.materials[0].node_tree.nodes["Principled BSDF"].inputs["Roughness"].default_value = 0.1
            self.assertEqual(link.changes(), [("Box", "roughness", "0.1")])
            a.data.vertices[0].co.x -= 1
            a.data.update()
            self.assertEqual(link.changes(), [("Box", "geometry", None)])
            solid("cone", "New")
            bpy.data.objects.remove(b)
            self.assertEqual(sorted(link.changes(), key=str), [("New", "added", None), ("Still", "removed", None)])
        self.assertNotIn(link._heard, list(bpy.app.handlers.depsgraph_update_post))

    def test_flat_faces_stay_flat(self):
        m = drawn_mesh(solid("cube", "C"))
        self.assertEqual((len(m.points), len(m.triangles)), (24, 12))


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]] + sys.argv[1:])

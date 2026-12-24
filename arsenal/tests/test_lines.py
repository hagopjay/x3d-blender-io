# SPDX-License-Identifier: GPL-3.0-or-later
"""Ink and NURBS: the drawn-on frames, and control nets checked against Blender's own tessellation."""

import os
import sys
import tempfile
import unittest

import bpy
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from x3d_arsenal import nurbs, strokes  # noqa: E402
from x3d_arsenal.core import ArsenalError, World, evaluated_mesh, yup  # noqa: E402

OUT = os.environ.get("ARSENAL_OUT") or tempfile.mkdtemp(prefix="arsenal_")


def fresh():
    bpy.ops.wm.read_factory_settings(use_empty=True)


def on_surface(net, k, o, points, grid=72):
    """Worst distance from each point to the exact surface: grid start, then Gauss-Newton with numeric derivatives."""

    def at(u, v):
        rows = np.array([nurbs.evaluate(nurbs.evaluate(net, k[1], o[1], b)[0], k[0], o[0], a)[0] for a, b in zip(u, v)])
        return rows[:, :3] / rows[:, 3:]

    g = np.linspace(0, 1, grid)
    rows = nurbs.evaluate(net, k[1], o[1], g)  # (grid, U, 4)
    field = nurbs.evaluate(rows.swapaxes(0, 1), k[0], o[0], g).reshape(-1, 4)  # (u, v)
    field = field[:, :3] / field[:, 3:]
    near = ((points[:, None] - field[None]) ** 2).sum(2).argmin(1)
    u, v = g[near // grid], g[near % grid]
    for _ in range(8):
        h = 1e-5
        base = at(u, v)
        du = (at(np.minimum(u + h, 1), v) - at(np.maximum(u - h, 0), v)) / (
            np.minimum(u + h, 1) - np.maximum(u - h, 0)
        )[:, None]
        dv = (at(u, np.minimum(v + h, 1)) - at(u, np.maximum(v - h, 0))) / (
            np.minimum(v + h, 1) - np.maximum(v - h, 0)
        )[:, None]
        step = np.array(
            [np.linalg.lstsq(np.stack([a, b], 1), r, rcond=None)[0] for a, b, r in zip(du, dv, points - base)]
        )
        u, v = np.clip(u + step[:, 0], 0, 1), np.clip(v + step[:, 1], 0, 1)
    return np.linalg.norm(at(u, v) - points, axis=1).max()


class Nurbs(unittest.TestCase):
    def check(self, add, change=None):
        fresh()
        add(radius=1, location=(0.3, -0.2, 0.5))
        obj = bpy.context.object
        if change:
            change(obj.data.splines[0])
        bpy.context.view_layer.update()
        ((net, k, o),) = nurbs.exact(obj)
        self.assertTrue(all((x[:n] == 0).all() and (x[-n:] == 1).all() for x, n in zip(k, o)))  # clamped
        self.assertTrue(all(len(x) == d + n for x, n, d in zip(k, o, net.shape[1::-1])))
        points = yup(evaluated_mesh(obj).points)
        points = points[np.random.default_rng(0).choice(len(points), min(60, len(points)), replace=False)]
        worst = on_surface(net, k, o, points)
        self.assertLess(worst, 2e-5)
        broken = net.copy()
        broken[net.shape[0] // 2, net.shape[1] // 2, 1] += 0.05
        self.assertGreater(on_surface(broken, k, o, points), 1e-3)  # the check can fail
        return obj

    def test_sphere(self):
        self.check(bpy.ops.surface.primitive_nurbs_surface_sphere_add)

    def test_torus(self):
        obj = self.check(bpy.ops.surface.primitive_nurbs_surface_torus_add)
        for x_ite, name in ((False, "nurbs.x3d"), (True, "nurbs-x_ite.x3d")):
            World("NURBS torus").add(nurbs.patch(obj, x_ite=x_ite)).save(os.path.join(OUT, name))

    def test_open_uniform_surface(self):
        def loosen(s):
            s.use_endpoint_u = s.use_endpoint_v = False
            s.points[5].co = (*s.points[5].co[:3], 3.0)

        self.check(bpy.ops.surface.primitive_nurbs_surface_surface_add, loosen)

    def test_bezier_knots(self):
        def pinned(s):
            s.use_endpoint_u, s.use_bezier_u, s.order_u = False, True, 3

        self.check(bpy.ops.surface.primitive_nurbs_surface_surface_add, pinned)

    def test_empty_spline_refused(self):
        fresh()
        bpy.ops.surface.primitive_nurbs_surface_surface_add()
        s = bpy.context.object.data.splines[0]
        s.use_endpoint_u, s.use_bezier_u = False, True
        with self.assertRaises(ArsenalError):
            nurbs.exact(bpy.context.object)


class Ink(unittest.TestCase):
    def setUp(self):
        fresh()
        data = bpy.data.grease_pencils.new("Note")
        self.obj = bpy.data.objects.new("Note", data)
        bpy.context.scene.collection.objects.link(self.obj)
        m = bpy.data.materials.new("Red")
        bpy.data.materials.create_gpencil_data(m)
        m.grease_pencil.color = (0.8, 0.05, 0.02, 1)
        data.materials.append(m)
        drawing = data.layers.new("Lines").frames.new(1).drawing
        drawing.add_strokes([40, 30])
        for j, s in enumerate(drawing.strokes):
            t = np.linspace(0, 1, len(s.points))
            for p, x in zip(s.points, t):
                p.position = (2 * x - 1, 0, 0.6 * np.sin(6 * x + 2 * j) + 0.9 * j)
                p.radius = 0.01 + 0.03 * np.sin(np.pi * x)
                p.opacity = 1

    def test_draws_itself(self):
        f = strokes.ink(self.obj, seconds=3, pen="points")
        self.assertEqual(f.receipt["strokes"], 2)
        self.assertEqual(len(f.nodes[0]), 2)
        finished = []
        for shape, pen in zip(f.nodes[0], [n for n in f.nodes if n.tag == "CoordinateInterpolator"]):
            keys = np.fromstring(pen.get("key"), sep=" ")
            states = np.fromstring(pen.get("keyValue"), sep=" ").reshape(len(keys), -1, 3)
            self.assertTrue((np.diff(keys) >= 0).all() and keys[0] == 0 and keys[-1] == 1)
            finished.append(states[-1])
            self.assertEqual(np.ptp(states[0], axis=0).max(), 0)  # nothing drawn yet
            drawn = [np.ptp(s[:, 0]) for s in states]
            self.assertTrue((np.diff(drawn) > -1e-3).all())
        still = np.concatenate(
            [np.fromstring(c.get("point"), sep=" ") for s in strokes.ink(self.obj).nodes for c in s.iter("Coordinate")]
        )
        np.testing.assert_allclose(np.concatenate(finished).ravel(), still)  # it ends as the still drawing
        World("Ink").add(f).save(os.path.join(OUT, "ink.x3d"))

    def test_suzanne_by_blender(self):
        """Blender's own drawing: which strokes are lines and which are fills is stored on the stroke since 5.3."""
        bpy.ops.object.grease_pencil_add(type="MONKEY")
        read = strokes.read(bpy.context.object)
        raw = [s for layer in bpy.context.object.data.layers for f in layer.frames for s in f.drawing.strokes]
        self.assertEqual(
            (sum(s.lined for s in read), sum(s.fill is not None for s in read)),
            (sum(not s.hide_stroke for s in raw), sum(s.fill_id > 0 for s in raw)),
        )
        self.assertGreater(min(sum(s.lined for s in read), sum(s.fill is not None for s in read)), 4)
        World("Suzanne").add(strokes.ink(bpy.context.object, seconds=4)).save(os.path.join(OUT, "suzanne-ink.x3d"))

    def test_the_curtain_opens_where_the_pen_is(self):
        moved, slid = strokes.ink(self.obj, seconds=3, pen="points"), strokes.ink(self.obj, seconds=3)
        self.assertEqual([n.tag for n in slid.nodes if "Interpolator" in n.tag], ["PositionInterpolator2D"])
        when = np.concatenate(
            [np.fromstring(c.get("point"), sep=" ")[::2] for n in slid.nodes for c in n.iter("TextureCoordinate")]
        )
        where = np.concatenate(
            [np.fromstring(c.get("point"), sep=" ").reshape(-1, 3) for s in slid.nodes[0] for c in s.iter("Coordinate")]
        )
        for t in (0.0, 0.1, 0.37, 0.6, 1.0):  # both pens have drawn the same points at any moment
            shown = where[when + 0.5 - t < 0.5]
            for pen in [n for n in moved.nodes if n.tag == "CoordinateInterpolator"]:
                keys, values = np.fromstring(pen.get("key"), sep=" "), np.fromstring(pen.get("keyValue"), sep=" ")
                values = values.reshape(len(keys), -1, 3)
                i = max(np.searchsorted(keys, t, side="right") - 1, 0)
                done = np.isclose(values[i], values[-1], atol=1e-9).all(1) & (keys[i] < t)
                for p in values[-1][done]:
                    self.assertLess(np.abs(shown - p).max(1).min(), 1e-3)
        self.assertEqual((when + 0.5 < 0.5).sum(), 0)
        self.assertTrue((when - 0.5 < 0.5).all())
        World("Curtain").add(slid).save(os.path.join(OUT, "curtain.x3d"))

    def test_fill_keeps_its_hole(self):
        drawing = self.obj.data.layers[0].frames[0].drawing
        drawing.remove_strokes()
        style = self.obj.data.materials[0].grease_pencil
        style.fill_color = (1, 0.8, 0.1, 1)
        drawing.add_strokes([64, 64])
        for s, r in zip(drawing.strokes, (1.0, 0.5)):
            s.cyclic, s.fill_id = True, 7
            for p, a in zip(s.points, np.linspace(0, 2 * np.pi, 64, endpoint=False)):
                p.position, p.radius, p.opacity = (r * np.cos(a), 0, r * np.sin(a)), 0.02, 1

        def area(shape):
            p = np.fromstring(shape.find(".//Coordinate").get("point"), sep=" ").reshape(-1, 3)
            t = p[np.fromstring(shape.find("IndexedTriangleSet").get("index"), sep=" ", dtype=int).reshape(-1, 3)]
            return np.linalg.norm(np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0]), axis=1).sum() / 2

        still = strokes.ink(self.obj)
        self.assertAlmostEqual(
            area(still.nodes[0][0]), 32 * np.sin(2 * np.pi / 64) * 0.75, places=3
        )  # polygon ring, hole empty
        World("Ring").add(strokes.ink(self.obj, seconds=2)).save(os.path.join(OUT, "fill.x3d"))

    def test_modifiers_and_cels(self):
        noise = self.obj.modifiers.new("Boil", "GREASE_PENCIL_NOISE")
        noise.use_random, noise.step, noise.factor = True, 4, 0.5
        f = strokes.animate(self.obj, range(4, 28))
        self.assertEqual((f.receipt["frames"], f.receipt["drawings"]), (24, 6))  # held on fours: 6 cels

    def test_line_art(self):
        bpy.data.objects.remove(self.obj)
        bpy.ops.mesh.primitive_cube_add()
        cube = bpy.context.object
        camera = bpy.data.objects.new("Eye", bpy.data.cameras.new("Eye"))
        bpy.context.scene.collection.objects.link(camera)
        camera.location = (5, -6, 4)
        camera.rotation_euler = (-camera.location).to_track_quat("-Z", "Y").to_euler()
        names = {k: len(getattr(bpy.data, k)) for k in ("objects", "materials", "grease_pencils", "collections")}
        with strokes.line_art([cube], camera, crease=2.5) as drawing:
            seen = strokes.read(drawing)
        with strokes.line_art([cube], camera, crease=2.5, hidden_lines=True) as drawing:
            every = strokes.read(drawing)
        length = lambda ss: sum(np.linalg.norm(np.diff(s.points, axis=0), axis=1).sum() for s in ss)  # noqa: E731
        self.assertAlmostEqual(length(seen), 18, delta=0.1)  # 9 of 12 edges of side 2 face the camera
        self.assertAlmostEqual(length(every), 24, delta=0.1)
        corners = np.vstack([s.points for s in seen])
        self.assertLess(np.abs(np.abs(corners) - 1).max(), 2e-3)  # and lie on the cube
        self.assertEqual(names, {k: len(getattr(bpy.data, k)) for k in names})


if __name__ == "__main__":
    unittest.main()

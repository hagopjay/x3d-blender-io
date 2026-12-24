# SPDX-License-Identifier: GPL-3.0-or-later
"""Retopology, rig, walk and the HAnimHumanoid the stock exporter writes from them."""

import os
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

import bpy
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from x3d_arsenal import body  # noqa: E402
from x3d_arsenal.core import ArsenalError, evaluated_mesh  # noqa: E402

OUT = os.environ.get("ARSENAL_OUT") or tempfile.mkdtemp(prefix="arsenal_")


class Body(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        cls.high = body.mannequin()
        cls.low, cls.receipt = body.retopo(cls.high, faces=1800)
        cls.arm, cls.rigged = body.rig(cls.low, "Walker")
        cls.walked = body.walk(cls.arm)
        print("\n", cls.receipt, "\n", cls.rigged, "\n", cls.walked)

    def test_retopo(self):
        self.assertGreater(self.receipt["quads_share"], 0.99)
        area = np.sum([p.area for p in self.low.data.polygons])
        self.assertLess(
            self.receipt["worst_m"], np.sqrt(area / self.receipt["faces"])
        )  # never worse than one quad's edge
        self.assertLess(self.receipt["rms_m"], 0.004)
        self.assertLess(self.receipt["faces"] * 2, self.receipt["triangles_before"])

    def test_rig(self):
        self.assertLessEqual(self.rigged["max_influences"], 4)
        self.assertLess(self.rigged["weight_sum_error"], 1e-6)

    def test_walk(self):
        self.assertLess(self.walked["worst_foot_error_m"], 0.002)
        self.assertLess(self.walked["loop_gap"], 1e-4)
        soles = []
        for f in range(1, 34, 4):
            bpy.context.scene.frame_set(f)
            soles.append(evaluated_mesh(self.low).points[:, 2].min())
        self.assertLess(np.ptp(soles), 0.02)  # someone is always standing, nobody sinks

    def test_not_a_figure(self):
        bpy.ops.mesh.primitive_plane_add(location=(5, 0, 0))
        with self.assertRaises(ArsenalError):
            body.rig(bpy.context.object)
        bpy.data.objects.remove(bpy.context.object)

    @unittest.skipUnless(
        os.environ.get("X3D_EXPORTER"), "set X3D_EXPORTER to the x3d-blender-io source folder's parent"
    )
    def test_export(self):
        sys.path.insert(0, os.environ["X3D_EXPORTER"])
        import source as exporter

        exporter.register()
        self.high.hide_viewport = self.high.hide_render = True
        path = os.path.join(OUT, "walker.x3d")
        body.only(self.low, self.arm)
        self.assertEqual(
            bpy.ops.export_scene.x3d(filepath=path, x3d_version="X3D40", use_animation=True, use_selection=True),
            {"FINISHED"},
        )
        root = ET.parse(path).getroot()
        names = {j.get("name") for j in root.iter("HAnimJoint")} - {None}
        self.assertEqual(names, {j for _, _, j in body.JOINTS})
        turned = {r.get("toNode") for r in root.iter("ROUTE") if r.get("toField") in ("set_rotation", "rotation")}
        print(len(turned), "joints driven;", os.path.getsize(path) // 1024, "kB")
        self.assertGreaterEqual(len(turned), 12)


if __name__ == "__main__":
    unittest.main()

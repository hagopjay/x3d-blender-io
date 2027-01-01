# SPDX-FileCopyrightText: 2026 HagopJay
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Renderable Only: what Blender hides from renders (helpers, boolean cutters, mirror grounds) stays out of the file.

Skipped when ``bpy`` is not importable::

    cd tests && python -m unittest test_export_renderable_bpy
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET

try:
    import bpy
    HAVE_BPY = True
except Exception:  # pragma: no cover - plain Python
    HAVE_BPY = False

from test_roundtrip_bpy import _register_extension


@unittest.skipUnless(HAVE_BPY, "bpy not available")
class RenderableOnlyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="x3d_renderable_")
        _register_extension(self.tmp)
        bpy.ops.wm.read_factory_settings(use_empty=True)
        _register_extension(self.tmp)

    def _cube(self, name, parent=None, collection=None):
        bpy.ops.mesh.primitive_cube_add()
        cube = bpy.context.object
        cube.name = name
        cube.parent = parent
        if collection is not None:
            bpy.context.scene.collection.objects.unlink(cube)
            collection.objects.link(cube)
        return cube

    def _export(self, **options):
        self.out = os.path.join(self.tmp, "out.x3d")
        self.assertEqual(bpy.ops.export_scene.x3d(filepath=self.out, x3d_version="X3D40", **options), {"FINISHED"})
        root = ET.parse(self.out).getroot()
        return root, {t.get("DEF"): t for t in root.iter("Transform") if (t.get("DEF") or "").startswith("OB_")}

    def test_a_hidden_helper_is_left_out_and_said_so(self):
        self._cube("Shown")
        self._cube("Cutter").hide_render = True
        root, transforms = self._export(use_receipt=True)
        self.assertEqual(sorted(transforms), ["OB_Shown"])
        notes = " ".join(m.get("content") for m in root.iter("meta"))
        self.assertIn("Left out 1 object(s) hidden from renders: Cutter.", notes)
        with open(self.out + ".receipt.json", encoding="utf-8") as handle:
            entries = [(e["row"], e["locus"]["datablock"]) for e in json.load(handle)["entries"]]
        self.assertIn(("object:hide_render", "Cutter"), entries)
        self.assertEqual([row for row, name in entries if name == "Cutter"], ["object:hide_render"])

    def test_the_option_off_writes_it(self):
        self._cube("Shown")
        self._cube("Cutter").hide_render = True
        self.assertEqual(sorted(self._export(use_renderable=False)[1]), ["OB_Cutter", "OB_Shown"])

    def test_a_hidden_parent_keeps_its_place_but_not_its_mesh(self):
        ground = self._cube("Ground")
        ground.location, ground.hide_render = (3.0, 0.0, 0.0), True
        self._cube("Statue", parent=ground)
        _, transforms = self._export()
        self.assertEqual(sorted(transforms), ["OB_Ground", "OB_Statue"])
        self.assertEqual(transforms["OB_Ground"].get("translation").split()[0], "3.000000")
        self.assertIsNone(transforms["OB_Ground"].find("Shape"))
        self.assertIsNotNone(transforms["OB_Ground"].find("Transform[@DEF='OB_Statue']/Shape"))
        self.assertIsNone(transforms["OB_Ground"].get("visible"))
        # flat, the parent holds nothing
        self.assertEqual(sorted(self._export(use_hierarchy=False)[1]), ["OB_Statue"])

    def test_a_collection_disabled_in_renders_hides_its_objects(self):
        scene = bpy.context.scene
        helpers, inner = (bpy.data.collections.new(n) for n in ("Helpers", "Inner"))
        scene.collection.children.link(helpers)
        helpers.children.link(inner)
        self._cube("Guide", collection=inner)
        both = self._cube("Both", collection=inner)
        scene.collection.objects.link(both)          # also in a collection that renders
        helpers.hide_render = True
        self.assertEqual(sorted(self._export()[1]), ["OB_Both"])

    def test_a_collection_instance_skips_its_hidden_members(self):
        scene = bpy.context.scene
        library = bpy.data.collections.new("Library")
        for name, hidden in (("Part", False), ("PartHelper", True)):
            mesh = bpy.data.meshes.new(name)
            mesh.from_pydata([(0, 0, 0), (1, 0, 0), (0, 1, 0)], [], [(0, 1, 2)])
            obj = bpy.data.objects.new(name, mesh)
            obj.hide_render = hidden
            library.objects.link(obj)
        holder = bpy.data.objects.new("Holder", None)
        holder.instance_type, holder.instance_collection = "COLLECTION", library
        scene.collection.objects.link(holder)
        _, transforms = self._export()
        self.assertIn("OB_Library_Part", transforms)
        self.assertNotIn("OB_Library_PartHelper", transforms)

    def test_cameras_animated_visibility_and_trigger_targets_stay(self):
        scene = bpy.context.scene
        camera = bpy.data.objects.new("Cam", bpy.data.cameras.new("Cam"))
        scene.collection.objects.link(camera)
        camera.hide_render = True
        blinking = self._cube("Blinking")
        blinking.hide_render = True
        blinking.keyframe_insert("hide_render", frame=1)
        button, door = self._cube("Button"), self._cube("Door")
        button["x3d_trigger"], button["x3d_target"] = "click", "Door"
        door.hide_render = True
        root, transforms = self._export()
        self.assertLessEqual({"OB_Blinking", "OB_Button", "OB_Door"}, set(transforms))
        self.assertIsNotNone(root.find(".//Viewpoint"))


if __name__ == "__main__":
    unittest.main()

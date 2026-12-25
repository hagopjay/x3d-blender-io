# SPDX-License-Identifier: GPL-3.0-or-later
"""Native volumes: a density in Blender is written as VolumeData and read back as a density, voxel for voxel."""

import re
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import bpy
    from mathutils import Euler, Matrix, Vector
    HAVE_BPY = hasattr(bpy.types, "GeometryNodeCubeGridTopology")
except Exception:  # pragma: no cover - plain Python
    HAVE_BPY = False

HEAD = '<?xml version="1.0" encoding="UTF-8"?>\n<X3D profile="Full" version="4.0"><head/><Scene>\n'
PIXELS = '<VolumeData DEF="Cloud" dimensions="2 1 1"><PixelTexture3D containerField="voxels" image="1 2 2 1 0 85 170 255"/></VolumeData>'


@unittest.skipUnless(HAVE_BPY, "needs Blender 5.1 or later: 5.0 cannot make a grid from voxels")
class VolumeTests(unittest.TestCase):
    def setUp(self):
        from test_roundtrip_bpy import _register_extension
        self.tmp = tempfile.mkdtemp(prefix="x3d_volume_")
        _register_extension(self.tmp)
        self.clear()
        import io_scene_x3d.volume_bridge as bridge
        self.bridge = bridge
        self.field = np.random.default_rng(3).random((6, 9, 12), np.float32) * 0.003
        self.field[self.field < 0.0004] = 0
        self.field[0, 0, 0] = self.field[-1, -1, -1] = 0.002

    def clear(self):
        from test_roundtrip_bpy import _register_extension
        bpy.ops.wm.read_factory_settings(use_empty=True)
        _register_extension(self.tmp)

    def export(self, name="out.x3d", **options):
        out = Path(self.tmp, name)
        self.assertEqual(bpy.ops.export_scene.x3d(filepath=str(out), x3d_version="X3D40", use_selection=False, **options), {"FINISHED"})
        return out

    def trip(self, name="out.x3d"):
        out = self.export(name)
        self.clear()
        self.assertEqual(bpy.ops.import_scene.x3d(filepath=str(out)), {"FINISHED"})
        bpy.context.view_layer.update()
        return out

    def text(self, body):
        src = Path(self.tmp, "in.x3d")
        src.write_text(HEAD + body + "</Scene></X3D>\n", encoding="utf-8")
        self.assertEqual(bpy.ops.import_scene.x3d(filepath=str(src)), {"FINISHED"})
        bpy.context.view_layer.update()

    def read(self, obj):
        grid = self.bridge.main_grid(self.bridge.grids_of(obj))
        return grid, *self.bridge.read_grid(obj, grid)

    def volumes(self):
        return [o for o in bpy.data.objects if self.bridge.grids_of(o)]

    def corner(self, obj):
        """Where the first voxel's centre is in the world."""
        grid, _values, first, _background = self.read(obj)
        return obj.matrix_world @ self.bridge.grids_of(obj)[grid] @ Vector(first)

    def test_every_voxel_and_its_place_survive(self):
        o = self.bridge.build("Heat", self.field, (0.1, 0.2, 0.3), "heat")
        o.matrix_world = Matrix.LocRotScale((1, 2, 3), Euler((0.3, 0.5, 0.7)), (1, 2, 0.5))
        bpy.context.view_layer.update()
        before = self.corner(o)
        self.trip()
        (o,) = self.volumes()
        grid, values, _first, background = self.read(o)
        self.assertEqual((o.name, grid, background, len(bpy.data.objects)), ("Heat", "heat", 0.0, 1))
        self.assertEqual(values.tobytes(), self.field.tobytes())
        self.assertLess((self.corner(o) - before).length, 1e-5)

    def test_one_changed_voxel_is_seen(self):
        self.bridge.build("Heat", self.field, (1, 1, 1))
        self.trip()
        values = self.read(self.volumes()[0])[1].copy()
        self.assertTrue(np.array_equal(values, self.field))
        values[3, 4, 5] = np.nextafter(values[3, 4, 5], np.float32(1))
        self.assertFalse(np.array_equal(values, self.field))

    def test_the_second_file_is_the_first(self):
        self.bridge.build("Heat", self.field, (0.1, 0.1, 0.1))
        node = lambda p: ET.tostring(ET.parse(p).getroot().find(".//VolumeData"))  # noqa: E731
        first = self.trip("a.x3d")
        self.assertEqual(node(first), node(self.export("b.x3d")))

    def test_the_file_is_valid_and_declares_what_it_uses(self):
        self.bridge.build("Heat", self.field, (0.1, 0.1, 0.1))
        out = self.export()
        from test_node_board_batch_bpy import _valid
        structural, errors = _valid(out)
        self.assertTrue(structural.valid, structural.errors)
        # x3d-4.0.xsd lists no containerField for a transfer function, X3DUOM 4.0 and X_ITE need one: nothing else may be wrong
        self.assertEqual([e for e in errors or [] if "transferFunction" not in e], [])
        declared = {c.get("name"): c.get("level") for c in ET.parse(out).getroot().iter("component")}
        self.assertEqual((declared["VolumeRendering"], declared["Texturing3D"]), ("1", "2"))

    def test_a_volume_object_with_no_mesh_is_written(self):
        # an OpenVDB file is what a VOLUME object usually holds; the build's own geometry saved as one stands in for it
        made = self.bridge.build("Heat", self.field, (0.1, 0.2, 0.3))
        held = bpy.data.objects.new("Cloud", bpy.data.volumes.new("Cloud"))
        bpy.context.scene.collection.objects.link(held)
        tree, out = self.bridge._tree("borrow")
        source = self.bridge._node(tree, "GeometryNodeObjectInfo", {"Object": made}, transform_space="ORIGINAL")
        tree.links.new(self.bridge._out(source, "Geometry"), out.inputs[0])
        held.modifiers.new("borrow", "NODES").node_group = tree
        made.hide_viewport = False
        bpy.context.view_layer.update()
        self.trip()
        cloud = bpy.data.objects["Cloud"]
        self.assertEqual(self.read(cloud)[1].tobytes(), self.field.tobytes())

    def test_a_simulation_grid_off_its_origin_is_placed(self):
        """Volume Cube, a grid Blender makes itself: tall box away from the origin."""
        tree, out = self.bridge._tree("fog")
        cube = self.bridge._node(tree, "GeometryNodeVolumeCube", {"Density": 0.25, "Min": (1, 2, 3), "Max": (2, 4, 6), "Resolution X": 8, "Resolution Y": 9, "Resolution Z": 10})
        tree.links.new(self.bridge._out(cube), out.inputs[0])
        o = bpy.data.objects.new("Fog", bpy.data.meshes.new("Fog"))
        bpy.context.scene.collection.objects.link(o)
        o.modifiers.new("fog", "NODES").node_group = tree
        _grid, before, _f, _b = self.read(o)
        place = self.corner(o)
        self.trip()
        (o,) = self.volumes()
        self.assertEqual(self.read(o)[1].tobytes(), before.tobytes())
        self.assertLess((self.corner(o) - place).length, 1e-5)

    def test_children_shapes_and_the_volume_share_one_object(self):
        o = self.bridge.build("Heat", self.field, (0.1, 0.1, 0.1))
        bpy.ops.mesh.primitive_cube_add(location=(3, 0, 0))
        cube = bpy.context.object
        cube.parent = o
        self.trip()
        self.assertEqual(len(self.volumes()), 1)
        self.assertEqual(len([m for m in bpy.data.objects if m.type == "MESH" and len(m.data.polygons) == 6]), 1)

    def test_reading_a_grid_leaves_the_meshes_alone(self):
        """Reading a grid rebuilds Blender's evaluated data: done halfway through an export, it crashed one run in a few."""
        for i in range(6):
            bpy.ops.mesh.primitive_uv_sphere_add(segments=64, ring_count=32, location=(i, 0, 0))
            bpy.context.object.modifiers.new("Finer", "SUBSURF")
            self.bridge.build(f"Heat{i}", self.field * (i + 1), (0.1, 0.1, 0.1))
        for i in range(4):
            root = ET.parse(self.export(f"{i}.x3d")).getroot()
            self.assertEqual((len(root.findall(".//VolumeData")), len(root.findall(".//Shape"))), (6, 6))

    def test_copies_share_their_voxels(self):
        o = self.bridge.build("Heat", self.field, (0.1, 0.1, 0.1))
        for i in range(3):
            c = o.copy()
            c.location.x = i + 1
            bpy.context.scene.collection.objects.link(c)
        out = self.trip()
        text = out.read_text(encoding="utf-8")
        self.assertEqual((text.count("base64,"), len(re.findall(r"<VolumeData USE=", text))), (1, 3))
        self.assertEqual(len({o.data for o in self.volumes()}), 1)
        self.assertEqual(sorted(round(o.location.x) for o in self.volumes()), [0, 1, 2, 3])

    def test_the_look_comes_back(self):
        field = np.linspace(0, 1, 256)
        color = np.stack([field, field**2, 1 - field], 1)
        material = self.bridge.material_for("Fire", "heat", field * 0.0039, color, field * 30)
        self.bridge.build("Heat", self.field, (0.1, 0.1, 0.1), "heat", material=material)
        notes = []
        look = lambda o: self.bridge._look(o.material_slots[0].material, "heat", np.linspace(0, 0.003, 200), notes, "x")  # noqa: E731
        before = look(self.volumes()[0])
        self.trip()
        after = look(self.volumes()[0])
        self.assertLess(np.abs(before[0] - after[0]).max(), 0.03)
        self.assertLess(np.abs(before[1] - after[1]).max(), 0.6)
        self.assertEqual(notes, [])

    def test_a_look_that_needs_more_than_the_density_is_reported(self):
        o = self.bridge.build("Heat", self.field, (0.1, 0.1, 0.1))
        mat = bpy.data.materials.new("Noisy")
        tree = mat.node_tree
        noise, volume = tree.nodes.new("ShaderNodeTexNoise"), tree.nodes.new("ShaderNodeVolumePrincipled")
        out = next(n for n in tree.nodes if n.type == "OUTPUT_MATERIAL")
        tree.links.new(noise.outputs[0], volume.inputs["Density"])
        tree.links.new(volume.outputs[0], out.inputs["Volume"])
        o.data.materials.append(mat)
        self.assertIn("depends on more than the density", self.export().read_text(encoding="utf-8"))

    def test_metadata_rides_along(self):
        o = self.bridge.build("Heat", self.field, (0.1, 0.1, 0.1))
        o["x3d_metadata"] = {"node": "MetadataSet", "name": "data", "value": [{"node": "MetadataString", "name": "source", "value": '"measured"'}]}
        self.trip()
        found = ET.parse(self.export("b.x3d")).getroot().findall(".//VolumeData//MetadataString[@name='source']")
        self.assertEqual([m.get("value") for m in found], ['"measured"'])

    def test_pixel_voxels_become_a_volume(self):
        self.text(f'<Transform DEF="Box" translation="1 2 3">{PIXELS}</Transform>')
        (o,) = self.volumes()
        self.assertEqual((o.name, len(bpy.data.objects), o.get("x3d_carried")), ("Box", 1, None))
        np.testing.assert_allclose(self.read(o)[1].ravel(), [0, 1 / 3, 2 / 3, 1], atol=1e-7)

    def test_a_volume_at_the_top_of_the_scene(self):
        self.text(PIXELS)
        self.assertEqual([o.name for o in self.volumes()], ["Cloud"])

    def test_what_blender_has_no_node_for_is_still_carried(self):
        self.text('<Transform DEF="Box"><VolumeData dimensions="1 1 1"><CartoonVolumeStyle/><PixelTexture3D containerField="voxels" image="1 1 1 1 9"/></VolumeData></Transform>'
                  '<VolumeData dimensions="1 1 1"><ImageTexture3D containerField="voxels" url=\'"absent.nrrd"\'/></VolumeData>')
        self.assertEqual(self.volumes(), [])
        root = ET.parse(self.export()).getroot()
        self.assertEqual((len(root.findall(".//CartoonVolumeStyle")), len(root.findall(".//VolumeData"))), (1, 2))

    def test_two_volumes_in_one_transform(self):
        self.text(f'<Transform DEF="Box">{PIXELS}{PIXELS.replace("Cloud", "Rain")}</Transform>')
        self.assertEqual({o.parent.name for o in self.volumes()}, {"Box"})
        self.assertEqual(len(self.volumes()), 2)

    def test_an_animated_transform_moves_the_volume(self):
        self.text(f'<Transform DEF="Box">{PIXELS}</Transform><TimeSensor DEF="T" cycleInterval="2" loop="true"/>'
                  '<PositionInterpolator DEF="P" key="0 1" keyValue="0 0 0 4 0 0"/>'
                  '<ROUTE fromNode="T" fromField="fraction_changed" toNode="P" toField="set_fraction"/>'
                  '<ROUTE fromNode="P" fromField="value_changed" toNode="Box" toField="set_translation"/>')
        (o,) = self.volumes()
        self.assertIsNotNone(o.animation_data)

    def test_a_large_grid_is_averaged_and_says_so(self):
        big, self.bridge.BIGGEST = self.bridge.BIGGEST, 100
        try:
            self.bridge.build("Heat", self.field, (0.1, 0.1, 0.1))
            _m, _xml, report = self.bridge.describe(self.volumes()[0], notes := [])
        finally:
            self.bridge.BIGGEST = big
        self.assertEqual((report["averaged"], report["voxels"]), (2, [6, 5, 3]))
        self.assertIn("averaged", notes[0])


if __name__ == "__main__":
    unittest.main()

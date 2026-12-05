# SPDX-FileCopyrightText: 2026 HagopJay
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""X3D 4.0 export of meshes made by geometry nodes: their own materials and colour attributes.

A geometry-node tree can make a mesh on an object that has no material slots and no colour attributes of its own:
Set Material assigns a material inside the tree, and Store Named Attribute writes a colour attribute. Both live on the
*evaluated* object and mesh. The export read the original object's material slots (empty), so such a mesh left as an
unnamed grey PhysicalMaterial; and it read only the *active* colour attribute, which an evaluated mesh leaves unset, so
the colours were lost. Found by Blenderizer v2's referee (witnesses 1 and 1b) on its terrain, cloth and ribbon scenes.

Skipped when ``bpy`` is not importable::

    blender -b --python-exit-code 1 --python .github/scripts/run_tests_in_blender.py -- test_export_geometry_nodes_bpy
"""

from __future__ import annotations

import re
import tempfile
import unittest

try:
    import bpy
    HAVE_BPY = True
except Exception:  # pragma: no cover - plain Python
    HAVE_BPY = False

if HAVE_BPY:
    from test_roundtrip_bpy import _register_extension


def _material(name, rgb):
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    bsdf = next(n for n in m.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
    bsdf.inputs["Base Color"].default_value = (*rgb, 1.0)
    return m


def _gn_object(name, *, material=None, colour=None):
    """A grid made by geometry nodes on an object with an empty mesh: Set Material and/or Store Named Attribute "Color"."""
    ng = bpy.data.node_groups.new(name + "_GN", "GeometryNodeTree")
    ng.interface.new_socket("Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
    out = ng.nodes.new("NodeGroupOutput")
    grid = ng.nodes.new("GeometryNodeMeshGrid")
    grid.inputs["Vertices X"].default_value = 3
    grid.inputs["Vertices Y"].default_value = 3
    sock = grid.outputs["Mesh"]
    if material is not None:
        sm = ng.nodes.new("GeometryNodeSetMaterial")
        sm.inputs["Material"].default_value = material
        ng.links.new(sock, sm.inputs["Geometry"])
        sock = sm.outputs["Geometry"]
    if colour is not None:
        st = ng.nodes.new("GeometryNodeStoreNamedAttribute")
        st.data_type, st.domain = "FLOAT_COLOR", "POINT"
        st.inputs["Name"].default_value = "Color"
        st.inputs["Value"].default_value = (*colour, 1.0)
        ng.links.new(sock, st.inputs["Geometry"])
        sock = st.outputs["Geometry"]
    ng.links.new(sock, out.inputs["Geometry"])
    ob = bpy.data.objects.new(name, bpy.data.meshes.new(name))
    bpy.context.scene.collection.objects.link(ob)
    ob.modifiers.new("GN", "NODES").node_group = ng
    return ob


@unittest.skipUnless(HAVE_BPY, "needs bpy")
class GeometryNodesExport(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = tempfile.mkdtemp()
        _register_extension(self.tmp)

    def _export(self):
        path = self.tmp + "/out.x3d"
        self.assertEqual(bpy.ops.export_scene.x3d(filepath=path, x3d_version="X3D40"), {"FINISHED"})
        with open(path, encoding="utf-8") as f:
            return f.read()

    def test_set_material_inside_the_tree_is_exported(self):
        _gn_object("Terrain", material=_material("Meadow", (0.2, 0.4, 0.1)))
        text = self._export()
        self.assertRegex(text, r'<PhysicalMaterial DEF="MA_Meadow" baseColor="0\.2\d* 0\.4\d* 0\.1\d*"',
                         "the tree's material must reach the Shape, not a default grey")
        self.assertNotIn('baseColor="0.800000 0.800000 0.800000"', text)

    def test_colour_attribute_made_by_the_tree_is_exported(self):
        _gn_object("Ribbon", colour=(0.9, 0.1, 0.05))
        text = self._export()
        m = re.search(r'<ColorRGBA color="([^"]*)"', text) or re.search(r'<Color color="([^"]*)"', text)
        self.assertIsNotNone(m, "the tree's only colour attribute must be written as a Color node")
        first = [float(v) for v in m.group(1).split()[:3]]
        self.assertAlmostEqual(first[0], 0.9, places=3)
        self.assertAlmostEqual(first[1], 0.1, places=3)

    def test_plain_mesh_materials_and_active_colour_are_unchanged(self):
        # a mesh with no modifiers keeps the old path: its own slot material and its own active colour attribute
        me = bpy.data.meshes.new("Plain")
        me.from_pydata([(0, 0, 0), (1, 0, 0), (0, 1, 0)], [], [(0, 1, 2)])
        a = me.color_attributes.new("Paint", "FLOAT_COLOR", "POINT")
        for d in a.data:
            d.color = (0.0, 0.5, 1.0, 1.0)
        me.color_attributes.active_color_name = "Paint"
        me.materials.append(_material("Chalk", (0.7, 0.7, 0.6)))
        ob = bpy.data.objects.new("Plain", me)
        bpy.context.scene.collection.objects.link(ob)
        text = self._export()
        self.assertRegex(text, r'<PhysicalMaterial DEF="MA_Chalk"')
        self.assertRegex(text, r'<Color(RGBA)? color="0(\.0+)? 0\.5')


if __name__ == "__main__":
    unittest.main()

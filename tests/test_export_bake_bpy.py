# SPDX-FileCopyrightText: 2026 HagopJay
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Node Colors and Bake Sky (source/bake.py): what only Blender's nodes say, baked into pictures or point colours.

Skipped when ``bpy`` is not importable::

    cd tests && python -m unittest test_export_bake_bpy
"""

from __future__ import annotations

import os
import tempfile
import unittest
import xml.etree.ElementTree as ET

try:
    import bpy
    HAVE_BPY = True
except Exception:  # pragma: no cover - plain Python
    HAVE_BPY = False

from test_node_board_batch_bpy import _valid
from test_roundtrip_bpy import _register_extension

BLOCKS = ("scenes", "objects", "meshes", "materials", "images", "cameras", "worlds")


def _numbers(text, width):
    values = [float(v) for v in text.split()]
    return [tuple(values[i:i + width]) for i in range(0, len(values), width)]


@unittest.skipUnless(HAVE_BPY, "bpy not available")
class BakeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="x3d_bake_")
        _register_extension(self.tmp)
        bpy.ops.wm.read_factory_settings(use_empty=True)
        _register_extension(self.tmp)

    # -- scenes

    def _mesh(self, name="Ball", location=(0.0, 0.0, 0.0)):
        bpy.ops.mesh.primitive_uv_sphere_add(segments=16, ring_count=8, location=location)
        obj = bpy.context.object
        obj.name = obj.data.name = name
        return obj

    def _material(self, name):
        material = bpy.data.materials.new(name)
        if material.node_tree is None:
            material.use_nodes = True
        tree = material.node_tree
        return material, tree, next(n for n in tree.nodes if n.type == "BSDF_PRINCIPLED")

    def _halves(self, name="Halves", socket="Base Color"):
        """Red where the object's own x is above 0, blue below: nothing but nodes says so."""
        material, tree, bsdf = self._material(name)
        where, split, side, mix = (tree.nodes.new(kind) for kind in (
            "ShaderNodeTexCoord", "ShaderNodeSeparateXYZ", "ShaderNodeMath", "ShaderNodeValToRGB"))
        side.operation, side.inputs[1].default_value = "GREATER_THAN", 0.0
        mix.color_ramp.elements[0].color, mix.color_ramp.elements[1].color = (0, 0, 1, 1), (1, 0, 0, 1)
        tree.links.new(where.outputs["Object"], split.inputs[0])
        tree.links.new(split.outputs[0], side.inputs[0])
        tree.links.new(side.outputs[0], mix.inputs[0])
        tree.links.new(mix.outputs[0], bsdf.inputs[socket])
        return material

    def _count(self):
        return {name: len(getattr(bpy.data, name)) for name in BLOCKS}

    def _export(self, name="out.x3d", **options):
        before = self._count()
        out = os.path.join(self.tmp, name)
        options.setdefault("bake_size", 128)
        self.assertEqual(bpy.ops.export_scene.x3d(filepath=out, x3d_version="X3D40", **options), {"FINISHED"})
        self.assertEqual(self._count(), before, "the bake left something behind")
        structural, errors = _valid(out)
        self.assertTrue(structural.valid, structural.errors)
        self.assertEqual(errors or [], [], "does not validate against x3d-4.0.xsd")
        return ET.parse(out).getroot()

    def _pixels(self, url):
        image = bpy.data.images.load(os.path.join(self.tmp, url.strip('"')))
        try:
            (columns, rows), pixels, channels = image.size[:2], image.pixels[:], image.channels
            return lambda u, v: pixels[(min(int(v * rows), rows - 1) * columns + min(int(u * columns), columns - 1))
                                       * channels:][:3]
        finally:
            bpy.data.images.remove(image)

    def _check_halves(self, geometry, picture=None):
        """Every face of ``geometry`` that lies on one side of x = 0 shows that side's colour."""
        points = _numbers(geometry.find("Coordinate").get("point"), 3)
        uv = _numbers(geometry.find("TextureCoordinate").get("point"), 2) if picture else None
        colors = _numbers(geometry.find("ColorRGBA").get("color"), 4) if picture is None else None
        checked, face = 0, []
        for index in [int(v) for v in geometry.get("coordIndex").split()]:
            if index >= 0:
                face.append(index)
                continue
            xs = [points[i][0] for i in face]
            if min(xs) > 0.05 or max(xs) < -0.05:
                if picture:
                    red, _, blue = picture(*(sum(uv[i][k] for i in face) / len(face) for k in (0, 1)))
                else:
                    red, _, blue, _ = colors[face[0]]
                self.assertEqual((red > 0.8, blue > 0.8), (xs[0] > 0, xs[0] < 0), f"face at x {xs}")
                checked += 1
            face = []
        self.assertGreater(checked, 60)

    # -- node colours

    def test_off_by_default(self):
        self._mesh().data.materials.append(self._halves())
        root = self._export()
        self.assertIsNone(root.find(".//ImageTexture"))
        self.assertIsNone(root.find(".//ColorRGBA"))
        self.assertEqual([f for f in os.listdir(self.tmp) if f.endswith(".jpg")], [])

    def test_a_picture_per_mesh_shows_what_the_nodes_say(self):
        ball = self._mesh()
        ball.data.materials.append(self._halves())
        layers, slots = [layer.name for layer in ball.data.uv_layers], [m.name for m in ball.data.materials]
        root = self._export(node_colors="IMAGE", use_receipt=True)
        material = root.find(".//PhysicalMaterial")
        self.assertEqual(material.get("baseColor"), "1.000000 1.000000 1.000000")
        texture = material.find("ImageTexture")
        self.assertEqual((texture.get("containerField"), texture.get("url")), ("baseTexture", '"Ball_color.jpg"'))
        self._check_halves(root.find(".//IndexedFaceSet"), self._pixels(texture.get("url")))
        self.assertEqual(([layer.name for layer in ball.data.uv_layers], [m.name for m in ball.data.materials]), (layers, slots))
        self.assertIn("Node colours baked to pictures of 128 x 128: Halves.", [m.get("content") for m in root.iter("meta")])
        with open(os.path.join(self.tmp, "out.x3d.receipt.json"), encoding="utf-8") as handle:
            self.assertNotIn("principled:Base Color link", handle.read())

    def test_point_colours(self):
        self._mesh().data.materials.append(self._halves())
        root = self._export(node_colors="COLOR")
        self.assertIsNone(root.find(".//ImageTexture"))
        self._check_halves(root.find(".//IndexedFaceSet"))

    def test_nodes_that_make_one_colour_are_written_as_it(self):
        material, tree, bsdf = self._material("Plain")
        gamma = tree.nodes.new("ShaderNodeGamma")
        gamma.inputs[0].default_value, gamma.inputs[1].default_value = (0.5, 0.2, 0.9, 1.0), 2.0
        tree.links.new(gamma.outputs[0], bsdf.inputs["Base Color"])
        for name in ("One", "Two"):
            self._mesh(name).data.materials.append(material)
        for mode in ("IMAGE", "COLOR"):
            root = self._export(node_colors=mode)
            self.assertIsNone(root.find(".//ImageTexture"))
            self.assertIsNone(root.find(".//ColorRGBA"))
            defined = [m for m in root.iter("PhysicalMaterial")]
            self.assertEqual(len(defined), 1, "one look, one material")
            for got, want in zip(_numbers(defined[0].get("baseColor"), 3)[0], (0.25, 0.04, 0.81)):
                self.assertAlmostEqual(got, want, places=4)

    def test_a_colour_that_differs_per_object_is_baked_per_object(self):
        material, tree, bsdf = self._material("Badge")
        info = tree.nodes.new("ShaderNodeObjectInfo")
        tree.links.new(info.outputs["Color"], bsdf.inputs["Base Color"])
        first = self._mesh("First")
        first.data.materials.append(material)
        second = bpy.data.objects.new("Second", first.data)
        bpy.context.scene.collection.objects.link(second)
        first.color, second.color = (1.0, 0.0, 0.0, 1.0), (0.0, 1.0, 0.0, 1.0)
        root = self._export(node_colors="IMAGE")
        shown = {}
        for name in ("First", "Second"):
            shape = root.find(f".//Transform[@DEF='OB_{name}']/Shape")
            shown[name] = shape.find("Appearance/PhysicalMaterial").get("baseColor").split()[:2]
        self.assertEqual(shown, {"First": ["1.000000", "0.000000"], "Second": ["0.000000", "1.000000"]})

    def test_random_per_object_follows_the_objects_name(self):
        material, tree, bsdf = self._material("Lots")
        info = tree.nodes.new("ShaderNodeObjectInfo")
        tree.links.new(info.outputs["Random"], bsdf.inputs["Base Color"])
        first = self._mesh("First")
        first.data.materials.append(material)
        second = bpy.data.objects.new("Second", first.data)
        bpy.context.scene.collection.objects.link(second)

        def greys():
            root = self._export(node_colors="IMAGE")
            return [root.find(f".//Transform[@DEF='OB_{n}']/Shape/Appearance/PhysicalMaterial").get("baseColor")
                    for n in ("First", "Second")]
        one = greys()
        self.assertNotEqual(one[0], one[1])
        self.assertEqual(greys(), one)
        self.assertEqual(sorted(o.name for o in bpy.context.scene.objects), ["First", "Second"])

    def test_emission_keeps_its_hue_and_an_emission_shader_is_unlit(self):
        glow = self._halves("Glow", "Emission Color")
        next(n for n in glow.node_tree.nodes if n.type == "BSDF_PRINCIPLED").inputs["Emission Strength"].default_value = 5.0
        self._mesh("Lamp").data.materials.append(glow)
        material, tree, bsdf = self._material("Neon")
        neon = self._halves("Neon2")
        ramp = next(n for n in neon.node_tree.nodes if n.type == "VALTORGB")
        emission = neon.node_tree.nodes.new("ShaderNodeEmission")
        neon.node_tree.links.new(ramp.outputs[0], emission.inputs["Color"])
        neon.node_tree.links.new(emission.outputs[0], next(
            n for n in neon.node_tree.nodes if n.type == "OUTPUT_MATERIAL").inputs["Surface"])
        self._mesh("Tube").data.materials.append(neon)
        root = self._export(node_colors="IMAGE")
        lamp = root.find(".//Transform[@DEF='OB_Lamp']/Shape")
        texture = lamp.find("Appearance/PhysicalMaterial/ImageTexture")
        self.assertEqual((texture.get("containerField"), lamp.find("Appearance/PhysicalMaterial").get("emissiveColor")),
                         ("emissiveTexture", "1.000000 1.000000 1.000000"))
        self._check_halves(lamp.find("IndexedFaceSet"), self._pixels(texture.get("url")))
        tube = root.find(".//Transform[@DEF='OB_Tube']/Shape")
        self._check_halves(tube.find("IndexedFaceSet"),
                           self._pixels(tube.find("Appearance/UnlitMaterial/ImageTexture").get("url")))

    def test_other_slots_keep_their_uvs_and_their_colour(self):
        ball = self._mesh()
        plain, _, bsdf = self._material("Plain")
        bsdf.inputs["Base Color"].default_value = (0.1, 0.2, 0.3, 1.0)
        ball.data.materials.append(plain)
        before = _numbers(self._export().find(".//TextureCoordinate").get("point"), 2)
        ball.data.materials.append(self._halves())
        for polygon in ball.data.polygons:
            polygon.material_index = polygon.index % 2
        root = self._export(node_colors="IMAGE")
        shapes = root.findall(".//Transform[@DEF='OB_Ball']/Shape")
        looks = [(s.find("Appearance/PhysicalMaterial").get("baseColor").split()[0],
                  s.find(".//ImageTexture") is not None) for s in shapes]
        self.assertEqual(looks, [("0.100000", False), ("1.000000", True)])
        kept = _numbers(shapes[0].find("IndexedFaceSet/TextureCoordinate").get("point"), 2)
        self.assertLessEqual({tuple(round(v, 4) for v in uv) for uv in kept},
                             {tuple(round(v, 4) for v in uv) for uv in before})

    def test_modifiers_and_collection_instances(self):
        ball = self._mesh()
        ball.data.materials.append(self._halves())
        ball.modifiers.new("Fine", "SUBSURF").levels = 1
        library = bpy.data.collections.new("Library")
        bpy.context.scene.collection.objects.unlink(ball)
        library.objects.link(ball)
        holder = bpy.data.objects.new("Holder", None)
        holder.instance_type, holder.instance_collection = "COLLECTION", library
        bpy.context.scene.collection.objects.link(holder)
        root = self._export(node_colors="IMAGE", use_hierarchy=True)
        self.assertIsNotNone(root.find(".//Transform[@DEF='OB_Holder']//ImageTexture"))

    def test_a_mesh_that_geometry_nodes_instance(self):
        source = self._mesh("Seed")
        source.data.materials.append(self._halves())
        source.hide_render = True
        group = bpy.data.node_groups.new("Scatter", "GeometryNodeTree")
        group.interface.new_socket("Geometry", in_out="INPUT", socket_type="NodeSocketGeometry")
        group.interface.new_socket("Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
        entry, leave = group.nodes.new("NodeGroupInput"), group.nodes.new("NodeGroupOutput")
        info, scatter = group.nodes.new("GeometryNodeObjectInfo"), group.nodes.new("GeometryNodeInstanceOnPoints")
        info.inputs["Object"].default_value = source
        info.inputs["As Instance"].default_value = True
        group.links.new(entry.outputs[0], scatter.inputs["Points"])
        group.links.new(info.outputs["Geometry"], scatter.inputs["Instance"])
        group.links.new(scatter.outputs[0], leave.inputs[0])
        bpy.ops.mesh.primitive_plane_add(size=6.0)
        field = bpy.context.object
        field.name = "Field"
        field.modifiers.new("Scatter", "NODES").node_group = group
        root = self._export(node_colors="IMAGE")
        shapes = root.findall(".//Transform[@DEF='OB_Field']//Shape")
        self.assertEqual(len(shapes), 4)
        self._check_halves(shapes[0].find("IndexedFaceSet"),
                           self._pixels(shapes[0].find("Appearance/PhysicalMaterial/ImageTexture").get("url")))
        self.assertEqual(len([s for s in shapes if s.find("IndexedFaceSet").get("USE")]), 3)

    def test_a_skin_with_two_materials_points_at_its_own_texture_coordinates(self):
        ball = self._mesh()
        plain = self._material("Plain")[0]
        ball.data.materials.append(plain)
        ball.data.materials.append(self._halves())
        for polygon in ball.data.polygons:
            polygon.material_index = polygon.index % 2
        rig = bpy.data.objects.new("Rig", bpy.data.armatures.new("Rig"))
        bpy.context.scene.collection.objects.link(rig)
        bpy.context.view_layer.objects.active = rig
        bpy.ops.object.mode_set(mode="EDIT")
        rig.data.edit_bones.new("root").tail = (0.0, 0.0, 1.0)
        bpy.ops.object.mode_set(mode="OBJECT")
        ball.vertex_groups.new(name="root").add(range(len(ball.data.vertices)), 1.0, "REPLACE")
        ball.modifiers.new("Armature", "ARMATURE").object = rig
        root = self._export(node_colors="IMAGE")
        faces = root.findall(".//HAnimHumanoid/Shape/IndexedFaceSet")
        self.assertEqual(len(faces), 2)
        for face in faces:
            count = len(face.find("TextureCoordinate").get("point").split()) // 2
            index = [int(v) for v in (face.get("texCoordIndex") or face.get("coordIndex")).split()]
            self.assertLess(max(index), count)
            self.assertEqual(len(index), len(face.get("coordIndex").split()))
        self.assertIsNotNone(root.find(".//HAnimHumanoid/Shape/Appearance/PhysicalMaterial/ImageTexture"))

    # -- the sky

    def _sky(self):
        world = bpy.data.worlds.new("Sky")
        if world.node_tree is None:
            world.use_nodes = True
        bpy.context.scene.world = world
        tree = world.node_tree
        background = next((n for n in tree.nodes if n.type == "BACKGROUND"), None)
        where = tree.nodes.new("ShaderNodeTexCoord")
        tree.links.new(where.outputs["Generated"], background.inputs["Color"])       # the direction itself, as a colour
        return background

    def test_the_skys_six_pictures_face_the_right_way(self):
        self._sky()
        self._mesh()
        root = self._export(use_bake_sky=True, bake_size=64)
        background = root.find(".//Background")
        # Blender's +y is ahead (X3D -z), +x right, +z up; each colour is a direction, black where it is negative
        middle = {"frontUrl": (0, 1, 0), "backUrl": (0, 0, 0), "rightUrl": (1, 0, 0), "leftUrl": (0, 0, 0),
                  "topUrl": (0, 0, 1), "bottomUrl": (0, 0, 0)}
        for face, want in middle.items():
            pixel = self._pixels(background.get(face))
            self.assertEqual([round(v) for v in pixel(0.45, 0.45)], list(want), face)
        self.assertGreater(self._pixels(background.get("frontUrl"))(0.5, 0.97)[2], 0.7, "up is up")
        self.assertGreater(self._pixels(background.get("frontUrl"))(0.97, 0.5)[0], 0.7, "right is right")
        self.assertGreater(self._pixels(background.get("topUrl"))(0.5, 0.03)[1], 0.7, "the top's lower edge is ahead")
        self.assertGreater(self._pixels(background.get("bottomUrl"))(0.5, 0.97)[1], 0.7, "the bottom's upper edge is ahead")

    def test_a_plain_sky_and_an_unticked_box_bake_nothing(self):
        background = self._sky()
        self._mesh()
        self.assertIsNone(self._export().find(".//Background").get("frontUrl"))
        for link in list(background.inputs["Color"].links):
            background.id_data.links.remove(link)
        background.inputs["Color"].default_value = (0.1, 0.2, 0.3, 1.0)
        written = self._export(use_bake_sky=True).find(".//Background")
        self.assertIsNone(written.get("frontUrl"))
        self.assertEqual(written.get("skyColor"), "0.100000 0.200000 0.300000")


if __name__ == "__main__":
    unittest.main()

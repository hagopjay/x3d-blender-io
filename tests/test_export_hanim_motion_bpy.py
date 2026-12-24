# SPDX-FileCopyrightText: 2026 HagopJay
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Armatures written as dancing HAnim humanoids: HAnimMotion, shared skins, loops of their own (source/hanim_motion.py).

The check of the motion is independent of the code that writes it: the file's joint tree, centres and channels are put
together again here, and every bone must stand where Blender's own pose has it.

Skipped when ``bpy`` is not importable::

    cd tests && python -m unittest test_export_hanim_motion_bpy
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET

try:
    import bpy
    from mathutils import Matrix, Vector
    HAVE_BPY = True
except Exception:  # pragma: no cover - plain Python
    HAVE_BPY = False

from test_node_board_batch_bpy import _valid
from test_roundtrip_bpy import _register_extension

BONES = (("hips", None, (0, 0, 1.0), (0, 0.02, 1.2)), ("spine", "hips", (0, 0.02, 1.2), (0, 0, 1.6)),
         ("arm", "spine", (0.15, 0, 1.5), (0.45, 0.05, 1.4)), ("hand", "arm", (0.45, 0.05, 1.4), (0.6, 0.05, 1.45)))
TURNS = {"X": Vector((1, 0, 0)), "Y": Vector((0, 1, 0)), "Z": Vector((0, 0, 1))}


@unittest.skipUnless(HAVE_BPY, "bpy not available")
class HAnimMotionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="x3d_dance_")
        _register_extension(self.tmp)
        bpy.ops.wm.read_factory_settings(use_empty=True)
        _register_extension(self.tmp)
        scene = bpy.context.scene
        scene.render.fps, scene.render.fps_base = 24, 1.0
        scene.frame_start, scene.frame_end = 1, 25
        scene.frame_set(1)

    # -- a small dancer

    def _rig(self, name="Dancer"):
        rig = bpy.data.objects.new(name, bpy.data.armatures.new(name))
        bpy.context.scene.collection.objects.link(rig)
        bpy.context.view_layer.objects.active = rig
        bpy.ops.object.mode_set(mode="EDIT")
        for number, (bone, parent, head, tail) in enumerate(BONES):
            edit = rig.data.edit_bones.new(bone)
            edit.head, edit.tail, edit.roll = head, tail, 0.3 * number
            edit.parent = rig.data.edit_bones[parent] if parent else None
        bpy.ops.object.mode_set(mode="OBJECT")
        return rig

    def _skin(self, rig, mesh=None, colour=(1.0, 1.0, 1.0, 1.0)):
        if mesh is None:
            mesh = bpy.data.meshes.new("Body")
            points = [Vector(p) for _, _, head, tail in BONES for p in (head, tail, (head[0], head[1] + 0.1, head[2]))]
            mesh.from_pydata([tuple(p) for p in points], [], [(i, i + 1, i + 2) for i in range(0, len(points), 3)])
            mesh.materials.append(None)
        body = bpy.data.objects.new(f"{rig.name}_body", mesh)
        bpy.context.scene.collection.objects.link(body)
        body.parent = rig
        for number, (bone, *_rest) in enumerate(BONES):
            body.vertex_groups.new(name=bone).add([3 * number + i for i in range(3)], 1.0, "REPLACE")
        body.modifiers.new("Armature", "ARMATURE").object = rig
        material = bpy.data.materials.new(f"{rig.name}_cloth")
        if material.node_tree is None:
            material.use_nodes = True
        next(n for n in material.node_tree.nodes if n.type == "BSDF_PRINCIPLED").inputs["Base Color"].default_value = colour
        body.material_slots[0].link = "OBJECT"
        body.material_slots[0].material = material
        return body

    def _dance(self, rig, length=24, cyclic=True):
        """One loop of ``length`` frames that uses all three kinds of rotation, a travelling root and a whole turn."""
        action = bpy.data.actions.new(f"{rig.name}_groove")
        rig.animation_data_create().action = action
        bones = rig.pose.bones
        bones["hips"].rotation_mode, bones["arm"].rotation_mode, bones["hand"].rotation_mode = "XYZ", "ZYX", "AXIS_ANGLE"
        for i in range(0, length + 1, 4):
            phase, frame = 2.0 * math.pi * i / length, 1 + i
            bones["hips"].location = (0.1 * math.sin(phase), 0.05 * math.cos(phase), 0.0)
            bones["hips"].rotation_euler = (0.2 * math.sin(phase), phase, 0.1)
            bones["spine"].rotation_quaternion = Matrix.Rotation(0.5 * math.sin(phase), 3, Vector((1, 2, 0.5))).to_quaternion()
            bones["arm"].rotation_euler = (1.2 * math.cos(phase), 0.4, 1.5 * math.sin(phase))
            bones["hand"].rotation_axis_angle = (math.sin(phase), 0.0, 1.0, 1.0)
            for name, path in (("hips", "location"), ("hips", "rotation_euler"), ("spine", "rotation_quaternion"),
                               ("arm", "rotation_euler"), ("hand", "rotation_axis_angle")):
                bones[name].keyframe_insert(path, frame=frame)
        if cyclic:
            action.use_frame_range, action.use_cyclic = True, True
            action.frame_start, action.frame_end = 1, 1 + length
        return action

    def _export(self, name="out.x3d", **options):
        out = os.path.join(self.tmp, name)
        options = {"use_animation": True, "armature_animation": "MOTION", **options}
        self.assertEqual(bpy.ops.export_scene.x3d(filepath=out, x3d_version="X3D40", **options), {"FINISHED"})
        structural, errors = _valid(out)
        self.assertTrue(structural.valid, structural.errors)
        self.assertEqual(errors or [], [], "does not validate against x3d-4.0.xsd")
        return out, ET.parse(out).getroot()

    # -- the file, played

    @staticmethod
    def _play(humanoid, frame):
        """{joint name: matrix from the rest skin to the posed skin} of a humanoid at one frame of its HAnimMotion."""
        motion = humanoid.find("HAnimMotion")
        tokens, names = motion.get("channels").split(), motion.get("joints").split()
        groups, i = [], 0
        while i < len(tokens):
            count = int(tokens[i])
            groups.append(tokens[i + 1:i + 1 + count])
            i += 1 + count
        width = sum(map(len, groups))
        row = [float(v) for v in motion.get("values").split()[frame * width:(frame + 1) * width]]
        local = {}
        for name, channels in zip(names, groups):
            move, turn = Vector(), Matrix.Identity(4)
            for channel in channels:
                value = row.pop(0)
                if channel.endswith("position"):
                    move["XYZ".index(channel[0])] = value
                else:
                    turn = turn @ Matrix.Rotation(math.radians(value), 4, TURNS[channel[0]])
            local[name] = (move, turn)
        posed = {}

        def walk(joint, above):
            center = Vector(float(v) for v in joint.get("center").split())
            move, turn = local.get(joint.get("name"), (Vector(), Matrix.Identity(4)))
            here = posed[joint.get("name")] = above @ Matrix.Translation(move + center) @ turn @ Matrix.Translation(-center)
            for child in joint.findall("HAnimJoint"):
                walk(child, here)
        for joint in humanoid.findall("HAnimJoint"):
            if joint.get("containerField") == "skeleton":
                walk(joint, Matrix.Identity(4))
        return posed

    def _compare(self, rig, humanoid, frames):
        """Every bone's head, tail and a point beside it, from the file and from Blender."""
        scene = bpy.context.scene
        for index, frame in frames:
            scene.frame_set(frame)
            posed = self._play(humanoid, index)
            for bone in rig.data.bones:
                want = rig.pose.bones[bone.name].matrix @ bone.matrix_local.inverted()
                for point in (bone.head_local, bone.tail_local, bone.head_local + Vector((0.1, 0.2, 0.3))):
                    self.assertLess((posed[bone.name] @ point - want @ point).length, 5e-4, (bone.name, frame))

    def test_every_bone_stands_where_blender_has_it(self):
        rig = self._rig()
        self._skin(rig)
        self._dance(rig)
        _, root = self._export()
        humanoid = root.find(".//HAnimHumanoid")
        motion = humanoid.find("HAnimMotion")
        self.assertEqual((motion.get("loop"), motion.get("startFrame"), motion.get("endFrame"), motion.get("containerField")),
                         ("true", "0", "23", "motions"), "24 frames: the 25th is the first again")
        self.assertAlmostEqual(float(motion.get("frameDuration")), 1.0 / 24.0, places=6)
        self.assertEqual(motion.get("joints").split(), ["hips", "spine", "arm", "hand"])
        self.assertEqual(root.find(".//component[@name='HAnim']").get("level"), "2")
        self.assertEqual([r.get("toNode") for r in root.iter("ROUTE")], [], "not also interpolators")
        self._compare(rig, humanoid, [(i, 1 + i) for i in range(24)])

    def test_no_channel_jumps_between_two_frames(self):
        rig = self._rig()
        self._skin(rig)
        self._dance(rig, length=48)
        motion = self._export()[1].find(".//HAnimMotion")
        tokens = [t for t in motion.get("channels").split() if not t.isdigit()]
        values = [float(v) for v in motion.get("values").split()]
        rows = [values[i:i + len(tokens)] for i in range(0, len(values), len(tokens))]
        for before, after in zip(rows, rows[1:]):
            self.assertLess(max(abs(a - b) for a, b in zip(before, after)), 60.0)

    def test_what_curves_cannot_tell_goes_through_the_depsgraph(self):
        rig = self._rig()
        self._skin(rig)
        self._dance(rig, cyclic=False)
        plain = self._export("plain.x3d")[1].find(".//HAnimMotion")
        self.assertEqual(plain.get("endFrame"), "24", "not cyclic: the scene's 25 frames")
        limit = rig.pose.bones["arm"].constraints.new("LIMIT_ROTATION")
        limit.use_limit_x, limit.min_x, limit.max_x, limit.owner_space = True, -0.2, 0.2, "LOCAL"
        root = self._export("limited.x3d")[1]
        self.assertNotEqual(root.find(".//HAnimMotion").get("values"), plain.get("values"))
        self._compare(rig, root.find(".//HAnimHumanoid"), [(i, 1 + i) for i in range(0, 25, 3)])
        rig.pose.bones["arm"].constraints.remove(limit)
        track = rig.animation_data.nla_tracks.new()
        action, rig.animation_data.action = rig.animation_data.action, None
        track.strips.new("groove", 1, action)
        root = self._export("strip.x3d")[1]
        self._compare(rig, root.find(".//HAnimHumanoid"), [(i, 1 + i) for i in range(0, 25, 3)])

    def test_each_loop_keeps_its_own_length_and_its_place_in_it(self):
        for name, length in (("Quick", 12), ("Slow", 40)):
            rig = self._rig(name)
            self._skin(rig)
            self._dance(rig, length=length)
        scene = bpy.context.scene
        scene.frame_start, scene.frame_end = 9, 20
        root = self._export()[1]
        humanoids = {h.get("name"): h for h in root.iter("HAnimHumanoid") if h.get("name")}
        self.assertEqual({n: h.find("HAnimMotion").get("endFrame") for n, h in humanoids.items()}, {"Quick": "11", "Slow": "39"})
        self._compare(bpy.data.objects["Slow"], humanoids["Slow"], [(0, 9), (31, 40), (32, 1), (39, 8)])
        self._compare(bpy.data.objects["Quick"], humanoids["Quick"], [(0, 9), (3, 12), (4, 1), (11, 8)])

    def test_dancers_with_one_body_share_its_skin_and_keep_their_own_clothes_and_motion(self):
        first = self._rig("Ana")
        body = self._skin(first, colour=(1.0, 0.0, 0.0, 1.0))
        action = self._dance(first)
        second = bpy.data.objects.new("Ben", first.data)
        bpy.context.scene.collection.objects.link(second)
        second.location.x = 2.0
        bpy.context.view_layer.update()
        for bone in first.pose.bones:
            second.pose.bones[bone.name].rotation_mode = bone.rotation_mode
        second.animation_data_create().action = action
        if hasattr(second.animation_data, "action_slot"):
            second.animation_data.action_slot = first.animation_data.action_slot
        bpy.context.view_layer.update()
        self._skin(second, mesh=body.data, colour=(0.0, 0.0, 1.0, 1.0))
        root = self._export()[1]
        points = root.findall(".//HAnimHumanoid/Coordinate")
        self.assertEqual([(p.get("DEF") is not None, p.get("USE") is not None) for p in points], [(True, False), (False, True)])
        self.assertEqual(points[0].get("DEF"), points[1].get("USE"))
        faces = root.findall(".//HAnimHumanoid/Shape/IndexedFaceSet")
        self.assertEqual(faces[0].get("DEF"), faces[1].get("USE"))
        colours = [m.get("baseColor") for m in root.findall(".//HAnimHumanoid/Shape/Appearance/PhysicalMaterial")]
        self.assertEqual(colours, ["1.000000 0.000000 0.000000", "0.000000 0.000000 1.000000"])
        motions = root.findall(".//HAnimHumanoid/HAnimMotion")
        self.assertEqual(len({m.get("DEF") for m in motions}), 2, "a browser joins a motion to one humanoid")
        self.assertEqual(motions[0].get("values"), motions[1].get("values"))
        weights = [[j.get("skinCoordIndex") for j in h.iter("HAnimJoint") if j.get("DEF")] for h in root.iter("HAnimHumanoid")]
        self.assertEqual(weights[0], weights[1])
        self.assertIn("2 HAnimMotion(s) from 1 sampled movement(s), 24 frames",
                      " ".join(m.get("content") for m in root.iter("meta")))

    def test_interpolators_stay_the_default(self):
        rig = self._rig()
        self._skin(rig)
        self._dance(rig)
        root = self._export(armature_animation="INTERPOLATORS")[1]
        self.assertIsNone(root.find(".//HAnimMotion"))
        self.assertGreaterEqual(len(root.findall(".//OrientationInterpolator")), 4)

    def test_the_motion_comes_back_as_the_same_dance(self):
        rig = self._rig()
        self._skin(rig)
        self._dance(rig)
        path, root = self._export()
        want = self._play(root.find(".//HAnimHumanoid"), 7)
        bpy.ops.wm.read_factory_settings(use_empty=True)
        _register_extension(self.tmp)
        self.assertEqual(bpy.ops.import_scene.x3d(filepath=path), {"FINISHED"})
        rig = next(o for o in bpy.data.objects if o.type == "ARMATURE")
        self.assertEqual(json.loads(rig.animation_data.action["x3d_hanim_motion"])["unit"], "degree")
        scene = bpy.context.scene
        frame = scene.frame_start + 7.0 / 24.0 * scene.render.fps / scene.render.fps_base
        scene.frame_set(int(frame), subframe=frame % 1.0)
        for name, matrix in want.items():
            bone = rig.pose.bones[name]
            here = bone.matrix @ bone.bone.matrix_local.inverted()
            point = bone.bone.head_local + Vector((0.1, 0.2, 0.3))
            self.assertLess((here @ point - matrix @ point).length, 2e-3, name)

    def test_an_action_imported_as_radians_is_written_back_as_it_was(self):
        fixture = os.path.join(os.path.dirname(os.path.abspath(__file__)), "node_board", "gap_batch_11.x3d")
        self.assertEqual(bpy.ops.import_scene.x3d(filepath=fixture), {"FINISHED"})
        action = bpy.data.objects["Walker"].animation_data.action
        record = json.loads(action["x3d_hanim_motion"])
        values = [float(v) for v in record["values"].split()]
        # what 2.9 left in a .blend: the same curves, the numbers taken for radians, no unit
        channels = [c for c in record["fields"]["channels"].split() if not c.isdigit()]
        record["values"] = " ".join(repr(math.radians(v) if c.endswith("rotation") else v)
                                    for v, c in zip(values, channels * 3))
        del record["unit"]
        action["x3d_hanim_motion"] = json.dumps(record)
        written = self._export(use_animation=False)[1].find(".//HAnimMotion").get("values")
        self.assertEqual(written, record["values"])

    # -- objects with a loop of their own

    def test_a_cyclic_object_loops_on_its_own_clock_with_few_keys(self):
        bpy.ops.mesh.primitive_cube_add()
        wheel = bpy.context.object
        wheel.name = "Wheel"
        wheel.location.x = 3.0
        for frame, angle in ((1, 0.0), (91, 2.0 * math.pi)):
            wheel.rotation_euler = (0.0, 0.0, angle)
            wheel.keyframe_insert("rotation_euler", frame=frame)
        action = wheel.animation_data.action
        action.use_frame_range, action.use_cyclic = True, True
        action.frame_start, action.frame_end = 1, 91
        for curve in (action.fcurves if hasattr(action, "fcurves") and len(getattr(action, "fcurves")) else
                      action.layers[0].strips[0].channelbags[0].fcurves):
            for point in curve.keyframe_points:
                point.interpolation = "LINEAR"
        root = self._export()[1]
        full = root.find(".//OrientationInterpolator").get("key").split()
        self.assertEqual(len(full), 91)
        root = self._export(use_key_reduction=True)[1]
        timer = root.find(".//TimeSensor")
        self.assertAlmostEqual(float(timer.get("cycleInterval")), 90.0 / 24.0, places=5)
        turn = root.find(".//OrientationInterpolator")
        keys = [float(v) for v in turn.get("key").split()]
        self.assertLess(len(keys), 8)
        self.assertEqual((keys[0], keys[-1]), (0.0, 1.0))
        routes = {(r.get("fromNode"), r.get("toNode")) for r in root.iter("ROUTE")}
        self.assertEqual(routes, {(timer.get("DEF"), turn.get("DEF")), (turn.get("DEF"), "OB_Wheel")})
        # between two keys, the turn is where the wheel is
        from mathutils import Quaternion
        rows = [float(v) for v in turn.get("keyValue").split()]
        turns = [Quaternion(rows[i:i + 3], rows[i + 3]) for i in range(0, len(rows), 4)]
        up = Matrix(((1, 0, 0), (0, 0, 1), (0, -1, 0))).to_quaternion()        # Blender's axes to X3D's
        for k, (a, b) in enumerate(zip(keys, keys[1:])):
            for share in (0.25, 0.5, 0.8):
                angle = 2.0 * math.pi * (a + (b - a) * share)
                want = up @ Quaternion((0, 0, 1), angle)
                self.assertLess(turns[k].slerp(turns[k + 1], share).rotation_difference(want).angle % (2 * math.pi - 1e-3), 2e-3)


if __name__ == "__main__":
    unittest.main()

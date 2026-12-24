# SPDX-License-Identifier: GPL-3.0-or-later
"""Splats, scale, light, motion and volumes, each checked against an independent reader or with a failing control."""

import json
import os
import struct
import sys
import tempfile
import unittest

import bpy
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from x3d_arsenal import graph, light, motion, scale, splats, volume  # noqa: E402
from x3d_arsenal.core import ArsenalError, World  # noqa: E402

OUT = os.environ.get("ARSENAL_OUT") or tempfile.mkdtemp(prefix="arsenal_")


def fresh():
    bpy.ops.wm.read_factory_settings(use_empty=True)


def host(tree, name="Host"):
    obj = bpy.data.objects.new(name, bpy.data.meshes.new(name))
    bpy.context.scene.collection.objects.link(obj)
    obj.modifiers.new("Nodes", "NODES").node_group = tree
    bpy.context.view_layer.update()
    return obj


def random_splats(n=400, degree=3, seed=3):
    r = np.random.default_rng(seed)
    q = r.normal(size=(n, 4))
    return splats.Splats(
        r.uniform(-3, 3, (n, 3)),
        np.exp(r.uniform(-5, -1, (n, 3))),
        q / np.linalg.norm(q, axis=1, keepdims=True),
        r.uniform(0.05, 1, n),
        r.uniform(-0.6, 0.6, (n, (degree + 1) ** 2, 3)),
    )


def covariance(s):
    x, y, z, w = s.rotations.T
    r = np.stack(
        [
            1 - 2 * (y * y + z * z),
            2 * (x * y - z * w),
            2 * (x * z + y * w),
            2 * (x * y + z * w),
            1 - 2 * (x * x + z * z),
            2 * (y * z - x * w),
            2 * (x * z - y * w),
            2 * (y * z + x * w),
            1 - 2 * (x * x + y * y),
        ],
        1,
    ).reshape(-1, 3, 3)
    return np.einsum("nij,nj,nkj->nik", r, s.scales**2, r)


class SplatTests(unittest.TestCase):
    def setUp(self):
        fresh()

    def test_spz_read_back_by_blender(self):
        """Blender's own SPZ importer is the judge: positions, covariance, opacity, colour and every SH band."""
        s = random_splats()
        path = splats.write_spz(s, os.path.join(OUT, "random.spz"))
        bpy.ops.wm.spz_import(filepath=path)
        back = splats.read(bpy.context.object)
        self.assertEqual(len(back), len(s))
        self.assertLess(np.abs(back.positions - s.positions).max(), 2e-4)
        self.assertLess(
            (
                np.linalg.norm(covariance(back) - covariance(s), axis=(1, 2))
                / np.linalg.norm(covariance(s), axis=(1, 2))
            ).max(),
            0.09,
        )
        self.assertLess(np.abs(back.opacity - s.opacity).max(), 0.004)
        self.assertLess(np.abs(back.sh[:, 0] - s.sh[:, 0]).max(), 0.02)
        # SPZ keeps 4 bits above degree 1: half a step is 16 / 128 / 2. Measured in the file's own Y-up frame, where it
        # rounds.
        self.assertLess(np.abs(splats.to_yup(back).sh[:, 1:] - splats.to_yup(s).sh[:, 1:]).max(), 0.0626 + 0.004)

    def test_transform_turns_everything(self):
        """A turned splat must show direction R d exactly what it showed along d, and its ellipsoid must turn with
        it."""
        s, r = random_splats(50), np.linalg.qr(np.random.default_rng(5).normal(size=(3, 3)))[0]
        r = r * np.sign(np.linalg.det(r))
        m = np.eye(4)
        m[:3, :3] = r * 1.7
        t = splats.transform(s, m)
        d = np.random.default_rng(0).normal(size=(40, 3))
        d /= np.linalg.norm(d, axis=1, keepdims=True)
        see = lambda c, v: np.einsum("dk,nkc->ndc", splats.sh_basis(v, 3), c.sh)  # noqa: E731
        self.assertLess(np.abs(see(t, d @ r.T) - see(s, d)).max(), 1e-9)
        self.assertLess(np.abs(covariance(t) - 1.7**2 * r @ covariance(s) @ r.T).max(), 1e-9)
        self.assertGreater(
            np.abs(see(s, d @ r.T) - see(s, d)).max(), 0.1, "control: without the SH turn the colours are wrong"
        )

    def test_uneven_matrix_is_refused(self):
        with self.assertRaises(ArsenalError):
            splats.transform(random_splats(3), np.diag([1, 2, 1, 1]))

    def test_mesh_to_splats_lies_on_the_mesh(self):
        bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=5, radius=2)
        s = splats.from_mesh(bpy.context.object, 5000)
        self.assertLess(np.abs(np.linalg.norm(s.positions, axis=1) - 2).max(), 0.01)
        self.assertEqual(splats.write_cloud(s).data.type, "GAUSSIAN_SPLAT")


FIELD = {
    "name": "Field",
    "type": "GeometryNodeTree",
    "interface": [
        {"name": "Geometry", "in_out": "OUTPUT", "type": "NodeSocketGeometry"},
        {"name": "Side", "in_out": "INPUT", "type": "NodeSocketInt", "default_value": 100},
    ],
    "nodes": [
        {"id": "in", "type": "NodeGroupInput"},
        {"id": "out", "type": "NodeGroupOutput"},
        {"id": "grid", "type": "GeometryNodeMeshGrid", "inputs": {"Size X": 100, "Size Y": 100}},
        {"id": "noise", "type": "ShaderNodeTexNoise", "inputs": {"Scale": 0.08}},
        {
            "id": "rot",
            "type": "FunctionNodeRandomValue",
            "props": {"data_type": "FLOAT_VECTOR"},
            "inputs": {"Max": [0.3, 0.3, 6.28]},
        },
        {"id": "cube", "type": "GeometryNodeMeshCube", "inputs": {"Size": [0.6, 0.6, 0.6]}},
        {"id": "inst", "type": "GeometryNodeInstanceOnPoints"},
        {
            "id": "store",
            "type": "GeometryNodeStoreNamedAttribute",
            "props": {"data_type": "FLOAT_COLOR", "domain": "INSTANCE"},
            "inputs": {"Name": "Color"},
        },
    ],
    "links": [
        ["in", "Side", "grid", "Vertices X"],
        ["in", "Side", "grid", "Vertices Y"],
        ["grid", "Mesh", "inst", "Points"],
        ["cube", "Mesh", "inst", "Instance"],
        ["rot", 0, "inst", "Rotation"],
        ["noise", 0, "inst", "Scale"],
        ["inst", 0, "store", "Geometry"],
        ["noise", "Color", "store", "Value"],
        ["store", 0, "out", 0],
    ],
}


def read_glb(path):
    with open(path, "rb") as f:
        raw = f.read()
    n = struct.unpack("<I", raw[12:16])[0]
    return json.loads(raw[20 : 20 + n]), raw[28 + n :]


class ScaleTests(unittest.TestCase):
    def setUp(self):
        fresh()
        self.obj = host(graph.build(FIELD))
        self.cloud = scale.cloud(self.obj)

    def test_matrices_match_the_depsgraph(self):
        """The bulk read must equal Blender's own per-instance iterator."""
        dg = bpy.context.evaluated_depsgraph_get()
        slow = np.array([[*map(tuple, i.matrix_world)] for i in dg.object_instances if i.is_instance])
        self.assertEqual(slow.shape, (10000, 4, 4))
        a, b = (m[np.lexsort(np.round(m[:, :3, 3], 3).T)] for m in (slow, self.cloud.matrices))
        self.assertLess(np.abs(a - b).max(), 1e-5)

    def test_tiles_hold_every_instance(self):
        path, receipt = scale.write_tiles(self.cloud, os.path.join(OUT, "tiles_test"), tiles=4)
        self.assertEqual(receipt["instances"], 10000)
        total, seen = 0, []
        for f in sorted(os.listdir(os.path.join(OUT, "tiles_test", "tiles"))):
            if ".far." in f:
                continue
            doc, blob = read_glb(os.path.join(OUT, "tiles_test", "tiles", f))
            for n in doc["nodes"]:
                a = doc["accessors"][n["extensions"]["EXT_mesh_gpu_instancing"]["attributes"]["TRANSLATION"]]
                v = doc["bufferViews"][a["bufferView"]]
                seen.append(np.frombuffer(blob, "<f4", a["count"] * 3, v["byteOffset"]).reshape(-1, 3))
                total += a["count"]
        self.assertEqual(total, 10000)
        from x3d_arsenal.core import yup

        want, got = yup(self.cloud.matrices[:, :3, 3]), np.concatenate(seen)
        key = lambda p: p[np.lexsort(np.round(p, 2).T)]  # noqa: E731
        self.assertLess(np.abs(key(want) - key(got)).max(), 1e-4)

    def test_usd_read_by_pxr(self):
        try:
            from pxr import Usd, UsdGeom
        except ImportError:
            self.skipTest("usd-core is not installed")
        path = scale.write_usd(self.cloud, os.path.join(OUT, "field.usda"))
        stage = Usd.Stage.Open(path)
        inst = UsdGeom.PointInstancer(stage.GetPrimAtPath("/World/Instances"))
        got = np.array(inst.ComputeInstanceTransformsAtTime(Usd.TimeCode.Default(), Usd.TimeCode.Default()))
        self.assertLess(np.abs(got.transpose(0, 2, 1) - self.cloud.matrices).max(), 3e-3)


class MotionTests(unittest.TestCase):
    def setUp(self):
        fresh()
        bpy.context.scene.frame_end = 48

    def test_driven_shape_key_crosses(self):
        """The census listed this as dropped: a shape key moved by a driver."""
        bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=3)
        obj = bpy.context.object
        obj.shape_key_add(name="Basis")
        key = obj.shape_key_add(name="Puff")
        for d in key.data:
            d.co = d.co * 1.5
        key.driver_add("value").driver.expression = "0.5 - 0.5 * cos(frame * 0.13)"
        f = motion.deform(obj, tolerance=2e-3)
        self.assertGreater(f.receipt["travel_m"], 0.4)
        self.assertLessEqual(f.receipt["max_error_m"], 2e-3)
        self.assertLess(f.receipt["keys"], 48)
        World("Puff").add(f).save(os.path.join(OUT, "deform.x3d"))

    def test_changing_topology_goes_to_the_flipbook(self):
        for i, x in enumerate((-0.9, 0.9)):
            bpy.ops.object.metaball_add(type="BALL", radius=1, location=(x, 0, 0))
            ball = bpy.context.object
            ball.keyframe_insert("location", frame=1)
            ball.location.x = -x
            ball.keyframe_insert("location", frame=48)
        base = next(
            o
            for o in bpy.data.objects
            if o.evaluated_get(bpy.context.evaluated_depsgraph_get()).to_mesh()
            and len(o.evaluated_get(bpy.context.evaluated_depsgraph_get()).to_mesh().vertices)
        )
        with self.assertRaisesRegex(ArsenalError, "flipbook"):
            motion.deform(base)
        f = motion.flipbook(base, step=4)
        self.assertGreater(f.receipt["topologies"], 1)
        World("Meta").add(f).save(os.path.join(OUT, "flipbook.x3d"))


class VolumeTests(unittest.TestCase):
    def test_a_known_density(self):
        """Density = x: every sampled voxel must read its own X, which also proves the axis order."""
        fresh()
        obj = host(
            graph.build(
                {
                    "name": "Ramp",
                    "type": "GeometryNodeTree",
                    "interface": [{"name": "Geometry", "in_out": "OUTPUT", "type": "NodeSocketGeometry"}],
                    "nodes": [
                        {"id": "p", "type": "GeometryNodeInputPosition"},
                        {"id": "s", "type": "ShaderNodeSeparateXYZ"},
                        {"id": "m", "type": "ShaderNodeMath", "props": {"operation": "ADD"}, "inputs": {"1": 2.0}},
                        {
                            "id": "v",
                            "type": "GeometryNodeVolumeCube",
                            "inputs": {
                                "Min": [-1, -2, -0.5],
                                "Max": [1, 2, 0.5],
                                "Resolution X": 40,
                                "Resolution Y": 80,
                                "Resolution Z": 20,
                            },
                        },
                        {"id": "o", "type": "NodeGroupOutput"},
                    ],
                    "links": [["p", 0, "s", 0], ["s", 0, "m", 0], ["m", 0, "v", "Density"], ["v", 0, "o", 0]],
                }
            )
        )
        v, lo, hi = volume.voxels(obj, "density", 24, ((-0.9, -1.8, -0.4), (0.9, 1.8, 0.4)))
        x = lo[0] + (np.arange(v.shape[2]) + 0.5) * (hi[0] - lo[0]) / v.shape[2] + 2
        self.assertLess(np.abs(v - x).max(), 0.03)
        World("Ramp").add(volume.volume(obj, resolution=24)).save(os.path.join(OUT, "volume.x3d"))


class LightTests(unittest.TestCase):
    def test_procedural_material_becomes_images(self):
        """The census listed procedural texture as dropped. A metal is used because a DIFFUSE bake would lose it."""
        fresh()
        bpy.ops.mesh.primitive_uv_sphere_add()
        obj, m = bpy.context.object, bpy.data.materials.new("Marble")
        m.use_nodes = True
        bsdf, noise = (
            next(n for n in m.node_tree.nodes if n.type == "BSDF_PRINCIPLED"),
            m.node_tree.nodes.new("ShaderNodeTexNoise"),
        )
        m.node_tree.links.new(noise.outputs["Color"], bsdf.inputs["Base Color"])
        bsdf.inputs["Metallic"].default_value, bsdf.inputs["Roughness"].default_value = 1.0, 0.25
        obj.data.materials.append(m)
        baked, receipt = light.bake_material(obj, os.path.join(OUT, "bake"), size=256, samples=4)
        self.assertGreater(receipt["base_spread"], 0.03)
        orm = light._pixels(bpy.data.images[f"{baked.name}_orm"])
        lit = orm[..., 2] > 0.5
        self.assertAlmostEqual(float(np.median(orm[..., 1][lit])), 0.25, delta=0.01)
        self.assertGreater(lit.mean(), 0.4)

    def test_light_bake_has_a_shadow(self):
        fresh()
        bpy.ops.mesh.primitive_grid_add(x_subdivisions=40, y_subdivisions=40, size=6)
        floor = bpy.context.object
        bpy.ops.mesh.primitive_cube_add(size=1, location=(0, 0, 1))
        bpy.ops.object.light_add(type="SUN", location=(0, 0, 5))
        bpy.context.object.data.energy = 3
        light.bake_light(floor, samples=8)
        c = np.array([d.color[0] for d in floor.data.color_attributes["Light"].data])
        r = np.array([v.co.xy.length for v in floor.data.vertices])
        self.assertLess(c[r < 0.3].mean(), 0.35 * c[r > 2].mean())


if __name__ == "__main__":
    unittest.main(argv=["test_heavy"] + os.environ.get("ONLY", "").split(), verbosity=1)

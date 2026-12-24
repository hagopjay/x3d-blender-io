# SPDX-License-Identifier: GPL-3.0-or-later
"""Round-trips real, complex graphs. Blenderizer's scene builders are the corpus: set BLENDERIZER_ADDON to its
source/addon folder."""

import hashlib
import json
import os
import sys
import unittest

import bpy
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from x3d_arsenal import graph  # noqa: E402
from x3d_arsenal.core import ArsenalError  # noqa: E402

ADDON = os.environ.get("BLENDERIZER_ADDON", "")
NEEDS_SPLATS = {"G5", "G10", "G11"}  # these read capture files the repository does not ship
FIELDS = {
    "FLOAT_VECTOR": ("vector", 3),
    "FLOAT": ("value", 1),
    "INT": ("value", 1),
    "FLOAT_COLOR": ("color", 4),
    "BOOLEAN": ("value", 1),
    "QUATERNION": ("value", 4),
    "FLOAT4X4": ("value", 16),
}


def fingerprint(obj):
    """Every attribute of everything the tree produced, bit for bit."""
    geometry = obj.evaluated_get(bpy.context.evaluated_depsgraph_get()).evaluated_geometry()
    out = {}
    for kind, data in (
        ("mesh", geometry.mesh),
        ("points", geometry.pointcloud),
        ("curves", geometry.curves),
        ("instances", geometry.instances_pointcloud()),
    ):
        for a in data.attributes if data else ():
            if a.data_type in FIELDS and not a.name.startswith(
                (".select", ".uv_select")
            ):  # edit-mode state, not geometry
                key, width = FIELDS[a.data_type]
                values = np.empty(len(a.data) * width, np.float32)
                a.data.foreach_get(key, values)
                out[kind, a.name] = (len(a.data), hashlib.sha256(values.tobytes()).hexdigest())
    return out


@unittest.skipUnless(ADDON, "set BLENDERIZER_ADDON")
class RoundTrip(unittest.TestCase):
    def test_blenderizer_graphs(self):
        sys.path.insert(0, ADDON)
        from blenderizer_link import scenes

        trees = nodes = links = 0
        for sid in (f"G{i}" for i in range(1, 24)):
            if sid in NEEDS_SPLATS:
                continue
            bpy.ops.wm.read_factory_settings(use_empty=True)
            scenes.build(sid)
            for obj in list(bpy.data.objects):
                for m in list(obj.modifiers):
                    if m.type != "NODES" or not m.node_group:
                        continue
                    with self.subTest(scene=sid, object=obj.name):
                        before, original = fingerprint(obj), m.node_group
                        spec = json.loads(json.dumps(graph.read(original)))
                        m = graph.swap(m, graph.build(spec))
                        self.assertIsNot(m.node_group, original)
                        again = json.loads(json.dumps(graph.read(m.node_group)))
                        self.assertEqual(graph.signature(spec), graph.signature(again))
                        self.assertEqual(before, fingerprint(obj))
                        self.assertTrue(before)
                        trees, nodes, links = trees + 1, nodes + len(spec["nodes"]), links + len(spec["links"])
        print(f"\n{trees} graphs, {nodes} nodes, {links} links rebuilt from JSON")

    def test_a_changed_value_is_noticed(self):
        """Control: the comparison above must fail when one socket differs."""
        sys.path.insert(0, ADDON)
        from blenderizer_link import scenes

        bpy.ops.wm.read_factory_settings(use_empty=True)
        scenes.build("G3")
        obj = next(o for o in bpy.data.objects if any(m.type == "NODES" for m in o.modifiers))
        m = next(m for m in obj.modifiers if m.type == "NODES")
        before, spec = fingerprint(obj), json.loads(json.dumps(graph.read(m.node_group)))
        noise = next(n for n in spec["nodes"] if n["type"] == "ShaderNodeTexNoise")
        noise["inputs"]["Detail"] += 1.0
        graph.swap(m, graph.build(spec))
        self.assertNotEqual(before, fingerprint(obj))


class Refusals(unittest.TestCase):
    def refuse(self, spec, text):
        count = len(bpy.data.node_groups)
        with self.assertRaisesRegex(ArsenalError, text):
            graph.build(spec)
        self.assertEqual(count, len(bpy.data.node_groups), "a refused graph must leave nothing behind")

    def test_unknown_type(self):
        self.refuse(
            {"name": "x", "type": "GeometryNodeTree", "nodes": [{"id": "a", "type": "GeometryNodeNope"}]},
            "GeometryNodeNope",
        )

    def test_unknown_socket(self):
        self.refuse(
            {
                "name": "x",
                "type": "GeometryNodeTree",
                "nodes": [{"id": "a", "type": "GeometryNodeMeshCube", "inputs": {"Sise": 1}}],
            },
            "Sise",
        )

    def test_link_to_nothing(self):
        self.refuse(
            {
                "name": "x",
                "type": "GeometryNodeTree",
                "nodes": [{"id": "a", "type": "GeometryNodeMeshCube"}],
                "links": [["a", 0, "b", 0]],
            },
            "'b'",
        )


if __name__ == "__main__":
    unittest.main(argv=["test_graph"], verbosity=1)

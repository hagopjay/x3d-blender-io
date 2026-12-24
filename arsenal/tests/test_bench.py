# SPDX-License-Identifier: GPL-3.0-or-later
"""The workbench: the same operations for people and agents, atomic, with refusals that teach."""

import os
import sys
import unittest

import bpy

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from studio import bench  # noqa: E402
from x3d_arsenal import graph  # noqa: E402
from x3d_arsenal.core import ArsenalError  # noqa: E402

TOWN = [
    {"op": "add", "id": "lots", "type": "MeshGrid", "in": {"Size X": 100, "Size Y": 100}},
    {"op": "add", "id": "tower", "type": "MeshCube"},
    {"op": "add", "id": "place", "type": "InstanceOnPoints"},
    {"op": "link", "from": "lots.Mesh", "to": "place.Points"},
    {"op": "link", "from": "tower.Mesh", "to": "place.Instance"},
    {"op": "link", "from": "place.Instances", "to": "out.Geometry"},
    {
        "op": "param",
        "name": "Blocks",
        "to": ["lots.Vertices X", "lots.Vertices Y"],
        "min": 2,
        "max": 400,
        "value": 50,
        "type": "INT",
    },
]


class BenchTests(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.b = bench.Bench()

    def refused(self, ops, *words):
        before, revision = graph.signature(graph.read(self.b.tree)), self.b.revision
        with self.assertRaises(ArsenalError) as e:
            self.b.apply(ops)
        self.assertEqual(
            (graph.signature(graph.read(self.b.tree)), self.b.revision), (before, revision)
        )  # nothing changed
        self.assertEqual(len(bpy.data.node_groups), 1)
        for w in words:
            self.assertIn(w, str(e.exception))

    def test_build_and_measure(self):
        self.b.apply(TOWN)
        m = self.b.measure()
        self.assertEqual((m["instances"], m["unique_triangles"], m["drawn_triangles"]), (2500, 12, 30000))
        self.assertEqual((m["low"], m["high"]), ([-50.5, -50.5, -0.5], [50.5, 50.5, 0.5]))
        self.b.values({"Blocks": 10})
        self.assertEqual(self.b.measure()["instances"], 100)
        self.b.values({"Blocks": 9999})
        self.assertEqual(self.b.measure()["instances"], 160000)  # held to its range
        self.b.apply([{"op": "set", "id": "tower", "in": {"Size": [1, 1, 3]}}])
        self.assertEqual(self.b.params()[0]["value"], 400)  # edits keep the settings
        self.assertEqual(self.b.measure()["overlap"], 1.0)

    def test_refusals_teach_and_change_nothing(self):
        self.b.apply(TOWN)
        self.refused([{"op": "add", "id": "x", "type": "MeshCubes"}], "did you mean", "MeshCube")
        self.refused(
            [
                {"op": "set", "id": "tower", "in": {"Size": [1, 1, 9]}},
                {"op": "link", "from": "tower.Mash", "to": "place.Instance"},
            ],
            "operation 1",
            "Mesh",
        )
        self.refused([{"op": "set", "id": "towr"}], "tower")
        self.refused([{"op": "link", "from": "place.Instances", "to": "lots.Size X"}], "cannot drive")
        self.refused([{"op": "link", "from": "place.Instances", "to": "place.Points"}], "loop")
        self.refused([{"op": "set", "id": "lots", "in": {"Size X": float("nan")}}], "finite")
        self.refused([{"op": "set", "id": "lots", "in": {"Vertices X": 3}}], "driven by a wire")
        self.refused([{"op": "remove", "id": "out"}], "stay")
        self.refused([{"op": "run", "code": "import os"}], "'op' must be one of")
        self.refused("nonsense", "list")

    def test_catalogue(self):
        c = bench.catalogue()
        self.assertGreater(len(c.cards), 300)
        self.assertIn("InstanceOnPoints", c.search("instance points"))
        self.assertIn("ADD", c.cards["Math"]["props"]["operation"])
        print("\n", len(c.cards), "node types")


if __name__ == "__main__":
    unittest.main()

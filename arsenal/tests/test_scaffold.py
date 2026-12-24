# SPDX-License-Identifier: GPL-3.0-or-later
"""Real X3D files through Blender's node editor and back. X3D_CORPUS is a colon-separated list of folders."""

import glob
import os
import sys
import unittest
import xml.etree.ElementTree as ET

import bpy

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from x3d_arsenal import scaffold  # noqa: E402
from x3d_arsenal.core import ArsenalError  # noqa: E402

LIMIT = 400_000


def same(a, b, path=""):
    """First difference between two elements, ignoring whitespace between tags and a containerField that states the
    default."""
    if a.tag != b.tag:
        return f"{path}: {a.tag} became {b.tag}"
    strip = lambda e: {
        k: v
        for k, v in e.attrib.items()
        if not (k == "containerField" and v == scaffold.NODES.get(e.tag, {}).get("container"))
    }  # noqa: E731
    if strip(a) != strip(b):
        return f"{path}/{a.tag}: {str(strip(a))[:120]} became {str(strip(b))[:120]}"
    if (a.text or "").strip() != (b.text or "").strip():
        return f"{path}/{a.tag}: text changed"
    if len(a) != len(b):
        return f"{path}/{a.tag}: {len(a)} children became {len(b)}; lost {[(c.tag, c.attrib) for c in a if ET.tostring(c).strip() not in [ET.tostring(d).strip() for d in b]][:2]}"
    return next((d for x, y in zip(a, b) if (d := same(x, y, f"{path}/{a.tag}"))), None)


class Corpus(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("X3D_CORPUS"), "set X3D_CORPUS")
    def test_round_trip(self):
        files = sorted(
            {f for d in os.environ["X3D_CORPUS"].split(":") for f in glob.glob(d + "/**/*.x3d", recursive=True)}
        )
        done = nodes = routes = 0
        kinds, skipped, bad = set(), {}, []
        for f in files:
            if os.path.getsize(f) > LIMIT:
                skipped["over 400 kB"] = skipped.get("over 400 kB", 0) + 1
                continue
            with open(f, encoding="utf-8", errors="replace") as handle:
                text = handle.read()
            try:
                before = ET.fromstring(text)
            except ET.ParseError:
                skipped["not XML"] = skipped.get("not XML", 0) + 1
                continue
            if before.tag != "X3D" or before.find("Scene") is None or len(list(before.iter())) > 900:
                skipped["not a scene, or over 900 elements"] = skipped.get("not a scene, or over 900 elements", 0) + 1
                continue
            try:
                tree = scaffold.from_xml(text)
                after = ET.fromstring(scaffold.to_xml(tree))
            except ArsenalError as e:
                bad.append((os.path.basename(f), f"refused: {e}"))
                continue
            finally:
                for t in list(bpy.data.node_groups):
                    bpy.data.node_groups.remove(t)
            hoist = lambda r: (
                r.find("Scene").extend(x := [c for c in r.find("Scene") if c.tag == "ROUTE"]),
                [r.find("Scene").remove(c) for c in x],
            )  # noqa: E731
            hoist(before)  # top-level ROUTEs may stand anywhere; the tree writes them last
            hoist(after)
            difference = same(before, after)
            if difference:
                bad.append((os.path.basename(f), difference))
                continue
            done += 1
            for e in before.iter():
                nodes += e.tag in scaffold.NODES
                routes += e.tag == "ROUTE"
                kinds |= {e.tag} & set(scaffold.NODES)
        print(
            f"\n{done} files identical, {len(bad)} not, skipped {skipped}; {nodes} nodes of {len(kinds)} types, {routes} ROUTEs"
        )
        for b in bad[:12]:
            print("  ", *b)
        if bad and os.environ.get("X3D_MCP"):  # a file the official schema rejects may be refused here too
            sys.path.insert(0, os.environ["X3D_MCP"])
            from x3d_mcp.validation.validate import validate_xml

            texts = {os.path.basename(f): f for f in files}
            bad = [b for b in bad if validate_xml(open(texts[b[0]], encoding="utf-8").read())["valid"]]
        self.assertEqual(bad, [])
        self.assertGreater(done, 0)


class Editor(unittest.TestCase):
    def setUp(self):
        scaffold.register()
        self.tree = bpy.data.node_groups.new("New", scaffold.TREE)

    def test_every_type_can_be_made(self):
        for name in scaffold.NODES:
            self.assertTrue(self.tree.nodes.new(f"X3DN_{name}").outputs)
        self.assertEqual(len(self.tree.nodes), 267)

    def wire(self, a, out, b, into):
        for node, end in ((a, out), (b, into)):
            if node.x3d and ":" in end:
                node.expose(end.split(":")[1])
        self.tree.links.new(
            next(s for s in a.outputs if s.identifier == out), next(s for s in b.inputs if s.identifier == into)
        )
        self.tree.update()

    def test_a_scene_from_nothing(self):
        new = self.tree.nodes.new
        scene, t, shape, box, clock, turn = (
            new("X3DN_" + n) for n in ("_Scene", "Transform", "Shape", "Box", "TimeSensor", "OrientationInterpolator")
        )
        clock.set_value("loop", "true")
        self.wire(box, "node", shape, "node:geometry")
        self.wire(shape, "node", t, "node:children")
        for n in (t, clock, turn):
            self.wire(n, "node", scene, "node:children")
        self.wire(clock, "out:fraction_changed", turn, "in:set_fraction")
        self.wire(turn, "out:value_changed", t, "in:rotation")
        text = scaffold.to_xml(self.tree)
        self.assertEqual(text.count("<ROUTE"), 2)
        with self.assertRaises(ArsenalError):
            box.set_value("radius", "2")

    def test_illegal_wires_are_removed(self):
        new = self.tree.nodes.new
        shape, box, clock, t = (new("X3DN_" + n) for n in ("Shape", "Box", "TimeSensor", "Transform"))
        self.wire(box, "node", shape, "node:appearance")
        self.wire(clock, "out:isActive", t, "in:translation")
        self.wire(clock, "node", t, "in:translation")
        self.assertEqual(len(self.tree.links), 0)
        self.wire(box, "node", shape, "node:geometry")
        self.assertEqual(len(self.tree.links), 1, "control: a legal wire stays")

    def test_use(self):
        new = self.tree.nodes.new
        scene, a, b, shape = (new("X3DN_" + n) for n in ("_Scene", "Transform", "Transform", "Shape"))
        for n in (a, b):
            self.wire(shape, "node", n, "node:children")
            self.wire(n, "node", scene, "node:children")
        text = scaffold.to_xml(self.tree)
        self.assertEqual((text.count('DEF="Shape"'), text.count('USE="Shape"')), (1, 1))


if __name__ == "__main__":
    unittest.main(argv=["test_scaffold"], verbosity=1)

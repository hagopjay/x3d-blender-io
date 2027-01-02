# SPDX-FileCopyrightText: 2027 HagopJay
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Defects the nightly chaos run of 1 January 2027 (seed 39) found, kept fixed.

* a material whose name fills Blender's limit (63 bytes before 5.0, 255 since) lost the "_lines" or "_colour" the
  import adds, clashed with its source and got another name on every round trip;
* a file nested 20,000 elements deep took over a minute to import, 40,000 ran out of memory: refused while it is read.

Skipped when ``bpy`` is not importable::

    cd tests && python -m unittest test_chaos_round5_bpy
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path

try:
    import bpy  # noqa: F401
    HAVE_BPY = True
except Exception:  # pragma: no cover - plain Python
    HAVE_BPY = False

from test_roundtrip_bpy import _register_extension

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "source"))

LINES = ("<IndexedLineSet coordIndex='0 1 -1'><Coordinate point='0 0 0 1 0 0'/></IndexedLineSet>")
FACES = ("<IndexedFaceSet coordIndex='0 1 2 -1'><Coordinate point='0 0 0 1 0 0 1 1 0'/><Color color='1 0 0 0 1 0 0 0 1'/>"
         "</IndexedFaceSet>")


def _x3d(body: str) -> str:
    return ("<?xml version='1.0' encoding='UTF-8'?>\n<X3D profile='Full' version='4.0'><Scene>"
            f"{body}</Scene></X3D>\n")


@unittest.skipUnless(HAVE_BPY, "bpy is not available")
class ChaosRound5(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="x3d_chaos5_")
        _register_extension(cls.tmp)

    def _import(self, path):
        import bpy
        bpy.ops.wm.read_factory_settings(use_empty=True)
        return bpy.ops.import_scene.x3d(filepath=path)

    def _material_defs(self, path):
        return sorted(re.findall(r'(?:Material|Appearance) DEF="([^"]*)"', Path(path).read_text(encoding="utf-8")))

    def test_a_name_at_the_limit_is_the_same_after_every_round_trip(self):
        import bpy
        limit = 255 if bpy.app.version >= (5, 0, 0) else 63
        for geometry, material in ((LINES, "UnlitMaterial"), (FACES, "PhysicalMaterial"), (FACES, "UnlitMaterial")):
            for length in (limit - 8, limit - 3, limit, limit + 20):
                with self.subTest(material=material, lines=geometry is LINES, length=length):
                    path = os.path.join(self.tmp, "name0.x3d")
                    shape = (f"<Shape><Appearance><{material} DEF='MA_{'x' * length}'/></Appearance>{geometry}</Shape>")
                    Path(path).write_text(_x3d(shape), encoding="utf-8")
                    seen = []
                    for trip in range(1, 5):
                        self.assertEqual(self._import(path), {"FINISHED"})
                        path = os.path.join(self.tmp, f"name{trip}.x3d")
                        self.assertEqual(bpy.ops.export_scene.x3d(filepath=path), {"FINISHED"})
                        seen.append(self._material_defs(path))
                    self.assertTrue(seen[0])
                    self.assertEqual(seen[1:], seen[:-1])

    def test_two_shapes_of_one_long_named_appearance_share_one_line_material(self):
        import bpy
        limit = 255 if bpy.app.version >= (5, 0, 0) else 63
        name = "x" * (limit - 6) + "_lines"
        path = os.path.join(self.tmp, "shared.x3d")
        Path(path).write_text(_x3d(
            f"<Shape><Appearance DEF='A'><UnlitMaterial DEF='MA_{name}'/></Appearance>{LINES}</Shape>"
            f"<Shape><Appearance USE='A'/>{LINES}</Shape>"), encoding="utf-8")
        self.assertEqual(self._import(path), {"FINISHED"})
        used = {slot.material.name for ob in bpy.data.objects for slot in ob.material_slots}
        self.assertEqual(len(used), 1, used)
        self.assertTrue(used.pop().endswith("_lines"))

    def test_a_file_nested_too_deeply_is_refused_as_it_is_read(self):
        for depth, want in ((1000, {"FINISHED"}), (20000, {"CANCELLED"})):
            path = os.path.join(self.tmp, f"deep{depth}.x3d")
            Path(path).write_text(_x3d("<Group>" * depth + f"<Shape>{LINES}</Shape>" + "</Group>" * depth),
                                  encoding="utf-8")
            start = time.monotonic()
            self.assertEqual(self._import(path), want)
            self.assertLess(time.monotonic() - start, 20)


if __name__ == "__main__":
    unittest.main()

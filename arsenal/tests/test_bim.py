# SPDX-License-Identifier: GPL-3.0-or-later
"""A small house goes IFC, X3D, IFC and is the same house. Then it is tampered with, one way at a time."""

import os
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from x3d_arsenal import bim  # noqa: E402
from x3d_arsenal.core import ArsenalError  # noqa: E402

try:
    import ifcopenshell
    import ifcopenshell.util.element
except ImportError:
    ifcopenshell = None
OUT = os.environ.get("ARSENAL_OUT") or tempfile.mkdtemp(prefix="arsenal_")


def house(path, at=(0, 0, 0)):
    """Three walls and a slab on two storeys, as extrusions, one with a property set."""
    f = ifcopenshell.file(schema="IFC4")
    make, new = f.create_entity, ifcopenshell.guid.new
    point = lambda *p: make("IfcCartesianPoint", tuple(map(float, p)))  # noqa: E731
    axes = lambda *p: make("IfcAxis2Placement3D", point(*p))  # noqa: E731
    context = make("IfcGeometricRepresentationContext", None, "Model", 3, 1e-5, axes(0, 0, 0))
    units = make("IfcUnitAssignment", [make("IfcSIUnit", None, "LENGTHUNIT", None, "METRE")])
    project = make("IfcProject", new(), None, "House", RepresentationContexts=[context], UnitsInContext=units)
    floors = [
        make("IfcBuildingStorey", new(), None, n, ObjectPlacement=make("IfcLocalPlacement", None, axes(0, 0, 0)))
        for n in ("Ground", "First")
    ]
    make("IfcRelAggregates", new(), None, None, None, project, floors)
    for floor, items in zip(
        floors,
        (
            [("IfcWall", 0, 0, 0, 4, 0.2, 2.5), ("IfcWall", 0, 3, 0, 4, 0.2, 2.5)],
            [("IfcSlab", 0, 0, 2.5, 4, 3.2, 0.2), ("IfcWall", 0, 0, 2.7, 4, 0.2, 2.5)],
        ),
    ):
        made = []
        for k, (kind, x, y, z, a, b, h) in enumerate(items):
            outline = make(
                "IfcRectangleProfileDef", "AREA", None, make("IfcAxis2Placement2D", point(0, 0)), a + 1 / 3, b
            )
            solid = make("IfcExtrudedAreaSolid", outline, axes(0, 0, 0), make("IfcDirection", (0.0, 0.0, 1.0)), h)
            shape = make(
                "IfcProductDefinitionShape",
                None,
                None,
                [make("IfcShapeRepresentation", context, "Body", "SweptSolid", [solid])],
            )
            place = make("IfcLocalPlacement", None, axes(x + at[0], y + at[1], z + at[2]))
            made.append(make(kind, new(), None, f'{floor.Name} "{k}"', ObjectPlacement=place, Representation=shape))
        make("IfcRelContainedInSpatialStructure", new(), None, None, None, made, floor)
        make(
            "IfcRelDefinesByProperties",
            new(),
            None,
            None,
            None,
            made[:1],
            make(
                "IfcPropertySet",
                new(),
                None,
                "Pset_Test",
                None,
                [make("IfcPropertySingleValue", "FireRating", None, make("IfcLabel", "REI 60"))],
            ),
        )
    f.write(path)
    return f


@unittest.skipIf(ifcopenshell is None, "needs ifcopenshell")
class Bim(unittest.TestCase):
    def test_round_trip(self):
        a, x, b = (os.path.join(OUT, n) for n in ("house.ifc", "house.x3d", "again.ifc"))
        first = house(a)
        r = bim.carry(a, x)
        self.assertEqual((r["elements"], r["storeys"], r["triangles"]), (4, 2, 48))
        self.assertEqual(bim.check(x, r["receipts"]), [])
        self.assertEqual(bim.check(x, r["receipts"], np.float32), [])
        bim.back(x, b)
        second = ifcopenshell.open(b)
        for e in first.by_type("IfcElement"):
            twin = second.by_guid(e.GlobalId)
            self.assertEqual((twin.is_a(), twin.Name), (e.is_a(), e.Name))
        rated = [
            ifcopenshell.util.element.get_psets(e).get("Pset_Test", {}).get("FireRating")
            for e in second.by_type("IfcElement")
        ]
        self.assertEqual(rated.count("REI 60"), 2)
        self.assertEqual(bim.carry(b, os.path.join(OUT, "again.x3d"))["receipts"], r["receipts"])

    def test_on_a_national_grid(self):
        a, x, b = (os.path.join(OUT, n) for n in ("far.ifc", "far.x3d", "far_again.ifc"))
        house(a, (553000, 4120000, 640))
        r = bim.carry(a, x)
        self.assertNotEqual(r["origin"], [0, 0, 0])
        self.assertEqual(bim.check(x, r["receipts"], np.float32), [])
        bim.back(x, b)
        self.assertEqual(bim.carry(b, x)["receipts"], r["receipts"])

    def test_tampering(self):
        a, x = os.path.join(OUT, "t.ifc"), os.path.join(OUT, "t.x3d")
        house(a)
        want = bim.carry(a, x)["receipts"]

        def after(change):
            elements = bim.read(x)
            change(elements)
            return {k for k, _ in bim.check(elements, want)}

        def move(d):
            def go(e):
                e[0]["points"][0, 0] += d

            return go

        def swap(e):
            e[0]["receipt"], e[1]["receipt"] = e[1]["receipt"], e[0]["receipt"]

        def identity(e):
            e[0]["id"], e[1]["id"] = e[1]["id"], e[0]["id"]

        def order(e):
            e[0]["triangles"] = np.roll(e[0]["triangles"][::-1], 1, 1)

        def inside_out(e):
            e[0]["triangles"] = e[0]["triangles"][:, ::-1]

        for change, expected in (
            (move(0.001), {"HASH_MISMATCH"}),
            (move(0.00002), set()),
            (swap, {"HASH_MISMATCH"}),
            (identity, {"FOREIGN_RECEIPT"}),
            (order, set()),
            (inside_out, {"HASH_MISMATCH"}),
            (lambda e: e.pop(), {"MISSING"}),
            (lambda e: e.append(e[0]), {"DUPLICATE"}),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(after(change), expected)

    def test_not_a_building(self):
        with self.assertRaises(ArsenalError):
            bim.carry(os.path.join(OUT, "none.ifc"), os.path.join(OUT, "none.x3d"))


if __name__ == "__main__":
    unittest.main(verbosity=2)

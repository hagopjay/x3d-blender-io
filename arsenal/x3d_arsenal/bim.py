# SPDX-License-Identifier: GPL-3.0-or-later
"""Buildings from IFC to X3D and home again, with every element still knowing who it is.

carry  IFC to X3D: one Shape for each element, with its class, GlobalId, name, properties and a hash of its geometry,
       grouped by storey
check  reads only the X3D and says which elements are missing, doubled, unknown or not the shape their receipt describes
back   X3D to IFC4: the same GlobalIds, classes, names and properties, with the geometry as triangulated faces

Bonsai puts the same IFC into Blender, so a building can be edited there, lit in Cycles and walked in a browser without
losing its papers. Coordinates are snapped to a tenth of a millimetre and hashed as whole numbers. A browser that reads
them as 32-bit floats still gets the same hash for anything within 800 m of the origin; `carry` moves the origin when a
model sits on a national grid. Needs IfcOpenShell (`pip install ifcopenshell`).
"""

import collections
import hashlib
import json
import xml.etree.ElementTree as ET

import numpy as np

from .core import ArsenalError, World, el, ints, nmtoken, nums

GRID = 10000  # steps in a metre: a tenth of a millimetre
RECEIPT, SPOT = "GeometrySHA256", "Origin"
SKIP = ("IfcOpeningElement", "IfcSpace", "IfcVirtualElement", "IfcGrid", "IfcAnnotation")


def _ifc():
    try:
        import ifcopenshell
        import ifcopenshell.geom
        import ifcopenshell.util.element
        import ifcopenshell.util.unit

        return ifcopenshell
    except ImportError:
        raise ArsenalError("buildings need IfcOpenShell: pip install ifcopenshell") from None


def fingerprint(points, triangles):
    """A hash of the shape itself: whole tenths of a millimetre, whatever the order of points and faces, but not
    whichever way they face."""
    t = np.rint(np.asarray(points, float)[np.asarray(triangles)] * GRID).astype(np.int64)
    first = np.lexsort((t[..., 2].ravel(), t[..., 1].ravel(), t[..., 0].ravel()))
    rank = np.empty(t.shape[:2], np.int64).ravel()
    rank[first] = np.arange(len(first))
    lead = rank.reshape(-1, 3).argmin(1)  # begin each face at its smallest corner, keeping its winding
    t = np.stack([t[np.arange(len(t)), (lead + k) % 3] for k in range(3)], 1).reshape(len(t), 9)
    # equal corners share a place, so ties in rank cannot change the face; sort the faces themselves last
    return hashlib.sha256(json.dumps(sorted(t.tolist()), separators=(",", ":")).encode()).hexdigest()


def _text(name, value):
    value = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return el("MetadataString", name=name, value=f'"{value}"', containerField="value")


def _said(node):
    return (node.get("value") or "").strip()[1:-1].replace('\\"', '"').replace("\\\\", "\\")


def carry(ifc_path, x3d_path, properties=True, skip=SKIP, title=None):
    """Write the building. `properties` may be True for all property sets, False for none, or a list of property set
    names."""
    ifc = _ifc()
    try:
        model = ifc.open(ifc_path)
    except Exception as e:
        raise ArsenalError(f"cannot read {ifc_path}: {e}") from None
    settings = ifc.geom.settings()
    settings.set("use-world-coords", True)
    wanted, bare, shapes = [], [], []
    for e in model.by_type("IfcElement"):
        if not any(e.is_a(s) for s in skip):
            (wanted if e.Representation else bare).append(e)
    if not wanted:
        raise ArsenalError(f"{ifc_path} has no elements with geometry")
    for e in wanted:
        try:
            shape = ifc.geom.create_shape(settings, e)
        except RuntimeError:  # an axis or a footprint only
            bare.append(e)
            continue
        g = shape.geometry
        points, faces = np.array(g.verts).reshape(-1, 3), np.array(g.faces, int).reshape(-1, 3)
        if not len(faces):
            bare.append(e)
            continue
        look = [
            (*m.diffuse.components, 0.0 if m.transparency != m.transparency else m.transparency) for m in g.materials
        ]
        shapes.append((e, points, faces, look, np.array(g.material_ids, int)))
    everything = np.concatenate([s[1] for s in shapes])
    middle = (everything.min(0) + everything.max(0)) / 2
    origin = np.round(middle) if np.abs(everything).max() > 800 else np.zeros(3)
    storeys, looks, receipts, corners = collections.OrderedDict(), {}, {}, 0
    for e, points, faces, look, material in shapes:
        snapped = np.rint((points - origin) * GRID)
        snapped, merged = np.unique(snapped, axis=0, return_inverse=True)
        points, faces = snapped / GRID, merged.reshape(-1)[faces]
        real = (
            np.linalg.norm(
                np.cross(points[faces[:, 1]] - points[faces[:, 0]], points[faces[:, 2]] - points[faces[:, 0]]), axis=1
            )
            > 0
        )
        faces, material = faces[real], material[real] if len(material) == len(real) else np.zeros(int(real.sum()), int)
        print_ = fingerprint(points, faces)
        receipts[e.GlobalId] = print_
        papers = [_text("GlobalId", e.GlobalId), _text("Name", e.Name or ""), _text(RECEIPT, print_)]
        for name, values in (ifc.util.element.get_psets(e) if properties else {}).items():
            if properties is True or name in properties:
                kept = [_text(k, v) for k, v in values.items() if k != "id" and isinstance(v, (str, int, float, bool))]
                papers.append(el("MetadataSet", kept, name=name, reference="IfcPropertySet", containerField="value"))
        group = []
        for k in np.unique(material):  # the papers go on the element, once, however many materials it has
            color = tuple(np.round(look[k], 3)) if 0 <= k < len(look) else (0.7, 0.7, 0.7, 0.0)
            if color in looks:
                appearance = el("Appearance", USE=looks[color])
            else:
                looks[color] = f"Look{len(looks)}"
                appearance = el(
                    "Appearance",
                    [
                        el(
                            "PhysicalMaterial",
                            baseColor=nums(color[:3], 3),
                            metallic="0",
                            roughness="0.6",
                            transparency=nums(color[3:], 3),
                        )
                    ],
                    DEF=looks[color],
                )
            used, index = np.unique(faces[material == k], return_inverse=True)
            corners += index.size
            group.append(
                el(
                    "Shape",
                    [
                        appearance,
                        el(
                            "IndexedTriangleSet",
                            [el("Coordinate", point=nums(points[used], 4))],
                            index=ints(index),
                            solid="false",
                            normalPerVertex="false",
                        ),
                    ],
                )
            )
        meta = el("MetadataSet", papers, name=e.is_a(), reference=model.schema, containerField="metadata")
        floor = ifc.util.element.get_container(e)
        key = floor.GlobalId if floor else ""
        storeys.setdefault(key, (floor.Name or floor.is_a() if floor else "Elsewhere", []))[1].append(
            el("Group", [meta, *group], DEF=f"E_{nmtoken(e.GlobalId)}")
        )
    names, floors = set(), []
    for label, elements in storeys.values():
        d = "Storey_" + nmtoken(label)
        while d in names:
            d += "_"
        names.add(d)
        floors.append(el("Group", elements, DEF=d))
    building = el("Transform", floors, DEF="Building", rotation="1 0 0 -1.5707963")
    low, high = everything.min(0) - origin, everything.max(0) - origin
    size, centre = float(np.linalg.norm(high - low)), (low + high) / 2
    world = World(title or str(x3d_path).rsplit("/", 1)[-1], f"{len(shapes)} elements from IFC")
    world.add(
        el(
            "WorldInfo",
            [
                el(
                    "MetadataSet",
                    [_text("Schema", model.schema), _text(SPOT, " ".join(f"{v:.0f}" for v in origin))],
                    name="IFC",
                    reference="IFC",
                    containerField="metadata",
                )
            ],
            title="Building",
        ),
        el("NavigationInfo", type='"EXAMINE" "WALK" "ANY"'),
        el(
            "Viewpoint",
            description="All of it",
            position=nums((centre[0], centre[2] + 0.35 * size, -low[1] + 0.95 * size), 3),
            orientation="1 0 0 -0.3",
            centerOfRotation=nums((centre[0], centre[2], -centre[1]), 3),
        ),
        building,
    )
    world.save(x3d_path)
    return {
        "tool": "bim.carry",
        "elements": len(shapes),
        "storeys": len(storeys),
        "triangles": corners // 3,
        "without_geometry": len(bare),
        "origin": origin.tolist(),
        "receipts": receipts,
    }


def read(x3d_path, number=np.float64):
    """[{"id", "class", "name", "receipt", "sets", "points", "triangles"}] from the X3D alone. number=np.float32 reads
    as a browser does."""
    root, out = ET.parse(x3d_path).getroot(), []
    for g in root.iter("Group"):
        meta = g.find("MetadataSet")
        if meta is None or meta.get("reference", "")[:3] != "IFC":
            continue
        said = {m.get("name"): _said(m) for m in meta.findall("MetadataString")}
        sets = {
            s.get("name"): {m.get("name"): _said(m) for m in s.findall("MetadataString")}
            for s in meta.findall("MetadataSet")
        }
        points, faces, base = [], [], 0
        for mesh in g.iter("IndexedTriangleSet"):
            p = np.array(mesh.find("Coordinate").get("point").split(), number).reshape(-1, 3)
            points.append(p)
            faces.append(np.array(mesh.get("index").split(), int).reshape(-1, 3) + base)
            base += len(p)
        out.append(
            {
                "id": said.get("GlobalId"),
                "class": meta.get("name"),
                "name": said.get("Name", ""),
                "receipt": said.get(RECEIPT),
                "sets": sets,
                "points": np.concatenate(points) if points else np.zeros((0, 3)),
                "triangles": np.concatenate(faces) if faces else np.zeros((0, 3), int),
            }
        )
    return out


def check(x3d_path, receipts=None, number=np.float64):
    """[(problem, GlobalId)]. With `receipts` from `carry` the roll is called as well; without, each shape is held to
    its own paper."""
    elements = (
        read(x3d_path, number) if isinstance(x3d_path, (str, bytes)) or hasattr(x3d_path, "__fspath__") else x3d_path
    )
    seen, bad = collections.Counter(e["id"] for e in elements), []
    if receipts is not None:
        bad += [("MISSING", i) for i in receipts if i not in seen] + [("UNKNOWN", i) for i in seen if i not in receipts]
    bad += [("DUPLICATE", i) for i, n in seen.items() if n > 1]
    for e in elements:
        shape = fingerprint(e["points"], e["triangles"]) if len(e["triangles"]) else None
        if shape != e["receipt"]:
            bad.append(("HASH_MISMATCH", e["id"]))
        elif receipts is not None and e["id"] in receipts and receipts[e["id"]] != shape:
            bad.append(("FOREIGN_RECEIPT", e["id"]))
    return bad


def back(x3d_path, ifc_path):
    """An IFC4 file from nothing but the X3D. Refuses a file whose shapes do not match their receipts."""
    ifc = _ifc()
    elements, wrong = read(x3d_path), check(x3d_path)
    if not elements:
        raise ArsenalError(f"{x3d_path} carries no IFC elements")
    if wrong:
        raise ArsenalError(f"{len(wrong)} elements do not match their papers, the first is {wrong[0]}")
    origin = next(
        (
            np.array(_said(m).split(), float)
            for m in ET.parse(x3d_path).getroot().iter("MetadataString")
            if m.get("name") == SPOT
        ),
        np.zeros(3),
    )
    f = ifc.file(schema="IFC4")
    make, new = f.create_entity, ifc.guid.new
    point = lambda *p: make("IfcCartesianPoint", tuple(map(float, p)))  # noqa: E731
    axes = make("IfcAxis2Placement3D", point(0, 0, 0))
    context = make("IfcGeometricRepresentationContext", None, "Model", 3, 1e-5, axes)
    body = make("IfcGeometricRepresentationSubContext", "Body", "Model", ParentContext=context, TargetView="MODEL_VIEW")
    units = make(
        "IfcUnitAssignment",
        [
            make("IfcSIUnit", None, "LENGTHUNIT", None, "METRE"),
            make("IfcSIUnit", None, "PLANEANGLEUNIT", None, "RADIAN"),
        ],
    )
    project = make("IfcProject", new(), None, "From X3D", RepresentationContexts=[context], UnitsInContext=units)
    where = make("IfcLocalPlacement", None, axes)
    site = make("IfcSite", new(), None, "Site", ObjectPlacement=where)
    storey = make("IfcBuilding", new(), None, "Building", ObjectPlacement=where)
    make("IfcRelAggregates", new(), None, None, None, project, [site])
    make("IfcRelAggregates", new(), None, None, None, site, [storey])
    made = []
    for e in elements:
        faces = make(
            "IfcTriangulatedFaceSet",
            make("IfcCartesianPointList3D", (e["points"] + origin).tolist()),
            None,
            None,
            (e["triangles"] + 1).tolist(),
        )
        shape = make(
            "IfcProductDefinitionShape",
            None,
            None,
            [make("IfcShapeRepresentation", body, "Body", "Tessellation", [faces])],
        )
        made.append(make(e["class"], e["id"], None, e["name"] or None, ObjectPlacement=where, Representation=shape))
        for name, values in e["sets"].items():
            kept = [make("IfcPropertySingleValue", k, None, make("IfcText", v)) for k, v in values.items()]
            if kept:
                make(
                    "IfcRelDefinesByProperties",
                    new(),
                    None,
                    None,
                    None,
                    [made[-1]],
                    make("IfcPropertySet", new(), None, name, None, kept),
                )
    make("IfcRelContainedInSpatialStructure", new(), None, None, None, made, storey)
    f.write(str(ifc_path))
    return {"tool": "bim.back", "elements": len(made), "file": str(ifc_path)}

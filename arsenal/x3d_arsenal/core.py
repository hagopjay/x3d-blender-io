# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared ground for every tool: frames, numbers, X3D writing, evaluated geometry and receipts.

A tool reads *evaluated* Blender data and returns a Fragment: X3D nodes, their ROUTEs, the components they need and a
receipt that states what was measured. Fragments compose into a document of their own (`World`) or into a file written
by the x3d-blender-io exporter (`World.merge_into`), so the exporter itself is never modified.
"""

from __future__ import annotations

import contextlib
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

import bpy
import numpy as np


class ArsenalError(RuntimeError):
    """The scene does not meet a tool's preconditions; the message says which and what to use instead."""


# -- numbers and frames ------------------------------------------------------------------------------------------------


def yup(v):
    """Blender (right-handed, Z up) to X3D (right-handed, Y up): (x, y, z) -> (x, z, -y)."""
    v = np.asarray(v, dtype=np.float64)
    return np.stack([v[..., 0], v[..., 2], -v[..., 1]], axis=-1)


def apply(matrix, points):
    """Transform an (..., 3) array by a 4x4 matrix."""
    m = np.array(matrix, dtype=np.float64)
    return np.asarray(points, dtype=np.float64) @ m[:3, :3].T + m[:3, 3]


def digits_for(tolerance):
    """Decimals that keep rounding below a tenth of the tolerance."""
    return int(np.clip(np.ceil(-np.log10(max(tolerance, 1e-9))) + 1, 2, 9))


def num(value, digits=5):
    text = f"{float(value):.{digits}f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def nums(values, digits=5):
    a = np.asarray(values, dtype=np.float64).ravel()
    if not np.isfinite(a).all():
        raise ArsenalError("refusing to write a non-finite number into X3D")
    return " ".join(num(v, digits) for v in a)


def ints(values):
    return " ".join(map(str, np.asarray(values, dtype=np.int64).ravel().tolist()))


def srgb(linear):
    c = np.clip(np.asarray(linear, dtype=np.float64), 0.0, 1.0)
    return np.where(c <= 0.0031308, c * 12.92, 1.055 * c ** (1 / 2.4) - 0.055)


def nmtoken(name, prefix="N"):
    """A legal, stable DEF from any Blender name."""
    token = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
    return token if re.match(r"[A-Za-z_]", token) else f"{prefix}_{token}"


# -- fragments and documents
# ---------------------------------------------------------------------------------------------


def el(tag, _children=(), **attrs):
    """An X3D element. None attributes are left out; a trailing underscore escapes a Python keyword."""
    node = ET.Element(
        tag, {k.rstrip("_"): (v if isinstance(v, str) else str(v)) for k, v in attrs.items() if v is not None}
    )
    node.extend(c for c in _children if c is not None)
    return node


def use(tag, name, **attrs):
    return el(tag, USE=name, **attrs)


def route(a, a_field, b, b_field):
    return el("ROUTE", fromNode=a, fromField=a_field, toNode=b, toField=b_field)


@dataclass
class Fragment:
    name: str
    nodes: list = field(default_factory=list)
    routes: list = field(default_factory=list)
    components: dict = field(default_factory=dict)
    receipt: dict = field(default_factory=dict)

    def placed(self, translation=(0, 0, 0), scale=1.0, rotation=None):
        """The same fragment under one Transform (X3D frame), for laying several out in a world."""
        s = (scale,) * 3 if np.isscalar(scale) else scale
        wrapper = el(
            "Transform",
            self.nodes,
            DEF=f"{self.name}_Place",
            translation=nums(translation),
            scale=nums(s),
            rotation=nums(rotation) if rotation is not None else None,
        )
        return Fragment(self.name, [wrapper], self.routes, dict(self.components), dict(self.receipt))


# the nodes X3D 4.1 adds to 4.0: a document that uses one has to say so in its version
_NEW_IN_41 = {
    "EnvironmentLight",
    "FontLibrary",
    "GaussianSplats",
    "HAnimPose",
    "InlineGeometry",
    "RenderedTexture",
    "Tangent",
}


def version_for(scene):
    return "4.1" if any(n.tag in _NEW_IN_41 for n in scene.iter()) else "4.0"


def _merge_components(into, more):
    for name, level in more.items():
        into[name] = max(level, into.get(name, 0))


class World:
    """Composes Fragments into one X3D 4.0 file, refusing duplicate DEFs and dangling USEs or ROUTEs."""

    def __init__(self, title, description=""):
        self.meta = [("title", title), ("generator", f"x3d_arsenal, Blender {bpy.app.version_string}")]
        if description:
            self.meta.insert(1, ("description", description))
        self.fragments = []
        self.head = []

    def add(self, *items):
        for item in items:
            (self.fragments if isinstance(item, Fragment) else self.head).append(item)
        return self

    @staticmethod
    def check(scene):
        defs, problems = {}, []
        for n in scene.iter():
            d = n.get("DEF")
            if d:
                if d in defs:
                    problems.append(f"duplicate DEF {d}")
                defs[d] = n.tag
        for n in scene.iter():
            u = n.get("USE")
            if u and defs.get(u) != n.tag:
                problems.append(f"USE {u} on {n.tag} names {defs.get(u, 'nothing')}")
            if n.tag == "ROUTE":
                problems += [
                    f"ROUTE end {n.get(k)} is not a DEF" for k in ("fromNode", "toNode") if n.get(k) not in defs
                ]
        if problems:
            raise ArsenalError("; ".join(problems[:6]))

    def _components(self):
        need = {}
        for f in self.fragments:
            _merge_components(need, f.components)
        return need

    def save(self, path):
        head = el(
            "head",
            [el("component", name=n, level=lv) for n, lv in sorted(self._components().items())]
            + [el("meta", name=n, content=c) for n, c in self.meta],
        )
        scene = el(
            "Scene",
            self.head + [n for f in self.fragments for n in f.nodes] + [r for f in self.fragments for r in f.routes],
        )
        self.check(scene)
        self._write(el("X3D", [head, scene], profile="Immersive", version=version_for(scene)), path)
        return path

    def merge_into(self, path, out=None):
        """Add the fragments to an X3D 4 file that x3d-blender-io wrote."""
        root = ET.parse(path).getroot()
        head, scene = root.find("head"), root.find("Scene")
        need = self._components()
        for c in head.findall("component"):
            if c.get("name") in need:
                c.set("level", str(max(int(c.get("level")), need.pop(c.get("name")))))
        at = len(head.findall("component"))
        for n, lv in sorted(need.items(), reverse=True):
            head.insert(at, el("component", name=n, level=lv))
        first_route = next((i for i, n in enumerate(scene) if n.tag == "ROUTE"), len(scene))
        for i, n in enumerate([n for f in self.fragments for n in f.nodes]):
            scene.insert(first_route + i, n)
        scene.extend(r for f in self.fragments for r in f.routes)
        self.check(scene)
        root.set("version", max(root.get("version", "4.0"), version_for(scene)))
        self._write(root, out or path)
        return out or path

    @staticmethod
    def _write(root, path):
        ET.indent(root, " ")
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            v = root.get("version")
            f.write(
                f'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE X3D PUBLIC "ISO//Web3D//DTD X3D {v}//EN" '
                f'"https://www.web3d.org/specifications/x3d-{v}.dtd">\n'
            )
            f.write(ET.tostring(root, encoding="unicode") + "\n")


def clock(name, seconds, loop=True):
    return el("TimeSensor", DEF=name, cycleInterval=num(seconds), loop=str(loop).lower())


# -- evaluated Blender data
# ----------------------------------------------------------------------------------------------


@contextlib.contextmanager
def frame_kept(scene=None):
    """Tools step the timeline; the user's frame always comes back."""
    scene = scene or bpy.context.scene
    was, sub = scene.frame_current, scene.frame_subframe
    try:
        yield scene
    finally:
        scene.frame_set(was, subframe=sub)


def seconds(scene, frames):
    return len(frames) / (scene.render.fps / scene.render.fps_base)


@dataclass
class MeshData:
    points: np.ndarray  # (V, 3), world space, Blender frame
    triangles: np.ndarray  # (T, 3)
    normals: np.ndarray  # (V, 3), Blender frame
    colors: np.ndarray | None  # (V, 4) linear, or None
    face_material: np.ndarray  # (T,)
    polygons: bytes = b""  # the faces as Blender has them

    @property
    def topology(self):
        """Compares polygons, not triangles: Blender may cut the same bending quad along its other diagonal a frame
        later."""
        return (len(self.points), self.polygons or self.triangles.tobytes())


def _read(collection, name, width, dtype=np.float32):
    out = np.empty(len(collection) * width, dtype=dtype)
    collection.foreach_get(name, out)
    return out.reshape(-1, width) if width > 1 else out


def point_colors(mesh):
    """The colour attribute per vertex. An evaluated geometry-node mesh has no *active* one, so fall back to the
    first."""
    attrs = mesh.color_attributes
    a = attrs.active_color or (attrs[0] if len(attrs) else None)
    if a is None or not len(a.data):
        return None
    data = _read(a.data, "color", 4).astype(np.float64)
    if a.domain == "POINT":
        return data
    corner_vertex = _read(mesh.loops, "vertex_index", 1, np.int32)
    total = np.zeros((len(mesh.vertices), 4))
    np.add.at(total, corner_vertex, data)
    return total / np.maximum(np.bincount(corner_vertex, minlength=len(mesh.vertices)), 1)[:, None]


def evaluated_mesh(obj, depsgraph=None):
    """The object as Blender would draw it now: every modifier, simulation and node tree applied, in world space."""
    dg = depsgraph or bpy.context.evaluated_depsgraph_get()
    ev = obj.evaluated_get(dg)
    mesh = ev.to_mesh(preserve_all_data_layers=True, depsgraph=dg)
    if mesh is None:
        raise ArsenalError(f"{obj.name} ({obj.type}) has no mesh when evaluated")
    try:
        mesh.calc_loop_triangles()
        world = np.array(ev.matrix_world, dtype=np.float64)
        normals = _read(mesh.vertices, "normal", 3) @ np.linalg.inv(world[:3, :3])
        normals /= np.maximum(np.linalg.norm(normals, axis=1, keepdims=True), 1e-12)
        return MeshData(
            apply(world, _read(mesh.vertices, "co", 3)),
            _read(mesh.loop_triangles, "vertices", 3, np.int32),
            normals,
            point_colors(mesh),
            _read(mesh.loop_triangles, "material_index", 1, np.int32),
            _read(mesh.loops, "vertex_index", 1, np.int32).tobytes()
            + _read(mesh.polygons, "loop_start", 1, np.int32).tobytes(),
        )
    finally:
        ev.to_mesh_clear()


def drawn_mesh(obj, depsgraph=None):
    """evaluated_mesh with vertices split wherever the shading breaks, so flat faces and sharp edges stay sharp in
    X3D."""
    dg = depsgraph or bpy.context.evaluated_depsgraph_get()
    ev = obj.evaluated_get(dg)
    mesh = ev.to_mesh(preserve_all_data_layers=True, depsgraph=dg)
    if mesh is None:
        raise ArsenalError(f"{obj.name} ({obj.type}) has no mesh when evaluated")
    try:
        mesh.calc_loop_triangles()
        world = np.array(ev.matrix_world, dtype=np.float64)
        normals = _read(mesh.corner_normals, "vector", 3) @ np.linalg.inv(world[:3, :3])
        normals /= np.maximum(np.linalg.norm(normals, axis=1, keepdims=True), 1e-12)
        vertex, colors = _read(mesh.loops, "vertex_index", 1, np.int32), point_colors(mesh)
        _, first, corner = np.unique(
            np.column_stack([vertex, np.round(normals * 500).astype(np.int64)]),
            axis=0,
            return_index=True,
            return_inverse=True,
        )
        points = apply(world, _read(mesh.vertices, "co", 3))[vertex[first]]
        return MeshData(
            points,
            corner.ravel()[_read(mesh.loop_triangles, "loops", 3, np.int32)],
            normals[first],
            None if colors is None else colors[vertex[first]],
            _read(mesh.loop_triangles, "material_index", 1, np.int32),
        )
    finally:
        ev.to_mesh_clear()


def by_material(mesh):
    """{material index: MeshData}: an X3D Shape has one Appearance, a Blender mesh has as many as it has slots."""
    out = {}
    for i in np.unique(mesh.face_material).tolist():
        used, index = np.unique(mesh.triangles[mesh.face_material == i], return_inverse=True)
        out[i] = MeshData(
            mesh.points[used],
            index.reshape(-1, 3),
            mesh.normals[used],
            None if mesh.colors is None else mesh.colors[used],
            np.zeros(len(index.ravel()) // 3, np.int32),
        )
    return out


def material_of(obj, index=0):
    """The material the evaluated object really uses: node trees may set one the object's own slots never list."""
    ev = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
    slots = getattr(ev.data, "materials", None) or obj.data.materials
    return slots[index] if len(slots) > index else None


# -- appearance and geometry
# ---------------------------------------------------------------------------------------------


def principled(material):
    if material and material.node_tree:
        return next((n for n in material.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None)
    return None


def appearance(material=None, name=None, base=None, metallic=None, roughness=None, emissive=None, transparency=None):
    """An Appearance with a PhysicalMaterial from the Principled constants; keyword values win."""
    bsdf = principled(material)

    def const(socket, fallback):
        return bsdf.inputs[socket].default_value if bsdf else fallback

    base = base if base is not None else tuple(const("Base Color", (0.8, 0.8, 0.8, 1)))[:3]
    if emissive is None:
        strength = const("Emission Strength", 0.0)
        emissive = np.asarray(tuple(const("Emission Color", (0, 0, 0, 1)))[:3]) * strength
        emissive = emissive / max(1.0, float(emissive.max()))  # keep the hue; X3D clamps at 1
    alpha = const("Alpha", 1.0)
    physical = el(
        "PhysicalMaterial",
        baseColor=nums(srgb(base), 4),
        emissiveColor=nums(srgb(emissive), 4),
        metallic=num(metallic if metallic is not None else const("Metallic", 0.0), 3),
        roughness=num(roughness if roughness is not None else const("Roughness", 0.5), 3),
        transparency=num(transparency if transparency is not None else 1 - alpha, 3),
    )
    return el("Appearance", [physical], DEF=name)


def color_node(colors):
    if colors is None:
        return None
    encoded = np.column_stack([srgb(colors[:, :3]), np.clip(colors[:, 3], 0, 1)])
    return el("ColorRGBA", color=nums(encoded, 3))


def triangle_set(mesh, coord_def=None, digits=5, normals=True):
    children = [color_node(mesh.colors), el("Coordinate", DEF=coord_def, point=nums(yup(mesh.points), digits))]
    if normals:
        children.append(el("Normal", vector=nums(yup(mesh.normals), 3)))
    return el("IndexedTriangleSet", children, index=ints(mesh.triangles), solid="false", normalPerVertex="true")

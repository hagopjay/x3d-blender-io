# SPDX-License-Identifier: GPL-3.0-or-later
"""Instance clouds of a million and more, straight from Geometry Nodes to X3D tiles, glTF and OpenUSD.

An X3D Transform per instance costs about 150 bytes of XML and one scene-graph node. Here each tile is a GLB whose
instances are one EXT_mesh_gpu_instancing draw, and the X3D world is a page of LOD + Inline that streams tiles by
distance. The same cloud goes to OpenUSD as a PointInstancer, which is what Omniverse draws.
"""

import json
import os
import struct
from dataclasses import dataclass

import bpy
import numpy as np

from .core import ArsenalError, World, apply, el, nmtoken, nums, principled, yup
from .splats import matrix_to_quat


@dataclass
class Cloud:
    prototypes: list  # [{name, points, normals, triangles, material}] in the prototype's own frame, Blender axes
    which: np.ndarray  # (N,)
    matrices: np.ndarray  # (N, 4, 4) world, Blender axes
    colors: np.ndarray | None  # (N, 3) linear

    def __len__(self):
        return len(self.which)


def _attribute(points, name, key, width, dtype=np.float32):
    a = points.attributes.get(name)
    if a is None:
        return None
    out = np.empty(len(a.data) * width, dtype)
    a.data.foreach_get(key, out)
    return out.reshape(-1, width) if width > 1 else out


def _prototype(ref):
    mesh = (
        ref
        if isinstance(ref, bpy.types.Mesh)
        else getattr(ref, "mesh", None) or getattr(getattr(ref, "data", None), "original", None)
    )
    if not isinstance(mesh, bpy.types.Mesh):
        raise ArsenalError(f"instance prototype {getattr(ref, 'name', ref)} is not a mesh; realize or convert it first")
    mesh.calc_loop_triangles()
    co = np.empty(len(mesh.vertices) * 3, np.float32)
    mesh.vertices.foreach_get("co", co)
    corners = np.empty(len(mesh.loop_triangles) * 3, np.int32)
    mesh.loop_triangles.foreach_get("vertices", corners)
    normals = np.empty(len(mesh.loop_triangles) * 9, np.float32)
    mesh.loop_triangles.foreach_get("split_normals", normals)
    vertex = np.column_stack([co.reshape(-1, 3)[corners], np.round(normals.reshape(-1, 3), 4)])
    unique, index = np.unique(vertex, axis=0, return_inverse=True)  # one vertex per position and normal
    return {
        "name": mesh.name,
        "points": unique[:, :3],
        "normals": unique[:, 3:],
        "triangles": index.reshape(-1, 3),
        "material": next((m for m in mesh.materials if m), None),
    }


def cloud(obj, color="Color"):
    """Every instance the object's node tree makes, read in bulk (no per-instance Python)."""
    ev = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
    geometry = ev.evaluated_geometry()  # owns everything read below
    points = geometry.instances_pointcloud()
    if points is None:
        raise ArsenalError(f"{obj.name} makes no instances")
    m = _attribute(points, "instance_transform", "value", 16)
    n = len(m)
    m = m.reshape(n, 4, 4).transpose(0, 2, 1).astype(np.float64)  # Blender stores columns
    which = _attribute(points, ".reference_index", "value", 1, np.int32)
    tint = _attribute(points, color, "color", 4)
    if tint is None:
        tint = _attribute(points, color, "vector", 3) if color in points.attributes else None
    return Cloud(
        [_prototype(r) for r in geometry.instance_references()],
        which,
        np.array(ev.matrix_world, dtype=np.float64) @ m,
        None if tint is None else tint[:, :3].astype(np.float64),
    )


def decompose(m):
    """Translation, x y z w rotation and scale, vectorised. Mirrored instances keep a negative X scale."""
    s = np.linalg.norm(m[:, :3, :3], axis=1)
    s[:, 0] *= np.where(np.linalg.det(m[:, :3, :3]) < 0, -1, 1)
    return m[:, :3, 3], matrix_to_quat(m[:, :3, :3] / np.where(np.abs(s) < 1e-12, 1e-12, s)[:, None, :]), s


def palette(colors, size=16, rounds=8, seed=0):
    """k-means colours: a renderer draws each palette entry as one batch. Returns (palette, index, rms error)."""
    sample = colors[np.random.default_rng(seed).choice(len(colors), min(len(colors), 20000), replace=False)]
    centres = sample[np.linspace(0, len(sample) - 1, min(size, len(sample))).astype(int)][
        np.argsort(np.random.default_rng(seed).random(min(size, len(sample))))
    ]
    for _ in range(rounds):
        near = ((sample[:, None] - centres[None]) ** 2).sum(2).argmin(1)
        for k in range(len(centres)):
            if (near == k).any():
                centres[k] = sample[near == k].mean(0)
    index = np.concatenate(
        [
            ((part[:, None] - centres[None]) ** 2).sum(2).argmin(1)
            for part in np.array_split(colors, max(1, len(colors) // 100000))
        ]
    )
    return centres, index, float(np.sqrt(((colors - centres[index]) ** 2).mean()))


# -- glTF
# ----------------------------------------------------------------------------------------------------------------


class _Glb:
    def __init__(self):
        self.doc = {
            "asset": {"version": "2.0", "generator": "x3d_arsenal"},
            "extensionsUsed": ["EXT_mesh_gpu_instancing"],
            "extensionsRequired": ["EXT_mesh_gpu_instancing"],
            "scene": 0,
            "scenes": [{"nodes": []}],
            "nodes": [],
            "meshes": [],
            "materials": [],
            "accessors": [],
            "bufferViews": [],
            "buffers": [{}],
        }
        self.blob = bytearray()

    def accessor(self, array, kind, component=5126, bounds=False):
        self.blob += b"\0" * (-len(self.blob) % 4)
        raw = array.astype({5126: "<f4", 5125: "<u4", 5123: "<u2"}[component]).tobytes()
        self.doc["bufferViews"].append({"buffer": 0, "byteOffset": len(self.blob), "byteLength": len(raw)})
        self.blob += raw
        row = {
            "bufferView": len(self.doc["bufferViews"]) - 1,
            "componentType": component,
            "count": len(array),
            "type": kind,
        }
        if bounds:
            f = array.astype(np.float32)
            row |= {"min": f.min(0).tolist(), "max": f.max(0).tolist()}
        self.doc["accessors"].append(row)
        return len(self.doc["accessors"]) - 1

    def save(self, path):
        self.blob += b"\0" * (-len(self.blob) % 4)
        self.doc["buffers"][0]["byteLength"] = len(self.blob)
        text = json.dumps(self.doc, separators=(",", ":")).encode()
        text += b" " * (-len(text) % 4)
        with open(path, "wb") as f:
            f.write(
                struct.pack("<III", 0x46546C67, 2, 28 + len(text) + len(self.blob))
                + struct.pack("<II", len(text), 0x4E4F534A)
                + text
                + struct.pack("<II", len(self.blob), 0x004E4942)
                + self.blob
            )


_AXES = np.array([[1.0, 0, 0, 0], [0, 0, 1, 0], [0, -1, 0, 0], [0, 0, 0, 1]])


def _pbr(bsdf, base=None):
    base = base if base is not None else tuple(bsdf.inputs["Base Color"].default_value)[:3] if bsdf else (0.8, 0.8, 0.8)
    glow = bsdf.inputs["Emission Strength"].default_value if bsdf else 0.0
    out = {
        "pbrMetallicRoughness": {
            "baseColorFactor": [*map(float, np.clip(base, 0, 1)), 1.0],
            "metallicFactor": float(bsdf.inputs["Metallic"].default_value) if bsdf else 0.0,
            "roughnessFactor": float(bsdf.inputs["Roughness"].default_value) if bsdf else 0.6,
        }
    }
    if glow > 0:
        out["emissiveFactor"] = [float(v) for v in np.clip(np.asarray(base) * min(glow, 1.0), 0, 1)]
    return out


def write_solid(solid, path):
    """An ordinary mesh (terrain, a road) as a GLB, next to the instances that stand on it."""
    mesh, material = solid
    g = _Glb()
    del g.doc["extensionsUsed"], g.doc["extensionsRequired"]
    attributes = {
        "POSITION": g.accessor(yup(mesh.points), "VEC3", bounds=True),
        "NORMAL": g.accessor(yup(mesh.normals), "VEC3"),
    }
    if mesh.colors is not None:
        attributes["COLOR_0"] = g.accessor(np.clip(mesh.colors, 0, 1), "VEC4")
    g.doc["materials"].append(_pbr(principled(material)))
    g.doc["meshes"].append(
        {
            "primitives": [
                {
                    "attributes": attributes,
                    "indices": g.accessor(mesh.triangles.reshape(-1), "SCALAR", 5125),
                    "material": 0,
                }
            ]
        }
    )
    g.doc["nodes"].append({"mesh": 0})
    g.doc["scenes"][0]["nodes"].append(0)
    g.save(path)
    return os.path.getsize(path)


def write_glb(cloud_, chosen, path, colors=None, grow=1.0):
    """The chosen instances as one GLB: a node per prototype and palette colour, each a single instanced draw."""
    g = _Glb()
    m = _AXES @ cloud_.matrices[chosen] @ np.linalg.inv(_AXES)  # both sides turned, so prototypes are Y up too
    t, q, s = decompose(m)
    table, tint = colors if colors else (None, np.zeros(len(cloud_), int))
    for p, proto in enumerate(cloud_.prototypes):
        mine = cloud_.which[chosen] == p
        if not mine.any():
            continue
        attributes = {
            "POSITION": g.accessor(yup(proto["points"]), "VEC3", bounds=True),
            "NORMAL": g.accessor(yup(proto["normals"]), "VEC3"),
        }
        big = len(proto["points"]) > 65535
        index = g.accessor(proto["triangles"].reshape(-1), "SCALAR", 5125 if big else 5123)
        bsdf = principled(proto["material"])
        for k in np.unique(tint[chosen][mine]):
            at = mine & (tint[chosen] == k)
            material = _pbr(bsdf, table[k] if table is not None else None)
            g.doc["materials"].append(material)
            g.doc["meshes"].append(
                {
                    "name": proto["name"],
                    "primitives": [
                        {"attributes": attributes, "indices": index, "material": len(g.doc["materials"]) - 1}
                    ],
                }
            )
            g.doc["scenes"][0]["nodes"].append(len(g.doc["nodes"]))
            g.doc["nodes"].append(
                {
                    "mesh": len(g.doc["meshes"]) - 1,
                    "extensions": {
                        "EXT_mesh_gpu_instancing": {
                            "attributes": {
                                "TRANSLATION": g.accessor(t[at], "VEC3"),
                                "ROTATION": g.accessor(q[at], "VEC4"),
                                "SCALE": g.accessor(s[at] * grow, "VEC3"),
                            }
                        }
                    },
                }
            )
    g.save(path)


def _toward(eye, look):
    """Axis and angle that turn an X3D camera (looking down -Z, Y up) from eye to look."""
    z = np.asarray(eye, float) - look
    z /= np.linalg.norm(z)
    x = np.cross([0, 1, 0], z)
    x /= np.linalg.norm(x)
    q = matrix_to_quat(np.stack([x, np.cross(z, x), z], 1)[None])[0]
    s = np.linalg.norm(q[:3])
    return [0, 0, 1, 0] if s < 1e-9 else [*(q[:3] / s), 2 * np.arctan2(s, q[3])]


def write_tiles(
    cloud_, folder, title="World", tiles=8, far_share=16, colors=16, near_tiles=1.5, solid=None, camera=None
):
    """An X3D world of streamed tiles. Far away a tile is a random 1/far_share of its instances, grown to keep the
    covered area, so density reads the same while the draw is that much smaller."""
    os.makedirs(os.path.join(folder, "tiles"), exist_ok=True)
    at = apply(_AXES, cloud_.matrices[:, :3, 3])
    lo, hi = at.min(0), at.max(0)
    side = max(hi[0] - lo[0], hi[2] - lo[2]) / tiles
    cell = np.minimum(((at[:, [0, 2]] - lo[[0, 2]]) / side).astype(int), tiles - 1)
    key = cell[:, 0] * tiles + cell[:, 1]
    order = np.argsort(key, kind="stable")
    colours, error = None, 0.0
    if cloud_.colors is not None:
        table, index, error = palette(cloud_.colors, colors)
        colours = (table, index)
    rng, lods, near_total, far_total, size = np.random.default_rng(1), [], 0, 0, 0
    for k in np.unique(key):
        mine = order[np.searchsorted(key[order], k) : np.searchsorted(key[order], k, "right")]
        few = rng.choice(mine, max(1, len(mine) // far_share), replace=False)
        near, far = f"tiles/{k:04d}.glb", f"tiles/{k:04d}.far.glb"
        write_glb(cloud_, mine, os.path.join(folder, near), colours)
        write_glb(cloud_, few, os.path.join(folder, far), colours, grow=min(np.sqrt(len(mine) / len(few)), 3.0))
        near_total, far_total = near_total + len(mine), far_total + len(few)
        size += sum(os.path.getsize(os.path.join(folder, f)) for f in (near, far))
        centre = at[mine].mean(0)
        lods.append(
            el(
                "LOD",
                [el("Inline", url=f'"{near}"'), el("Inline", url=f'"{far}"')],
                center=nums(centre, 3),
                range=nums([side * near_tiles], 3),
                forceTransitions="true",
            )
        )
    if near_total != len(cloud_):
        raise ArsenalError(f"tiles hold {near_total} of {len(cloud_)} instances")
    if solid:
        size += write_solid(solid, os.path.join(folder, "tiles", "solid.glb"))
        lods.insert(0, el("Inline", url='"tiles/solid.glb"'))
    centre, reach = (lo + hi) / 2, float(np.linalg.norm(hi - lo))
    view = {"position": nums(centre + [0, reach * 0.32, reach * 0.55], 3), "orientation": "1 0 0 -0.5"}
    if camera:
        view = {
            "position": nums(yup(camera["eye"]), 3),
            "orientation": nums(_toward(yup(camera["eye"]), yup(camera["look"])), 5),
            "fieldOfView": nums([camera.get("fov", 0.785)]),
        }
    world = World(title, f"{len(cloud_):,} instances in {len(lods) - bool(solid)} streamed tiles")
    world.add(
        el("NavigationInfo", type='"EXAMINE" "FLY" "ANY"', speed=nums([reach / 40]), headlight="false"),
        el("Background", skyColor="0.01 0.015 0.03"),
        el("DirectionalLight", direction="-0.4 -0.8 -0.45", intensity="1", color="1 0.95 0.88"),
        el("DirectionalLight", direction="0.6 -0.3 0.7", intensity="0.35", color="0.55 0.7 1"),
        el(
            "Viewpoint", description="Overview", **view, centerOfRotation=nums(centre, 3), farDistance=nums([reach * 6])
        ),
        *lods,
    )
    path = os.path.join(folder, "world.x3d")
    world.save(path)
    return path, {
        "tool": "scale",
        "instances": near_total,
        "far_instances": far_total,
        "tiles": len(lods) - bool(solid),
        "bytes": size,
        "bytes_per_instance": round(size / near_total, 1),
        "palette_rms": round(error, 4),
        "prototypes": len(cloud_.prototypes),
    }


# -- OpenUSD
# ---------------------------------------------------------------------------------------------------------------


def write_usd(cloud_, path):
    """A UsdGeomPointInstancer in readable .usda, written without the pxr module (Blender's wheel does not ship one)."""
    t, q, s = decompose(cloud_.matrices)

    def rows(a, digits=5):
        return "[" + ", ".join("(" + ", ".join(f"{v:.{digits}g}" for v in r) + ")" for r in a.tolist()) + "]"

    names = [f"{nmtoken(p['name'])}_{i}" for i, p in enumerate(cloud_.prototypes)]
    with open(path, "w", encoding="utf-8") as f:
        f.write(
            '#usda 1.0\n(\n    defaultPrim = "World"\n    metersPerUnit = 1\n    upAxis = "Z"\n)\n\ndef Xform "World"\n{\n'
        )
        f.write('    def PointInstancer "Instances"\n    {\n')
        f.write("        rel prototypes = [" + ", ".join(f"</World/Instances/{n}>" for n in names) + "]\n")
        f.write("        int[] protoIndices = [" + ", ".join(map(str, cloud_.which.tolist())) + "]\n")
        f.write(f"        point3f[] positions = {rows(t, 7)}\n        float3[] scales = {rows(s)}\n")
        f.write(f"        quath[] orientations = {rows(q[:, [3, 0, 1, 2]], 4)}\n")
        if cloud_.colors is not None:
            f.write(f'        color3f[] primvars:displayColor = {rows(cloud_.colors, 3)} (interpolation = "varying")\n')
        for name, p in zip(names, cloud_.prototypes):
            f.write(f'\n        def Mesh "{name}"\n        {{\n            point3f[] points = {rows(p["points"])}\n')
            f.write(f'            normal3f[] normals = {rows(p["normals"], 4)} (interpolation = "vertex")\n')
            f.write("            int[] faceVertexCounts = [" + ", ".join(["3"] * len(p["triangles"])) + "]\n")
            f.write(
                "            int[] faceVertexIndices = [" + ", ".join(map(str, p["triangles"].ravel().tolist())) + "]\n"
            )
            f.write('            uniform token subdivisionScheme = "none"\n        }\n')
        f.write("    }\n}\n")
    return path

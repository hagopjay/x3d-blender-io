# SPDX-License-Identifier: GPL-3.0-or-later
"""Volume grids (OpenVDB files, fluid simulations, Geometry Nodes grids) as X3D VolumeData.

Blender's Python wheel has no openvdb module, so the grid is read by Blender itself: a throwaway node tree samples it on
a dense lattice and hands the values back as a point attribute.
"""

import contextlib

import bpy
import numpy as np

from .core import ArsenalError, Fragment, clock, el, frame_kept, ints, nmtoken, nums, route, seconds, srgb, yup


def _probe_tree(source, grid, lo, hi, shape):
    from .graph import build

    count = int(np.prod(shape))
    nx, ny = shape[0], shape[1]
    step = [(hi[i] - lo[i]) / max(shape[i], 1) for i in range(3)]
    tree = build(
        {
            "name": "x3d_arsenal_probe",
            "type": "GeometryNodeTree",
            "interface": [{"name": "Geometry", "in_out": "OUTPUT", "type": "NodeSocketGeometry"}],
            "nodes": [
                {"id": "obj", "type": "GeometryNodeObjectInfo", "props": {"transform_space": "ORIGINAL"}},
                {
                    "id": "grid",
                    "type": "GeometryNodeGetNamedGrid",
                    "props": {"data_type": "FLOAT"},
                    "inputs": {"Name": grid},
                },
                {"id": "i", "type": "GeometryNodeInputIndex"},
                {"id": "x", "type": "FunctionNodeIntegerMath", "props": {"operation": "MODULO"}, "inputs": {"1": nx}},
                {
                    "id": "row",
                    "type": "FunctionNodeIntegerMath",
                    "props": {"operation": "DIVIDE_FLOOR"},
                    "inputs": {"1": nx},
                },
                {"id": "y", "type": "FunctionNodeIntegerMath", "props": {"operation": "MODULO"}, "inputs": {"1": ny}},
                {
                    "id": "z",
                    "type": "FunctionNodeIntegerMath",
                    "props": {"operation": "DIVIDE_FLOOR"},
                    "inputs": {"1": nx * ny},
                },
                {"id": "cell", "type": "ShaderNodeCombineXYZ"},
                {
                    "id": "at",
                    "type": "ShaderNodeVectorMath",
                    "props": {"operation": "MULTIPLY_ADD"},
                    "inputs": {"1": step, "2": [lo[k] + step[k] / 2 for k in range(3)]},
                },
                {"id": "points", "type": "GeometryNodePoints", "inputs": {"Count": count}},
                {"id": "read", "type": "GeometryNodeSampleGrid", "props": {"data_type": "FLOAT"}},
                {
                    "id": "keep",
                    "type": "GeometryNodeStoreNamedAttribute",
                    "props": {"data_type": "FLOAT", "domain": "POINT"},
                    "inputs": {"Name": "voxel"},
                },
                {"id": "out", "type": "NodeGroupOutput"},
            ],
            "links": [
                ["obj", "Geometry", "grid", "Volume"],
                ["i", 0, "x", 0],
                ["i", 0, "row", 0],
                ["row", 0, "y", 0],
                ["i", 0, "z", 0],
                ["x", 0, "cell", 0],
                ["y", 0, "cell", 1],
                ["z", 0, "cell", 2],
                ["cell", 0, "at", 0],
                ["at", 0, "points", "Position"],
                ["grid", "Grid", "read", "Grid"],
                ["at", 0, "read", "Position"],
                ["points", 0, "keep", "Geometry"],
                ["read", 0, "keep", "Value"],
                ["keep", 0, "out", 0],
            ],
        }
    )
    tree.nodes["obj"].inputs["Object"].default_value = source
    return tree


@contextlib.contextmanager
def _hosted(tree):
    """The geometry a throwaway tree makes, alive for the block."""
    mesh = bpy.data.meshes.new("x3d_arsenal_probe")
    probe = bpy.data.objects.new("x3d_arsenal_probe", mesh)
    bpy.context.scene.collection.objects.link(probe)
    try:
        probe.modifiers.new("probe", "NODES").node_group = tree
        yield probe.evaluated_get(bpy.context.evaluated_depsgraph_get()).evaluated_geometry()
    finally:
        bpy.data.objects.remove(probe)
        bpy.data.meshes.remove(mesh)
        bpy.data.node_groups.remove(tree)


def bounds(obj):
    """Object-space bounds of the volume itself. Object.bound_box is empty when a node tree on a mesh makes the
    volume."""
    from .graph import build

    tree = build(
        {
            "name": "x3d_arsenal_bounds",
            "type": "GeometryNodeTree",
            "interface": [{"name": "Geometry", "in_out": "OUTPUT", "type": "NodeSocketGeometry"}],
            "nodes": [
                {"id": "obj", "type": "GeometryNodeObjectInfo", "props": {"transform_space": "ORIGINAL"}},
                {"id": "only", "type": "GeometryNodeSeparateComponents"},
                {"id": "box", "type": "GeometryNodeBoundBox"},
                {"id": "out", "type": "NodeGroupOutput"},
            ],
            "links": [["obj", "Geometry", "only", 0], ["only", "Volume", "box", 0], ["box", 0, "out", 0]],
        }
    )
    tree.nodes["obj"].inputs["Object"].default_value = obj
    with _hosted(tree) as geometry:
        co = np.array([tuple(v.co) for v in geometry.mesh.vertices]) if geometry.mesh else np.zeros((0, 3))
    if not len(co) or np.ptp(co, axis=0).min() <= 0:
        raise ArsenalError(f"{obj.name} has an empty volume at this frame; pass explicit bounds")
    return co.min(0), co.max(0)


def voxels(obj, grid="density", resolution=48, box=None):
    """(values[z, y, x], lo, hi) in the object's space, sampled at voxel centres by Blender."""
    lo, hi = box or bounds(obj)
    lo, hi = np.asarray(lo, float), np.asarray(hi, float)
    shape = np.maximum(np.round((hi - lo) / (hi - lo).max() * resolution), 1).astype(int)
    tree = _probe_tree(obj, grid, lo, hi, shape.tolist())
    with _hosted(tree) as geometry:
        cloud = geometry.pointcloud
        if cloud is None or "voxel" not in cloud.attributes:
            raise ArsenalError(f"{obj.name} has no float grid named {grid!r}")
        values = np.empty(len(cloud.attributes["voxel"].data), dtype=np.float32)
        cloud.attributes["voxel"].data.foreach_get("value", values)
    return values.reshape(shape[2], shape[1], shape[0]), lo, hi


FIRE = [
    (0.0, (0, 0, 0, 0)),
    (0.12, (0.05, 0.05, 0.09, 0.02)),
    (0.35, (0.35, 0.05, 0.02, 0.12)),
    (0.6, (1.0, 0.28, 0.03, 0.35)),
    (0.85, (1.0, 0.75, 0.25, 0.6)),
    (1.0, (1.0, 0.97, 0.85, 0.85)),
]


def _transfer(stops, width=64):
    x = np.linspace(0, 1, width)
    at = [s[0] for s in stops]
    rgba = np.stack([np.interp(x, at, [s[1][c] for s in stops]) for c in range(4)], 1)
    rgba[:, :3] = srgb(rgba[:, :3])
    b = np.round(np.clip(rgba, 0, 1) * 255).astype(int)
    return f"{width} 1 4 " + " ".join("0x%02X%02X%02X%02X" % tuple(p) for p in b)


def _pixel_texture_3d(values, top):
    """X3D slices run along +Z, rows bottom-up along +Y. Blender (x, y, z) is X3D (x, z, -y), so Y is reversed."""
    v = np.transpose(values, (1, 0, 2))[::-1]  # [blender y reversed][z][x]
    b = np.round(np.clip(v / top, 0, 1) * 255).astype(int)
    d, h, w = b.shape
    return el(
        "PixelTexture3D",
        containerField="voxels",
        repeatS="false",
        repeatT="false",
        repeatR="false",
        image=f"1 {w} {h} {d} " + ints(b),
    )


def volume(obj, grid="density", frames=None, resolution=48, ramp=FIRE, box=None, loop=True):
    """A density grid, still or animated, as VolumeData with a colour ramp. Values share one scale over all frames."""
    with frame_kept() as scene:
        frames = list(frames or [scene.frame_current])
        length = seconds(scene, frames)
        box = box or (None if len(frames) == 1 else _shared_box(obj, frames, scene))
        shots = []
        for f in range(min(scene.frame_start, frames[0]), frames[-1] + 1):
            scene.frame_set(f)
            if f in frames:
                shots.append(voxels(obj, grid, resolution, box))
    top = max(float(s[0].max()) for s in shots)
    if top <= 0:
        raise ArsenalError(f"grid {grid!r} of {obj.name} is empty in every sampled frame")
    name = nmtoken(obj.name)
    world = np.array(obj.matrix_world)
    lo, hi = shots[0][1], shots[0][2]
    centre = world[:3, :3] @ ((lo + hi) / 2) + world[:3, 3]
    size = (hi - lo) * np.linalg.norm(world[:3, :3], axis=0)
    dims = np.array([size[0], size[2], size[1]])
    # sample spacing changes opacity: the ramp is authored for a cube of 48 cells and VolumeStyle has no step length
    transfer = _transfer(ramp)
    pages = []
    for values, _, _ in shots:
        style = el(
            "OpacityMapVolumeStyle",
            [el("PixelTexture", containerField="transferFunction", repeatS="false", repeatT="false", image=transfer)],
        )
        pages.append(el("VolumeData", [style, _pixel_texture_3d(values, top)], dimensions=nums(dims, 4)))
    receipt = {
        "tool": "volume",
        "source": obj.name,
        "grid": grid,
        "voxels": list(shots[0][0].shape[::-1]),
        "frames": len(shots),
        "peak": top,
        "mass_first_last": [float(s[0].mean() * np.prod(hi - lo)) for s in (shots[0], shots[-1])],
    }
    body, extra, routes = pages[0], [], []
    if len(pages) > 1:
        body = el("Switch", pages, DEF=f"{name}_Pages", whichChoice=0)
        n = len(pages)
        extra = [
            clock(f"{name}_Clock", length, loop),
            el("IntegerSequencer", DEF=f"{name}_Turn", key=nums(np.arange(n) / n, 6), keyValue=ints(range(n))),
        ]
        routes = [
            route(f"{name}_Clock", "fraction_changed", f"{name}_Turn", "set_fraction"),
            route(f"{name}_Turn", "value_changed", f"{name}_Pages", "set_whichChoice"),
        ]
    placed = el("Transform", [body], DEF=name, translation=nums(yup(centre)))
    return Fragment(
        name, [placed, *extra], routes, {"VolumeRendering": 1, "Texturing3D": 1, "EventUtilities": 1}, receipt
    )


def _shared_box(obj, frames, scene):
    boxes = []
    for f in range(min(scene.frame_start, frames[0]), frames[-1] + 1):
        scene.frame_set(f)
        if f in frames:
            try:
                boxes.append(bounds(obj))
            except ArsenalError:
                continue
    if not boxes:
        raise ArsenalError(f"{obj.name} is empty in every sampled frame")
    return np.min([b[0] for b in boxes], 0), np.max([b[1] for b in boxes], 0)

# SPDX-License-Identifier: GPL-3.0-or-later
"""Motion that is computed, not keyed: cloth, soft bodies, driven shape keys, simulation zones, oceans, remeshing.

deform    one topology, moving points  -> CoordinateInterpolator, with keys dropped while a stated error bound holds
rigid     whole objects moved by physics, constraints, drivers -> Position and OrientationInterpolator, same error bound
flipbook  topology changes per frame   -> Switch + IntegerSequencer, identical frames stored once
"""

import hashlib

import numpy as np

from .core import (
    ArsenalError,
    Fragment,
    appearance,
    apply,
    by_material,
    clock,
    color_node,
    digits_for,
    drawn_mesh,
    el,
    evaluated_mesh,
    frame_kept,
    ints,
    material_of,
    nmtoken,
    nums,
    route,
    seconds,
    triangle_set,
    yup,
)


def sample(obj, frames=None):
    """Evaluated meshes for each frame. Simulations are stepped from the scene start, so their state is right."""
    with frame_kept() as scene:
        frames = list(frames or range(scene.frame_start, scene.frame_end + 1))
        wanted, out = set(frames), {}
        for f in range(min(scene.frame_start, frames[0]), frames[-1] + 1):
            scene.frame_set(f)
            if f in wanted:
                out[f] = evaluated_mesh(obj)
        return frames, [out[f] for f in frames], seconds(scene, frames)


def reduce_keys(stack, tolerance):
    """Fewest-first key choice (Douglas-Peucker over whole frames). Returns kept indices and the true worst error."""
    last = len(stack) - 1

    def gap(a, b):
        """Per-frame worst point distance between the samples a..b and the straight line a->b."""
        t = ((np.arange(a + 1, b) - a) / (b - a))[:, None, None]
        line = stack[a] * (1 - t) + stack[b] * t
        return np.linalg.norm(stack[a + 1 : b] - line, axis=2).max(axis=1)

    keep, worst, todo = {0, last}, 0.0, [(0, last)]
    while todo:
        a, b = todo.pop()
        if b - a < 2:
            continue
        error = gap(a, b)
        if error.max() <= tolerance:
            worst = max(worst, float(error.max()))
            continue
        k = a + 1 + int(error.argmax())
        keep.add(k)
        todo += [(a, k), (k, b)]
    return sorted(keep), worst


def deform(obj, frames=None, tolerance=1e-3, loop=True):
    """Any fixed-topology deformation as a CoordinateInterpolator whose error never exceeds `tolerance` metres."""
    frames, meshes, length = sample(obj, frames)
    if len(frames) < 2:
        raise ArsenalError("deform needs at least two frames")
    if len({m.topology for m in meshes}) > 1:
        raise ArsenalError(f"{obj.name} changes topology between frames; use flipbook")
    stack = np.stack([yup(m.points) for m in meshes])
    keep, worst = reduce_keys(stack, tolerance)
    name, digits = nmtoken(obj.name), digits_for(tolerance)
    first = meshes[0]
    tris = [first.triangles[:, i] for i in range(3)] + [np.full(len(first.triangles), -1)]
    # IndexedFaceSet, not IndexedTriangleSet: the browser rebuilds smooth normals from creaseAngle as the points move
    face_set = el(
        "IndexedFaceSet",
        [color_node(first.colors), el("Coordinate", DEF=f"{name}_Points", point=nums(stack[0], digits))],
        coordIndex=ints(np.stack(tris, 1)),
        creaseAngle="3.14159",
        solid="false",
    )
    shape = el("Shape", [appearance(material_of(obj)), face_set], DEF=f"{name}_Shape")
    keys = np.array(keep) / (len(frames) - 1)
    interpolator = el(
        "CoordinateInterpolator", DEF=f"{name}_Motion", key=nums(keys, 6), keyValue=nums(stack[keep], digits)
    )
    return Fragment(
        name,
        [shape, clock(f"{name}_Clock", length, loop), interpolator],
        [
            route(f"{name}_Clock", "fraction_changed", f"{name}_Motion", "set_fraction"),
            route(f"{name}_Motion", "value_changed", f"{name}_Points", "set_point"),
        ],
        receipt={
            "tool": "deform",
            "source": obj.name,
            "frames": len(frames),
            "points": len(first.points),
            "keys": len(keep),
            "max_error_m": worst,
            "tolerance_m": tolerance,
            "travel_m": float(np.linalg.norm(stack - stack[0], axis=2).max()),
        },
    )


def _pose(matrices):
    place, turn, scale = zip(*(m.decompose() for m in matrices))
    turn = np.array([tuple(q) for q in turn])  # w x y z, neighbours kept in one hemisphere
    for i in range(1, len(turn)):
        if turn[i] @ turn[i - 1] < 0:
            turn[i] = -turn[i]
    return np.array([tuple(p) for p in place]), turn, np.array([tuple(s) for s in scale])


def _turned(q, points):
    """(frames, points, 3): every point rotated by every quaternion."""
    w, v = q[:, None, :1], q[:, None, 1:]
    t = 2 * np.cross(v, points[None])
    return points[None] + w * t + np.cross(v, t)


def _slerped(q, keep):
    out = np.empty((keep[-1] + 1, 4))
    for a, b in zip(keep, keep[1:]):
        qa, qb = q[a], q[b]
        d = np.clip(qa @ qb, -1, 1)
        qb, d = (-qb, -d) if d < 0 else (qb, d)  # a browser takes the short way round
        w, t = np.arccos(d), (np.arange(a, b + 1) - a)[:, None] / (b - a)
        out[a : b + 1] = qa + (qb - qa) * t if w < 1e-6 else (np.sin((1 - t) * w) * qa + np.sin(t * w) * qb) / np.sin(w)
    return out


def rigid(objects, frames=None, tolerance=2e-3, loop=False, name="Motion"):
    """Objects that move whole, by any means Blender has, as interpolators on one clock.

    The bound is on the corners of each object's own box, checked with the interpolation the browser will use.
    """
    import bpy

    with frame_kept() as scene:
        frames = list(frames or range(scene.frame_start, scene.frame_end + 1))
        if len(frames) < 2:
            raise ArsenalError("rigid needs at least two frames")
        path = {o: [] for o in objects}
        for f in range(min(scene.frame_start, frames[0]), frames[-1] + 1):
            scene.frame_set(f)
            if f in frames:
                dg = bpy.context.evaluated_depsgraph_get()
                for o in objects:
                    path[o].append(o.evaluated_get(dg).matrix_world.copy())
        length, clock_name = seconds(scene, frames), f"{nmtoken(name)}_Clock"
    nodes, extra, routes, worst, total, seen, looks = [], [], [], 0.0, 0, {}, {}
    key = np.arange(len(frames)) / (len(frames) - 1)
    for o in objects:
        place, turn, scale = _pose(path[o])
        if np.abs(scale - scale[0]).max() > 1e-4:
            raise ArsenalError(f"{o.name} changes size; use deform")
        corners = np.array([tuple(c) for c in o.bound_box]) * scale[0]
        truth = _turned(turn, corners) + place[:, None]
        limit = tolerance
        while True:  # chords first; then what slerp really does decides
            keep, _ = reduce_keys(truth, limit)
            line = np.stack([np.interp(np.arange(len(frames)), keep, place[keep, i]) for i in range(3)], 1)
            error = float(np.linalg.norm(_turned(_slerped(turn, keep), corners) + line[:, None] - truth, axis=2).max())
            if error <= tolerance or len(keep) == len(frames):
                break
            limit *= 0.6
        worst, total = max(worst, error), total + len(keep)
        d, mesh = nmtoken(o.name), o.data.name
        half = np.arccos(np.clip(turn[:, 0], -1, 1))
        axis = turn[:, 1:] / np.maximum(np.sin(half), 1e-9)[:, None]
        axis[np.sin(half) < 1e-6] = (0, 0, 1)
        spin = np.column_stack([yup(axis), 2 * half])
        if mesh in seen:
            shapes = [el("Shape", USE=u) for u in seen[mesh]]
        else:
            was, local = np.array(o.matrix_world), drawn_mesh(o)
            local.points = apply(np.linalg.inv(was), local.points)
            local.normals = local.normals @ was[:3, :3]  # inverse transpose of the inverse
            local.normals /= np.maximum(np.linalg.norm(local.normals, axis=1, keepdims=True), 1e-12)
            shapes = []
            for i, part in by_material(local).items():
                m = material_of(o, i)
                label = nmtoken(m.name) if m else "Plain"
                look = (
                    el("Appearance", USE=looks[label])
                    if label in looks
                    else appearance(m, name=looks.setdefault(label, f"{nmtoken(name)}_{label}"))
                )
                shapes.append(el("Shape", [look, triangle_set(part)], DEF=f"{d}_Shape{i}"))
            seen[mesh] = [f"{d}_Shape{i}" for i in by_material(local)]
        nodes.append(
            el(
                "Transform",
                shapes,
                DEF=d,
                translation=nums(yup(place[0])),
                rotation=nums(spin[0], 5),
                scale=nums(scale[0][[0, 2, 1]]),
            )
        )
        for kind, field, data, digits in (
            ("PositionInterpolator", "translation", yup(place), 4),
            ("OrientationInterpolator", "rotation", spin, 5),
        ):
            if np.ptp(data, axis=0).max() > 1e-6:
                i = f"{d}_{field}"
                extra.append(el(kind, DEF=i, key=nums(key[keep], 5), keyValue=nums(data[keep], digits)))
                routes += [
                    route(clock_name, "fraction_changed", i, "set_fraction"),
                    route(i, "value_changed", d, f"set_{field}"),
                ]
    return Fragment(
        nmtoken(name),
        [*nodes, clock(clock_name, length, loop), *extra],
        routes,
        receipt={
            "tool": "rigid",
            "objects": len(objects),
            "frames": len(frames),
            "keys": total,
            "keys_unreduced": len(objects) * len(frames),
            "max_error_m": worst,
            "tolerance_m": tolerance,
        },
    )


def flipbook(obj, frames=None, step=1, digits=4, loop=True):
    """Meshes whose topology changes (metaballs, SDF grids, remesh, Build) as a deduplicated Switch."""
    frames, meshes, length = sample(obj, frames)
    pages, order = {}, []
    for m in meshes[::step]:
        key = hashlib.sha256(np.round(m.points, digits).tobytes() + m.triangles.tobytes()).hexdigest()
        order.append(pages.setdefault(key, (len(pages), m))[0])
    name = nmtoken(obj.name)
    look = appearance(material_of(obj), name=f"{name}_Look")
    shapes = []
    for _, m in pages.values():
        if not len(m.triangles):
            shapes.append(el("Group"))  # an empty frame still needs its slot
            continue
        a = look if look is not None else el("Appearance", USE=f"{name}_Look")
        look = None
        shapes.append(el("Shape", [a, triangle_set(m, digits=digits)]))
    switch = el("Switch", shapes, DEF=f"{name}_Pages", whichChoice=order[0])
    sequencer = el(
        "IntegerSequencer", DEF=f"{name}_Turn", key=nums(np.arange(len(order)) / len(order), 6), keyValue=ints(order)
    )
    return Fragment(
        name,
        [switch, clock(f"{name}_Clock", length, loop), sequencer],
        [
            route(f"{name}_Clock", "fraction_changed", f"{name}_Turn", "set_fraction"),
            route(f"{name}_Turn", "value_changed", f"{name}_Pages", "set_whichChoice"),
        ],
        {"EventUtilities": 1},
        {
            "tool": "flipbook",
            "source": obj.name,
            "frames": len(order),
            "pages": len(pages),
            "triangles": int(sum(len(m.triangles) for _, m in pages.values())),
            "topologies": len({m.topology for m in meshes[::step]}),
        },
    )

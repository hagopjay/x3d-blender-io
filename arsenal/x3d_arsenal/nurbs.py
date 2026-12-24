# SPDX-License-Identifier: GPL-3.0-or-later
"""NURBS that stay NURBS: Blender surface and curve splines as X3D control nets, exact at any zoom, not tessellated.

Blender hides its knot vectors, and an unclamped or cyclic one reads differently in different viewers. So the knots are
rebuilt from the spline's flags and then clamped by Boehm knot insertion, which changes no point of the surface.
"""

import numpy as np

from .core import ArsenalError, Fragment, appearance, apply, el, nmtoken, nums, yup


def knots(count, order, endpoint, bezier, cyclic):
    """The knot vector Blender evaluates with (calculate_knots in its curves library); cyclic splines wrap order - 1
    points."""
    repeat = order - 1 if bezier else 1
    head = order - bool(cyclic) if endpoint else (min(2, repeat) if bezier else 1)
    tail = 2 * order - 1 if cyclic else (order if endpoint else 0)
    total = count + order + (order - 1 if cyclic else 0)
    out, current, left = [], 0.0, head
    if endpoint and cyclic:
        out, current = [0.0], 1.0
    while len(out) < total - tail:
        out.append(current)
        left -= 1
        if left == 0:
            current, left = current + 1, repeat
    return np.array(out + [current + out[i] - out[0] for i in range(tail)])


def _clamp_start(points, knot, order):
    p, u = order - 1, knot[order - 1]
    while np.count_nonzero(knot == u) < p:  # Boehm knot insertion: adds a point, moves no surface
        k = np.searchsorted(knot, u, side="right") - 1
        i = np.arange(k - p + 1, k + 1)
        t = ((u - knot[i]) / (knot[i + p] - knot[i])).reshape(-1, *[1] * (points.ndim - 1))
        points = np.concatenate([points[: k - p + 1], (1 - t) * points[i - 1] + t * points[i], points[k:]])
        knot = np.insert(knot, k + 1, u)
    cut = np.searchsorted(knot, u, side="right") - order
    knot = knot[cut:].copy()
    knot[0] = u
    return points[cut:], knot


def clamp(points, knot, order):
    """The same curve or surface, over the same domain, with full end knots on a 0..1 range."""
    points, knot = _clamp_start(points, knot, order)
    points, knot = _clamp_start(points[::-1], -knot[::-1], order)
    points, knot = points[::-1], -knot[::-1]
    return points, (knot - knot[0]) / (knot[-1] - knot[0])


def evaluate(points, knot, order, u):
    """de Boor along axis 0 for an array of parameters."""
    p, out = order - 1, []
    for x in np.atleast_1d(u):
        k = int(np.clip(np.searchsorted(knot, x, side="right") - 1, p, len(points) - 1))
        d = points[k - p : k + 1].copy()
        for r in range(1, p + 1):
            for j in range(p, r - 1, -1):
                span = knot[j + 1 + k - r] - knot[j + k - p]
                t = (x - knot[j + k - p]) / span if span else 0.0
                d[j] = (1 - t) * d[j - 1] + t * d[j]
        out.append(d[p])
    return np.array(out)


def _net(obj, spline):
    co = np.array([p.co[:] for p in spline.points], np.float64)
    w = co[:, 3:]
    if (w <= 0).any():
        raise ArsenalError(
            f"{obj.name} has a control point with weight {float(w.min()):g}; X3D needs weights above zero"
        )
    return np.hstack([yup(apply(obj.matrix_world, co[:, :3])) * w, w])


def _direction(net, spline, axis):
    order = getattr(spline, f"order_{axis}")
    cyclic = getattr(spline, f"use_cyclic_{axis}")
    order = min(order, len(net))
    k = knots(len(net), order, getattr(spline, f"use_endpoint_{axis}"), getattr(spline, f"use_bezier_{axis}"), cyclic)
    if cyclic:
        net = np.concatenate([net, net[: order - 1]])
    if k[order - 1] >= k[len(net)]:
        raise ArsenalError(
            f"a spline with {len(net)} points and order {order} along {axis} has no surface with these flags; "
            "lower the order or turn Endpoint on"
        )
    return (*clamp(net, k, order), order)


def exact(obj):
    """[(homogeneous net, knots, orders)] per NURBS spline; nets are (v, u, 4) for surfaces and (n, 4) for curves."""
    out = []
    for s in obj.data.splines:
        if s.type != "NURBS":
            raise ArsenalError(f"{obj.name} has a {s.type} spline; set the spline type to NURBS")
        net = _net(obj, s)
        if obj.type == "SURFACE" and s.point_count_v > 1:
            net = net.reshape(s.point_count_v, s.point_count_u, 4)
            net, kv, ov = _direction(net, s, "v")
            net, ku, ou = _direction(net.swapaxes(0, 1), s, "u")
            out.append((net.swapaxes(0, 1), (ku, kv), (ou, ov)))
        else:
            net, k, o = _direction(net, s, "u")
            out.append((net, (k,), (o,)))
    return out


def patch(obj, digits=6, x_ite=False):
    """NurbsPatchSurface per surface spline, NurbsCurve per curve spline.

    The standard's control points are Cartesian, with the weight beside them. X_ITE (checked in 16.9.3) reads them as
    already multiplied by the weight, so a weighted net needs x_ite=True to look right there, and is then wrong
    elsewhere.
    """
    if obj.type not in ("SURFACE", "CURVE"):
        raise ArsenalError(f"{obj.name} is {obj.type}; NURBS export needs a surface or curve object")
    name, shapes, counted, rational = nmtoken(obj.name), [], 0, False
    look = appearance(obj.data.materials[0] if obj.data.materials else None)
    for net, k, o in exact(obj):
        flat = net.reshape(-1, 4)
        counted += len(flat)
        weighted = bool(np.ptp(flat[:, 3]) > 1e-9)  # equal weights cancel out: leave them away
        rational |= bool(weighted)
        cartesian = flat[:, :3] if weighted and x_ite else flat[:, :3] / flat[:, 3:]
        coord = el("Coordinate", containerField="controlPoint", point=nums(cartesian, digits))
        weight = nums(flat[:, 3], digits) if weighted else None
        if len(k) == 2:
            geometry = el(
                "NurbsPatchSurface",
                [coord],
                uDimension=net.shape[1],
                vDimension=net.shape[0],
                uOrder=o[0],
                vOrder=o[1],
                uKnot=nums(k[0], 8),
                vKnot=nums(k[1], 8),
                weight=weight,
                solid="false",
            )
        else:
            geometry = el("NurbsCurve", [coord], order=o[0], knot=nums(k[0], 8), weight=weight)
        shapes.append(el("Shape", [look, geometry], DEF=f"{name}_Nurbs{len(shapes) or ''}"))
        look = el("Appearance", [el("PhysicalMaterial")]) if look is None else look
    return Fragment(
        name,
        shapes,
        components={"NURBS": 1},
        receipt={
            "tool": "nurbs",
            "source": obj.name,
            "patches": len(shapes),
            "control_points": counted,
            "rational": rational,
            "weights_for": "X_ITE only" if rational and x_ite else "the X3D standard",
        },
    )

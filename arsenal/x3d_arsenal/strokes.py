# SPDX-License-Identifier: GPL-3.0-or-later
"""Grease Pencil as ink in 3D: tapered tubes and flat fills that keep pressure, colour, holes and the order of drawing.

Everything is read from the evaluated object, so Line Art, Build, Noise, Dash, Armature and the other Grease Pencil
modifiers count without being applied.

ink       the drawing on this frame, still, or drawing itself with one pen
line_art  a camera's view of real 3D geometry as ink that stays in 3D: contours, creases and intersections
animate   a frame-by-frame drawing (or a modifier that changes over time) as a Switch, equal frames stored once
"""

import contextlib
import hashlib
import math
from dataclasses import dataclass

import bpy
import numpy as np
from mathutils import Vector
from mathutils.geometry import tessellate_polygon

from .core import (
    ArsenalError,
    Fragment,
    apply,
    clock,
    el,
    frame_kept,
    ints,
    nmtoken,
    num,
    nums,
    route,
    seconds as length_of,
    srgb,
    yup,
)


@dataclass
class Stroke:
    points: np.ndarray  # (n, 3) world, Blender frame; a cyclic stroke repeats its first point
    radii: np.ndarray
    color: np.ndarray  # linear rgba
    fill: np.ndarray | None  # linear rgba of its fill
    fill_group: tuple  # strokes that share one are cut out of each other: outline and holes
    lined: bool


def _mix(base, paint):
    out = base.copy()
    out[:3] = base[:3] * (1 - paint[3]) + paint[:3] * paint[3]
    return out


def read(obj):
    """Strokes visible now, layer by layer, in drawing order."""
    if obj.type != "GREASEPENCIL":
        raise ArsenalError(f"{obj.name} is {obj.type}, not Grease Pencil")
    ev = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
    world = np.array(ev.matrix_world)
    size, out = float(np.cbrt(abs(np.linalg.det(world[:3, :3])))), []
    for depth, layer in enumerate(ev.data.layers):
        frame = layer.current_frame()
        if layer.hide or frame is None:
            continue
        matrix = world @ np.array(layer.matrix_local)
        tint = np.array((*layer.tint_color[:3], layer.tint_factor)) if hasattr(layer, "tint_factor") else np.zeros(4)
        for i, s in enumerate(frame.drawing.strokes):
            slot = ev.data.materials[s.material_index] if s.material_index < len(ev.data.materials) else None
            style = slot.grease_pencil if slot else None
            if style and style.hide:
                continue
            p = np.array([q.position[:] for q in s.points], np.float64)
            r = np.array([q.radius for q in s.points], np.float64) * size
            paint = np.array([q.vertex_color[:] for q in s.points], np.float64).mean(0)
            ink = _mix(_mix(np.array(style.color[:] if style else (0, 0, 0, 1), np.float64), paint), tint)
            ink[3] *= float(np.mean([q.opacity for q in s.points])) * layer.opacity
            fill = None
            if style and s.fill_id and len(p) > 2:  # since 5.3 the stroke says so, not its material
                fill = _mix(
                    _mix(np.array(style.fill_color[:], np.float64), np.array(s.fill_color[:], np.float64)), tint
                )
                fill[3] *= s.fill_opacity * layer.opacity
                fill = fill if fill[3] > 0.004 else None
            keep = np.append(True, np.linalg.norm(np.diff(p, axis=0), axis=1) > 1e-7)
            p, r = p[keep], r[keep]
            if s.cyclic and len(p) > 2:
                p, r = np.vstack([p, p[:1]]), np.append(r, r[0])
            if len(p) > 1:
                group = (depth, s.fill_id) if s.fill_id else (depth, "stroke", i)
                out.append(Stroke(apply(matrix, p), r, ink, fill, group, not s.hide_stroke and ink[3] > 0.004))
    return out


def _tube(points, radii, sides):
    """Rings along a parallel-transported frame, so a tube never twists where the stroke turns. (n, sides, 3)"""
    t = np.gradient(points, axis=0)
    t /= np.maximum(np.linalg.norm(t, axis=1, keepdims=True), 1e-12)
    axis = np.eye(3)[np.abs(t[0]).argmin()]
    u = np.cross(t[0], axis)
    u /= np.linalg.norm(u)
    angles = np.linspace(0, 2 * np.pi, sides, endpoint=False)
    rings = []
    for p, r, d in zip(points, radii, t):
        u = u - d * (u @ d)
        u /= max(np.linalg.norm(u), 1e-12)
        v = np.cross(d, u)
        rings.append(p + r * (np.cos(angles)[:, None] * u + np.sin(angles)[:, None] * v))
    return np.array(rings)


def _faces(rings, sides):
    i = np.arange(rings - 1)[:, None] * sides + np.arange(sides)[None]
    j = np.arange(rings - 1)[:, None] * sides + (np.arange(sides)[None] + 1) % sides
    quads = np.stack([i, i + sides, j, j, i + sides, j + sides], -1).reshape(-1, 3)
    fan = np.arange(1, sides - 1)
    start = np.stack([np.zeros_like(fan), fan, fan + 1], -1)
    end = np.stack([np.zeros_like(fan), fan + 1, fan], -1) + (rings - 1) * sides
    return np.vstack([quads, start, end])


def _unlit(color, name=None):
    return el(
        "Appearance",
        [el("UnlitMaterial", emissiveColor=nums(srgb(color[:3]), 4), transparency=num(1 - color[3], 3))],
        DEF=name,
    )


def _fills(strokes, digits):
    """Filled outlines, holes cut out. A hair of offset per fill keeps painted layers in painting order from the
    front."""
    groups = {}
    for s in strokes:
        if s.fill is not None:
            groups.setdefault(s.fill_group, []).append(s)
    shapes = []
    for loops in groups.values():
        rings = [yup(s.points[:-1] if np.allclose(s.points[0], s.points[-1]) else s.points) for s in loops]
        triangles = np.array(tessellate_polygon([[Vector(p) for p in r] for r in rings]), np.int64).reshape(-1, 3)
        if len(triangles):
            shapes.append(
                el(
                    "Shape",
                    [
                        _unlit(loops[0].fill),
                        el(
                            "IndexedTriangleSet",
                            [el("Coordinate", point=nums(np.vstack(rings), digits))],
                            index=ints(triangles),
                            solid="false",
                        ),
                    ],
                )
            )
    return shapes


def _merged(strokes, sides, digits):
    """Still ink: one Shape per colour, however many strokes."""
    colors = {}
    for s in strokes:
        if s.lined:
            points, index, count = colors.setdefault(tuple(np.round(s.color, 4)), ([], [], [0]))
            rings = _tube(yup(s.points), s.radii, sides)
            points.append(rings.reshape(-1, 3))
            index.append(_faces(len(rings), sides) + count[0])
            count[0] += rings.shape[0] * sides
    return [
        el(
            "Shape",
            [
                _unlit(np.array(c)),
                el(
                    "IndexedTriangleSet",
                    [el("Coordinate", point=nums(np.vstack(p), digits))],
                    index=ints(np.vstack(i)),
                    solid="false",
                ),
            ],
        )
        for c, (p, i, _) in colors.items()
    ]


def _receipt(tool, obj, strokes, **more):
    return {
        "tool": tool,
        "source": obj.name,
        "strokes": len(strokes),
        "points": int(sum(len(s.points) for s in strokes)),
        "length_m": round(float(sum(np.linalg.norm(np.diff(s.points, axis=0), axis=1).sum() for s in strokes)), 4),
        "fills": sum(s.fill is not None for s in strokes),
        **more,
    }


def _curtain(strokes, times, sides, digits, name):
    """All the ink of one colour as one Shape. Each vertex carries its moment of drawing as a texture coordinate, and
    one two-pixel texture, solid then clear, slides along: a thousand strokes cost the browser one moving number."""
    colors = {}
    for s, (begin, end) in zip(strokes, times):
        if s.lined:
            along = np.append(0, np.cumsum(np.linalg.norm(np.diff(s.points, axis=0), axis=1)))
            colors.setdefault(tuple(np.round(s.color, 4)), []).append(
                (s, (begin + (end - begin) * along / along[-1]) * 0.9999)
            )
    shapes = []
    for i, (color, group) in enumerate(colors.items()):
        points, index, moment, count = [], [], [], 0
        for s, when in group:
            rings = _tube(yup(s.points), s.radii, sides)
            points.append(rings.reshape(-1, 3))
            index.append(_faces(len(rings), sides) + count)
            moment.append(np.repeat(when, sides))
            count += len(rings) * sides
        look = _unlit(np.array(color))
        look.set("alphaMode", "MASK")
        look.append(
            el(
                "PixelTexture",
                [
                    el(
                        "TextureProperties",
                        magnificationFilter="NEAREST_PIXEL",
                        minificationFilter="NEAREST_PIXEL",
                        generateMipMaps="false",
                        boundaryModeS="CLAMP_TO_EDGE",
                        boundaryModeT="CLAMP_TO_EDGE",
                    )
                ],
                image="2 1 2 0xFFFF 0xFF00",
            )
        )
        look.append(
            el("TextureTransform", DEF=f"{name}_Curtain", translation="0.5 0")
            if i == 0
            else el("TextureTransform", USE=f"{name}_Curtain")
        )
        when = np.concatenate(moment)
        shapes.append(
            el(
                "Shape",
                [
                    look,
                    el(
                        "IndexedTriangleSet",
                        [
                            el("Coordinate", point=nums(np.vstack(points), digits)),
                            el("TextureCoordinate", point=nums(np.column_stack([when, np.full(len(when), 0.5)]), 6)),
                        ],
                        index=ints(np.vstack(index)),
                        solid="false",
                    ),
                ],
            )
        )
    return shapes


def ink(obj, seconds=None, sides=6, steps=24, pen_up=0.15, loop=True, hold=0.3, digits=4, order=None, pen="curtain"):
    """The drawing on this frame. With `seconds` it draws itself at one pen speed; fills appear once their outline
    closes.

    pen="curtain" uncovers finished ink with one sliding texture, whatever the number of strokes. pen="points" moves the
    geometry instead, for browsers without alpha masks: the undrawn part of a tube is folded onto the pen tip, exact for
    strokes of up to `steps` points and sampled above, at one interpolator per stroke. The last frame is the whole
    drawing, kept for `hold` of the cycle. With loop=False it is drawn once, when a viewer arrives.
    """
    name, strokes = nmtoken(obj.name), read(obj)
    if not strokes:
        raise ArsenalError(f"{obj.name} has no visible stroke on this frame")
    if order:
        strokes = sorted(strokes, key=order)
    receipt = _receipt("ink", obj, strokes, seconds=seconds)
    if not seconds:
        return Fragment(
            name, [el("Group", _fills(strokes, digits) + _merged(strokes, sides, digits), DEF=name)], receipt=receipt
        )
    lengths = [np.linalg.norm(np.diff(s.points, axis=0), axis=1).sum() for s in strokes]
    pause = pen_up * float(np.mean(lengths))
    total = (sum(lengths) + pause * (len(strokes) - 1)) * (1 + hold)
    shapes, extra, routes, looks, closed, parts = (
        [],
        [clock(f"{name}_Hand", seconds * (1 + hold), loop)],
        [],
        {},
        {},
        {},
    )
    if not loop:  # a clock with loop off and no start time never runs by itself
        extra.append(el("ProximitySensor", DEF=f"{name}_Seen", size="1e4 1e4 1e4"))
        routes.append(route(f"{name}_Seen", "enterTime", f"{name}_Hand", "set_startTime"))
        parts = {"EnvironmentalSensor": 1}
    if pen not in ("curtain", "points"):
        raise ArsenalError("pen is 'curtain' or 'points'")
    times, at = [], 0.0
    for s, length in zip(strokes, lengths):
        times.append((at / total, min((at + length) / total, 1.0)))
        at += length + pause
        if s.fill is not None:
            closed[s.fill_group] = times[-1][1]
    if pen == "curtain":
        shapes = _curtain(strokes, times, sides, digits, name)
        if shapes:
            extra.append(el("PositionInterpolator2D", DEF=f"{name}_Pull", key="0 1", keyValue="0.5 0 -0.5 0"))
            routes += [
                route(f"{name}_Hand", "fraction_changed", f"{name}_Pull", "set_fraction"),
                route(f"{name}_Pull", "value_changed", f"{name}_Curtain", "set_translation"),
            ]
            parts |= {"Interpolation": 3, "Texturing": 3}
    for i, (s, (begin, end)) in enumerate(zip(strokes, times) if pen == "points" else ()):
        if not s.lined:
            continue
        points = yup(s.points)
        full = _tube(points, s.radii, sides)
        along = np.append(0, np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1))) / length
        along[-1] = 1
        cuts = along if len(along) <= steps else np.linspace(0, 1, steps)
        states = []
        for c in cuts:
            k = np.searchsorted(along, c, side="right")
            state = full.copy()
            state[k:] = [np.interp(c, along, points[:, a]) for a in range(3)]
            states.append(state)
        states[0], states[-1] = np.broadcast_to(points[0], full.shape), full  # nothing at all before the pen lands
        key = begin + (end - begin) * cuts
        if begin > 0:
            key, states = np.append(0, key), [states[0], *states]
        if end < 1:
            key, states = np.append(key, 1), [*states, full]
        coord, tone = f"{name}_S{i}", tuple(np.round(s.color, 4))
        if tone in looks:
            look = el("Appearance", USE=looks[tone])
        else:
            looks[tone] = f"{name}_Ink{len(looks)}"
            look = _unlit(s.color, looks[tone])
        shapes.append(
            el(
                "Shape",
                [
                    look,
                    el(
                        "IndexedTriangleSet",
                        [el("Coordinate", DEF=coord, point=nums(states[0], digits))],
                        index=ints(_faces(len(full), sides)),
                        solid="false",
                    ),
                ],
            )
        )
        extra.append(el("CoordinateInterpolator", DEF=f"{coord}_Pen", key=nums(key, 6), keyValue=nums(states, digits)))
        routes += [
            route(f"{name}_Hand", "fraction_changed", f"{coord}_Pen", "set_fraction"),
            route(f"{coord}_Pen", "value_changed", coord, "set_point"),
        ]
    fills = []
    for j, (shape, at) in enumerate(zip(_fills(strokes, digits), closed.values())):
        paint, show = f"{name}_Fill{j}", shape.find("Appearance/UnlitMaterial")
        show.set("DEF", paint)
        clear = show.get("transparency")
        show.set("transparency", "1")
        extra.append(
            el(
                "ScalarInterpolator",
                DEF=f"{paint}_Dry",
                key=nums((0, at, min(at + 0.04, 1)), 6),
                keyValue=f"1 1 {clear}",
            )
        )
        routes += [
            route(f"{name}_Hand", "fraction_changed", f"{paint}_Dry", "set_fraction"),
            route(f"{paint}_Dry", "value_changed", paint, "set_transparency"),
        ]
        fills.append(shape)
    return Fragment(name, [el("Group", fills + shapes, DEF=name)] + extra, routes, parts, receipt)


@contextlib.contextmanager
def line_art(objects=None, camera=None, radius=0.006, crease=math.radians(140), color=(0, 0, 0, 1), hidden_lines=False):
    """Ink of 3D geometry as `camera` sees it. Yields a temporary Grease Pencil object for ink() or animate().

    Blender finds contours, creases, material borders and intersections, and removes what is hidden from the camera. The
    lines lie on the model, so the finished drawing can still be walked around.
    """
    scene = bpy.context.scene
    if not (camera or scene.camera):
        raise ArsenalError("line art needs a camera: contours only exist from a point of view")
    data = bpy.data.grease_pencils.new("LineArt")
    obj = bpy.data.objects.new("LineArt", data)
    scene.collection.objects.link(obj)
    ink_material = bpy.data.materials.new("LineArt")
    bpy.data.materials.create_gpencil_data(ink_material)
    ink_material.grease_pencil.color = color
    data.materials.append(ink_material)
    data.layers.new("Lines").frames.new(scene.frame_start)
    group = None
    try:
        m = obj.modifiers.new("LineArt", "LINEART")
        if objects:
            group = bpy.data.collections.new("_LineArt")
            scene.collection.children.link(group)
            for o in objects:
                group.objects.link(o)
            m.source_type, m.source_collection = "COLLECTION", group
        else:
            m.source_type = "SCENE"
        m.target_layer, m.target_material, m.radius, m.crease_threshold = "Lines", ink_material, radius, crease
        m.stroke_depth_offset = 0  # the default shifts every line by up to 5 cm, off the edge it belongs to
        if camera:
            m.use_custom_camera, m.source_camera = True, camera
        if hidden_lines:
            m.use_multiple_levels, m.level_start, m.level_end = True, 0, 128
        bpy.context.view_layer.update()
        yield obj
    finally:
        bpy.data.objects.remove(obj)
        bpy.data.grease_pencils.remove(data)
        bpy.data.materials.remove(ink_material)
        if group:
            bpy.data.collections.remove(group)


def animate(obj, frames=None, step=1, sides=5, digits=4, loop=True):
    """Every distinct drawing once, on a Switch the clock turns: cel animation, boiling lines, line art of a moving
    scene."""
    name, pages, order, peak = nmtoken(obj.name), {}, [], 0
    with frame_kept() as scene:
        frames = list(frames or range(scene.frame_start, scene.frame_end + 1))[::step]
        for f in frames:
            scene.frame_set(f)
            strokes = read(obj)
            peak = max(peak, len(strokes))
            mark = hashlib.sha256()
            for s in strokes:
                mark.update(
                    np.round(s.points, digits).tobytes()
                    + np.round(s.radii, digits).tobytes()
                    + np.round(s.color, 3).tobytes()
                    + (b"" if s.fill is None else np.round(s.fill, 3).tobytes())
                )
            key = mark.hexdigest()
            if key not in pages:
                pages[key] = (len(pages), el("Group", _fills(strokes, digits) + _merged(strokes, sides, digits)))
            order.append(pages[key][0])
        length = length_of(scene, frames) * step
    if peak == 0:
        raise ArsenalError(f"{obj.name} draws nothing on these frames")
    switch = el("Switch", [g for _, g in pages.values()], DEF=f"{name}_Cels", whichChoice=order[0])
    turn = el(
        "IntegerSequencer", DEF=f"{name}_Turn", key=nums(np.arange(len(order)) / len(order), 6), keyValue=ints(order)
    )
    return Fragment(
        name,
        [switch, clock(f"{name}_Clock", length, loop), turn],
        [
            route(f"{name}_Clock", "fraction_changed", f"{name}_Turn", "set_fraction"),
            route(f"{name}_Turn", "value_changed", f"{name}_Cels", "set_whichChoice"),
        ],
        {"EventUtilities": 1},
        {
            "tool": "animate",
            "source": obj.name,
            "frames": len(order),
            "drawings": len(pages),
            "most_strokes": peak,
            "seconds": round(length, 4),
        },
    )

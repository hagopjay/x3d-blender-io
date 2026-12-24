# SPDX-License-Identifier: GPL-3.0-or-later
"""Theatre tricks: worlds behind mirrors, walls of screens, and a film's cameras running live in the browser.

two_worlds  one place, two times: a mirror that shows the ballroom as it was, while the camera sees it as it is (Cycles)
reflected   the same trick for X3D, with no render to texture: the other world, really built, behind the glass
wall        any number of screens on one film, one texture and one draw call, each showing its own part or all of it
cameras     every camera move and every cut of a film as one Viewpoint, so the browser plays the film in the live scene
"""

import math
import os

import bpy
import numpy as np
from mathutils import Matrix

from .core import ArsenalError, Fragment, clock, el, frame_kept, ints, nmtoken, nums, route, yup

TOUCHES = {"MESH", "CURVE", "SURFACE", "META", "FONT", "VOLUME", "CURVES", "POINTCLOUD"}


def two_worlds(here, beyond, name="Worlds"):
    """Objects of `here` are seen by the camera and never in a mirror. Objects of `beyond`, standing in the same place,
    are seen in mirrors and nowhere else. The lamps in each list light only that list. What is in neither, such as the
    room, is shared.

    Anything glossy is a mirror here, so a polished floor shows the other world too, which is usually what one wants of
    a ghost story. Returns a function that undoes it all.
    """
    here, beyond = list(here), list(beyond)
    both = set(here) & set(beyond)
    if both:
        raise ArsenalError(f"{next(iter(both)).name} cannot be in both worlds; leave shared things out of both lists")
    flags = (
        "visible_camera",
        "visible_diffuse",
        "visible_glossy",
        "visible_transmission",
        "visible_volume_scatter",
        "visible_shadow",
    )
    was = {o: {f: getattr(o, f) for f in flags} for o in here + beyond}
    linked = {
        o: (o.light_linking.receiver_collection, o.light_linking.blocker_collection)
        for o in here + beyond
        if o.type == "LIGHT"
    }
    made = []
    for objects, label in ((here, "here"), (beyond, "beyond")):
        lit = bpy.data.collections.new(f"{name} {label}")
        made.append(lit)
        shared = [o for o in bpy.context.scene.objects if o not in was and o.type in TOUCHES]
        for o in [o for o in objects if o.type in TOUCHES] + shared:
            lit.objects.link(o)
        for o in objects:
            if o.type == "LIGHT":
                o.light_linking.receiver_collection = o.light_linking.blocker_collection = lit
            elif label == "here":
                o.visible_glossy = False
            else:
                o.visible_camera = o.visible_diffuse = o.visible_transmission = o.visible_volume_scatter = False

    def undo():
        for o, values in was.items():
            for flag, value in values.items():
                setattr(o, flag, value)
        for o, (receivers, blockers) in linked.items():
            o.light_linking.receiver_collection, o.light_linking.blocker_collection = receivers, blockers
        for c in made:
            bpy.data.collections.remove(c)

    return undo


def reflected(fragment, point, normal, name=None):
    """A Fragment turned inside out through a plane given in Blender axes: put it behind a hole in the wall and the hole
    is a mirror.

    A reflection is a scale of -1 along the normal, so every browser can draw it. Faces wind the other way after it, and
    browsers differ in whether they turn them back, so the geometry is made two-sided.
    """
    n, p = yup(np.asarray(normal, float)), yup(np.asarray(point, float))
    n = n / np.linalg.norm(n)
    axis = np.cross((0, 0, 1), n)
    turn = (
        (*(axis / np.linalg.norm(axis)), math.acos(np.clip(n[2], -1, 1)))
        if np.linalg.norm(axis) > 1e-9
        else (0, 1, 0, 0 if n[2] > 0 else math.pi)
    )
    for node in (d for top in fragment.nodes for d in top.iter()):
        if node.tag in (
            "IndexedFaceSet",
            "IndexedTriangleSet",
            "TriangleSet",
            "Box",
            "Sphere",
            "Cylinder",
            "Cone",
            "Extrusion",
            "Rectangle2D",
            "IndexedTriangleStripSet",
            "IndexedTriangleFanSet",
            "IndexedQuadSet",
            "QuadSet",
            "ElevationGrid",
        ) and not node.get("USE"):
            node.set("solid", "false")
    # stand on the plane with z along the normal, flip z, and go back: T(p) R(turn) S(1, 1, -1) R(-turn) T(-p)
    inner = el(
        "Transform", [el("Transform", fragment.nodes, translation=nums(-p, 6))], rotation=nums((*turn[:3], -turn[3]), 6)
    )
    outer = el(
        "Transform",
        [inner],
        DEF=name or f"{fragment.name}_Beyond",
        translation=nums(p, 6),
        rotation=nums(turn, 6),
        scale="1 1 -1",
    )
    return Fragment(
        name or f"{fragment.name}_Beyond",
        [outer],
        fragment.routes,
        dict(fragment.components),
        {**fragment.receipt, "reflected": True},
    )


# -- screens
# ---------------------------------------------------------------------------------------------------------------


def tiles(columns, rows, picture=None):
    """UV rectangles (u0, v0, u1, v1) for a wall read left to right from the top. picture: a list that gives each screen
    its part of the film as (column, row, columns, rows) of an atlas, "all" for the whole film, or None for one picture
    spread over the whole wall."""
    out = []
    for k in range(columns * rows):
        part = picture[k % len(picture)] if picture else (k % columns, k // columns, columns, rows)
        c, r, cs, rs = (0, 0, 1, 1) if part == "all" else part
        out.append((c / cs, 1 - (r + 1) / rs, (c + 1) / cs, 1 - r / rs))
    return out


def wall(
    path,
    columns=4,
    rows=3,
    size=(1.0, 0.5625),
    gap=0.04,
    bend=0.0,
    picture=None,
    name="Wall",
    brightness=1.0,
    build=True,
):
    """A wall of screens playing one film: (Blender object or None, Fragment). `bend` is the angle in degrees between
    neighbouring columns.

    A browser may refuse to decode a dozen films at once. It has no trouble with one, whatever is cut into it.
    """
    if columns < 1 or rows < 1:
        raise ArsenalError("a wall has at least one screen")
    points, uvs, step = [], [], size[0] + gap
    for k, (u0, v0, u1, v1) in enumerate(tiles(columns, rows, picture)):
        c, r = k % columns - (columns - 1) / 2, (rows - 1) / 2 - k // columns
        if bend:
            angle = math.radians(bend) * c
            radius = step / 2 / math.tan(math.radians(bend) / 2)
            middle, side = (
                np.array([radius * math.sin(angle), -radius * (1 - math.cos(angle)), 0]),
                np.array([math.cos(angle), -math.sin(angle), 0]),
            )
        else:
            middle, side = np.array([c * step, 0, 0]), np.array([1.0, 0, 0])
        middle = middle + [0, 0, r * (size[1] + gap)]
        for sx, sz, u, v in ((-1, -1, u0, v0), (1, -1, u1, v0), (1, 1, u1, v1), (-1, 1, u0, v1)):
            points.append(middle + side * sx * size[0] / 2 + [0, 0, sz * size[1] / 2])
            uvs.append((u, v))
    points, uvs, count = np.array(points), np.array(uvs), columns * rows
    quads = np.arange(4 * count).reshape(-1, 4)
    name = nmtoken(name)
    texture = el(
        "MovieTexture",
        DEF=f"{name}_Film",
        url=f'"{os.path.basename(path)}"',
        loop="true",
        containerField="emissiveTexture",
    )
    look = el(
        "Appearance",
        [
            el(
                "PhysicalMaterial",
                [texture],
                baseColor="0 0 0",
                metallic="0",
                roughness="1",
                emissiveColor=nums((min(brightness, 1.0),) * 3),
            )
        ],
    )
    faces = np.concatenate([quads[:, [0, 1, 2]], quads[:, [0, 2, 3]]])
    shape = el(
        "Shape",
        [
            look,
            el(
                "IndexedTriangleSet",
                [el("Coordinate", point=nums(yup(points), 4)), el("TextureCoordinate", point=nums(uvs, 5))],
                index=ints(faces),
                solid="false",
            ),
        ],
        DEF=f"{name}_Screens",
    )
    fragment = Fragment(
        name,
        [el("Transform", [shape], DEF=name)],
        components={"Shape": 4},
        receipt={"tool": "stage.wall", "screens": count, "films": 1, "draw_calls": 1},
    )
    if not build:
        return None, fragment
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata([tuple(map(float, p)) for p in points], [], quads.tolist())
    mesh.uv_layers.new(name="UV").data.foreach_set("uv", uvs[quads.ravel()].astype(np.float32).ravel())
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.scene.collection.objects.link(obj)
    material = bpy.data.materials.new(name)
    nodes, links = material.node_tree.nodes, material.node_tree.links
    shader = next(n for n in nodes if n.type == "BSDF_PRINCIPLED")
    film = nodes.new("ShaderNodeTexImage")
    film.image = bpy.data.images.load(path, check_existing=True)
    if film.image.source == "MOVIE":
        film.image_user.frame_duration, film.image_user.use_auto_refresh, film.image_user.use_cyclic = (
            film.image.frame_duration,
            True,
            True,
        )
    shader.inputs["Base Color"].default_value = (0, 0, 0, 1)
    shader.inputs["Emission Strength"].default_value = brightness
    links.new(film.outputs["Color"], shader.inputs["Emission Color"])
    mesh.materials.append(material)
    return obj, fragment


# -- the film, live
# ------------------------------------------------------------------------------------------------------------


def cameras(shots, name="Film", tolerance=0.004, loop=True):
    """shots: [{"start", "end", "camera" (optional, else the scene's or its markers')}], frames inclusive and in order.

    One Viewpoint follows them all. At a cut two keys share almost the same moment, so the picture jumps as it does in
    the film. Turn the Viewpoint's TimeSensor off and the viewer may walk away from the film into the scene it was shot
    in.
    """
    scene, rate = bpy.context.scene, bpy.context.scene.render.fps / bpy.context.scene.render.fps_base
    if any(b["start"] <= a["end"] for a, b in zip(shots, shots[1:])):
        raise ArsenalError("shots must be in order and must not overlap")
    aspect = scene.render.resolution_x / scene.render.resolution_y
    keys, places, turns, angles, unreduced, total = [], [], [], [], 0, sum(s["end"] - s["start"] + 1 for s in shots)
    done, worst = 0, 0.0
    with frame_kept():
        for shot in shots:
            eye, turn, angle = [], [], []
            frames = range(shot["start"], shot["end"] + 1)
            for f in frames:
                scene.frame_set(f)
                camera = shot.get("camera") or scene.camera
                camera = bpy.data.objects[camera] if isinstance(camera, str) else camera
                if camera is None or camera.data.type != "PERSP":
                    raise ArsenalError(f"no perspective camera at frame {f}")
                place, way, _ = camera.evaluated_get(bpy.context.evaluated_depsgraph_get()).matrix_world.decompose()
                q = (Matrix.Rotation(-math.pi / 2, 3, "X") @ way.to_matrix()).to_quaternion()
                if turn and q.dot(turn[-1]) < 0:
                    q.negate()
                eye.append(tuple(place))
                turn.append(q)
                angle.append(
                    2 * math.atan(math.tan(camera.data.angle / 2) / max(aspect, 1.0))
                )  # X3D measures the smaller side
            eye, turn = yup(np.array(eye)), np.array([tuple(q) for q in turn])
            kept, error = _camera_keys(eye, turn, np.array(angle), tolerance)
            worst, unreduced = max(worst, error), unreduced + len(eye)
            for k, moment in [(k, done + k) for k in kept] + [
                (len(eye) - 1, done + len(eye) - 1e-3)
            ]:  # the last frame holds until the cut
                keys.append(moment / total)
                places.append(eye[k])
                turns.append(turn[k])
                angles.append(angle[k])
            done += len(eye)
    keys[-1] = 1.0
    turns = np.array(turns)
    half = np.arccos(np.clip(turns[:, 0], -1, 1))
    axis = turns[:, 1:] / np.maximum(np.sin(half), 1e-9)[:, None]
    axis[np.sin(half) < 1e-6] = (0, 1, 0)
    spin = np.column_stack([axis, 2 * half])
    n = nmtoken(name)
    view = el(
        "Viewpoint",
        DEF=f"{n}_View",
        description=name,
        position=nums(places[0]),
        orientation=nums(spin[0], 6),
        fieldOfView=nums([angles[0]]),
        retainUserOffsets="false",
    )
    parts = [("PositionInterpolator", "position", places, 4), ("OrientationInterpolator", "orientation", spin, 6)]
    if np.ptp(angles) > 1e-5:
        parts.append(("ScalarInterpolator", "fieldOfView", angles, 5))
    nodes, routes = [view, clock(f"{n}_Clock", total / rate, loop)], []
    for kind, field, values, digits in parts:
        nodes.append(el(kind, DEF=f"{n}_{field}", key=nums(keys, 7), keyValue=nums(values, digits)))
        routes += [
            route(f"{n}_Clock", "fraction_changed", f"{n}_{field}", "set_fraction"),
            route(f"{n}_{field}", "value_changed", f"{n}_View", f"set_{field}"),
        ]
    return Fragment(
        n,
        nodes,
        routes,
        receipt={
            "tool": "stage.cameras",
            "shots": len(shots),
            "seconds": round(total / rate, 3),
            "keys": len(keys),
            "frames": unreduced,
            "max_error_m": round(worst, 5),
            "tolerance_m": tolerance,
        },
    )


def _camera_keys(eye, turn, angle, tolerance):
    """Keys whose straight lines and slerps keep the eye, a point two metres ahead and one above it within the
    tolerance."""
    from .motion import _slerped, _turned, reduce_keys

    if len(eye) == 1:
        return [0], 0.0
    marks = np.array([[0, 0, 0], [0, 0, -2.0], [0, 1.0, 0]])
    truth, limit, frames = _turned(turn, marks) + eye[:, None], tolerance, np.arange(len(eye))
    zoom = np.column_stack([angle * 2, angle * 0, angle * 0])[:, None]  # an angle is worth its sweep at two metres
    while True:
        keep, _ = reduce_keys(np.concatenate([truth, zoom], 1), limit)
        line = np.stack([np.interp(frames, keep, eye[keep, i]) for i in range(3)], 1)
        error = float(np.linalg.norm(_turned(_slerped(turn, keep), marks) + line[:, None] - truth, axis=2).max())
        if error <= tolerance or len(keep) == len(eye):
            return keep, error
        limit *= 0.6

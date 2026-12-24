# SPDX-License-Identifier: GPL-3.0-or-later
"""The scenes of the sizzle reel, each a short use of the arsenal.   python examples/heroes.py <folder> [names…]

drawing   a temple that draws itself as a blueprint, hidden lines and all, then turns to stone
collapse  the same temple, its drums and blocks as rigid bodies, hit by a ball; plays backwards as well
graph     the node graph of the megacity as a thing you can walk around
sabotage  the same streets before and after the builder's repair, at the setting the saboteur found
ghost     one walker three times: joints, quads, skin
splats    the walker as Gaussian splats made without a camera
"""

import math
import os
import sys

import bpy
import numpy as np
from mathutils.kdtree import KDTree

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from x3d_arsenal import body, graph, motion, ninja, scale, splats, strokes  # noqa: E402
from x3d_arsenal.core import (
    Fragment,
    World,
    appearance,
    by_material,
    drawn_mesh,
    el,
    evaluated_mesh,
    material_of,
    nmtoken,
    nums,
    route,
    triangle_set,
)  # noqa: E402


def fresh():
    bpy.ops.wm.read_factory_settings(use_empty=True)


def paint(name, color, rough=0.6, metal=0.0):
    m = bpy.data.materials.get(name) or bpy.data.materials.new(name)
    b = m.node_tree.nodes["Principled BSDF"].inputs
    b["Base Color"].default_value, b["Roughness"].default_value, b["Metallic"].default_value = (*color, 1), rough, metal
    return m


def mesh(name, points, faces, material, at=(0, 0, 0), smooth=False):
    data = bpy.data.meshes.new(name)
    data.from_pydata([tuple(p) for p in points], [], faces)
    data.materials.append(material)
    if smooth:
        data.shade_smooth()
        data.set_sharp_from_angle(angle=math.radians(35))
    o = bpy.data.objects.new(name, data)
    o.location = at
    bpy.context.scene.collection.objects.link(o)
    return o


def lathe(name, profile, material, a0=0.0, a1=2 * math.pi, steps=48, at=(0, 0, 0)):
    """A solid of revolution between two angles; a full turn closes on itself, a part gets end faces. profile: [(r, z),
    …] closed loop."""
    full, n, k = (
        abs(a1 - a0 - 2 * math.pi) < 1e-9,
        len(profile),
        steps if abs(a1 - a0 - 2 * math.pi) < 1e-9 else steps + 1,
    )
    points, faces = [], []
    for i in range(k):
        a = a0 + (a1 - a0) * i / steps
        points += [(r * math.cos(a), r * math.sin(a), z) for r, z in profile]
    for i in range(steps):
        j = (i + 1) % k
        for p in range(n):
            q = (p + 1) % n
            faces.append((i * n + p, j * n + p, j * n + q, i * n + q))
    if not full:
        faces += [tuple(range(n))[::-1], tuple((k - 1) * n + p for p in range(n))]
    middle = np.mean(points, 0)
    return mesh(name, np.array(points) - middle, faces, material, tuple(np.array(at) + middle), smooth=True)


def drum(name, r0, r1, z0, z1, material, at, sides=20):
    ring = lambda r, z: [
        (r * math.cos(2 * math.pi * i / sides), r * math.sin(2 * math.pi * i / sides), z) for i in range(sides)
    ]  # noqa: E731
    h = (z1 - z0) / 2
    faces = [(i, (i + 1) % sides, sides + (i + 1) % sides, sides + i) for i in range(sides)] + [
        tuple(range(sides))[::-1],
        tuple(range(sides, 2 * sides)),
    ]
    return mesh(name, ring(r0, -h) + ring(r1, h), faces, material, (*at, (z0 + z1) / 2), smooth=True)


def temple(columns=10, drums=4, dome_rows=4, blocks=20):
    """A round temple in loose stones: three steps, columns of drums, a ring of blocks, a dome of wedges, a gold
    finial."""
    marble, warm, gold = (
        paint("Marble", (0.83, 0.79, 0.72), 0.55),
        paint("Sandstone", (0.72, 0.55, 0.38), 0.7),
        paint("Gold", (1, 0.62, 0.18), 0.25, 1),
    )
    steps = [drum(f"Step{i}", 5.6 - 0.5 * i, 5.6 - 0.5 * i, 0.3 * i, 0.3 * (i + 1), warm, (0, 0), 64) for i in range(3)]
    stones, top = [], 0.9
    height = 4.4
    for c in range(columns):
        a = 2 * math.pi * (c + 0.5) / columns
        at = (3.7 * math.cos(a), 3.7 * math.sin(a))
        for d in range(drums):
            r = lambda t: 0.42 - 0.08 * t  # noqa: E731
            stones.append(
                drum(
                    f"Drum{c}_{d}",
                    r(d / drums),
                    r((d + 1) / drums),
                    top + height * d / drums,
                    top + height * (d + 1) / drums,
                    marble,
                    at,
                )
            )
        stones.append(drum(f"Capital{c}", 0.40, 0.58, top + height, top + height + 0.25, marble, at))
    z = top + height + 0.25
    for b in range(blocks):
        a = 2 * math.pi / blocks
        stones.append(
            lathe(
                f"Ring{b}",
                [(3.1, z), (4.3, z), (4.3, z + 0.55), (4.5, z + 0.55), (4.5, z + 0.8), (3.1, z + 0.8)],
                warm,
                a * b,
                a * (b + 1),
                4,
            )
        )
    z += 0.8
    angle = lambda i: math.pi / 2 * i / dome_rows * 0.94  # noqa: E731
    for i in range(dome_rows):
        count = (16, 16, 12, 8)[min(i, 3)]
        arc = [angle(i) + (angle(i + 1) - angle(i)) * t / 3 for t in range(4)]
        profile = [(3.75 * math.cos(t), z + 3.3 * math.sin(t)) for t in arc] + [
            (3.35 * math.cos(t), z + 2.9 * math.sin(t)) for t in arc[::-1]
        ]
        for w in range(count):
            a = 2 * math.pi / count
            stones.append(lathe(f"Dome{i}_{w}", profile, marble, a * w, a * (w + 1), 4))
    tip = z + 3.3 * math.sin(angle(dome_rows))
    stones.append(
        lathe(
            "Finial",
            [
                (0.001, tip - 0.1),
                (0.42, tip - 0.1),
                (0.42, tip + 0.1),
                (0.14, tip + 0.25),
                (0.12, tip + 0.55),
                (0.3, tip + 0.75),
                (0.22, tip + 1.0),
                (0.001, tip + 1.5),
            ],
            gold,
            steps=20,
        )
    )
    bpy.context.view_layer.update()
    return steps, stones


def eye(at, look, fov=0.7):
    from mathutils import Vector

    data = bpy.data.cameras.new("Eye")
    data.sensor_fit, data.angle = "VERTICAL", fov
    o = bpy.data.objects.new("Eye", data)
    o.location = at
    o.rotation_euler = (Vector(at) - Vector(look)).to_track_quat("Z", "Y").to_euler()
    bpy.context.scene.collection.objects.link(o)
    bpy.context.scene.camera = o
    bpy.context.view_layer.update()
    return o


SUN = [
    el("NavigationInfo", headlight="false", type='"EXAMINE" "ANY"'),
    el("DirectionalLight", direction="-0.6 -0.55 -0.6", color="1 0.86 0.66", intensity="3.4"),
    el("DirectionalLight", direction="0.7 -0.3 0.5", color="0.45 0.6 1", intensity="1.2"),
    el("DirectionalLight", direction="0.2 0.8 -0.6", color="0.5 0.6 0.9", intensity="0.7"),
]


def drawing(folder, seconds=7.5, hold=0.6):
    fresh()
    steps, stones = temple()
    camera = eye((11, -13.5, 6.2), (0, 0, 4.6))
    solids = [*steps, *stones]
    # the outline follows whole shapes, not every joint of the masonry: merge stones that touch before looking for lines
    with strokes.line_art(solids, camera, radius=0.02, crease=math.radians(150), color=(0.75, 0.9, 1, 1)) as lines:
        middle = lambda s: float(s.points[:, 2].mean())  # noqa: E731
        ink = strokes.ink(lines, seconds=seconds, sides=4, pen_up=0, hold=hold, digits=3, order=middle)
    share = 1 / (1 + hold)
    parts, extra, routes = {}, [], []
    for o in solids:
        for i, part in by_material(drawn_mesh(o)).items():
            parts.setdefault(material_of(o, i), []).append(part)
    shapes = []
    for m, pieces in parts.items():
        base = np.cumsum([0] + [len(p.points) for p in pieces])
        whole = type(pieces[0])(
            np.concatenate([p.points for p in pieces]),
            np.concatenate([p.triangles + b for p, b in zip(pieces, base)]),
            np.concatenate([p.normals for p in pieces]),
            None,
            np.zeros(sum(len(p.triangles) for p in pieces), int),
        )
        look = appearance(m)
        surface = look.find("PhysicalMaterial")
        d = nmtoken(m.name) + "_Stone"
        surface.set("DEF", d)
        surface.set("transparency", "1")
        extra.append(
            el(
                "ScalarInterpolator",
                DEF=d + "_Fade",
                key=nums([0, share * 0.93, share * 1.06, 1], 4),
                keyValue="1 1 0 0",
            )
        )
        routes += [
            route("LineArt_Hand", "fraction_changed", d + "_Fade", "set_fraction"),
            route(d + "_Fade", "value_changed", d, "set_transparency"),
        ]
        shapes.append(el("Shape", [look, triangle_set(whole, digits=4)]))
    stone = Fragment("Stone", [el("Group", shapes, DEF="Stone"), *extra], routes)
    print(ink.receipt)
    return (
        World("A drawing that becomes the world")
        .add(*SUN, el("Background", skyColor="0.02 0.07 0.20"), ink, stone)
        .save(os.path.join(folder, "drawing.x3d"))
    )


def collapse(folder, frames=132):
    fresh()
    steps, stones = temple()
    bpy.ops.mesh.primitive_plane_add(size=200)
    ground = bpy.context.object
    bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=4, radius=1.35, location=(13, -15.5, 4.0))
    ball = bpy.context.object
    ball.name = "Ball"
    ball.data.shade_smooth()
    ball.data.materials.append(paint("Iron", (0.12, 0.13, 0.16), 0.3, 1))
    scene = bpy.context.scene
    scene.render.fps = 30
    ninja.fall(
        [*stones, ball],
        [*steps, ground],
        frames=frames,
        bounce=0.05,
        friction=0.8,
        push=lambda o: (-26, 31, 3.5) if o == ball else None,
    )
    f = motion.rigid([*stones, ball], range(1, frames + 1), tolerance=0.01, loop=True, name="Collapse")
    print(f.receipt)
    still = [el("Shape", [appearance(material_of(o)), triangle_set(drawn_mesh(o), digits=4)]) for o in steps]
    floor = el(
        "Transform",
        [
            el(
                "Shape",
                [
                    el(
                        "Appearance",
                        [el("PhysicalMaterial", baseColor="0.05 0.09 0.18", roughness="0.9", metallic="0")],
                    ),
                    el("Box", size="200 0.02 200"),
                ],
            )
        ],
        translation="0 -0.02 0",
    )
    # the same motion backwards: turn the clock's fraction round before the interpolators see it
    paths = [
        World("Collapse")
        .add(*SUN, el("Background", skyColor="0.02 0.07 0.20"), Fragment("Base", [*still, floor]), f)
        .save(os.path.join(folder, "collapse.x3d"))
    ]
    turn = el("ScalarInterpolator", DEF="Rewind", key="0 0.45 1", keyValue="1 0 0")
    next(n for n in f.nodes if n.tag == "TimeSensor").set("cycleInterval", "8.5")  # 3.8 s of rebuilding, then it stands
    routes = [route("Collapse_Clock", "fraction_changed", "Rewind", "set_fraction")]
    for r in f.routes:
        if r.get("fromNode") == "Collapse_Clock":
            r.set("fromNode", "Rewind")
            r.set("fromField", "value_changed")
    back = Fragment("Back", [*f.nodes, turn], routes + f.routes, f.components, f.receipt)
    paths.append(
        World("Rebuilt")
        .add(*SUN, el("Background", skyColor="0.02 0.07 0.20"), Fragment("Base", [*still, floor]), back)
        .save(os.path.join(folder, "rebuild.x3d"))
    )
    return paths


def city(stop=None):
    from studio.bench import Bench
    from studio.missions import MEGACITY

    fresh()
    b = Bench()
    for s in MEGACITY["stages"]:
        b.apply(s["ops"])
    if stop is None:
        for name in ("overlap", "scale", "box", "instances"):
            for s in MEGACITY["repairs"][name]:
                b.apply(s["ops"])
    return b


def graph_scene(folder):
    b = city()
    w = graph.world(b.tree, width=26.0)
    print(w.receipt)
    return (
        World("The graph that makes the city")
        .add(
            el("NavigationInfo", headlight="true", type='"EXAMINE" "ANY"'),
            el("Background", skyColor="0.01 0.015 0.03"),
            w,
        )
        .save(os.path.join(folder, "graph.x3d"))
    )


def sabotage(folder):
    for label, stop in (("broken", 1), ("repaired", None)):
        b = city(stop)
        b.values({"Width": 16, "Blocks": 1000})
        cloud = b.cloud()
        near = np.linalg.norm(cloud.matrices[:, :2, 3] - [300, -300], axis=1) < 900
        cloud = scale.Cloud(cloud.prototypes, cloud.which[near], cloud.matrices[near], cloud.colors[near])
        print(label, near.sum(), scale.write_tiles(cloud, os.path.join(folder, label), title=label, tiles=3)[1])


def bones(arm, name="Bones"):
    """The skeleton as one mesh, each bone a slim octahedron that rides its own bone."""
    points, faces, groups = [], [], []
    for bone in arm.data.bones:
        a, b = arm.matrix_world @ bone.head_local, arm.matrix_world @ bone.tail_local
        along = b - a
        side = along.orthogonal().normalized()
        other = along.cross(side).normalized()
        w, k = max(along.length * 0.11, 0.012), len(points)
        points += [
            a,
            *(
                a + along * 0.18 + (side * math.cos(t) + other * math.sin(t)) * w
                for t in (0, math.pi / 2, math.pi, 3 * math.pi / 2)
            ),
            b,
        ]
        faces += [(k, k + 1 + i, k + 1 + (i + 1) % 4) for i in range(4)] + [
            (k + 5, k + 1 + (i + 1) % 4, k + 1 + i) for i in range(4)
        ]
        groups.append((bone.name, range(k, k + 6)))
    o = mesh(name, points, faces, paint("Bone", (1, 0.45, 0.08), 0.4))
    for bone, index in groups:
        o.vertex_groups.new(name=bone).add(list(index), 1, "REPLACE")
    o.modifiers.new("Armature", "ARMATURE").object = arm
    bpy.context.view_layer.update()
    return o


def ghost(folder):
    fresh()
    high = body.mannequin()
    low, receipt = body.retopo(high, faces=1500)
    low.data.materials.clear()
    low.data.materials.append(paint("Skin", (0.16, 0.42, 0.95), 0.35, 0.1))
    low.data.shade_smooth()
    arm, _ = body.rig(low, "Walker")
    walked = body.walk(arm)
    print(receipt, walked)
    sticks = bones(arm)
    frames = range(1, 33)
    skeleton, skin = motion.deform(sticks, frames, 2e-4), motion.deform(low, frames, 2e-4)
    sticks_shape = skeleton.nodes[0]
    sticks_shape.find("IndexedFaceSet").set("creaseAngle", "0.3")
    edges = np.array([e.vertices[:] for e in low.data.edges])
    name = nmtoken(low.name)
    # the wire shares the skin's very points, so it cannot drift from it
    wire = el(
        "Shape",
        [
            el(
                "Appearance",
                [el("UnlitMaterial", emissiveColor="0.35 0.95 0.85"), el("LineProperties", linewidthScaleFactor="1.4")],
            ),
            el(
                "IndexedLineSet",
                [el("Coordinate", USE=f"{name}_Points")],
                coordIndex=" ".join(f"{a} {b} -1" for a, b in edges),
            ),
        ],
    )
    solid = skin.nodes[0]
    walkers = Fragment(
        "Walkers",
        [
            el("Transform", [solid], translation="1.15 0 0"),
            el("Transform", [sticks_shape], translation="-1.15 0 0"),
            el("Transform", [wire]),
            *[n for f in (skeleton, skin) for n in f.nodes[1:]],
        ],
        skeleton.routes + skin.routes,
        {**skeleton.components, **skin.components},
    )
    floor = el(
        "Shape",
        [
            el("Appearance", [el("PhysicalMaterial", baseColor="0.03 0.04 0.07", roughness="0.6", metallic="0")]),
            el(
                "IndexedFaceSet",
                [el("Coordinate", point="-30 0 -30 -30 0 30 30 0 30 30 0 -30")],
                coordIndex="0 1 2 3 -1",
                solid="false",
            ),
        ],
    )
    path = (
        World("One walker, three ways to see it")
        .add(*SUN, el("Background", skyColor="0.015 0.02 0.04"), Fragment("Floor", [floor]), walkers)
        .save(os.path.join(folder, "ghost.x3d"))
    )
    bpy.context.scene.frame_set(9)
    high.hide_viewport = False
    return path


def splat_scene(folder, count=90000):
    fresh()
    figure = body.mannequin(detail=3)
    s = splats.from_mesh(figure, count, cover=2.2, thickness=0.08)
    p = s.positions
    whole = evaluated_mesh(figure)  # paint light into the splats: they carry colour, not normals
    tree = KDTree(len(whole.points))
    for i, q in enumerate(whole.points):
        tree.insert(q, i)
    tree.balance()
    n = whole.normals[[tree.find(q)[1] for q in p]]
    warm, cool = np.clip(n @ [0.64, -0.55, 0.53], 0, 1), np.clip(n @ [-0.8, 0.1, 0.55], 0, 1)
    shade = np.array([0.05, 0.07, 0.13]) + warm[:, None] * [0.12, 0.72, 0.70] + cool[:, None] * [0.85, 0.22, 0.45]
    s.sh[:, 0] = (np.clip(shade, 0, 1) - 0.5) / 0.28209479177387814
    f = splats.fragment(s, "Figure")
    print(f.receipt)
    return (
        World("Splats without a camera")
        .add(el("Background", skyColor="0.015 0.02 0.04"), f)
        .save(os.path.join(folder, "splats.x3d"))
    )


SCENES = {
    "drawing": drawing,
    "collapse": collapse,
    "graph": graph_scene,
    "sabotage": sabotage,
    "ghost": ghost,
    "splats": splat_scene,
}

if __name__ == "__main__":
    where = os.path.abspath(sys.argv[1])
    os.makedirs(where, exist_ok=True)
    for scene in sys.argv[2:] or SCENES:
        print(scene, SCENES[scene](where))

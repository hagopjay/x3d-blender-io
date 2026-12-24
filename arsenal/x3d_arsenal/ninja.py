# SPDX-License-Identifier: GPL-3.0-or-later
"""Small sharp tools: things bpy can do that few scripts use, each chosen because an X3D world gets better for it.

clean_room   work in Blender and leave nothing behind, whatever happens inside
ask          use Geometry Nodes as a calculator: numpy points in, any field out
fuse         weld a pile of overlapping parts into one closed skin through signed distance grids
peel         delete every face nobody could ever see from outside
lods         levels of detail whose switch distances come from the measured error, in pixels
one_draw     many objects and materials as one mesh with one baked material
shatter      break a solid into closed convex-cut pieces, ready for rigid bodies
frame        the camera that just fits these objects
Link         a live link: only the X3D fields that really changed since you last looked
"""

import contextlib
import math

import bmesh
import bpy
import numpy as np
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from mathutils.kdtree import KDTree

from .body import distance
from .core import (
    ArsenalError,
    Fragment,
    appearance,
    drawn_mesh,
    el,
    evaluated_mesh,
    material_of,
    nmtoken,
    num,
    nums,
    principled,
    srgb,
    triangle_set,
    yup,
)
from .light import bake_material, only
from .scale import _toward

_KINDS = (
    "objects",
    "meshes",
    "materials",
    "images",
    "node_groups",
    "curves",
    "cameras",
    "lights",
    "armatures",
    "actions",
    "collections",
    "worlds",
    "volumes",
    "pointclouds",
    "metaballs",
    "texts",
    "brushes",
    "lattices",
    "lightprobes",
    "speakers",
    "cache_files",
    "sounds",
    "movieclips",
)


@contextlib.contextmanager
def clean_room(keep=()):
    """Everything made inside is removed at the end, except what `keep` names (it may be filled in during the block)."""
    kinds = [k for k in _KINDS if hasattr(bpy.data, k)]
    before = {k: {i.as_pointer() for i in getattr(bpy.data, k)} for k in kinds}
    try:
        yield
    finally:
        held, todo = set(), list(keep)
        while todo:  # what is kept keeps its mesh, materials, trees and images
            item = todo.pop()
            if item.as_pointer() in held:
                continue
            held.add(item.as_pointer())
            todo += [i for i, users in bpy.data.user_map().items() if item in users]
        bpy.data.batch_remove(
            [i for k in kinds for i in getattr(bpy.data, k) if i.as_pointer() not in before[k] | held]
        )


def ask(points, nodes, links, answer, kind="FLOAT", **objects):
    """Evaluate a field at your own points and get numpy back: `nodes` and `links` as graph.build takes them.

    The points arrive as the ordinary Position field. `answer` is [node id, socket]; `objects` fill Object sockets by
    node id.
    """
    from .graph import build
    from .volume import _hosted

    points = np.asarray(points, np.float32).reshape(-1, 3)
    cloud = bpy.data.meshes.new("x3d_arsenal_points")
    cloud.vertices.add(len(points))
    cloud.vertices.foreach_set("co", points.ravel())
    holder = bpy.data.objects.new("x3d_arsenal_points", cloud)
    bpy.context.scene.collection.objects.link(holder)
    width, key, dtype = {
        "FLOAT": (1, "value", np.float32),
        "INT": (1, "value", np.int32),
        "BOOLEAN": (1, "value", bool),
        "FLOAT_VECTOR": (3, "vector", np.float32),
        "FLOAT_COLOR": (4, "color", np.float32),
    }[kind]
    tree = build(
        {
            "name": "x3d_arsenal_ask",
            "type": "GeometryNodeTree",
            "interface": [{"name": "Geometry", "in_out": "OUTPUT", "type": "NodeSocketGeometry"}],
            "nodes": [
                *nodes,
                {"id": "_in", "type": "GeometryNodeObjectInfo", "props": {"transform_space": "ORIGINAL"}},
                {
                    "id": "_keep",
                    "type": "GeometryNodeStoreNamedAttribute",
                    "props": {"data_type": kind, "domain": "POINT"},
                    "inputs": {"Name": "answer"},
                },
                {"id": "_out", "type": "NodeGroupOutput"},
            ],
            "links": [
                *links,
                ["_in", "Geometry", "_keep", "Geometry"],
                [*answer, "_keep", "Value"],
                ["_keep", 0, "_out", 0],
            ],
        }
    )
    tree.nodes["_in"].inputs["Object"].default_value = holder
    for node, obj in objects.items():
        tree.nodes[node].inputs["Object"].default_value = obj
    try:
        with _hosted(tree) as geometry:
            data = geometry.mesh.attributes["answer"].data
            out = np.empty(len(data) * width, dtype)
            data.foreach_get(key, out)
    finally:
        bpy.data.objects.remove(holder)
        bpy.data.meshes.remove(cloud)
    return out.reshape(-1, width) if width > 1 else out


def fuse(objects, voxel=None, soft=0, adaptivity=0.0, name="Fused"):
    """One closed skin around overlapping closed parts. `soft` rounds the seams (grid fillet passes); nothing inside
    survives."""
    from .graph import build

    if not objects:
        raise ArsenalError("fuse needs at least one object")
    corners = np.concatenate([evaluated_mesh(o).points for o in objects])
    voxel = voxel or float(np.ptp(corners, axis=0).max()) / 120
    nodes = [
        {"id": "round", "type": "GeometryNodeSDFGridFillet", "inputs": {"Iterations": soft}},
        {"id": "mesh", "type": "GeometryNodeGridToMesh", "inputs": {"Threshold": 0.0, "Adaptivity": adaptivity}},
        {"id": "smooth", "type": "GeometryNodeSetShadeSmooth"},
        {"id": "out", "type": "NodeGroupOutput"},
    ]
    links = [["round", 0, "mesh", "Grid"], ["mesh", 0, "smooth", 0], ["smooth", 0, "out", 0]]
    mesh = bpy.data.meshes.new(name)
    out = bpy.data.objects.new(name, mesh)
    bpy.context.scene.collection.objects.link(out)
    nodes.append({"id": "all", "type": "GeometryNodeSDFGridBoolean", "props": {"operation": "UNION"}})
    links.append(["all", 0, "round", "Grid"])
    for i, _ in enumerate(objects):  # one grid per part: a grid of the joined triangles would keep inner walls
        nodes += [
            {"id": f"o{i}", "type": "GeometryNodeObjectInfo", "props": {"transform_space": "RELATIVE"}},
            {"id": f"s{i}", "type": "GeometryNodeMeshToSDFGrid", "inputs": {"Voxel Size": voxel, "Band Width": 4}},
        ]
        links += [[f"o{i}", "Geometry", f"s{i}", "Mesh"], [f"s{i}", 0, "all", "Grid 2"]]
    tree = build(
        {
            "name": name,
            "type": "GeometryNodeTree",
            "interface": [{"name": "Geometry", "in_out": "OUTPUT", "type": "NodeSocketGeometry"}],
            "nodes": nodes,
            "links": links,
        }
    )
    for i, o in enumerate(objects):
        tree.nodes[f"o{i}"].inputs["Object"].default_value = o
    modifier = out.modifiers.new("fuse", "NODES")
    modifier.node_group = tree
    dg = bpy.context.evaluated_depsgraph_get()
    made = bpy.data.meshes.new_from_object(out.evaluated_get(dg), depsgraph=dg)
    out.modifiers.clear()
    out.data = made
    made.name = name
    bpy.data.meshes.remove(mesh)
    bpy.data.node_groups.remove(tree)
    if not made.polygons:
        raise ArsenalError("the parts vanished: they must be closed, and thicker than a voxel")
    m = material_of(objects[0])
    if m and not made.materials:
        made.materials.append(m)
    return out


def _sphere(count):
    i = np.arange(count) + 0.5
    z, a = 1 - 2 * i / count, np.pi * (1 + 5**0.5) * i
    r = np.sqrt(1 - z * z)
    return np.stack([r * np.cos(a), r * np.sin(a), z], 1)


def peel(objects, rays=64, name="Peeled"):
    """A joined copy without the faces that no eye outside the group can reach. The visible picture does not change.

    Each face sends rays from several points of itself; a face stays when any ray leaves the group. More rays find
    narrower gaps, so a deep, thin crack is where this errs, and it errs by removing.
    """
    meshes = [evaluated_mesh(o) for o in objects]
    points = np.concatenate([m.points for m in meshes])
    base = np.cumsum([0] + [len(m.points) for m in meshes])
    tris = np.concatenate([m.triangles + b for m, b in zip(meshes, base)])
    colors = [m.colors for m in meshes]
    tree = BVHTree.FromPolygons(points.tolist(), tris.tolist())
    a, b, c = (points[tris[:, i]] for i in range(3))
    normal = np.cross(b - a, c - a)
    area = np.linalg.norm(normal, axis=1)
    normal /= np.maximum(area, 1e-20)[:, None]
    size = float(np.ptp(points, axis=0).max())
    nudge, around = size * 1e-5, _sphere(rays)
    spots = np.stack(
        [(a + b + c) / 3, a * 0.9 + b * 0.05 + c * 0.05, a * 0.05 + b * 0.9 + c * 0.05, a * 0.05 + b * 0.05 + c * 0.9],
        1,
    )
    seen = np.zeros(len(tris), bool)
    for t in range(len(tris)):
        if area[t] <= 0:
            continue
        side = np.sign(around @ normal[t])
        for k in np.argsort(-np.abs(around @ normal[t])):  # straight out is most often free, so try it first
            start = spots[t, k % 4] + normal[t] * side[k] * nudge
            if tree.ray_cast(Vector(start), Vector(around[k]))[0] is None:
                seen[t] = True
                break
    kept = tris[seen]
    used, index = np.unique(kept, return_inverse=True)
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(points[used].tolist(), [], index.reshape(-1, 3).tolist())
    if all(c is not None for c in colors):
        layer = mesh.color_attributes.new("Color", "FLOAT_COLOR", "POINT")
        layer.data.foreach_set("color", np.concatenate(colors)[used].astype(np.float32).ravel())
    normals = np.concatenate([m.normals for m in meshes])[used]
    mesh.shade_smooth()
    mesh.normals_split_custom_set_from_vertices(normals.tolist())
    materials = {id(m): m for m in map(material_of, objects) if m}
    if len(materials) == 1:
        mesh.materials.append(next(iter(materials.values())))
    out = bpy.data.objects.new(name, mesh)
    bpy.context.scene.collection.objects.link(out)
    out["x3d_arsenal"] = {"triangles_before": len(tris), "triangles_after": int(seen.sum())}
    return out


def lods(obj, steps=(0.5, 0.2, 0.06), pixels=1.0, height=1080, fov=math.pi / 4, digits=4):
    """An X3D LOD node. Each level takes over where its own measured surface error is smaller than `pixels` on screen.

    Ranges are usually guessed. Here each decimated copy is compared with the original, worst point either way, and the
    distance follows: error * height / (2 tan(fov/2) * pixels).
    """
    full = drawn_mesh(obj)
    center = (full.points.min(0) + full.points.max(0)) / 2
    radius = float(np.linalg.norm(full.points - center, axis=1).max())
    per_metre = height / (2 * math.tan(fov / 2) * pixels)
    levels, ranges, report = [full], [], [{"triangles": len(full.triangles)}]
    for ratio in steps:
        low = obj.copy()
        bpy.context.scene.collection.objects.link(low)
        try:
            m = low.modifiers.new("lod", "DECIMATE")
            m.ratio = ratio
            bpy.context.view_layer.update()
            error, mesh = distance(low, obj)["worst_m"], drawn_mesh(low)
        finally:
            bpy.data.objects.remove(low)
        reach = error * per_metre + radius  # LOD measures to its centre; the near side is closer
        if len(mesh.triangles) < 0.9 * len(levels[-1].triangles) and (not ranges or reach > ranges[-1]):
            levels.append(mesh)
            ranges.append(reach)
            report.append({"triangles": len(mesh.triangles), "worst_error_m": error, "from_m": round(reach, 3)})
    name = nmtoken(obj.name)
    look = appearance(material_of(obj), name=f"{name}_Look")
    shapes = [
        el(
            "Shape",
            [look if i == 0 else el("Appearance", USE=f"{name}_Look"), triangle_set(m, digits=digits)],
            DEF=f"{name}_L{i}",
        )
        for i, m in enumerate(levels)
    ]
    return Fragment(
        name,
        [
            el(
                "LOD",
                shapes,
                DEF=f"{name}_LOD",
                center=nums(yup(center), 4),
                range=nums(ranges, 3),
                forceTransitions="true",
            )
        ],
        receipt={"tool": "lods", "source": obj.name, "pixels": pixels, "screen_height": height, "levels": report},
    )


def one_draw(objects, folder, size=2048, samples=8, name="OneDraw"):
    """Many parts, many materials, procedural or not, as one mesh with one baked material: one draw call instead of
    dozens."""
    dg = bpy.context.evaluated_depsgraph_get()
    copies = []
    for o in objects:
        mesh = bpy.data.meshes.new_from_object(o.evaluated_get(dg), preserve_all_data_layers=True, depsgraph=dg)
        c = bpy.data.objects.new(o.name, mesh)
        bpy.context.scene.collection.objects.link(c)
        mesh.transform(o.matrix_world)
        copies.append(c)
    only(copies[0], *copies)
    bpy.ops.object.join()
    joined = copies[0]
    slots = {m for m in joined.data.materials}
    out, _ = bake_material(joined, folder, size, samples, name)
    mesh = joined.data
    bpy.data.objects.remove(joined)
    bpy.data.meshes.remove(mesh)
    return out, {"tool": "one_draw", "objects": len(objects), "materials_before": len(slots), "materials_after": 1}


def shatter(obj, pieces=24, seed=0, center=None, focus=0.0):
    """Closed pieces that fit together exactly: Voronoi cells cut straight out of the mesh. focus > 0 crowds them at
    `center`."""
    source = evaluated_mesh(obj)
    lo, hi = source.points.min(0), source.points.max(0)
    r = np.random.default_rng(seed)
    seeds = lo + (hi - lo) * r.random((pieces, 3))
    if focus:
        hub = np.array(center if center is not None else (lo + hi) / 2, float)
        seeds = hub + (seeds - hub) * r.random((pieces, 1)) ** focus
    tree = KDTree(pieces)
    for i, s in enumerate(seeds):
        tree.insert(s, i)
    tree.balance()
    whole = bmesh.new()
    whole.from_mesh(obj.evaluated_get(bpy.context.evaluated_depsgraph_get()).data)
    whole.transform(obj.matrix_world)
    if any(not e.is_manifold for e in whole.edges):
        whole.free()
        raise ArsenalError(f"{obj.name} is not closed; run fuse or a voxel retopo first")
    volume, out = whole.calc_volume(), []
    cap = len(obj.data.materials)
    for i, s in enumerate(seeds):
        cell = whole.copy()
        for co, j, d in tree.find_n(s, pieces):
            if j == i:
                continue
            reach = max(((v.co - Vector(s)).length for v in cell.verts), default=0)
            if d > 2 * reach:  # farther cells cannot touch what is left
                break
            normal = (co - Vector(s)).normalized()
            cut = bmesh.ops.bisect_plane(
                cell,
                geom=[*cell.verts, *cell.edges, *cell.faces],
                plane_co=(Vector(s) + co) / 2,
                plane_no=normal,
                clear_outer=True,
            )
            edges = [e for e in cut["geom_cut"] if isinstance(e, bmesh.types.BMEdge) and e.is_valid]
            if edges:
                for f in bmesh.ops.contextual_create(cell, geom=edges)["faces"] if len(edges) > 2 else ():
                    f.material_index = cap
                holes = [e for e in cell.edges if e.is_boundary]
                if holes:
                    bmesh.ops.holes_fill(cell, edges=holes, sides=0)
        bmesh.ops.recalc_face_normals(cell, faces=cell.faces)
        if len(cell.faces) >= 4 and cell.calc_volume() > volume * 1e-6:
            middle = sum((v.co for v in cell.verts), Vector()) / len(cell.verts)
            for v in cell.verts:
                v.co -= middle
            mesh = bpy.data.meshes.new(f"{obj.name}_{i:03d}")
            cell.to_mesh(mesh)
            for m in obj.data.materials:
                mesh.materials.append(m)
            piece = bpy.data.objects.new(mesh.name, mesh)
            piece.location = middle
            bpy.context.scene.collection.objects.link(piece)
            out.append(piece)
        cell.free()
    whole.free()
    bpy.context.view_layer.update()
    return out


def fall(moving, still=(), frames=120, bounce=0.2, friction=0.7, push=None):
    """Hand the objects to Blender's rigid bodies and step the simulation. push(obj) may return a start velocity in m/s.

    Afterwards motion.rigid(moving) writes what happened as interpolators.
    """
    scene = bpy.context.scene
    if not scene.rigidbody_world:
        bpy.ops.rigidbody.world_add()
    world = scene.rigidbody_world
    if world.collection is None:
        world.collection = bpy.data.collections.new("RigidBodies")
    scene.frame_start, scene.frame_end = 1, frames
    world.point_cache.frame_start, world.point_cache.frame_end = 1, frames + 1
    world.substeps_per_frame, world.solver_iterations = 20, 30
    for o in [*moving, *still]:
        if o.rigid_body is None:
            world.collection.objects.link(o)
        body = o.rigid_body
        body.type = "ACTIVE" if o in moving else "PASSIVE"
        body.collision_shape = "CONVEX_HULL" if o in moving else "MESH"
        body.restitution, body.friction, body.use_margin, body.collision_margin = bounce, friction, True, 0.0005
        if o in moving:
            volume = bmesh.new()
            volume.from_mesh(o.data)
            body.mass = max(abs(volume.calc_volume()) * 2400, 1e-3)  # concrete
            volume.free()
            v = push(o) if push else None
            if v is not None:  # Bullet takes over the speed of the keyed frames
                fps, at = scene.render.fps, o.location.copy()
                for f in (1, 2, 3):
                    o.location = at + Vector(v) * ((f - 1) / fps)
                    o.keyframe_insert("location", frame=f)
                    body.kinematic = True
                    body.keyframe_insert("kinematic", frame=f)
                body.kinematic = False
                body.keyframe_insert("kinematic", frame=4)
                for layer in o.animation_data.action.layers:
                    for strip in layer.strips:
                        for bag in strip.channelbags:
                            for curve in bag.fcurves:
                                for key in curve.keyframe_points:
                                    key.interpolation = "LINEAR" if curve.data_path == "location" else "CONSTANT"
    scene.frame_set(1)
    for f in range(1, frames + 1):
        scene.frame_set(f)
    return world


def frame(objects, name="Fit", direction=(1, -1.4, 0.8), fov=math.pi / 4, aspect=16 / 9, margin=1.05):
    """(camera object, Viewpoint element): the closest camera along `direction` that holds every corner of the
    objects."""
    bpy.context.view_layer.update()
    data = bpy.data.cameras.new(name)
    data.sensor_fit, data.angle = "VERTICAL", fov
    camera = bpy.data.objects.new(name, data)
    bpy.context.scene.collection.objects.link(camera)
    camera.rotation_euler = Vector(direction).to_track_quat("Z", "Y").to_euler()
    render = bpy.context.scene.render
    was = render.resolution_x, render.resolution_y
    render.resolution_x, render.resolution_y = round(1080 * aspect), 1080
    try:
        bpy.context.view_layer.update()
        corners = np.concatenate([evaluated_mesh(o).points for o in objects])
        place, _ = camera.camera_fit_coords(bpy.context.evaluated_depsgraph_get(), corners.ravel().tolist())
    finally:
        render.resolution_x, render.resolution_y = was
    middle = Vector((corners.min(0) + corners.max(0)) / 2)
    camera.location = middle + (place - middle) * margin
    data.clip_end = max(data.clip_end, 10 * (camera.location - middle).length)
    bpy.context.view_layer.update()
    # aim point straight ahead of the lens, level with the middle, so the view keeps its exact direction
    ahead = camera.matrix_world.to_quaternion() @ Vector((0, 0, -1))
    look = camera.location + ahead * (middle - camera.location).dot(ahead)
    eye, look = yup(tuple(camera.location)), yup(tuple(look))
    return camera, el(
        "Viewpoint",
        DEF=nmtoken(name),
        description=name,
        position=nums(eye, 4),
        orientation=nums(_toward(eye, look), 6),
        centerOfRotation=nums(yup(tuple(middle)), 4),
        fieldOfView=num(fov, 5),
    )


class Link:
    """Watch the scene and report X3D field changes, the way a live link to a running X3D world wants them.

    with Link() as link:
        cube.location.x += 1
        link.changes()   ->  [("Cube", "translation", "1 0 0")]
    """

    def __init__(self):
        self.touched, self.last = {}, {}

    def __enter__(self):
        for o in bpy.context.scene.objects:
            self.last[o.name] = self._fields(o)
        bpy.app.handlers.depsgraph_update_post.append(self._heard)
        return self

    def __exit__(self, *_):
        bpy.app.handlers.depsgraph_update_post.remove(self._heard)

    def _heard(self, scene, depsgraph):
        for u in depsgraph.updates:
            item = u.id.original
            if isinstance(item, bpy.types.Object):
                self.touched.setdefault(item.name, False)
            elif (
                isinstance(item, bpy.types.Mesh) and u.is_updated_geometry
            ):  # the object says so for a new colour too; the mesh does not
                for o in scene.objects:
                    if o.data == item:
                        self.touched[o.name] = True
            elif isinstance(item, bpy.types.Material):
                for o in scene.objects:
                    if any(s.material == item for s in o.material_slots):
                        self.touched.setdefault(o.name, False)

    @staticmethod
    def _fields(o):
        place, turn, scale = o.matrix_local.decompose()
        axis, angle = turn.to_axis_angle()
        out = {
            "translation": nums(yup(tuple(place)), 5),
            "rotation": nums([*yup(tuple(axis)), angle], 5),
            "scale": nums([scale.x, scale.z, scale.y], 5),
        }
        bsdf = (
            principled(o.active_material)
            if o.type in {"MESH", "CURVE", "SURFACE", "META", "FONT"} and o.active_material
            else None
        )
        if bsdf:
            out |= {
                "baseColor": nums(srgb(tuple(bsdf.inputs["Base Color"].default_value)[:3]), 4),
                "metallic": num(bsdf.inputs["Metallic"].default_value),
                "roughness": num(bsdf.inputs["Roughness"].default_value),
            }
        return out

    def changes(self):
        bpy.context.view_layer.update()
        out = []
        for name, geometry in self.touched.items():
            o = bpy.context.scene.objects.get(name)
            if o is None:
                continue
            now, was = self._fields(o), self.last.get(name)
            if was is None:
                out.append((nmtoken(name), "added", None))
            else:
                out += [(nmtoken(name), k, v) for k, v in now.items() if was.get(k) != v]
                if geometry:
                    out.append((nmtoken(name), "geometry", None))
            self.last[name] = now
        for name in [n for n in self.last if n not in bpy.context.scene.objects]:
            out.append((nmtoken(name), "removed", None))
            del self.last[name]
        self.touched.clear()
        return out

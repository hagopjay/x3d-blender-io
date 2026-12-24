# SPDX-License-Identifier: GPL-3.0-or-later
"""From a dense character to an HAnim 2.0 humanoid that walks.

retopo     a clean low-poly surface (Quadriflow or voxels), with the distance to the original measured both ways
bake_down  what retopology removed, kept as a tangent normal map
rig        a skeleton fitted to an upright mesh, skinned by Blender's heat diffusion, named with HAnim 2.0 joints
walk       feet planned first, legs solved exactly for them, keyed as rotations the stock exporter writes as
           OrientationInterpolators

The stock exporter does the writing: a rig made here is an ordinary armature whose bones carry `x3d_hanim_joint`.
"""

import math
import os

import bpy
import numpy as np
from mathutils import Matrix, Vector
from mathutils.bvhtree import BVHTree

from .core import ArsenalError, evaluated_mesh, principled
from .light import _image, cycles, only

# bone, parent, HAnim 2.0 joint. Alias names such as l_ankle and l_wrist are HAnim 1; the X3D 4 schema lists these.
JOINTS = [
    ("Root", None, "humanoid_root"),
    ("Pelvis", "Root", "sacroiliac"),
    ("Spine", "Root", "vl5"),
    ("Chest", "Spine", "vt12"),
    ("Neck", "Chest", "vc7"),
    ("Head", "Neck", "skullbase"),
] + [
    (f"{b}.{s.upper()}", p if p in ("Pelvis", "Chest") else f"{p}.{s.upper()}", f"{s}_{j}")
    for s in "lr"
    for b, p, j in (
        ("Clavicle", "Chest", "sternoclavicular"),
        ("UpperArm", "Clavicle", "shoulder"),
        ("ForeArm", "UpperArm", "elbow"),
        ("Hand", "ForeArm", "radiocarpal"),
        ("Thigh", "Pelvis", "hip"),
        ("Shin", "Thigh", "knee"),
        ("Foot", "Shin", "talocrural"),
    )
]


# -- retopology
# ------------------------------------------------------------------------------------------------------------


def _tree(mesh):
    return BVHTree.FromPolygons(mesh.points.tolist(), mesh.triangles.tolist())


def _surface(mesh, count, seed=0):
    """Area-weighted random points on the triangles."""
    r = np.random.default_rng(seed)
    a, b, c = (mesh.points[mesh.triangles[:, i]] for i in range(3))
    area = np.linalg.norm(np.cross(b - a, c - a), axis=1)
    pick = r.choice(len(area), count, p=area / area.sum())
    u, v = r.random(count), r.random(count)
    flip = u + v > 1
    u[flip], v[flip] = 1 - u[flip], 1 - v[flip]
    return a[pick] + (b[pick] - a[pick]) * u[:, None] + (c[pick] - a[pick]) * v[:, None]


def distance(a, b, samples=6000):
    """Two-sided surface distance between two objects: worst (sampled Hausdorff) and root mean square, in metres."""
    ma, mb = evaluated_mesh(a), evaluated_mesh(b)
    gaps = [
        np.array([tree.find_nearest(p)[3] for p in _surface(m, samples).tolist()])
        for m, tree in ((ma, _tree(mb)), (mb, _tree(ma)))
    ]
    return {"worst_m": float(max(g.max() for g in gaps)), "rms_m": float(np.sqrt(np.mean(np.concatenate(gaps) ** 2)))}


def _copy(obj, name):
    dg = bpy.context.evaluated_depsgraph_get()
    mesh = bpy.data.meshes.new_from_object(obj.evaluated_get(dg), depsgraph=dg)
    out = bpy.data.objects.new(name, mesh)
    out.matrix_world = obj.matrix_world
    bpy.context.scene.collection.objects.link(out)
    bpy.context.view_layer.update()
    return out


def retopo(obj, faces=2000, method="QUADRIFLOW", voxel=None, name=None):
    """An all-quad (QUADRIFLOW) or watertight (VOXEL) low-poly copy, pulled back onto the original surface."""
    out = _copy(obj, name or f"{obj.name}_Low")
    only(out)
    size = max(out.dimensions)
    if method == "VOXEL":
        out.data.remesh_voxel_size = voxel or size / 60
        bpy.ops.object.voxel_remesh()
    elif method == "QUADRIFLOW":
        # Quadriflow needs a closed manifold surface; a fine voxel pass makes any input one. It also takes an edge
        # shorter
        # than 0.1 mm for a fault, which voxel meshes of person-sized things contain, so it works on an enlarged mesh.
        out.data.remesh_voxel_size = voxel or size / 160
        bpy.ops.object.voxel_remesh()
        out.data.transform(Matrix.Scale(1000 / size, 4))
        if bpy.ops.object.quadriflow_remesh(mode="FACES", target_faces=faces, use_mesh_symmetry=False) != {"FINISHED"}:
            raise ArsenalError(f"Quadriflow could not solve {obj.name}; try method='VOXEL'")
        out.data.transform(Matrix.Scale(size / 1000, 4))
    else:
        raise ArsenalError("method is QUADRIFLOW or VOXEL")
    if not out.data.polygons:
        raise ArsenalError(f"{obj.name} vanished in remeshing: it is thinner than the voxel size; pass a smaller voxel")
    snap = out.modifiers.new("Snap", "SHRINKWRAP")
    snap.target, snap.wrap_method = obj, "NEAREST_SURFACEPOINT"
    bpy.ops.object.modifier_apply(modifier=snap.name)
    out.data.shade_smooth()
    for m in obj.data.materials:
        out.data.materials.append(m)
    sides = np.empty(len(out.data.polygons), np.int32)
    out.data.polygons.foreach_get("loop_total", sides)
    before = len(evaluated_mesh(obj).triangles)
    return out, {
        "tool": "retopo",
        "source": obj.name,
        "method": method,
        "triangles_before": before,
        "faces": len(sides),
        "quads_share": round(float((sides == 4).mean()), 4),
        **distance(obj, out),
    }


def bake_down(high, low, folder, size=1024, reach=None):
    """high's surface detail as a tangent-space normal map on low, wired into low's own copy of the material."""
    os.makedirs(folder, exist_ok=True)
    only(low)
    if not low.data.uv_layers:
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_all(action="SELECT")
        bpy.ops.uv.smart_project(angle_limit=1.15, island_margin=0.01)
        bpy.ops.object.mode_set(mode="OBJECT")
    source = low.data.materials[0] if low.data.materials else None
    material = source.copy() if source else bpy.data.materials.new(low.name)
    low.data.materials.clear()
    low.data.materials.append(material)
    for p in low.data.polygons:
        p.material_index = 0
    nodes, links = material.node_tree.nodes, material.node_tree.links
    texture = nodes.new("ShaderNodeTexImage")
    texture.image = _image(f"{low.name}_normal", size, folder, False)
    nodes.active = texture
    reach = reach or max(high.dimensions) * 0.03
    only(low, high)
    bpy.context.view_layer.update()
    with cycles(4):
        bpy.ops.object.bake(
            type="NORMAL", use_selected_to_active=True, cage_extrusion=reach, max_ray_distance=reach * 2, margin=8
        )
    texture.image.save()
    bump = nodes.new("ShaderNodeNormalMap")
    links.new(texture.outputs["Color"], bump.inputs["Color"])
    links.new(bump.outputs["Normal"], principled(material).inputs["Normal"])
    px = np.empty(size * size * 4, np.float32)
    texture.image.pixels.foreach_get(px)
    tilt = np.linalg.norm(px.reshape(-1, 4)[:, :2] - 0.5, axis=1)
    return {
        "tool": "bake_down",
        "high": high.name,
        "low": low.name,
        "map": os.path.basename(texture.image.filepath_raw),
        "detailed_texels_share": round(float((tilt > 0.02).mean()), 4),
    }


# -- rigging
# ---------------------------------------------------------------------------------------------------------------


def fit(mesh):
    """Joint centres and bone tips for an upright figure facing -Y with arms anywhere from A-pose to T-pose.

    Height and proportions give the trunk; the arms and feet are measured: the hand is the farthest point sideways and
    the ankle sits over the centre of the points that touch the ground.
    """
    p = mesh.points
    low, high = p.min(0), p.max(0)
    h = high[2] - low[2]
    mid = (low[0] + high[0]) / 2
    band = p[np.abs(p[:, 2] - (low[2] + 0.62 * h)) < 0.04 * h]
    core = band[np.abs(band[:, 0] - mid) < 0.13 * h]
    if h <= 0 or len(core) < 4:
        raise ArsenalError("the mesh does not look like an upright figure standing on Z")
    depth = float(np.median(core[:, 1]))

    def at(fraction, x=0.0, y=0.0):
        return Vector((mid + x * h, depth + y * h, low[2] + fraction * h))

    joints = {
        "Root": (at(0.52), at(0.56)),
        "Pelvis": (at(0.55), at(0.52)),
        "Spine": (at(0.60), at(0.68)),
        "Chest": (at(0.68), at(0.82)),
        "Neck": (at(0.84), at(0.90)),
        "Head": (at(0.90), at(1.0)),
    }
    for side, sign in (("L", 1), ("R", -1)):
        lateral = (p[:, 0] - mid) * sign
        # the hand is the sideways extreme above the knee; a wide stance must not be mistaken for it
        arm = p[(p[:, 2] > low[2] + 0.35 * h)]
        reach = (arm[:, 0] - mid) * sign
        tip = Vector(arm[reach > reach.max() - 0.03 * h].mean(0))
        shoulder = at(0.815, 0.105 * sign)
        along = tip - shoulder
        joints[f"Clavicle.{side}"] = at(0.82, 0.02 * sign), shoulder
        joints[f"UpperArm.{side}"] = shoulder, shoulder + along * 0.43
        # rest-pose elbows and knees keep a slight natural bend, which fixes their hinge direction
        elbow = shoulder + along * 0.43 + Vector((0, 0.006 * h, 0))
        joints[f"UpperArm.{side}"] = shoulder, elbow
        joints[f"ForeArm.{side}"] = elbow, shoulder + along * 0.80
        joints[f"Hand.{side}"] = shoulder + along * 0.80, tip
        sole = p[(p[:, 2] < low[2] + 0.02 * h) & (lateral > 0)]
        if len(sole) < 2:
            raise ArsenalError(f"no foot found on the {side} side")
        centre = sole.mean(0)
        toe = Vector((centre[0], float(sole[:, 1].min()), low[2] + 0.015 * h))
        hip = at(0.52, 0.052 * sign)
        ankle = Vector((centre[0], float(np.quantile(sole[:, 1], 0.75)), low[2] + 0.045 * h))
        knee = hip.lerp(ankle, 0.5) + Vector((0, -0.012 * h, 0))
        joints[f"Thigh.{side}"], joints[f"Shin.{side}"], joints[f"Foot.{side}"] = (
            (hip, knee),
            (knee, ankle),
            (ankle, toe),
        )
    return joints, h


def rig(obj, name=None, influences=4):
    """An HAnim 2.0 armature fitted and skinned to obj."""
    joints, h = fit(evaluated_mesh(obj))
    data = bpy.data.armatures.new(name or f"{obj.name}_Rig")
    arm = bpy.data.objects.new(data.name, data)
    bpy.context.scene.collection.objects.link(arm)
    only(arm)
    bpy.ops.object.mode_set(mode="EDIT")
    for bone, parent, _ in JOINTS:
        b = data.edit_bones.new(bone)
        b.head, b.tail = joints[bone]
        if parent:
            b.parent = data.edit_bones[parent]
        if bone.startswith(("Thigh", "Shin")):
            b.align_roll(Vector((0, -1, 0)))
    bpy.ops.object.mode_set(mode="OBJECT")
    for bone, _, joint in JOINTS:
        data.bones[bone]["x3d_hanim_joint"] = joint
    data.bones["Root"].use_deform = False
    only(arm, obj)
    bpy.ops.object.parent_set(type="ARMATURE_AUTO")
    weights, strays = _tidy_weights(obj, influences)
    if strays:
        raise ArsenalError(
            f"{strays} of {len(weights)} vertices got no bone (heat diffusion needs one closed surface); "
            "run retopo first"
        )
    return arm, {
        "tool": "rig",
        "source": obj.name,
        "joints": len(JOINTS),
        "height_m": round(float(h), 4),
        "vertices": len(weights),
        "max_influences": int((weights > 0).sum(1).max()),
        "weight_sum_error": float(np.abs(weights.sum(1) - 1).max()),
    }


def _tidy_weights(obj, influences):
    """Keep each vertex's strongest influences and normalise them: engines and HAnim players expect four at most."""
    groups = obj.vertex_groups
    w = np.zeros((len(obj.data.vertices), len(groups)))
    for v in obj.data.vertices:
        for g in v.groups:
            w[v.index, g.group] = g.weight
    strays = int((w.sum(1) < 1e-6).sum())
    cut = np.sort(w, 1)[:, -influences][:, None] if w.shape[1] > influences else 0
    w[w < cut] = 0
    w[w < 1e-4] = 0
    w /= np.maximum(w.sum(1, keepdims=True), 1e-9)
    for g in groups:
        g.remove(range(len(w)))
        column = w[:, g.index]
        for i in np.nonzero(column)[0]:
            g.add([int(i)], float(column[i]), "REPLACE")
    return w, strays


# -- walking
# ---------------------------------------------------------------------------------------------------------------


def _frame(direction, bend):
    """An orthonormal basis along a limb, with its hinge axis square to the bend direction."""
    y = direction.normalized()
    x = y.cross(bend).normalized()
    return Matrix((x, y, x.cross(y))).transposed()


def _knee(hip, ankle, thigh, shin, forward):
    """Exact two-bone solution: the knee lies in the plane of the leg and `forward`, on the forward side."""
    span = ankle - hip
    d = span.length
    if d >= thigh + shin:
        raise ArsenalError(f"the planned foot is {d - thigh - shin:.3f} m out of reach; use a shorter stride")
    along = span / d
    a = (thigh * thigh - shin * shin + d * d) / (2 * d)
    out = (forward - along * forward.dot(along)).normalized()
    return hip + along * a + out * math.sqrt(max(thigh * thigh - a * a, 0.0))


def walk(arm, frames=32, stride=0.6, lift=0.055, bounce=0.012, swing=0.5, start=1):
    """A looping walk on the spot (the ground moves). stride is in leg lengths; lift and bounce in body heights.

    Each foot is planned: during stance it moves back at exactly ground speed, during swing it returns through an arc.
    The legs are then solved exactly for those feet, so contact is a property of the plan, not of hand-set angles.
    """
    scene = bpy.context.scene
    rest = {b.name: b.matrix_local.copy() for b in arm.data.bones}
    forward = Vector((0, -1, 0))
    limbs = {s: (arm.data.bones[f"Thigh.{s}"].length, arm.data.bones[f"Shin.{s}"].length) for s in "LR"}
    leg, height = min(map(sum, limbs.values())), rest["Head"].translation.z / 0.9
    step = stride * leg
    crouch = 0.02 * leg + step * step / (8 * leg)  # lower the hips so the planned feet stay in reach
    arm.animation_data_clear()
    for bone in arm.pose.bones:
        bone.rotation_mode = "QUATERNION"
    R = Matrix.Rotation
    planned = {s: [] for s in "LR"}

    def key(bone, frame, turned):
        """Key a bone's rotation given as a turn about armature-space axes, relative to its rest pose."""
        r = rest[bone].to_3x3()
        pb = arm.pose.bones[bone]
        pb.rotation_quaternion = (r.inverted() @ turned @ r).to_quaternion()
        pb.keyframe_insert("rotation_quaternion", frame=frame)

    for i in range(frames + 1):
        f, phase = start + i, i / frames
        a = 2 * math.pi * phase
        drop = Vector((0.012 * height * math.sin(a), 0, -crouch - bounce * height * math.cos(2 * a)))
        root = arm.pose.bones["Root"]
        root.location = rest["Root"].to_3x3().inverted() @ drop
        root.keyframe_insert("location", frame=f)
        hips = R(0.10 * math.cos(a), 3, "Z")
        key("Pelvis", f, hips)
        key("Chest", f, R(-0.14 * math.cos(a), 3, "Z") @ R(0.04, 3, "X"))
        key("Head", f, R(0.14 * math.cos(a), 3, "Z") @ R(-0.03, 3, "X"))
        for side, sign, offset in (("L", 1, 0.0), ("R", -1, 0.5)):
            u = (phase + offset) % 1.0
            ankle = rest[f"Foot.{side}"].translation.copy()
            y, up, pitch = (-0.5 + 2 * u) * step, 0.0, 0.0  # stance: forward is -Y, the ground carries the foot to +Y
            if u >= 0.5:
                t = 2 * u - 1
                arc = math.sin(math.pi * t) ** 2
                y, up, pitch = (0.5 - t * t * t * (t * (6 * t - 15) + 10)) * step, lift * height * arc, 0.5 * arc
            ankle += Vector((0, y, up))
            planned[side].append((u < 0.5, tuple(ankle)))
            # the hip joint rides on the pelvis, which turns about its own joint centre
            pivot = rest["Pelvis"].translation
            hip = hips @ (rest[f"Thigh.{side}"].translation - pivot) + pivot + drop
            knee = _knee(hip, ankle, *limbs[side], forward)
            turned = hips
            for bone, to in ((f"Thigh.{side}", knee - hip), (f"Shin.{side}", ankle - knee)):
                r = arm.data.bones[bone]
                want = _frame(to, forward) @ _frame(r.tail_local - r.head_local, forward).transposed()
                key(bone, f, turned.transposed() @ want)
                turned = want
            key(f"Foot.{side}", f, turned.transposed() @ R(pitch, 3, "X"))  # level in stance, toe down in swing
            hang = arm.data.bones[f"UpperArm.{side}"]
            along = hang.tail_local - hang.head_local
            lower = math.atan2(abs(along.x), -along.z) - 0.16  # from the A- or T-pose down to the side
            key(f"UpperArm.{side}", f, R(swing * sign * math.cos(a), 3, "X") @ R(sign * lower, 3, "Y"))
            key(f"ForeArm.{side}", f, R(-0.30 + 0.20 * sign * math.cos(a), 3, "X"))
    scene.frame_start, scene.frame_end = start, start + frames
    fps = scene.render.fps / scene.render.fps_base
    return {
        "tool": "walk",
        "frames": frames,
        "seconds": round(frames / fps, 4),
        "ground_speed_mps": round(2 * step * fps / frames, 4),
        "worst_foot_error_m": round(_slip(arm, planned, start, frames), 6),
        "loop_gap": round(_loop_gap(arm, start, frames), 9),
    }


def _slip(arm, planned, start, frames):
    worst = 0.0
    for i in range(frames + 1):
        bpy.context.scene.frame_set(start + i)
        ev = arm.evaluated_get(bpy.context.evaluated_depsgraph_get())
        for side in "LR":
            stance, at = planned[side][i]
            if stance:
                worst = max(worst, (ev.pose.bones[f"Foot.{side}"].head - Vector(at)).length)
    return worst


def _loop_gap(arm, start, frames):
    ends = []
    for f in (start, start + frames):
        bpy.context.scene.frame_set(f)
        ev = arm.evaluated_get(bpy.context.evaluated_depsgraph_get())
        ends.append(np.array([b.matrix for b in ev.pose.bones]))
    return float(np.abs(ends[0] - ends[1]).max())


# -- a figure to work on
# -----------------------------------------------------------------------------------------------------


def mannequin(name="Mannequin", height=1.75, detail=2):
    """A dense A-pose figure grown from a stick skeleton with the Skin modifier: a stand-in for a sculpt or a scan."""
    h = height
    points = {
        "pelvis": (0, 0, 0.53, 0.075),
        "waist": (0, 0, 0.62, 0.062),
        "chest": (0, 0, 0.74, 0.085),
        "collar": (0, 0, 0.82, 0.05),
        "neck": (0, 0, 0.87, 0.030),
        "head": (0, -0.005, 0.925, 0.052),
        "crown": (0, 0, 0.965, 0.042),
    }
    edges = [
        ("pelvis", "waist"),
        ("waist", "chest"),
        ("chest", "collar"),
        ("collar", "neck"),
        ("neck", "head"),
        ("head", "crown"),
    ]
    for s, x in (("l", 1), ("r", -1)):
        points |= {
            s + "sh": (0.105 * x, 0, 0.81, 0.036),
            s + "el": (0.215 * x, 0.005, 0.665, 0.024),
            s + "wr": (0.30 * x, 0, 0.545, 0.018),
            s + "ha": (0.335 * x, 0, 0.49, 0.020),
            s + "hip": (0.055 * x, 0, 0.50, 0.055),
            s + "kn": (0.065 * x, -0.005, 0.285, 0.034),
            s + "an": (0.070 * x, 0.010, 0.055, 0.024),
            s + "to": (0.075 * x, -0.085, 0.024, 0.022),
        }
        edges += [
            ("collar", s + "sh"),
            (s + "sh", s + "el"),
            (s + "el", s + "wr"),
            (s + "wr", s + "ha"),
            ("pelvis", s + "hip"),
            (s + "hip", s + "kn"),
            (s + "kn", s + "an"),
            (s + "an", s + "to"),
        ]
    names = list(points)
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(
        [tuple(c * h for c in points[n][:3]) for n in names], [(names.index(a), names.index(b)) for a, b in edges], []
    )
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.scene.collection.objects.link(obj)
    only(obj)
    obj.modifiers.new("Skin", "SKIN")
    for v, n in zip(mesh.skin_vertices[0].data, names):
        v.radius = (points[n][3] * h,) * 2
        v.use_root = n == "pelvis"
    smooth = obj.modifiers.new("Smooth", "SUBSURF")
    smooth.levels = smooth.render_levels = detail
    bpy.context.view_layer.update()
    return obj

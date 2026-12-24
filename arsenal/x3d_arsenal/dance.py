# SPDX-License-Identifier: GPL-3.0-or-later
"""Dance as data: clips in beats that any HAnim figure can perform, in Blender and in X3D.

record   what a rig does over a range of frames, as a Clip: one turn per HAnim joint in the standard's own axes, and the
         hips' path
Clip     sampled at any beat, so a figure stays with a band that drags; saved and loaded as the .npz files of x3d.dance
phrase   clips one after another with the weight carried over, the way a dancer changes steps
play     a Clip or a phrase keyed on a rig, on the beats of a song
humanoid a rig and its skin as an HAnimHumanoid with those joints
perform  the same as OrientationInterpolators for a humanoid in an X3D file, with a stated bound in degrees

A turn is stored as HAnim defines it: about the joint's centre, in axes that are upright in the rest pose. That is why a
clip recorded from one skeleton fits another of a different size.
"""

import math

import bpy
import numpy as np
from mathutils import Matrix, Quaternion

from .core import (
    ArsenalError,
    Fragment,
    appearance,
    clock,
    color_node,
    el,
    evaluated_mesh,
    frame_kept,
    ints,
    material_of,
    nmtoken,
    nums,
    route,
    yup,
)

ROOT = "humanoid_root"
STAND = Matrix.Rotation(-math.pi / 2, 3, "X").to_quaternion()  # Blender's axes to X3D's


def _hemisphere(q):
    """The same turns with neighbours on one side of the sphere, so that nothing goes the long way round."""
    q = np.array(q, float)
    flips = np.sign(np.sum(q[1:] * q[:-1], -1))
    q[1:] *= np.where(np.cumprod(np.where(flips == 0, 1, flips), 0) < 0, -1, 1)[..., None]
    return q


def slerp(a, b, t):
    d = (a * b).sum(-1, keepdims=True)
    b, d = np.where(d < 0, -b, b), np.clip(np.abs(d), 0, 1)
    w = np.arccos(d)
    s = np.sin(w)
    near = s < 1e-5
    s = np.where(near, 1, s)
    out = np.where(near, a + (b - a) * t, (np.sin((1 - t) * w) * a + np.sin(t * w) * b) / s)
    return out / np.linalg.norm(out, axis=-1, keepdims=True)


class Clip:
    """joints: names. turns: (samples, joints, 4) as w x y z in X3D axes. root: (samples, 3), the hips' move from rest
    in X3D metres. beats: how many beats the samples cover, evenly. A clip that loops does so without its first sample
    repeated at the end."""

    def __init__(self, joints, turns, root, beats, loop=True):
        self.joints, self.turns, self.root = [str(j) for j in joints], np.asarray(turns, float), np.asarray(root, float)
        self.beats, self.loop = float(beats), loop
        if self.turns.shape != (len(self.root), len(self.joints), 4) or self.beats <= 0:
            raise ArsenalError(
                f"a clip needs turns (samples, {len(self.joints)}, 4), root (samples, 3) and a length in beats"
            )

    @classmethod
    def load(cls, path, loop=True):
        with np.load(path, allow_pickle=False) as z:
            return cls(z["joints"], z["quats"], z["root"], z["beats"], loop)

    def save(self, path):
        np.savez(
            path,
            joints=np.array(self.joints),
            quats=self.turns.astype(np.float32),
            root=self.root.astype(np.float32),
            beats=self.beats,
        )
        return path

    def at(self, beats):
        """(turns, root) at any beats, inside or outside the clip."""
        n = len(self.root)
        if self.loop:
            x = np.mod(np.asarray(beats, float), self.beats) / self.beats * n
            i = np.floor(x).astype(int) % n
            j = (i + 1) % n
        else:
            x = np.clip(np.asarray(beats, float) / self.beats, 0, 1) * (n - 1)
            i = np.minimum(np.floor(x).astype(int), max(n - 2, 0))
            j = np.minimum(i + 1, n - 1)
        t = (x - i)[:, None]
        return slerp(self.turns[i], self.turns[j], t[..., None]), self.root[i] + (self.root[j] - self.root[i]) * t

    def mended(self, limit=0.05):
        """The clip without the sideways hop that a loop of steps may have where it joins. Height is left alone."""
        from .critic import mend

        root = self.root.copy()
        root[:, [0, 2]] = mend(root[:, [0, 2]], limit)
        return Clip(self.joints, self.turns, root, self.beats, self.loop)

    def mirrored(self):
        """Left for right, as in a dance studio's mirror."""
        other = [{"l": "r", "r": "l"}[j[0]] + j[1:] if j[:2] in ("l_", "r_") else j for j in self.joints]
        if set(other) != set(self.joints):
            raise ArsenalError("a clip can only be mirrored when it has both sides of every joint")
        return Clip(
            self.joints,
            self.turns[:, [other.index(j) for j in self.joints]] * [1, 1, -1, -1],
            self.root * [-1, 1, 1],
            self.beats,
            self.loop,
        )


# -- between rigs and clips
# --------------------------------------------------------------------------------------------------


def _bones(arm):
    return {b.get("x3d_hanim_joint", b.name): b.name for b in arm.data.bones}


def _axes(arm, bone):
    """The turn from a bone's own axes to X3D's, in the rest pose."""
    return STAND @ (arm.matrix_world.to_3x3().normalized() @ arm.data.bones[bone].matrix_local.to_3x3()).to_quaternion()


def record(arm, start, end, beats, loop=True):
    """Frames start to end, inclusive, of a rig whose bones carry `x3d_hanim_joint` or HAnim names. When it loops, leave
    out the last frame if it repeats the first."""
    bones = _bones(arm)
    axes, top = {j: _axes(arm, b) for j, b in bones.items()}, next(b.name for b in arm.data.bones if b.parent is None)
    turns, root = [], []
    with frame_kept() as scene:
        for f in range(start, end + 1):
            scene.frame_set(f)
            row = []
            for joint, bone in bones.items():
                pose, rest = arm.pose.bones[bone], arm.data.bones[bone]
                local = rest.convert_local_to_pose(
                    pose.matrix,
                    rest.matrix_local,
                    parent_matrix=pose.parent.matrix if pose.parent else Matrix(),
                    parent_matrix_local=pose.parent.bone.matrix_local if pose.parent else Matrix(),
                    invert=True,
                )
                q = axes[joint] @ local.to_quaternion() @ axes[joint].inverted()
                row.append(tuple(q))
            turns.append(row)
            moved = arm.pose.bones[top].head - arm.data.bones[top].head_local
            root.append(tuple(arm.matrix_world.to_3x3() @ moved))
    return Clip(list(bones), _hemisphere(turns), yup(np.array(root)), beats, loop)


def _ease(x):
    x = np.clip(x, 0, 1)
    return x * x * (3 - 2 * x)


def phrase(steps, beats, blend=0.5, travel=1.7):
    """steps: [(clip, starts at beat)]. Returns (joints, turns, root) at `beats`. From one step to the next the limbs
    change over `blend` beats before the new step starts and the hips over `travel` times that, because feet can change
    their minds faster than a body."""
    beats = np.asarray(beats, float)
    if not steps or any(b <= a for (_, a), (_, b) in zip(steps, steps[1:])):
        raise ArsenalError("a phrase needs steps in order, each starting later than the last")
    joints = sorted({j for clip, _ in steps for j in clip.joints})
    turns, root = None, None
    for clip, start in steps:
        q, p = clip.at(beats - start)
        whole = np.tile([1.0, 0, 0, 0], (len(beats), len(joints), 1))
        whole[:, [joints.index(j) for j in clip.joints]] = q
        if turns is None:
            turns, root = whole, p
            continue
        limbs, hips = (
            _ease((beats - (start - w)) / w)[:, None] if w else (beats >= start)[:, None].astype(float)
            for w in (blend, blend * travel)
        )
        turns, root = slerp(turns, whole, limbs[..., None]), root + (p - root) * hips
    return joints, _hemisphere(turns), root


def play(arm, moves, beats, start=1, size=None):
    """Key moves on a rig, one frame for each entry of `beats` (see `rhythm.beat_at`). moves: a Clip or the steps of a
    `phrase`. `size` scales the hips' path; by default nothing is scaled. Joints the rig lacks are left out and named in
    the receipt."""
    beats = np.asarray(beats, float)
    joints, turns, root = (moves.joints, *moves.at(beats)) if isinstance(moves, Clip) else phrase(moves, beats)
    bpy.context.view_layer.update()  # a rig made this moment has no pose yet
    bones = _bones(arm)
    found = [j for j in joints if j in bones]
    if not found:
        raise ArsenalError(
            f"{arm.name} has none of the joints {', '.join(joints[:4])}...; name its bones with x3d_hanim_joint"
        )
    top = next(b for b in arm.data.bones if b.parent is None)
    into = (arm.matrix_world.to_3x3() @ top.matrix_local.to_3x3()).inverted()
    path = np.stack([root[:, 0], -root[:, 2], root[:, 1]], 1) * (size or 1.0)
    for joint in found:
        pose, axes = arm.pose.bones[bones[joint]], _axes(arm, bones[joint])
        pose.rotation_mode, last = "QUATERNION", None
        for f, q in enumerate(turns[:, joints.index(joint)]):
            local = axes.inverted() @ Quaternion(q) @ axes
            if last is not None and local.dot(last) < 0:
                local.negate()
            pose.rotation_quaternion = last = local
            pose.keyframe_insert("rotation_quaternion", frame=start + f)
    for f, p in enumerate(path):
        arm.pose.bones[top.name].location = into @ Matrix.Translation(p).translation
        arm.pose.bones[top.name].keyframe_insert("location", frame=start + f)
    return {
        "tool": "dance.play",
        "frames": len(beats),
        "joints": len(found),
        "left_out": sorted(set(joints) - set(found)),
    }


def perform(moves, beats, seconds, prefix="", tolerance=0.6, name="Dance", loop=True, rest=(0, 0, 0)):
    """The moves as interpolators for a humanoid whose joints have the DEFs prefix + joint name, such as `l_hip`. `rest`
    is the translation its humanoid_root already has. No joint is ever more than `tolerance` degrees from the clip,
    checked with slerp as browsers do it."""
    from .motion import _slerped, reduce_keys

    beats = np.asarray(beats, float)
    if len(beats) < 2:
        raise ArsenalError("perform needs at least two moments")
    joints, turns, root = (moves.joints, *moves.at(beats)) if isinstance(moves, Clip) else phrase(moves, beats)
    turns = _hemisphere(turns)
    n, key = nmtoken(name), np.arange(len(beats)) / (len(beats) - 1)
    nodes, routes, worst, count = [clock(f"{n}_Clock", seconds, loop)], [], 0.0, 0
    marks = np.eye(3)

    def shown(q):
        w, v = q[:, None, :1], q[:, None, 1:]
        t = 2 * np.cross(v, marks[None])
        return marks[None] + w * t + np.cross(v, t)

    for k, joint in enumerate(joints):
        q = turns[:, k]
        if np.degrees(2 * np.arccos(np.clip(np.abs(q[:, 0]), 0, 1))).max() < 0.05:
            continue
        limit = math.radians(tolerance)
        while True:
            keep, _ = reduce_keys(shown(q), limit)
            error = float(np.degrees(2 * np.arccos(np.clip(np.abs((_slerped(q, keep) * q).sum(1)), 0, 1))).max())
            if error <= tolerance or len(keep) == len(q):
                break
            limit *= 0.6
        half = np.arccos(np.clip(q[:, 0], -1, 1))
        axis = q[:, 1:] / np.maximum(np.sin(half), 1e-9)[:, None]
        axis[np.sin(half) < 1e-6] = (0, 1, 0)
        worst, count = max(worst, error), count + len(keep)
        d = f"{n}_{nmtoken(joint)}"
        nodes.append(
            el(
                "OrientationInterpolator",
                DEF=d,
                key=nums(key[keep], 5),
                keyValue=nums(np.column_stack([axis, 2 * half])[keep], 5),
            )
        )
        routes += [
            route(f"{n}_Clock", "fraction_changed", d, "set_fraction"),
            route(d, "value_changed", prefix + joint, "set_rotation"),
        ]
    if np.ptp(root, axis=0).max() > 1e-4 or np.abs(root).max() > 1e-4:
        keep, _ = reduce_keys(root[:, None], 0.004)
        count += len(keep)
        nodes.append(
            el("PositionInterpolator", DEF=f"{n}_Path", key=nums(key[keep], 5), keyValue=nums(root[keep] + rest, 4))
        )
        routes += [
            route(f"{n}_Clock", "fraction_changed", f"{n}_Path", "set_fraction"),
            route(f"{n}_Path", "value_changed", prefix + ROOT, "set_translation"),
        ]
    return Fragment(
        n,
        nodes,
        routes,
        {"HAnim": 1},
        {
            "tool": "dance.perform",
            "joints": len(joints),
            "moments": len(beats),
            "keys": count,
            "max_error_degrees": round(worst, 3),
            "tolerance_degrees": tolerance,
        },
    )


def humanoid(arm, obj, prefix="", name=None, digits=4):
    """A rig and its skin as an HAnimHumanoid whose joints `perform` can turn: a few hundred kilobytes for any length of
    dance, where the same skin as moving points takes megabytes. Stands where the rig stands; the rig may be turned but
    not scaled."""
    if any(abs(s - 1) > 1e-4 for s in arm.matrix_world.to_scale()):
        raise ArsenalError(f"{arm.name} is scaled; apply the scale first")
    joint_of = {b: j for j, b in _bones(arm).items()}
    pose, arm.data.pose_position = arm.data.pose_position, "REST"
    try:
        bpy.context.view_layer.update()
        mesh = evaluated_mesh(obj)
    finally:
        arm.data.pose_position = pose
        bpy.context.view_layer.update()
    if len(mesh.points) != len(obj.data.vertices):
        raise ArsenalError(f"{obj.name} has modifiers that change its points; apply them before rigging")
    stand = np.array(arm.matrix_world.translation)
    points, name = yup(mesh.points - stand), nmtoken(name or arm.name)
    weights = {b.name: ([], []) for b in arm.data.bones}
    group = {g.index: g.name for g in obj.vertex_groups}
    for v in obj.data.vertices:
        held = [(group[g.group], g.weight) for g in v.groups if group[g.group] in weights and g.weight > 0]
        total = sum(w for _, w in held)
        if not held:
            raise ArsenalError(f"a point of {obj.name} hangs on no bone")
        for bone, w in held:
            weights[bone][0].append(v.index)
            weights[bone][1].append(w / total)

    def joint(bone):
        index, weight = weights[bone.name]
        centre = yup(np.array(arm.matrix_world @ bone.head_local) - stand)
        return el(
            "HAnimJoint",
            [joint(c) for c in bone.children],
            DEF=prefix + joint_of[bone.name],
            name=joint_of[bone.name],
            center=nums(centre, digits),
            skinCoordIndex=ints(index) if index else None,
            skinCoordWeight=nums(weight, 4) if index else None,
            containerField=None if bone.parent else "skeleton",
        )

    tops = [b for b in arm.data.bones if b.parent is None]
    skeleton = [joint(b) for b in tops]
    for j in skeleton:
        for child in j.iter("HAnimJoint"):
            if child is not j:
                child.set("containerField", "children")
    corners = np.concatenate([mesh.triangles, np.full((len(mesh.triangles), 1), -1)], 1)
    skin = el(
        "Shape",
        [
            appearance(material_of(obj)),
            el(
                "IndexedFaceSet",
                [color_node(mesh.colors), el("Coordinate", USE=f"{name}_Skin")],
                coordIndex=ints(corners),
                creaseAngle="3.14159",
                solid="false",
            ),
        ],
        containerField="skin",
    )
    figure = el(
        "HAnimHumanoid",
        [
            *skeleton,
            *(el("HAnimJoint", USE=prefix + joint_of[b.name], containerField="joints") for b in arm.data.bones),
            el("Coordinate", DEF=f"{name}_Skin", point=nums(points, digits), containerField="skinCoord"),
            skin,
        ],
        DEF=f"{name}_Humanoid",
        name=name,
        version="2.0",
        loa="1",
    )
    place = el("Transform", [figure], DEF=f"{name}_Place", translation=nums(yup(stand)))
    return Fragment(
        name,
        [place],
        components={"HAnim": 1},
        receipt={"tool": "dance.humanoid", "joints": len(arm.data.bones), "points": len(points)},
    )

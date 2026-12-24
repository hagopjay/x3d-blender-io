# SPDX-FileCopyrightText: 2026 HagopJay
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""An armature's animation as one HAnimMotion (export option Armature Animation: HAnim Motion).

Sampled into interpolators, a dancer of 23 bones costs up to 46 interpolators, 92 ROUTEs and an axis-angle text four
numbers wide for every bone and frame. An HAnimMotion holds the same dance as one table: a row per frame, up to six
channels for a joint that travels and three for one that only turns.

* **Values.** Each joint's transform relative to its parent joint, about its centre: positions in the humanoid's units,
  turns as Euler angles **in degrees** in the order Z, X, Y (``hanim_parts``: what BVH, X_ITE and x3d.dance use),
  followed from frame to frame so no channel jumps by a full turn between two frames.
* **Length.** An action marked cyclic (Action > Manual Frame Range > Cyclic Animation) is written as exactly one of its
  cycles, starting where it stands at the scene's first frame, so dancers with loops of different lengths each loop on
  their own and stay in step. Any other animation is written over the scene's frame range.
* **Speed.** A plain action on plain bones is read from its F-curves with numpy, once per action and skeleton, whatever
  the number of armatures that play it. Constraints, drivers, NLA strips and unusual bone inheritance go through the
  depsgraph, frame by frame.
"""

from __future__ import annotations

import math

import numpy as np

CHANNELS_TURN = ("Zrotation", "Xrotation", "Yrotation")
CHANNELS_MOVE = ("Xposition", "Yposition", "Zposition")
STILL = 1e-5
_MODES = {"XYZ", "XZY", "YXZ", "YZX", "ZXY", "ZYX"}


# ---------------------------------------------------------------- numpy: matrices in, channels out

def quaternion_matrices(q):
    """(..., 4) quaternions w x y z -> (..., 3, 3) rotations; a zero quaternion is no turn, as in Blender."""
    q = np.asarray(q, dtype=np.float64)
    length = np.linalg.norm(q, axis=-1, keepdims=True)
    q = np.where(length > 1e-12, q / np.maximum(length, 1e-12), np.array([1.0, 0.0, 0.0, 0.0]))
    w, x, y, z = np.moveaxis(q, -1, 0)
    return np.stack([1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y),
                     2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x),
                     2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)], -1).reshape(q.shape[:-1] + (3, 3))


def axis_matrices(axis, angle):
    """Rotations by ``angle`` (...,) about one of the axes "X", "Y", "Z"."""
    angle = np.asarray(angle, dtype=np.float64)
    c, s, o, i = np.cos(angle), np.sin(angle), np.zeros_like(angle), np.ones_like(angle)
    rows = {"X": (i, o, o, o, c, -s, o, s, c), "Y": (c, o, s, o, i, o, -s, o, c), "Z": (c, -s, o, s, c, o, o, o, i)}[axis]
    return np.stack(rows, -1).reshape(angle.shape + (3, 3))


def euler_matrices(euler, order):
    """Blender's Euler ``order``: "XYZ" turns about X first."""
    out = None
    for axis in order:
        turn = axis_matrices(axis, euler[..., "XYZ".index(axis)])
        out = turn if out is None else turn @ out
    return out


def zxy_degrees(turn):
    """(frames, joints, 3, 3) rotations -> (frames, joints, 3) angles a, b, c in degrees, turn = Rz(a) Rx(b) Ry(c).

    Every turn has two such spellings (and any number of full turns more); each frame takes the one nearest the frame
    before. Where the middle angle is a right angle only a and c together are known, and c stays where it was."""
    middle = np.arcsin(np.clip(turn[..., 2, 1], -1.0, 1.0))
    first = np.arctan2(-turn[..., 0, 1], turn[..., 1, 1])
    last = np.arctan2(-turn[..., 2, 0], turn[..., 2, 2])
    out = np.stack([first, middle, last], -1)
    other = np.stack([first + math.pi, math.pi - middle, last + math.pi], -1)
    locked = np.abs(np.cos(middle)) < 1e-4
    full = 2.0 * math.pi
    before = np.zeros(out.shape[1:])
    for frame in range(len(out)):
        here = locked[frame]
        if here.any():
            rest = turn[frame][here] @ np.swapaxes(axis_matrices("Y", before[here, 2]), -1, -2)      # Rz(a) Rx(b)
            out[frame][here, 0] = np.arctan2(rest[:, 1, 0], rest[:, 0, 0])
            out[frame][here, 2] = before[here, 2]
        choices = [value + np.round((before - value) / full) * full for value in (out[frame], other[frame])]
        distance = [np.abs(value - before).sum(-1) for value in choices]
        flip = (distance[1] < distance[0] - 1e-9) & ~here
        out[frame] = before = np.where(flip[:, None], choices[1], choices[0])
    return np.degrees(out)


def joint_channels(joint_matrices, centers):
    """(degrees, translations, largest scale error) of (frames, joints, 4, 4) joint transforms about ``centers``."""
    linear = joint_matrices[..., :3, :3]
    lengths = np.linalg.norm(linear, axis=-2)
    turn = linear / np.maximum(lengths, 1e-12)[..., None, :]
    offset = joint_matrices[..., :3, 3] - (centers - np.einsum("fjab,jb->fja", turn, centers))
    return zxy_degrees(turn), offset, float(np.abs(lengths - 1.0).max()) if lengths.size else 0.0


def _text(value, digits):
    text = f"{value:.{digits}f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def motion_table(names, degrees, offsets):
    """(joints, channels, values) texts of an HAnimMotion: the joints that leave their rest pose at some frame."""
    joints, channels, columns = [], [], []
    for number, name in enumerate(names):
        moves = np.abs(offsets[:, number]).max() > STILL
        turns = np.abs(degrees[:, number]).max() > 1e-3
        if not (moves or turns):
            continue
        joints.append(name)
        if moves:
            channels += ["6", *CHANNELS_MOVE, *CHANNELS_TURN]
            columns.append((offsets[:, number], 5))
        else:
            channels += ["3", *CHANNELS_TURN]
        columns.append((degrees[:, number], 2))
    values = " ".join(_text(v, digits) for frame in range(len(degrees)) for block, digits in columns for v in block[frame])
    return " ".join(joints), " ".join(channels), values


# ---------------------------------------------------------------- Blender: which frames, and the joints at each

def cycle_of(action):
    """(first frame, length in frames) of an action marked cyclic, else None. Its last frame is its first again."""
    if action is None or not getattr(action, "use_frame_range", False) or not getattr(action, "use_cyclic", False):
        return None
    start, end = float(action.frame_start), float(action.frame_end)
    return (start, end - start) if end - start >= 1.0 else None


def plain_action(obj):
    """The action that alone animates ``obj``, or None: no NLA strip, no driver takes part."""
    animation = obj.animation_data
    if animation is None or animation.action is None:
        return None
    if len(animation.drivers) or any(not track.mute and len(track.strips) for track in animation.nla_tracks):
        return None
    if animation.action_blend_type != "REPLACE" or animation.action_influence < 1.0:
        return None
    return animation.action


def slot_curves(obj, action):
    """The F-curves of ``action`` that act on ``obj``: those of its slot (Blender 4.4 on), or all of them."""
    slot = getattr(obj.animation_data, "action_slot", None)
    if slot is not None:
        for layer in action.layers:
            for strip in layer.strips:
                bag = strip.channelbag(slot)
                if bag is not None:
                    return list(bag.fcurves)
        return []
    return list(getattr(action, "fcurves", None) or ())


def sample_frames(action, scene, step):
    """The frames to sample: one cycle from the scene's first frame on, or the scene's range. (frames, step used)"""
    cycle = cycle_of(action)
    if cycle is not None:
        count = max(2, int(round(cycle[1] / step)))
        used = cycle[1] / count
        return scene.frame_start + np.arange(count) * used, used
    count = max(2, int((scene.frame_end - scene.frame_start) // step) + 1)
    return scene.frame_start + np.arange(count) * float(step), float(step)


def _into_cycle(frames, cycle):
    return frames if cycle is None else cycle[0] + np.mod(frames - cycle[0], cycle[1])


def _is_plain_skeleton(armature):
    if armature.data.pose_position != "POSE" or armature.data.animation_data is not None and (
            len(armature.data.animation_data.drivers) or armature.data.animation_data.action is not None):
        return False
    for bone in armature.data.bones:
        if not bone.use_inherit_rotation or bone.inherit_scale != "FULL" or not bone.use_local_location:
            return False
    for pose_bone in armature.pose.bones:
        if any(not c.mute for c in pose_bone.constraints) or pose_bone.rotation_mode not in _MODES | {"QUATERNION", "AXIS_ANGLE"}:
            return False
    return True


class MotionSampler:
    """Samples many armatures; what two of them share (one action on one skeleton) is worked out once."""

    def __init__(self, scene, step):
        self.scene = scene
        self.step = max(1, int(step))
        self._cache = {}

    def sample(self, armatures):
        """{armature name: (degrees, offsets, frame step, scale error, cyclic)} for the armatures that move."""
        found, slow = {}, []
        for armature in armatures:
            action = plain_action(armature)
            if action is None or not _is_plain_skeleton(armature):
                slow.append(armature)
                continue
            result = self._from_curves(armature, action)
            if result is not None:
                found[armature.name] = result
        if slow:
            found.update(self._from_depsgraph(slow))
        return found

    # one action, read off its curves

    def _from_curves(self, armature, action):
        defaults = tuple((b.name, tuple(b.location), tuple(b.rotation_quaternion), tuple(b.rotation_euler),
                          tuple(b.rotation_axis_angle), tuple(b.scale), b.rotation_mode) for b in armature.pose.bones)
        slot = getattr(armature.animation_data, "action_slot", None)
        key = (action.name, slot.identifier if slot is not None else None, armature.data.name, defaults)
        if key not in self._cache:
            self._cache[key] = self._evaluate(armature, action)
        return self._cache[key]

    def _evaluate(self, armature, action):
        curves = {(c.data_path, c.array_index): c for c in slot_curves(armature, action)
                  if c.data_path.startswith("pose.bones[") and not c.mute}
        if not curves:
            return None
        frames, step = sample_frames(action, self.scene, self.step)
        cycle = cycle_of(action)
        when = _into_cycle(frames, cycle)
        bones = list(armature.data.bones)
        joints = np.zeros((len(frames), len(bones), 4, 4))
        centers = np.array([bone.head_local for bone in bones], dtype=np.float64)

        def read(bone, prop, width, default):
            path = f'pose.bones["{bone.name}"].{prop}'
            columns = []
            for index in range(width):
                curve = curves.get((path, index))
                columns.append(np.full(len(when), float(default[index])) if curve is None
                               else np.array([curve.evaluate(frame) for frame in when]))
            return np.stack(columns, -1)

        for number, bone in enumerate(bones):
            pose_bone = armature.pose.bones[bone.name]
            basis = np.tile(np.eye(4), (len(frames), 1, 1))
            mode = pose_bone.rotation_mode
            if mode == "QUATERNION":
                turn = quaternion_matrices(read(bone, "rotation_quaternion", 4, pose_bone.rotation_quaternion))
            elif mode == "AXIS_ANGLE":
                spin = read(bone, "rotation_axis_angle", 4, pose_bone.rotation_axis_angle)
                axis = spin[:, 1:] / np.maximum(np.linalg.norm(spin[:, 1:], axis=1, keepdims=True), 1e-12)
                turn = quaternion_matrices(np.concatenate([np.cos(spin[:, :1] / 2), axis * np.sin(spin[:, :1] / 2)], 1))
            else:
                turn = euler_matrices(read(bone, "rotation_euler", 3, pose_bone.rotation_euler), mode)
            basis[:, :3, :3] = turn * read(bone, "scale", 3, pose_bone.scale)[:, None, :]
            if not bone.use_connect:       # a connected bone's location does nothing
                basis[:, :3, 3] = read(bone, "location", 3, pose_bone.location)
            rest = np.array(bone.matrix_local, dtype=np.float64)
            joints[:, number] = rest @ basis @ np.linalg.inv(rest)
        degrees, offsets, scaled = joint_channels(joints, centers)
        return degrees, offsets, step, scaled, cycle is not None

    # anything else, as the depsgraph poses it

    def _from_depsgraph(self, armatures):
        import bpy
        scene = self.scene
        plans = {}
        for armature in armatures:
            action = armature.animation_data.action if armature.animation_data is not None else None
            alone = plain_action(armature)
            # a cycle counts only when nothing but the action moves the armature
            frames, step = sample_frames(alone, scene, self.step) if alone is not None else sample_frames(None, scene, self.step)
            if action is None and not (armature.animation_data and (len(armature.animation_data.nla_tracks)
                                                                    or len(armature.animation_data.drivers))) \
                    and not any(len(b.constraints) for b in armature.pose.bones):
                continue
            plans[armature.name] = (armature, frames, step, alone is not None and cycle_of(alone) is not None)
        if not plans:
            return {}
        current, sub = scene.frame_current, scene.frame_subframe
        posed = {name: [] for name in plans}
        try:
            for frame in sorted({float(f) for _, frames, _, _ in plans.values() for f in frames}):
                whole = math.floor(frame)
                scene.frame_set(whole, subframe=frame - whole)
                depsgraph = bpy.context.evaluated_depsgraph_get() if scene == bpy.context.scene \
                    else scene.view_layers[0].depsgraph
                for name, (armature, frames, _, _) in plans.items():
                    if len(posed[name]) < len(frames) and abs(frames[len(posed[name])] - frame) < 1e-6:
                        bones = armature.evaluated_get(depsgraph).pose.bones
                        flat = np.zeros(len(bones) * 16, dtype=np.float32)
                        bones.foreach_get("matrix", flat)
                        posed[name].append(np.swapaxes(flat.reshape(-1, 4, 4), 1, 2).astype(np.float64))
        finally:
            scene.frame_set(current, subframe=sub)
        found = {}
        for name, (armature, _, step, cyclic) in plans.items():
            order = {bone.name: i for i, bone in enumerate(armature.pose.bones)}
            bones = list(armature.data.bones)
            pose = np.stack(posed[name])[:, [order[bone.name] for bone in bones]]
            rest = np.array([bone.matrix_local for bone in bones], dtype=np.float64)
            moved = pose @ np.linalg.inv(rest)                      # rest skin to posed skin
            index = {bone.name: i for i, bone in enumerate(bones)}
            joints = np.stack([moved[:, i] if bone.parent is None else np.linalg.inv(moved[:, index[bone.parent.name]]) @ moved[:, i]
                               for i, bone in enumerate(bones)], 1)
            degrees, offsets, scaled = joint_channels(joints, np.array([bone.head_local for bone in bones], dtype=np.float64))
            found[name] = (degrees, offsets, step, scaled, cyclic)
        return found


__all__ = ["MotionSampler", "cycle_of", "joint_channels", "motion_table", "plain_action", "sample_frames", "slot_curves",
           "zxy_degrees"]

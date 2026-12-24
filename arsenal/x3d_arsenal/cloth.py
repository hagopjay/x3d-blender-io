# SPDX-License-Identifier: GPL-3.0-or-later
"""Skirts, cloaks and tablecloths that swing: a small position-based cloth solver in numpy, made for people who dance.

solve    a ring that moves (a waist, a collar, a hoop) and the capsules inside it (legs) -> every point of the cloth,
         every frame
skirt    the same from an HAnim rig: measures the waist, follows the hips and legs, returns a mesh that plays the result
escaped  frames in which a leg has left the skirt, which looks fine to a distance test and dreadful to a viewer
write    any point animation as a PC2 cache on a mesh; `motion.deform` then turns that mesh into a
         CoordinateInterpolator

Blender's own cloth is better cloth. This one is faster for a dance floor (a second of one skirt, run-up included,
solves in about half a second), never explodes on a spin, and gives the same points on every run, which a film rendered
by several workers needs.
"""

import os
import struct

import bpy
import numpy as np

from .core import ArsenalError, evaluated_mesh, frame_kept

GRAVITY = 15.0  # more than 9.8: a hem reads as cloth when it falls like something weighted


def weave(ring, length, flare):
    """Rest points (rings, around, 3) of a cone below a ring. The hem is longer than the circle it hangs in; the surplus
    makes folds."""
    ring = np.asarray(ring, float)
    out = ring - ring.mean(0)
    out[:, 2] = 0
    out /= np.linalg.norm(out, axis=1, keepdims=True)
    rows = max(5, int(round(length / 0.055)) | 1)
    s = np.linspace(0, length, rows)[:, None, None]
    lean = np.radians(flare)
    return ring[None] + s * (np.sin(lean) * out[None] - np.cos(lean) * np.array([0.0, 0.0, 1.0]))


def _norm(a):
    return np.sqrt((a * a).sum(-1, keepdims=True)) + 1e-9


def _pull(a, b, rest, free_a, free_b, stiffness=1.0):
    """Move two sets of points toward their rest distance, sharing the move between those that are free."""
    d = b - a
    n = _norm(d)
    c = d * ((n - rest) / n * stiffness / np.maximum(free_a + free_b, 1))
    return a + c * free_a, b - c * free_b


def solve(rings, length=0.6, flare=28.0, capsules=(), fps=24, runup=30, substeps=8, passes=5, rise=0.42):
    """rings: (frames, around, 3) with an even number around. capsules: [(start (frames, 3), end (frames, 3), radius,
    radius)].

    The cloth settles for `runup` frames before the first one. In that time each capsule grows out from the middle,
    because a knee that begins on the wrong side of the cloth stays there. `rise` is how far the hem may fly up, as a
    share of the length. Returns (frames, rows, around, 3).
    """
    rings = np.asarray(rings, float)
    if rings.ndim != 3 or rings.shape[1] % 2 or rings.shape[1] < 8:
        raise ArsenalError("rings must be (frames, around, 3) with an even number of points, 8 or more, around")
    jump = _norm(np.diff(rings, axis=0)).max() if len(rings) > 1 else 0
    if jump > 1.0:
        raise ArsenalError(f"the ring jumps {jump:.2f} m between two frames; solve each side of a cut on its own")
    legs = [(np.asarray(a, float), np.asarray(b, float), float(ra), float(rb)) for a, b, ra, rb in capsules]
    middle, ease = rings.mean(1), np.clip(np.arange(runup) / max(runup * 0.6, 1), 0, 1)[:, None]
    ease = ease * ease * (3 - 2 * ease)

    def grown(p):
        axis = middle[0] + np.array([0, 0, 1.0]) * (p[0, 2] - middle[0, 2])
        inside = axis + (p[0] - axis) * 0.35
        return np.concatenate([inside + (p[0] - inside) * ease, p])

    legs = [(grown(a), grown(b), ra, rb) for a, b, ra, rb in legs]
    rings = np.concatenate([np.repeat(rings[:1], runup, 0), rings])

    rest = weave(rings[0], length, flare)
    rows, around = rest.shape[:2]
    now, before = rest.copy(), rest.copy()
    down, along = _norm(rest[1:] - rest[:-1]), _norm(np.roll(rest, -1, 1) - rest)
    shear, bend = _norm(np.roll(rest, -1, 1)[1:] - rest[:-1]), _norm(rest[2:] - rest[:-2])
    free = np.ones((rows, 1, 1))
    free[0] = 0
    dt = 1 / fps / substeps
    drag, highest = np.exp(-5.5 * dt), np.linspace(0, length, rows)[:, None] * rise - 0.02
    out = np.empty((len(rings), rows, around, 3), np.float32)
    for f in range(len(rings)):
        g = max(f - 1, 0)
        for s in range(substeps):
            t = (s + 1) / substeps
            moved = now + (now - before) * drag
            moved[..., 2] -= GRAVITY * dt * dt
            before, now = now, moved
            now[0] = rings[g] + (rings[f] - rings[g]) * t
            for _ in range(passes):
                for e in (0, 1):  # down the cloth, odd and even rows in turn
                    now[e : rows - 1 : 2], now[e + 1 : rows : 2] = _pull(
                        now[e : rows - 1 : 2],
                        now[e + 1 : rows : 2],
                        down[e::2],
                        free[e : rows - 1 : 2],
                        free[e + 1 : rows : 2],
                    )
                now[1:, 0::2], now[1:, 1::2] = _pull(now[1:, 0::2], now[1:, 1::2], along[1:, 0::2], 1.0, 1.0, 0.9)
                turned, length_ = np.roll(now[1:], -1, 1), np.roll(along[1:], -1, 1)
                turned[:, 0::2], turned[:, 1::2] = _pull(
                    turned[:, 0::2], turned[:, 1::2], length_[:, 0::2], 1.0, 1.0, 0.9
                )
                now[1:] = np.roll(turned, 1, 1)
                a, b = _pull(now[:-1], np.roll(now[1:], -1, 1), shear, free[:-1], 1.0, 0.12)
                now[1:-1] = a[1:]
                now[1:] = now[1:] * 0.5 + np.roll(b, 1, 1) * 0.5
                a, b = _pull(now[:-2], now[2:], bend, free[:-2], 1.0, 0.10)
                now[1:-2] = a[1:]
                now[2:] = now[2:] * 0.5 + b * 0.5
            for a, b, ra, rb in legs:
                p, q = a[g] + (a[f] - a[g]) * t, b[g] + (b[f] - b[g]) * t
                d = q - p
                u = np.clip(((now - p) * d).sum(-1, keepdims=True) / max((d * d).sum(), 1e-12), 0, 1)
                v = now - (p + d * u)
                n = _norm(v)
                push = v / n * np.maximum(ra + (rb - ra) * u - n, 0) * free
                now, before = (
                    now + push,
                    before + push * 0.6,
                )  # most of the push is position, not speed, so legs do not kick it
            over = np.maximum(now[..., 2] - (now[0, :, 2].mean() - highest), 0) * free[..., 0]
            now[..., 2] -= over  # weighted hems: a spin lifts a skirt only so far
            before[..., 2] -= over * 0.8
        out[f] = now
    return out[runup:]


def escaped(cloth, capsules, steps=5):
    """[(frame index, capsule index)] where a capsule's axis is outside the ring of cloth at its height."""
    cloth, bad = np.asarray(cloth, float), []
    level = cloth[..., 2].mean(2)  # (frames, rows)
    for k, (a, b, *_) in enumerate(capsules):
        a, b = np.asarray(a, float), np.asarray(b, float)
        for f in range(len(cloth)):
            for u in np.linspace(0, 1, steps):
                p = a[f] + (b[f] - a[f]) * u
                if not level[f].min() < p[2] < level[f].max():
                    continue
                r = np.searchsorted(-level[f], -p[2])
                w = (level[f, r - 1] - p[2]) / max(level[f, r - 1] - level[f, r], 1e-9)
                ring = cloth[f, r - 1] * (1 - w) + cloth[f, r] * w
                turn = np.unwrap(np.arctan2(ring[:, 1] - p[1], ring[:, 0] - p[0]))
                close = np.arctan2(ring[0, 1] - p[1], ring[0, 0] - p[0])
                last = turn[-1] + (close - turn[-1] + np.pi) % (2 * np.pi) - np.pi
                if abs(last - turn[0]) < np.pi:
                    bad.append((f, k))
                    break
    return bad


def pc2(path, points, start=1):
    """A PC2 point cache: (frames, points, 3) in the object's own space."""
    a = np.asarray(points, "<f4")
    a = a.reshape(len(a), -1, 3)
    with open(path, "wb") as f:
        f.write(struct.pack("<12siiffi", b"POINTCACHE2\0", 1, a.shape[1], float(start), 1.0, len(a)))
        f.write(a.tobytes())
    return path


def write(name, cloth, folder, start=1, smooth=1):
    """The solved cloth as a mesh object that plays it, with UVs in metres down and 0 to 1 around."""
    frames, rows, around = cloth.shape[:3]
    mesh = bpy.data.meshes.new(name)
    faces = [
        (r * around + i, (r + 1) * around + i, (r + 1) * around + (i + 1) % around, r * around + (i + 1) % around)
        for r in range(rows - 1)
        for i in range(around)
    ]
    mesh.from_pydata([tuple(map(float, p)) for p in cloth[0].reshape(-1, 3)], [], faces)
    tall = float(_norm(cloth[0, 1:, 0] - cloth[0, :-1, 0]).sum())
    uv = [
        (u / around, -v / (rows - 1) * tall)
        for r in range(rows - 1)
        for i in range(around)
        for u, v in ((i, r), (i, r + 1), (i + 1, r + 1), (i + 1, r))
    ]
    mesh.uv_layers.new(name="UV").data.foreach_set("uv", np.array(uv, np.float32).ravel())
    mesh.shade_smooth()
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.scene.collection.objects.link(obj)
    os.makedirs(folder, exist_ok=True)
    play = obj.modifiers.new("Solved", "MESH_CACHE")
    play.cache_format, play.filepath = (
        "PC2",
        os.path.abspath(pc2(os.path.join(folder, f"{name}_{start:05d}.pc2"), cloth, start)),
    )
    play.frame_start, play.play_mode, play.interpolation = start, "SCENE", "LINEAR"
    if smooth:
        finer = obj.modifiers.new("Smooth", "SUBSURF")
        finer.levels, finer.render_levels = 0, smooth
    return obj


# -- from a rig
# ----------------------------------------------------------------------------------------------------------


def _bones(arm):
    named = {b.get("x3d_hanim_joint", b.name): b.name for b in arm.data.bones}
    want = ["sacroiliac"] + [f"{s}_{j}" for s in "lr" for j in ("hip", "knee", "talocrural")]
    missing = [w for w in want if w not in named]
    if missing:
        raise ArsenalError(
            f"{arm.name} has no bone for HAnim joint {', '.join(missing)}; name them with x3d_hanim_joint"
        )
    return {w: named[w] for w in want}


def measure(obj, height, around=56, ease=0.012):
    """The outline of a body at a height, as a smooth ring `ease` metres outside it: what a tailor's tape would
    follow."""
    mesh = evaluated_mesh(obj)
    band = np.asarray(mesh.points)
    band = band[np.abs(band[:, 2] - height) < 0.035]
    if len(band) < 8:
        raise ArsenalError(f"{obj.name} has no surface at {height:.2f} m")
    middle = (band.max(0) + band.min(0)) / 2
    near = np.hypot(*(band[:, :2] - middle[:2]).T)
    band = band[near < np.median(near) * 2.2]  # hands hang at waist height too
    middle = (band.max(0) + band.min(0)) / 2
    angle = np.arange(around) * 2 * np.pi / around
    ray = np.stack([np.cos(angle), np.sin(angle)], 1)
    reach = (ray @ (band[:, :2] - middle[:2]).T).max(1)  # the hull, as a tape bridges hollows
    for _ in range(2):
        reach = (np.roll(reach, 1) + 2 * reach + np.roll(reach, -1)) / 4
    ring = np.zeros((around, 3))
    ring[:, :2], ring[:, 2] = middle[:2] + ray * (reach + ease)[:, None], height
    return ring


def skirt(
    arm, body, folder, frames=None, length=0.62, flare=28.0, legs=(0.085, 0.062, 0.045), rise=0.03, name=None, **how
):
    """A skirt for a rigged HAnim figure over a range of frames: (object, receipt).

    The waist is measured in the rest pose, `rise` metres above the sacroiliac joint. legs are the radii at hip, knee
    and ankle. Give every shot of a film its own skirt: a figure that turns round at a cut would leave its skirt facing
    the old way.
    """
    scene, bones = bpy.context.scene, _bones(arm)
    frames = list(frames or range(scene.frame_start, scene.frame_end + 1))
    pose = arm.data.pose_position
    arm.data.pose_position = "REST"
    bpy.context.view_layer.update()
    try:
        hips = arm.matrix_world @ arm.data.bones[bones["sacroiliac"]].matrix_local
        ring = measure(body, hips.translation.z + rise)
    finally:
        arm.data.pose_position = pose
    local = ring @ np.array(hips.inverted())[:3, :3].T + np.array(hips.inverted())[:3, 3]
    rings, joints = [], {k: [] for k in bones if k != "sacroiliac"}
    with frame_kept():
        for f in frames:
            scene.frame_set(f)
            m = np.array(arm.matrix_world @ arm.pose.bones[bones["sacroiliac"]].matrix)
            rings.append(local @ m[:3, :3].T + m[:3, 3])
            for k in joints:
                joints[k].append(np.array(arm.matrix_world @ arm.pose.bones[bones[k]].head))
    joints = {k: np.array(v) for k, v in joints.items()}
    capsules = [
        (joints[f"{s}_{a}"], joints[f"{s}_{b}"], ra, rb)
        for s in "lr"
        for a, b, ra, rb in (("hip", "knee", legs[0], legs[1]), ("knee", "talocrural", legs[1], legs[2]))
    ]
    capsules.append((joints["l_hip"], joints["r_hip"], legs[0], legs[0]))
    cloth = solve(np.array(rings), length, flare, capsules, fps=scene.render.fps / scene.render.fps_base, **how)
    out = escaped(cloth, capsules[:4])
    obj = write(name or f"{arm.name}_Skirt", cloth, folder, frames[0])
    if body.data.materials:
        obj.data.materials.append(body.data.materials[0])
    stretch = _norm(np.diff(cloth, axis=1)).mean() / _norm(np.diff(weave(rings[0], length, flare), axis=0)).mean()
    return obj, {
        "tool": "cloth.skirt",
        "frames": len(frames),
        "points": int(np.prod(cloth.shape[1:3])),
        "stretch": round(float(stretch), 4),
        "frames_with_a_leg_outside": sorted({frames[f] for f, _ in out}),
    }

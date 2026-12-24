# SPDX-License-Identifier: GPL-3.0-or-later
"""Somebody has to watch the whole film. The critic measures the mistakes that a contact sheet hides.

film        a finished file: length, black and frozen stretches, one-frame glitches, flashes that could hurt somebody
hops        a part of a figure that moves further in one frame than a body can
seam        how badly a loop joins, in metres and degrees; `mend` spreads the difference over the loop
collisions  two figures whose heads, hips or spines pass through each other near the camera
framing     a subject whose head leaves the picture, or who is not in the shot at all
review      hops, collisions and framing for rigs and a camera in the open scene, shot by shot

Every check here was written after the mistake it finds had been rendered.
"""

import json
import math
import shutil
import subprocess

import bpy
import numpy as np

from .core import ArsenalError, frame_kept

# the fastest a joint moves between two frames at 24 a second in energetic dancing, with room to spare
FASTEST = {"skullbase": 0.14, "sacroiliac": 0.12, "vl5": 0.12}
CORE = ("skullbase", "sacroiliac", "vl5")
FLASHES = 3  # WCAG 2.3.1: no more than three in any one second


# -- the finished file
# ---------------------------------------------------------------------------------------------------


def _probe(path):
    run = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,width,height,r_frame_rate,duration",
            "-of",
            "json",
            path,
        ],
        capture_output=True,
        text=True,
    )
    if run.returncode:
        raise ArsenalError(f"cannot read {path}: {run.stderr.strip()[:200]}")
    streams = json.loads(run.stdout)["streams"]
    video = next((s for s in streams if s["codec_type"] == "video"), None)
    if video is None:
        raise ArsenalError(f"{path} has no picture")
    top, bottom = map(int, video["r_frame_rate"].split("/"))
    return video, top / bottom, next((s for s in streams if s["codec_type"] == "audio"), None)


def luminance(path, width=96):
    """Relative luminance of every frame, small: (frames, height, width) from 0 to 1, and the frame rate."""
    if not shutil.which("ffmpeg"):
        raise ArsenalError("critic.film needs ffmpeg")
    video, fps, _ = _probe(path)
    height = max(2, round(width * video["height"] / video["width"]))
    run = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            path,
            "-vf",
            f"scale={width}:{height}:flags=area",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        capture_output=True,
    )
    if run.returncode:
        raise ArsenalError(f"{path} does not decode: {run.stderr.decode(errors='replace')[:200]}")
    c = np.frombuffer(run.stdout, np.uint8).reshape(-1, height, width, 3)
    table = np.arange(256) / 255
    table = np.where(table <= 0.04045, table / 12.92, ((table + 0.055) / 1.055) ** 2.4).astype(np.float32)
    return table[c] @ np.array([0.2126, 0.7152, 0.0722], np.float32), fps


def _runs(mask, least):
    edge = np.flatnonzero(np.diff(np.concatenate([[0], np.asarray(mask, int), [0]])))
    return [(int(a), int(z)) for a, z in zip(edge[::2], edge[1::2]) if z - a >= least]


def flash_rate(light, fps, share=0.25):
    """The most flashes in any second. A flash is a pair of opposite changes in relative luminance of a tenth or more,
    over `share` of the picture, where the darker side is below 0.8."""
    turns = np.zeros(len(light))  # share of the picture that turned, up as + and down as -
    low = high = light[0].copy()
    way = np.zeros(light[0].shape, np.int8)
    for f in range(1, len(light)):
        now = light[f]
        low, high = np.minimum(low, now), np.maximum(high, now)
        up, down = (now - low >= 0.1) & (low < 0.8) & (way <= 0), (high - now >= 0.1) & (now < 0.8) & (way >= 0)
        turns[f] = up.mean() if up.mean() >= down.mean() else -down.mean()
        way = np.where(up, 1, np.where(down, -1, way)).astype(np.int8)
        low, high = np.where(up | down, now, low), np.where(up | down, now, high)
    at = [(f, np.sign(turns[f])) for f in np.flatnonzero(np.abs(turns) >= share)]
    kept = [f for k, (f, s) in enumerate(at) if k == 0 or at[k - 1][1] != s]
    window = int(round(fps))
    most = max((sum(a <= f < a + window for f in kept) for a in kept), default=0)
    return int(most) // 2


def film(path, cuts=(), black=0.004, frozen=0.5):
    """What is wrong with a finished film. `cuts` are frame numbers where a sudden change is meant."""
    light, fps = luminance(path)
    video, _, audio = _probe(path)
    n, level, step = len(light), light.mean((1, 2)), np.abs(np.diff(light, axis=0)).mean((1, 2))
    cuts = {int(c) for c in cuts}
    glitches = []
    for f in range(1, n - 1):  # one frame unlike both neighbours, which are like each other
        across = np.abs(light[f + 1] - light[f - 1]).mean()
        if f not in cuts and f + 1 not in cuts and min(step[f - 1], step[f]) > max(0.02, 4 * across):
            glitches.append(f)
    still = _runs(step < 2e-5, max(2, int(frozen * fps)))
    seconds = n / fps
    report = {
        "file": path,
        "frames": n,
        "fps": fps,
        "seconds": round(seconds, 3),
        "size": [video["width"], video["height"]],
        "sound_off_by": round(float(audio["duration"]) - seconds, 3) if audio and audio.get("duration") else None,
        "black": [[a, z] for a, z in _runs(level < black, 2) if a > 0.1 * fps and z < n - 0.1 * fps],
        "frozen": [[a, z] for a, z in still],
        "glitches": glitches,
        "flashes_in_a_second": flash_rate(light, fps),
        "mean_luminance": round(float(level.mean()), 4),
    }
    report["ok"] = not (report["black"] or report["frozen"] or glitches or report["flashes_in_a_second"] > FLASHES)
    return report


# -- figures
# -------------------------------------------------------------------------------------------------------------


def hops(path, limit=0.14, turns=None, most=40.0):
    """Frames after which a point (frames, 3) moves more than `limit` metres, or a rotation (frames, 4) turns more than
    `most` degrees."""
    far = np.linalg.norm(np.diff(np.asarray(path, float), axis=0), axis=1)
    bad = far > limit
    if turns is not None:
        q = np.asarray(turns, float)
        bad = bad | (np.degrees(2 * np.arccos(np.clip(np.abs((q[1:] * q[:-1]).sum(1)), 0, 1))) > most)
    return [int(f) for f in np.flatnonzero(bad)]


def seam(points):
    """How a loop joins: the step from its last frame to its first, against its own typical step. Above about 3 it
    shows."""
    p = np.asarray(points, float).reshape(len(points), -1, 3)
    steps = np.linalg.norm(np.diff(np.concatenate([p, p[:1]]), axis=0), axis=2).max(1)
    return {
        "join_m": float(steps[-1]),
        "typical_m": float(np.median(steps[:-1])),
        "times": float(steps[-1] / max(np.median(steps[:-1]), 1e-6)),
    }


def mend(path, limit=0.05, every=None):
    """A looping path (frames, axes) with its jumps taken out. Steps over `limit` are replaced by what their neighbours
    do, and what is left over is spread along the loop. `every` frames (one bar, say) the path is also brought home, so
    slow drift does not build up."""
    r = np.asarray(path, float)
    n = len(r)
    step = np.diff(np.concatenate([r, r[:1]]), axis=0)
    bad = np.flatnonzero(np.linalg.norm(step, axis=1) > limit)
    if not len(bad):
        return r.copy()
    good = np.setdiff1d(np.arange(n), np.concatenate([bad, (bad + 1) % n, (bad - 1) % n]))
    if len(good) < 2:
        raise ArsenalError(f"every step of this path is over {limit} m; raise the limit")
    round_ = np.concatenate([good - n, good, good + n])
    smooth = np.stack([np.interp(np.arange(n), round_, np.tile(step[good, k], 3)) for k in range(r.shape[1])], 1)
    smooth -= smooth.mean(0)
    x = np.concatenate([np.zeros((1, r.shape[1])), np.cumsum(smooth[:-1], 0)])
    if every:
        bars = np.arange(0, n + 1, every)
        x = x - np.stack([np.interp(np.arange(n), bars, x[bars % n, k]) for k in range(r.shape[1])], 1)
    return x + r.mean(0) - x.mean(0)


def collisions(figures, eye=None, near=6.0, closest=0.17, core=CORE):
    """figures: {name: {joint: (frames, 3)}}. Pairs where one's head, hips or spine comes within `closest` metres of any
    joint of the other, in frames where they are `near` the eye."""
    out, names = [], sorted(figures)
    for i, a in enumerate(names):
        for b in names[i + 1 :]:
            worst, frames = 9.0, set()
            for one, other in ((a, b), (b, a)):
                heart = np.stack([figures[one][j] for j in core if j in figures[one]], 1)
                rest = np.stack(list(figures[other].values()), 1)
                gap = np.linalg.norm(heart[:, :, None] - rest[:, None], axis=-1).min((1, 2))
                if eye is not None:
                    gap = np.where(np.linalg.norm(heart[:, 0] - eye, axis=1) < near, gap, 9.0)
                worst = min(worst, float(gap.min()))
                frames |= set(np.flatnonzero(gap < closest).tolist())
            if frames:
                out.append({"pair": [a, b], "closest_m": round(worst, 3), "frames": sorted(frames)})
    return sorted(out, key=lambda c: -len(c["frames"]))


def project(points, matrices, lens, aspect, sensor=36.0):
    """World points (frames, 3) seen by a camera (frames, 4, 4): x and y from -1 to 1 across the picture, and the
    distance ahead."""
    m = np.asarray(matrices, float)
    v = np.einsum("fij,fj->fi", np.swapaxes(m[:, :3, :3], 1, 2), np.asarray(points, float) - m[:, :3, 3])
    ahead = np.maximum(-v[:, 2], 1e-6)
    k = np.asarray(lens, float) / (sensor / 2)
    wide = max(aspect, 1.0)
    return v[:, 0] / ahead * k * wide / aspect, v[:, 1] / ahead * k * wide, -v[:, 2]


def framing(head, matrices, lens, aspect, crown=0.23, edge=0.98):
    """Frames where a subject's head is cut by the picture's edge, and frames where it is outside altogether."""
    x, y, ahead = project(head, matrices, lens, aspect)
    _, top, _ = project(np.asarray(head) + [0, 0, crown], matrices, lens, aspect)
    lost = (ahead < 0) | (np.abs(x) > 1) | (np.abs(y) > 1)
    return {"cropped": np.flatnonzero(~lost & (top > edge)).tolist(), "lost": np.flatnonzero(lost).tolist()}


# -- the open scene
# ------------------------------------------------------------------------------------------------------


def joints(arm, frames):
    """World places of every HAnim joint of a rig: {joint: (frames, 3)}."""
    named = {b.name: b.get("x3d_hanim_joint", b.name) for b in arm.data.bones}
    out = {j: [] for j in named.values()}
    with frame_kept() as scene:
        for f in frames:
            scene.frame_set(f)
            for bone, joint in named.items():
                out[joint].append(np.array(arm.matrix_world @ arm.pose.bones[bone].head))
    return {k: np.array(v) for k, v in out.items()}


def review(shots, rigs=None):
    """shots: [{"start", "end", "camera" (optional), "subject" (a rig's name, optional)}], frames inclusive.
    Returns one line for each finding; an empty list means nothing was found, and does not mean the film is good."""
    scene = bpy.context.scene
    rigs = rigs or [o for o in scene.objects if o.type == "ARMATURE" and not o.hide_render]
    by_name, found = {r.name: r for r in rigs}, []
    aspect = (
        scene.render.resolution_x
        * scene.render.pixel_aspect_x
        / (scene.render.resolution_y * scene.render.pixel_aspect_y)
    )
    for number, shot in enumerate(shots):
        frames = list(range(shot["start"], shot["end"] + 1))
        camera = shot.get("camera") or scene.camera
        camera = bpy.data.objects[camera] if isinstance(camera, str) else camera
        figures, eye, lens = {name: joints(r, frames) for name, r in by_name.items()}, [], []
        say = lambda kind, at, **more: found.append(
            {"shot": number, "kind": kind, "frames": [frames[f] for f in at], **more}
        )  # noqa: E731,B023
        with frame_kept():
            for f in frames if camera else ():
                scene.frame_set(f)
                eye.append(np.array(camera.matrix_world))
                lens.append(camera.data.lens)
        for name, figure in figures.items():
            for joint, limit in FASTEST.items():
                bad = hops(figure[joint], limit) if joint in figure else []
                if bad:
                    say("hop", bad, who=name, joint=joint)
        for c in collisions(figures, np.array(eye)[:, :3, 3] if eye else None):
            say("collision", c["frames"], who=c["pair"], closest_m=c["closest_m"])
        subject = shot.get("subject")
        if subject and subject not in by_name:
            raise ArsenalError(f"shot {number} follows {subject}, which is not a rig in the scene")
        if subject and eye:
            for kind, bad in framing(figures[subject]["skullbase"], np.array(eye), lens, aspect).items():
                if bad:
                    say(kind, bad, who=subject)
        if eye and len(eye) > 1:
            place, way = np.array(eye)[:, :3, 3], np.array(eye)[:, :3, 2]
            turn = np.degrees(np.arccos(np.clip((way[1:] * way[:-1]).sum(1), -1, 1)))
            bad = np.flatnonzero((np.linalg.norm(np.diff(place, axis=0), axis=1) > 0.35) | (turn > 6)).tolist()
            if bad:
                say("camera jump", bad)
    return found


def pov(eye, look, up=(0, 0, 1)):
    """A camera matrix (4, 4) at `eye` looking at `look`, for the checks above and for placing cameras."""
    z = np.asarray(eye, float) - np.asarray(look, float)
    z /= max(np.linalg.norm(z), 1e-9)
    x = np.cross(up, z)
    if np.linalg.norm(x) < 1e-6:
        raise ArsenalError("the camera looks straight along `up`")
    x /= np.linalg.norm(x)
    m = np.eye(4)
    m[:3, 0], m[:3, 1], m[:3, 2], m[:3, 3] = x, np.cross(z, x), z, eye
    return m


def lens_for(height, distance, share=0.8, aspect=16 / 9, sensor=36.0):
    """The focal length in millimetres that makes something `height` metres tall fill `share` of the picture at a
    distance."""
    return float(np.clip(sensor / 2 / max(aspect, 1.0) / math.tan(math.atan(height / share / 2 / distance)), 8, 400))

# SPDX-License-Identifier: GPL-3.0-or-later
"""The darkroom: from Cycles' linear light to a finished film, without paying the renderer for what a lens does.

read      an EXR's picture and depth
beams     dust in the light of every spot lamp, measured along each ray and stopped at whatever it hits
bokeh     depth of field afterwards: the subject stays sharp and never bleeds into the background
star      a star filter: bright points drawn into thin rays
develop   all of it in order, then glow, exposure, colour, film curve, vignette and a trace of colour fringing
finish    frames to a film; each borrows from its neighbours along the motion, which calms the shimmer of few samples

At 854x480 a frame with eight lamps develops in about 0.3 s on one core and finishes in about the same.
Needs OpenCV (`opencv-python-headless`), and OpenEXR to read EXR files.
"""

import math
import os
import shutil
import subprocess
from dataclasses import dataclass

import numpy as np

from .core import ArsenalError

try:
    import cv2

    cv2.setNumThreads(1)  # one process per core does better than one library fighting itself
except ImportError:
    cv2 = None


@dataclass
class Look:
    exposure: float = 1.0
    tint: tuple = (1.0, 1.0, 1.0)
    saturation: float = 1.0
    contrast: float = 0.24  # 0 leaves the film curve alone, 1 is a full S
    glow: float = 1.0
    star: float = 0.0
    haze: float = 1.0
    vignette: float = 0.40
    fringe: float = 0.0028


def _need():
    if cv2 is None:
        raise ArsenalError("develop needs OpenCV: pip install opencv-python-headless")


def read(path):
    """(height, width, 3) linear light and (height, width) distance along the view, from a multilayer EXR with a Z
    pass."""
    try:
        import OpenEXR
    except ImportError:
        raise ArsenalError("reading EXR files needs OpenEXR: pip install OpenEXR") from None
    channels = {
        k: c.pixels for part in OpenEXR.File(path, separate_channels=True).parts for k, c in part.channels.items()
    }

    def pick(*ends):
        found = next((channels[k] for e in ends for k in sorted(channels) if k == e or k.endswith("." + e)), None)
        return None if found is None else np.asarray(found, np.float32)

    rgb = [pick(f"Combined.{c}", c) for c in "RGB"]
    if any(c is None for c in rgb):
        raise ArsenalError(f"{path} has no Combined pass")
    return np.stack(rgb, -1), pick("Depth.Z", "Depth.V", "Z")


def spots(scene, name=None):
    """What `beams` needs to know of the scene's visible spot lamps at this frame. `name` keeps those whose names
    contain it."""
    import bpy

    graph, out = bpy.context.evaluated_depsgraph_get(), []
    for o in scene.objects:
        if o.type == "LIGHT" and o.data.type == "SPOT" and not o.hide_render and (name is None or name in o.name):
            e = o.evaluated_get(graph)
            m = np.array(e.matrix_world)
            out.append(
                [
                    *m[:3, 3],
                    *(-m[:3, 2] / np.linalg.norm(m[:3, 2])),
                    *(np.array(e.data.color) * e.data.energy),
                    math.cos(e.data.spot_size / 2),
                ]
            )
    return np.array(out, np.float32).reshape(-1, 10)


def rays(matrix, lens, width, height, sensor=36.0):
    """Where the eye is, the unit direction through each pixel, and that direction's length before it was made a
    unit."""
    m, half = np.asarray(matrix, np.float32), sensor / 2 / lens / max(width, height)
    x, y = (2 * np.arange(width) + 1 - width) * half, (height - 1 - 2 * np.arange(height)) * half
    d = np.stack(np.broadcast_arrays(x[None], y[:, None], -1.0), -1).astype(np.float32) @ m[:3, :3].T
    n = np.linalg.norm(d, axis=-1)
    return m[:3, 3], d / n[..., None], n


def beams(depth, matrix, lens, lamps, seconds=0.0, reach=14.0, steps=6, shrink=2, smoke=0.38):
    """Light scattered towards the eye from inside each cone, at the size of `depth`. Lamps come from `spots`.

    Every ray is cut against every cone exactly, so a few steps inside the cone are enough and a thin beam is never
    missed.
    """
    _need()
    height, width = depth.shape
    h, w = max(1, height // shrink), max(1, width // shrink)
    eye, way, stretch = rays(matrix, lens, w, h)
    d = way.reshape(-1, 3)
    far = (
        np.minimum(cv2.resize(depth.astype(np.float32), (w, h), interpolation=cv2.INTER_NEAREST), 1e4) * stretch
    ).reshape(-1)
    far, out = np.minimum(far, reach), np.zeros((len(d), 3), np.float32)
    for lamp in np.asarray(lamps, np.float32):
        place, axis, color, edge = lamp[:3], lamp[3:6], lamp[6:9], float(lamp[9])
        o, k = eye - place, edge * edge
        along, start, across = d @ axis, float(o @ axis), d @ o
        a, b, c = along * along - k, along * start - k * across, start * start - k * float(o @ o)
        a = np.where(np.abs(a) < 1e-6, 1e-6, a)
        under = b * b - a * c
        root = np.sqrt(np.maximum(under, 0))
        t0, t1 = (-b - root) / a, (-b + root) / a
        first, last = np.minimum(t0, t1), np.maximum(t0, t1)
        lit0, lit1, inside = (
            start + first * along > 0,
            start + last * along > 0,
            start > 0 and c > 0,
        )  # the cone, not its mirror image
        if inside:
            near, end = (
                np.zeros_like(first),
                np.where(lit0 & (first > 0), first, np.where(lit1 & (last > 0), last, reach)),
            )
        else:
            near, end = np.where(lit0 & lit1, first, np.where(lit1, last, first)), np.where(lit0 & lit1, last, reach)
        near, end = np.maximum(near, 0), np.minimum(end, far)
        hit = (
            np.flatnonzero((under > 0) & (lit0 | lit1 | inside) & (end > near))
            if not inside
            else np.flatnonzero(end > near)
        )
        if not len(hit):
            continue
        t = near[hit, None] + (end - near)[hit, None] * (np.arange(steps, dtype=np.float32) + 0.5) / steps
        p = eye + d[hit, None] * t[..., None]
        v = p - place
        square = (v * v).sum(-1)
        inner = np.clip(((v @ axis) / np.sqrt(square) - edge) / (1 - edge) * 1.7, 0, 1)
        drift = (
            1
            - smoke
            + smoke
            * np.sin(p[..., 0] * 2.1 + seconds + 1.7 * np.sin(p[..., 2] * 1.7 - 0.6 * seconds))
            * np.sin(p[..., 1] * 1.9 - 0.8 * seconds + np.sin(p[..., 0] * 1.3))
        )
        light = (inner * inner * drift / (square * (1 - edge) * 6 + 0.35)).sum(1) * (end - near)[hit] / steps
        out[hit] += light[:, None] * color
    soft = cv2.GaussianBlur(out.reshape(h, w, 3), (0, 0), 1.2)
    return cv2.resize(soft, (width, height), interpolation=cv2.INTER_LINEAR) * 5e-5


def bokeh(x, depth, focus, fstop, lens=50.0, sensor=36.0, sharp=0.45):
    """Blur what lies behind the subject, as a lens at `fstop` focused at `focus` metres would. Points within `sharp`
    metres behind stay sharp."""
    _need()
    width = x.shape[1]
    z = cv2.medianBlur(np.minimum(depth, 1e3).astype(np.float32), 5)
    f = lens / 1000
    size = (
        np.maximum(z - focus - sharp, 0)
        / np.maximum(z, 0.1)
        * f
        * f
        / fstop
        / max(focus - f, 0.05)
        / (sensor / 1000)
        * width
        / 2
    )
    out = x
    for low, high, r in ((0.8, 3.0, 2), (3.0, 5.5, 4), (5.5, 9.0, 7), (9.0, 99.0, 11)):
        disc = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1)).astype(np.float32)
        behind = (size > low * 0.7).astype(np.float32)  # only what is itself out of focus may spread
        total, count = cv2.filter2D(np.minimum(x, 20) * behind[..., None], -1, disc), cv2.filter2D(behind, -1, disc)
        t = np.clip((size - low) / (max(high - low, 0.1) if high < 50 else 3) * 2, 0, 1)
        t = (cv2.GaussianBlur(t.astype(np.float32), (0, 0), 0.8) * (size > low * 0.5))[..., None]
        out = out * (1 - t) + np.where(count[..., None] > 3, total / np.maximum(count, 1)[..., None], out) * t
    return out


def star(x, angles=(38, 128), threshold=3.2, length=30):
    """Rays through every point brighter than `threshold`, at half size."""
    _need()
    h, w = x.shape[:2]
    bright = np.maximum(np.minimum(cv2.resize(x, (w // 2, h // 2), interpolation=cv2.INTER_AREA), 24) - threshold, 0)
    out = np.zeros_like(bright)
    for angle in angles:
        kernel = np.zeros((2 * length + 1,) * 2, np.float32)
        for r in np.arange(-length, length + 0.25, 0.5):
            at = (
                int(round(length + math.cos(math.radians(angle)) * r)),
                int(round(length + math.sin(math.radians(angle)) * r)),
            )
            kernel[at[1], at[0]] = math.exp(-abs(r) / (length * 0.3))
        out += cv2.filter2D(bright, -1, kernel / kernel.sum() * 4)
    return cv2.resize(out, (w, h), interpolation=cv2.INTER_LINEAR)


def film_curve(x):
    """Narkowicz's fit of the ACES curve: linear light in, linear display light out."""
    return np.clip(x * (2.51 * x + 0.03) / (x * (2.43 * x + 0.59) + 0.14), 0, 1)


def _optics(x, look):
    h, w = x.shape[:2]
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    r2 = ((xx / w - 0.5) ** 2 + (yy / h - 0.5) ** 2) * 2
    if look.fringe:
        k = look.fringe * r2
        red, blue = (
            cv2.remap(
                x[..., c],
                xx + (xx - w / 2) * k * s,
                yy + (yy - h / 2) * k * s,
                cv2.INTER_LINEAR,
                borderMode=cv2.BORDER_REPLICATE,
            )
            for c, s in ((0, 1), (2, -1))
        )
        x = np.stack([red, x[..., 1], blue], -1)
    return x * (1 - look.vignette * r2**1.3)[..., None]


def develop(x, look=None, depth=None, matrix=None, lens=50.0, lamps=(), focus=0.0, fstop=0.0, seconds=0.0, fade=1.0):
    """Linear light to an 8-bit RGB picture. Give depth, camera and lamps for beams, focus and fstop for depth of
    field."""
    _need()
    look = look or Look()
    x = np.nan_to_num(np.clip(x, 0, 60)).astype(np.float32)
    h, w = x.shape[:2]
    if depth is not None and focus > 0 and fstop > 0:
        x = bokeh(x, depth, focus, fstop, lens)
    if depth is not None and matrix is not None and len(lamps) and look.haze:
        x = x + beams(depth, matrix, lens, lamps, seconds) * look.haze
    if look.star:
        x = x + star(x) * look.star * 0.3
    if look.glow:
        small = cv2.resize(np.minimum(x, 14), (max(1, w // 4), max(1, h // 4)), interpolation=cv2.INTER_AREA)
        halo = sum(cv2.GaussianBlur(small, (0, 0), s * h / 480) * k for s, k in ((2, 0.08), (6, 0.045), (20, 0.018)))
        x = x * (1 - 0.08 * look.glow) + cv2.resize(halo, (w, h), interpolation=cv2.INTER_CUBIC) * look.glow
    x = np.maximum(x * look.exposure * fade * np.array(look.tint, np.float32), 0)
    grey = (x @ np.array([0.2126, 0.7152, 0.0722], np.float32))[..., None]
    x = film_curve(np.maximum(grey + (x - grey) * look.saturation, 0)) ** (1 / 2.2)
    x = x + look.contrast * (x * x * (3 - 2 * x) - x)
    return (np.clip(_optics(x.astype(np.float32), look), 0, 1) * 255 + 0.5).astype(np.uint8)


# -- the finished film
# -----------------------------------------------------------------------------------------------------


def _borrow(here, grey, other, other_grey, flow):
    """A neighbour pulled onto this frame along the motion, and how far to believe it at each pixel."""
    f = flow.calc(grey, other_grey, None)
    h, w = grey.shape
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    moved = cv2.remap(other, xx + f[..., 0], yy + f[..., 1], cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE).astype(
        np.float32
    )
    apart = cv2.GaussianBlur(np.abs(moved - here).max(-1), (0, 0), 1.5)
    return moved, np.exp(-((apart / 14.0) ** 2))[..., None] * 0.8


def calm(frames, cuts=(), sharpen=0.55, grain=3.1, first=0):
    """Yields each 8-bit frame averaged with what its neighbours show of the same thing, a little sharper, with grain
    that hides banding. `cuts` are the numbers of the frames that start a shot, counted from `first`; nothing is
    borrowed across one."""
    _need()
    flow, cuts = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_FAST), set(cuts)
    pair = lambda a: (a, cv2.cvtColor(a, cv2.COLOR_RGB2GRAY))  # noqa: E731
    source = iter(frames)
    before, now, number = None, next(source, None), first
    now = None if now is None else pair(now)
    while now is not None:
        after = next(source, None)
        after = None if after is None else pair(after)
        here = now[0].astype(np.float32)
        total, weight = here.copy(), np.ones((*now[1].shape, 1), np.float32)
        for other, starts in ((before, number), (after, number + 1)):
            if other is not None and starts not in cuts:
                moved, trust = _borrow(here, now[1], *other, flow)
                total += moved * trust
                weight += trust
        s = total / weight
        s += sharpen * (s - cv2.GaussianBlur(s, (0, 0), 1.1))
        if grain:
            noise = np.random.default_rng(number).standard_normal((*now[1].shape, 1), dtype=np.float32)
            s += noise * grain * (1 - 0.7 * s.mean(-1, keepdims=True) / 255)
        yield np.clip(s + 0.5, 0, 255).astype(np.uint8)
        before, now, number = now, after, number + 1


def finish(frames, out, fps=24, cuts=(), sound=None, quality=16, first=0, **how):
    """frames: 8-bit RGB arrays or image paths, in order. Writes H.264 that plays anywhere, with `sound` if given."""
    _need()
    if not shutil.which("ffmpeg"):
        raise ArsenalError("develop.finish needs ffmpeg")

    def loaded():
        for f in frames:
            if isinstance(f, (str, os.PathLike)):
                picture = cv2.imread(os.fspath(f))
                if picture is None:
                    raise ArsenalError(f"cannot read {f}")
                f = picture[..., ::-1].copy()
            yield f

    pipe, count = None, 0
    try:
        for frame in calm(loaded(), cuts, first=first, **how):
            if pipe is None:
                h, w = frame.shape[:2]
                if h % 2 or w % 2:
                    raise ArsenalError(f"{w}x{h}: H.264 needs an even width and height")
                command = [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-y",
                    "-f",
                    "rawvideo",
                    "-pix_fmt",
                    "rgb24",
                    "-s",
                    f"{w}x{h}",
                    "-r",
                    str(fps),
                    "-i",
                    "-",
                ]
                command += ["-i", os.fspath(sound), "-c:a", "aac", "-b:a", "224k", "-shortest"] if sound else []
                pipe = subprocess.Popen(
                    [
                        *command,
                        "-c:v",
                        "libx264",
                        "-preset",
                        "slow",
                        "-crf",
                        str(quality),
                        "-pix_fmt",
                        "yuv420p",
                        "-movflags",
                        "+faststart",
                        os.fspath(out),
                    ],
                    stdin=subprocess.PIPE,
                )
            pipe.stdin.write(frame.tobytes())
            count += 1
    finally:
        if pipe:
            pipe.stdin.close()
            pipe.wait()
    if not count or pipe.returncode:
        raise ArsenalError("no frames to finish" if not count else f"ffmpeg stopped with code {pipe.returncode}")
    return {"tool": "develop.finish", "file": os.fspath(out), "frames": count, "seconds": count / fps}

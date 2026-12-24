# SPDX-License-Identifier: GPL-3.0-or-later
"""Long renders on ordinary machines: as many workers as you like, stopped and started whenever you like.

work     take shots nobody else has, render the frames that are missing, leave when the film is whole
status   how far it is, how fast it goes, when it will be done
release  give back the shots of workers that died

The folder is the only thing the workers share. A shot is claimed by making a directory, which a file system does for
one worker only. A frame is rendered under another name and moved into place, so a frame that is there is finished. A
worker that is killed loses one frame. Run each worker as its own process, for example four of `python film.py --work k`
on an eight-core machine.
"""

import json
import os
import socket
import time
import uuid

from .core import ArsenalError


def _frame(folder, f, ext):
    return os.path.join(folder, f"{f:05d}.{ext}")


def _lock(folder, k):
    return os.path.join(folder, f"shot_{k:04d}.lock")


def _alive(owner):
    if owner.get("host") != socket.gethostname():
        return True  # another machine's workers cannot be seen from here
    try:
        os.kill(owner["pid"], 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        with open(f"/proc/{owner['pid']}/stat") as f:
            state = f.read().rsplit(")", 1)[1].split()
    except OSError:
        return True
    if state[0] == "Z":  # ended, and nobody has collected it yet
        return False
    return owner.get("born") in (None, state[19])  # a new program may have been given an old worker's number


def _me():
    born = None
    try:
        with open("/proc/self/stat") as f:
            born = f.read().rsplit(")", 1)[1].split()[19]
    except OSError:
        pass
    return {"host": socket.gethostname(), "pid": os.getpid(), "born": born, "since": time.time()}


def missing(shots, folder, ext="exr"):
    """{shot: [frames not there yet]} for shots given as [(first, last)], both inclusive."""
    have = set(os.listdir(folder)) if os.path.isdir(folder) else set()
    out = {k: [f for f in range(a, z + 1) if f"{f:05d}.{ext}" not in have] for k, (a, z) in enumerate(shots)}
    return {k: v for k, v in out.items() if v}


def _owner(lock):
    """The name of the file that says whose lock this is. The name is new for every claim, which is what makes `release`
    safe."""
    return next((n for n in os.listdir(lock) if n.startswith("owner-") and not n.endswith(".tmp")), None)


def release(folder, stale=None):
    """Give back shots whose worker is gone. `stale` seconds also frees those claimed longer ago than that, for workers
    on other machines."""
    freed = []
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else ():
        if not name.endswith(".lock"):
            continue
        lock = os.path.join(folder, name)
        try:
            mine = _owner(lock)
            if mine is None:  # claimed this instant, or its worker died between two lines
                if time.time() - os.path.getmtime(lock) < 10:
                    continue
            else:
                with open(os.path.join(lock, mine)) as f:
                    owner = json.load(f)
                if _alive(owner) and not (stale and time.time() - owner["since"] > stale):
                    continue
                # Several workers may get this far with the same dead lock. A rename succeeds for one of them. By the
                # time another tries,
                # the shot may be somebody's again, but under a new name, so it cannot be taken from them by mistake.
                os.rename(os.path.join(lock, mine), os.path.join(lock, "dead-" + mine))
            _empty(lock)
            freed.append(int(name[5:-5]))
        except (OSError, ValueError):
            continue  # somebody else was quicker, or is writing: next time round
    return freed


def _empty(lock):
    for name in os.listdir(lock):
        os.remove(os.path.join(lock, name))
    os.rmdir(lock)


def _claim(folder, k):
    path = _lock(folder, k)
    try:
        os.mkdir(path)
        with open(os.path.join(path, f"owner-{uuid.uuid4().hex}.tmp"), "w") as f:
            json.dump(_me(), f)
        os.rename(f.name, f.name[:-4])
    except (FileExistsError, FileNotFoundError):
        return None
    return path


def work(shots, folder, build, render, ext="exr", limit=None):
    """Render until nothing is left that is not in another worker's hands.

    shots: [(first, last)], frames inclusive and not shared between shots. build(k) prepares shot k. render(frame, path)
    writes one frame to `path`, which keeps the extension. `limit` ends the worker after that many frames, for a time
    slot. Returns frames made.
    """
    seen = [f for a, z in shots for f in (a, z)]
    if any(z < a for a, z in shots) or any(b <= a for a, b in zip(seen[1::2], seen[2::2])):
        raise ArsenalError("shots must be in order and must not overlap: [(first, last), ...]")
    os.makedirs(folder, exist_ok=True)
    made = 0
    while True:
        release(folder)
        took = False
        for k in missing(shots, folder, ext):
            if limit is not None and made >= limit:
                return made
            lock = _claim(folder, k)
            if not lock:
                continue
            try:
                todo = missing(shots, folder, ext).get(k, [])  # looked at again now that nobody else can add to it
                if todo:
                    took = True
                    build(k)
                for f in todo:
                    if limit is not None and made >= limit:
                        return made
                    part = os.path.join(lock, f"{f:05d}.{ext}")
                    render(f, part)
                    if not os.path.exists(part) or not os.path.getsize(part):
                        raise ArsenalError(f"render() left no file for frame {f}")
                    os.replace(part, _frame(folder, f, ext))
                    made += 1
            finally:
                _empty(lock)
        if not took:
            return made


def status(shots, folder, ext="exr", recent=40):
    total = sum(z - a + 1 for a, z in shots)
    left = sum(len(v) for v in missing(shots, folder, ext).values())
    wanted = {f"{f:05d}.{ext}" for a, z in shots for f in range(a, z + 1)}
    times = (
        sorted(os.path.getmtime(os.path.join(folder, n)) for n in os.listdir(folder) if n in wanted)
        if os.path.isdir(folder)
        else []
    )
    pace = (times[-1] - times[-recent:][0]) / (len(times[-recent:]) - 1) if len(times) > 1 else None
    return {
        "frames": total,
        "done": total - left,
        "seconds_a_frame": round(pace, 3) if pace is not None else None,
        "seconds_left": round(pace * left) if pace is not None else None,
        "workers": sum(n.endswith(".lock") for n in os.listdir(folder)) if os.path.isdir(folder) else 0,
    }


# -- the renderer
# --------------------------------------------------------------------------------------------------------


def fast(scene, samples=8, size=(854, 480), threads=0, bounces=(4, 2, 3, 3), many_lights=False):
    """Cycles set for a film on a processor: few samples, the denoiser fed with albedo and normals, no caustics, kernels
    kept.

    many_lights turns the light tree on. It costs about a fifth more time and removes the worm-like speckle that the
    denoiser leaves around rows of small bulbs and on sequins.
    """
    scene.render.engine = "CYCLES"
    c, r = scene.cycles, scene.render
    c.samples, c.use_adaptive_sampling, c.use_denoising, c.denoiser = samples, False, True, "OPENIMAGEDENOISE"
    c.denoising_input_passes, c.denoising_prefilter = "RGB_ALBEDO_NORMAL", "FAST"
    c.max_bounces, c.diffuse_bounces, c.glossy_bounces, c.transmission_bounces = (
        bounces[0],
        bounces[1],
        bounces[2],
        bounces[3],
    )
    c.caustics_reflective = c.caustics_refractive = False
    c.sample_clamp_indirect, c.blur_glossy = 3.0, 1.0
    c.use_light_tree = many_lights
    r.resolution_x, r.resolution_y, r.resolution_percentage = (*size, 100)
    r.use_persistent_data = True
    r.threads_mode, r.threads = ("FIXED", threads) if threads else ("AUTO", r.threads)
    return scene


def exr(scene, depth=True):
    """Write half-float multilayer EXR with the depth that `develop` needs."""
    s = scene.render.image_settings
    s.media_type = "MULTI_LAYER_IMAGE"
    s.file_format, s.color_depth, s.exr_codec = "OPEN_EXR_MULTILAYER", "16", "DWAA"
    for layer in scene.view_layers:
        layer.use_pass_z = depth
    return scene

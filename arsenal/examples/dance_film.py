# SPDX-License-Identifier: GPL-3.0-or-later
"""From a song to a finished film and the same film live in X3D.   python examples/dance_film.py <folder> [song]
[--beats 16]

    1. the beats of the song, measured                      rhythm
    2. four steps written as formulas, danced by two rigs   dance
    3. a skirt that swings from the hips of one of them     cloth
    4. a floor and lamps that follow the drums              rhythm.keyframe
    5. cuts on the beat, and a critic before any rendering  critic
    6. Cycles, by as many workers as asked for              farm      (--workers 4)
    7. beams, lens blur, star filter, grade, sound          develop
    8. a critic again, on the finished file                 critic
    9. the same dance as HAnim, with the film's own cameras, in X3D            dance.humanoid, dance.perform,
    stage.cameras, beat.pulse

Without a song it plays the arsenal's own anthem. A song stays its owner's: neither the film nor the X3D file is yours
to publish because the pictures are.
"""

import argparse
import json
import math
import os
import subprocess
import sys

import bpy
import numpy as np
from mathutils import Matrix

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from x3d_arsenal import beat, body, cloth, critic, dance, develop, farm, motion, rhythm, stage  # noqa: E402
from x3d_arsenal.core import World, el, nums  # noqa: E402

FPS, SIZE = 24, (640, 360)


# -- the steps: angles in degrees about HAnim's axes, as functions of the beat
# --------------------------------------------------


def step(beats, moves, sink=lambda b: 0 * b, leg=0.41, sway=lambda b: 0 * b):
    """A clip from formulas. `sink` bends the knees by an angle and lowers the hips by just as much, so the feet stay on
    the floor."""
    b = np.arange(int(beats * 24)) / 24
    bend = sink(b)
    turns = {
        "l_hip": (-bend, 0, 0),
        "r_hip": (-bend, 0, 0),
        "l_knee": (2 * bend, 0, 0),
        "r_knee": (2 * bend, 0, 0),
        "l_talocrural": (-bend, 0, 0),
        "r_talocrural": (-bend, 0, 0),
    }
    for joint, move in moves.items():
        turns[joint] = move(b)
    quats = np.empty((len(b), len(turns), 4))
    for k, angles in enumerate(turns.values()):
        x, y, z = (np.broadcast_to(np.radians(a), b.shape) for a in angles)
        for i in range(len(b)):
            quats[i, k] = (
                Matrix.Rotation(y[i], 3, "Y") @ Matrix.Rotation(x[i], 3, "X") @ Matrix.Rotation(z[i], 3, "Z")
            ).to_quaternion()
    drop = -2 * leg * (1 - np.cos(np.radians(bend)))
    return dance.Clip(list(turns), quats, np.stack([sway(b), drop, 0 * b], 1), beats)


def pulse(b, high=1.0, sharp=2.0):
    """1 on the beat, 0 between."""
    return high * np.abs(np.cos(math.pi * b)) ** sharp


def steps():
    wave = lambda b, n=1, late=0.0: np.sin(2 * math.pi * (b - late) / n)  # noqa: E731
    return {
        "groove": step(
            4,
            {
                "vl5": lambda b: (6 * pulse(b), 9 * wave(b, 2), 0),
                "skullbase": lambda b: (10 * pulse(b), 0, 0),
                "l_shoulder": lambda b: (22 * wave(b, 2), 0, 6),
                "r_shoulder": lambda b: (-22 * wave(b, 2), 0, -6),
                "l_elbow": lambda b: (-55 - 15 * pulse(b), 0, 0),
                "r_elbow": lambda b: (-55 - 15 * pulse(b), 0, 0),
            },
            lambda b: 7 + 13 * pulse(b),
        ),
        "roof": step(
            2,
            {
                "vl5": lambda b: (-6 + 8 * pulse(b), 0, 5 * wave(b, 2)),
                "l_shoulder": lambda b: (0, 0, 118 + 14 * pulse(b)),
                "r_shoulder": lambda b: (0, 0, -118 - 14 * pulse(b)),
                "l_elbow": lambda b: (0, 0, 22 * pulse(b)),
                "r_elbow": lambda b: (0, 0, -22 * pulse(b)),
            },
            lambda b: 5 + 12 * pulse(b + 0.5),
        ),
        "twist": step(
            2,
            {
                "vl5": lambda b: (4, 26 * wave(b, 2), 0),
                "vt12": lambda b: (0, 14 * wave(b, 2, 0.1), 0),
                "skullbase": lambda b: (0, -30 * wave(b, 2), 0),
                "l_shoulder": lambda b: (-25, 0, 48),
                "r_shoulder": lambda b: (-25, 0, -48),
                "l_elbow": lambda b: (-70, 0, 0),
                "r_elbow": lambda b: (-70, 0, 0),
            },
            lambda b: 10 + 9 * pulse(b),
        ),
        "spin": step(
            4,
            {
                "humanoid_root": lambda b: (0, 360 * np.clip(b / 4, 0, 1), 0),
                "l_shoulder": lambda b: (0, 0, 62 + 8 * wave(b, 4)),
                "r_shoulder": lambda b: (0, 0, -62 + 8 * wave(b, 4)),
            },
            lambda b: 4 + 7 * pulse(b),
        ),
    }


# -- the room
# -------------------------------------------------------------------------------------------------------------------


def paint(name, color, rough=0.5, metal=0.0, glow=0.0):
    m = bpy.data.materials.new(name)
    s = m.node_tree.nodes["Principled BSDF"].inputs
    s["Base Color"].default_value, s["Roughness"].default_value, s["Metallic"].default_value = (*color, 1), rough, metal
    s["Emission Color"].default_value, s["Emission Strength"].default_value = (*color, 1), glow
    return m


def link(name, data):
    o = bpy.data.objects.new(name, data)
    bpy.context.scene.collection.objects.link(o)
    return o


def scene(song, beats, folder):
    """Builds everything. Every worker calls this, so it must come out the same each time."""
    bpy.ops.wm.read_factory_settings(use_empty=True)
    s = bpy.context.scene
    s.render.fps, s.frame_start = FPS, 1
    s.render.resolution_x, s.render.resolution_y = SIZE
    report = rhythm.analyze(song, FPS)
    times = [b["time"] for b in report["beats"][report["first_downbeat"] :]][: beats + 1]
    end = int(times[-1] * FPS)
    s.frame_end = end
    heard = (
        rhythm.beat_at(report, np.arange(end) / FPS) - report["first_downbeat"]
    )  # the music's own time, frame by frame

    moves, cast, danced = steps(), {}, {}
    routine = [(moves["groove"], -8), (moves["twist"], 4), (moves["roof"], 8), (moves["spin"], 12)]
    routine += [(moves["roof"], b) for b in range(16, beats, 8)] + [
        (moves["groove"], b + 4) for b in range(16, beats, 8)
    ]
    routine.sort(key=lambda r: r[1])
    for name, at, mirror in (("Ada", (-0.9, 0, 0), False), ("Rex", (0.9, 0.25, 0), True)):
        high = body.mannequin(name, 1.7 if name == "Ada" else 1.82)
        low, _ = body.retopo(high, faces=2600, name=f"{name}Body")
        bpy.data.objects.remove(high)
        low.data.materials.append(
            paint(
                name, (0.75, 0.42, 0.10) if name == "Ada" else (0.10, 0.16, 0.42), 0.35, 0.6 if name == "Ada" else 0.0
            )
        )
        low.data.shade_smooth()
        arm, _ = body.rig(low, name)
        arm.location = at
        bpy.context.view_layer.update()
        danced[name] = [(c.mirrored() if mirror else c, b) for c, b in routine]
        dance.play(arm, danced[name], heard)
        cast[name] = (arm, low)
    skirt, sewn = cloth.skirt(
        *cast["Ada"], os.path.join(folder, "cloth"), range(1, end + 1), length=0.55, flare=34, name="Skirt"
    )
    skirt.data.materials.clear()
    skirt.data.materials.append(paint("Gold", (0.95, 0.60, 0.16), 0.25, 0.7))

    colors = ((0.95, 0.10, 0.35), (0.10, 0.45, 0.95), (0.95, 0.62, 0.10), (0.15, 0.80, 0.55))
    glows = [paint(f"Tile{k}", c, 0.08, 0.0, 1.0) for k, c in enumerate(colors)]
    points, faces, which = [], [], []
    for i in range(-4, 4):
        for j in range(-4, 4):
            n = len(points)
            points += [
                ((i + u) * 0.9, (j + v) * 0.9, 0) for u, v in ((0.02, 0.02), (0.98, 0.02), (0.98, 0.98), (0.02, 0.98))
            ]
            faces.append((n, n + 1, n + 2, n + 3))
            which.append((3 * i + 5 * j) % 4)
    mesh = bpy.data.meshes.new("Floor")
    mesh.from_pydata(points, [], faces)
    for m in glows:
        mesh.materials.append(m)
    mesh.polygons.foreach_set("material_index", which)
    floor = link("Floor", mesh)
    for k, m in enumerate(glows):  # each drum has its own tiles, and one colour just breathes
        rhythm.keyframe(
            report,
            m.node_tree,
            'nodes["Principled BSDF"].inputs["Emission Strength"].default_value',
            ("kick", "snare", "energy", "hat")[k],
            0.12,
            0.9,
        )
    bpy.ops.mesh.primitive_plane_add(size=60, location=(0, 0, -0.01))
    bpy.context.object.data.materials.append(paint("Ground", (0.02, 0.02, 0.03), 0.3))
    for k, (x, y, color) in enumerate(
        ((-2.6, 1.6, (1, 0.35, 0.5)), (0, 2.4, (1, 0.9, 0.7)), (2.6, 1.6, (0.4, 0.6, 1)), (-1.5, -3.2, (1, 0.85, 0.6)))
    ):
        lamp = link(f"Beam{k}", bpy.data.lights.new(f"Beam{k}", "SPOT"))
        lamp.location = (x, y, 5)
        lamp.matrix_world = Matrix(critic.pov((x, y, 5), (0.4 * x, 0.1 * y, 0.8)).tolist())
        lamp.data.color, lamp.data.spot_size, lamp.data.spot_blend, lamp.data.shadow_soft_size = (
            color,
            math.radians(24),
            0.5,
            0.08,
        )
        rhythm.keyframe(report, lamp.data, "energy", "kick" if k % 2 else "snare", 500, 1100)

    # four beats a shot; every camera eases along its path in the music's time, not in frames
    eyes = [
        ((-3.6, -5.2, 1.0), (-1.2, -5.8, 1.5), (0, 0, 1.0), 38),
        ((1.6, -3.0, 1.3), (-0.2, -3.4, 1.2), (-0.9, 0, 1.15), 42),
        ((-2.8, -4.6, 3.4), (2.2, -4.8, 2.6), (0, 0, 0.9), 35),
        ((-0.4, -3.6, 0.35), (-1.8, -3.2, 0.7), (-0.6, 0, 1.0), 30),
    ]
    shots = []
    for k in range(math.ceil(beats / 4)):
        a, z = (
            int(np.ceil(times[4 * k] * FPS)) + 1 if k else 1,
            int(np.ceil(times[min(4 * k + 4, beats)] * FPS)) if 4 * k + 4 < beats else end,
        )
        here, there, look, lens = eyes[k % len(eyes)]
        camera = link(f"Camera{k}", bpy.data.cameras.new(f"Camera{k}"))
        camera.data.lens, camera.rotation_mode, last = lens, "QUATERNION", None
        for f in range(a, z + 1):
            t = (f - a) / max(z - a, 1)
            t = t * t * (3 - 2 * t)
            camera.matrix_world = Matrix(critic.pov(np.array(here) * (1 - t) + np.array(there) * t, look).tolist())
            if last is not None and last.dot(camera.rotation_quaternion) < 0:
                camera.rotation_quaternion.negate()
            last = camera.rotation_quaternion.copy()
            camera.keyframe_insert("location", frame=f)
            camera.keyframe_insert("rotation_quaternion", frame=f)
        shots.append({"start": a, "end": z, "camera": camera.name, "subject": "Ada"})
    s.world = bpy.data.worlds.new("Night")
    s.world.node_tree.nodes["Background"].inputs["Color"].default_value = (0.012, 0.014, 0.03, 1)
    return {
        "report": report,
        "shots": shots,
        "sewn": sewn,
        "cast": cast,
        "skirt": skirt,
        "floor": floor,
        "end": end,
        "heard": heard,
        "danced": danced,
    }


# -- the work
# --------------------------------------------------------------------------------------------------------------------


def render(film, folder, samples):
    s, frames = bpy.context.scene, os.path.join(folder, "frames")
    farm.exr(farm.fast(s, samples, SIZE, threads=1, many_lights=True))

    def build(k):
        s.camera = bpy.data.objects[film["shots"][k]["camera"]]

    def one(f, path):
        s.frame_set(f)
        s.render.filepath = path
        bpy.ops.render.render(write_still=True)
        np.savez(
            os.path.join(folder, "notes", f"{f:05d}.npz"),
            matrix=np.array(s.camera.matrix_world),
            lens=s.camera.data.lens,
            lamps=develop.spots(s, "Beam"),
            focus=np.linalg.norm(np.array(s.camera.matrix_world)[:3, 3] - [-0.4, 0, 1]),
        )

    os.makedirs(os.path.join(folder, "notes"), exist_ok=True)
    return farm.work([(x["start"], x["end"]) for x in film["shots"]], frames, build, one)


def darkroom(film, folder, song):
    look = develop.Look(exposure=1.25, tint=(1.02, 1.0, 0.98), star=0.12, haze=1.6)

    def frames():
        for f in range(1, film["end"] + 1):
            x, z = develop.read(os.path.join(folder, "frames", f"{f:05d}.exr"))
            n = np.load(os.path.join(folder, "notes", f"{f:05d}.npz"))
            fade = min(1, f / 10, (film["end"] + 1 - f) / 14)
            yield develop.develop(
                x, look, z, n["matrix"], float(n["lens"]), n["lamps"], float(n["focus"]), 0.9, f / FPS, fade
            )

    return develop.finish(
        frames(), os.path.join(folder, "film.mp4"), FPS, [x["start"] for x in film["shots"][1:]], song, first=1
    )


def live(film, folder, song):
    """The same film as a scene: figures as HAnim humanoids, the skirt as an interpolator, the floor on the drums, the
    film's cameras as one Viewpoint."""
    frames = range(1, film["end"] + 1)
    length = film["end"] / FPS
    parts = [motion.deform(film["skirt"], frames, tolerance=0.005), stage.cameras(film["shots"], "Film")]
    for name, (arm, skin) in film["cast"].items():
        parts += [
            dance.humanoid(arm, skin, f"{name}_"),
            dance.perform(film["danced"][name], film["heard"], length, f"{name}_", name=f"{name}Dance"),
        ]
    colors = ((0.95, 0.10, 0.35), (0.10, 0.45, 0.95), (0.95, 0.62, 0.10), (0.15, 0.80, 0.55))
    track, tiles = rhythm.track(film["report"], 0, length), []
    for k, voice in enumerate(("kick", "snare", "energy", "hat")):
        index = [p.index for p in film["floor"].data.polygons if p.material_index == k]
        points = np.array(
            [[tuple(film["floor"].data.vertices[v].co) for v in film["floor"].data.polygons[i].vertices] for i in index]
        ).reshape(-1, 3)
        quad = np.arange(len(points)).reshape(-1, 4)
        material = el(
            "Material",
            DEF=f"Tile{k}",
            diffuseColor=nums(np.array(colors[k]) * 0.35),
            emissiveColor=nums(np.array(colors[k]) * 0.8),
            ambientIntensity="0",
            transparency="0",
        )
        tiles.append(
            el(
                "Shape",
                [
                    el("Appearance", [material]),
                    el(
                        "IndexedFaceSet",
                        [el("Coordinate", point=nums(points[:, [0, 2, 1]] * [1, 1, -1], 3))],
                        coordIndex=" ".join(f"{a} {b} {c} {d} -1" for a, b, c, d in quad),
                        solid="false",
                    ),
                ],
            )
        )
        parts.append(beat.pulse(track, voice, f"Tile{k}", "transparency", 0.75, 0.0))
    beat.trim(song, os.path.join(folder, "live.wav"), 0, length)
    sound = el(
        "Sound",
        [el("AudioClip", DEF="Song", url='"live.wav"', loop="true", containerField="source")],
        spatialize="false",
        maxFront="100",
        maxBack="100",
        minFront="50",
        minBack="50",
    )
    world = World(
        "Dance film, live", "One Viewpoint plays the film. Take the scene from it with EXAMINE and look around."
    )
    world.add(
        el("Background", skyColor="0.02 0.02 0.05"),
        el("NavigationInfo", type='"NONE" "EXAMINE" "ANY"', headlight="false"),
        *(
            el(
                "SpotLight",
                location=nums((x, 5, -y)),
                direction=nums((-0.6 * x, -4.2, 0.9 * y)),
                color=nums(c),
                intensity="1",
                attenuation="0.05 0 0.02",
                radius="30",
                cutOffAngle="0.6",
                beamWidth="0.35",
            )
            for x, y, c in ((-2.6, 1.6, (1, 0.35, 0.5)), (2.6, 1.6, (0.4, 0.6, 1)))
        ),
        *(
            el("DirectionalLight", direction=d, color=c, intensity=i)
            for d, c, i in (("0.3 -0.6 -1", "1 0.93 0.82", "1"), ("-1 -0.2 0.5", "0.5 0.65 1", "1"))
        ),
        *tiles,
        sound,
        *parts,
    )
    path = world.save(os.path.join(folder, "film.x3d"))
    return {"file": path, "kB": os.path.getsize(path) // 1024, "receipts": [p.receipt for p in parts[:6]]}


def main():
    p = argparse.ArgumentParser(description="From a song to a film, and the film live in X3D.")
    p.add_argument("folder")
    p.add_argument("song", nargs="?")
    p.add_argument("--beats", type=int, default=16)
    p.add_argument("--samples", type=int, default=12)
    p.add_argument("--workers", type=int, default=2)
    p.add_argument(
        "--only",
        choices=("check", "live", "worker"),
        help="stop after the checks, write only the X3D scene, or be one render worker",
    )
    a = p.parse_args()
    os.makedirs(a.folder, exist_ok=True)
    song = (
        a.song or beat.anthem(os.path.join(a.folder, "anthem.wav"), 12, bpm=124)["file"]
        if a.only != "worker"
        else a.song
    )
    film = scene(song, a.beats, a.folder)
    if a.only == "worker":
        return print("frames rendered here:", render(film, a.folder, a.samples))
    found = critic.review(film["shots"], [r for r, _ in film["cast"].values()])
    print(
        json.dumps(
            {
                "bpm": film["report"]["bpm"],
                "shots": [(x["start"], x["end"]) for x in film["shots"]],
                "skirt": film["sewn"],
                "critic": found,
            }
        )
    )
    if a.only == "check":
        return None
    print(json.dumps(live(film, a.folder, song)))
    if a.only == "live":
        return None
    again = [
        sys.executable,
        os.path.abspath(__file__),
        a.folder,
        song,
        "--beats",
        str(a.beats),
        "--samples",
        str(a.samples),
        "--only",
        "worker",
    ]
    crew = [subprocess.Popen(again) for _ in range(a.workers)]
    if any([w.wait() for w in crew]):
        raise SystemExit("a render worker failed; run the same command again to go on from there")
    print(json.dumps(darkroom(film, a.folder, song)))
    print(json.dumps(critic.film(os.path.join(a.folder, "film.mp4"), [x["start"] - 1 for x in film["shots"][1:]])))


if __name__ == "__main__":
    main()

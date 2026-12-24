# SPDX-License-Identifier: GPL-3.0-or-later
"""Cycles and the video sequencer, delivered as things X3D can show.

sky       the world, or the whole scene around a point, as six Background faces and an EnvironmentLight
movie     frames, clips and sound cut together in the sequencer, played on a screen by MovieTexture
impostor  an object photographed from around, as a billboard for the far end of an LOD
"""

import contextlib
import math
import os

import bpy
import numpy as np
from mathutils import Matrix, Vector

from .core import ArsenalError, Fragment, evaluated_mesh, el, nmtoken, nums, yup
from .light import cycles

# X3D face: (looking direction, image up), both in X3D axes, as the Background node defines them
FACES = {
    "front": ((0, 0, -1), (0, 1, 0)),
    "back": ((0, 0, 1), (0, 1, 0)),
    "left": ((-1, 0, 0), (0, 1, 0)),
    "right": ((1, 0, 0), (0, 1, 0)),
    "top": ((0, 1, 0), (0, 0, 1)),
    "bottom": ((0, -1, 0), (0, 0, -1)),
}


@contextlib.contextmanager
def studio(width, height, samples, transparent=False, media="IMAGE"):
    """Render settings and a private camera, all put back afterwards."""
    scene = bpy.context.scene
    r, image = scene.render, scene.render.image_settings
    keep = [
        (r, k, getattr(r, k))
        for k in (
            "filepath",
            "resolution_x",
            "resolution_y",
            "resolution_percentage",
            "film_transparent",
            "use_file_extension",
            "pixel_aspect_x",
            "pixel_aspect_y",
        )
    ]
    keep += [(image, k, getattr(image, k)) for k in ("media_type", "file_format", "color_mode")]
    was = scene.camera
    camera = bpy.data.objects.new("_ArsenalCamera", bpy.data.cameras.new("_ArsenalCamera"))
    scene.collection.objects.link(camera)
    scene.camera = camera
    r.resolution_x, r.resolution_y, r.resolution_percentage = width, height, 100
    r.film_transparent, r.pixel_aspect_x, r.pixel_aspect_y = transparent, 1, 1
    image.media_type = media
    if media == "IMAGE":
        image.file_format = "PNG"
        image.color_mode = "RGBA" if transparent else "RGB"
    try:
        with cycles(samples):
            yield scene, camera
    finally:
        data = camera.data
        scene.camera = was
        bpy.data.objects.remove(camera)
        bpy.data.cameras.remove(data)
        for owner, k, v in keep:
            setattr(owner, k, v)


def _look(direction, up):
    """A Blender camera orientation from a direction and an up vector given in Blender axes."""
    z = -Vector(direction).normalized()
    x = Vector(up).cross(z).normalized()
    return Matrix((x, z.cross(x), z)).transposed().to_4x4()


def _shoot(scene, path):
    scene.render.filepath = path
    bpy.ops.render.render(write_still=True)
    return os.path.basename(path)


def _blender(v):
    return Vector((v[0], -v[2], v[1]))


def sky(folder, name="Sky", at=(0, 0, 0), size=512, samples=16, only_world=True, light=True):
    """Six seamless faces. X3D has no node for Blender's sky model, sun or cloud shaders, so Cycles paints them once."""
    os.makedirs(folder, exist_ok=True)
    scene = bpy.context.scene
    if scene.world is None:
        raise ArsenalError("the scene has no World to draw")
    hidden = [o for o in scene.objects if only_world and not o.hide_render]
    for o in hidden:
        o.hide_render = True
    try:
        with studio(size, size, samples) as (scene, camera):
            camera.data.angle = math.pi / 2
            camera.data.clip_end = 1e5
            urls = {}
            for face, (direction, up) in FACES.items():
                camera.matrix_world = Matrix.Translation(at) @ _look(_blender(direction), _blender(up))
                urls[face] = _shoot(scene, os.path.join(folder, f"{name}_{face}.png"))
    finally:
        for o in hidden:
            o.hide_render = False
    nodes = [el("Background", DEF=f"{name}_Background", **{f"{f}Url": f'"{u}"' for f, u in urls.items()})]
    parts = {"EnvironmentalEffects": 3}
    if light:
        cube = [el("ImageTexture", containerField=f"{f}Texture", url=f'"{u}"') for f, u in urls.items()]
        nodes.append(
            el(
                "EnvironmentLight",
                [
                    el("ComposedCubeMapTexture", cube, containerField="specularTexture"),
                    el(
                        "ComposedCubeMapTexture",
                        [el("ImageTexture", **dict(c.items())) for c in cube],
                        containerField="diffuseTexture",
                    ),
                ],
                DEF=f"{name}_Light",
                intensity="1",
                **{"global": "true"},
            )
        )
        parts |= {"CubeMapTexturing": 1, "Lighting": 4}
    return Fragment(
        name,
        nodes,
        components=parts,
        receipt={"tool": "sky", "size": size, "samples": samples, "files": sorted(urls.values())},
    )


def movie(shots, path, width=640, height=360, fps=None, audio=None, fade=0):
    """Cut a film in the sequencer and write H.264. A shot is a file path, or (scene name, first, last)."""
    if not shots:
        raise ArsenalError("movie needs at least one shot")
    scene = bpy.data.scenes.new("_ArsenalCut")
    try:
        r, source = scene.render, bpy.context.scene.render
        r.fps, r.fps_base = (fps, 1.0) if fps else (source.fps, source.fps_base)
        r.resolution_x, r.resolution_y, r.resolution_percentage = width - width % 2, height - height % 2, 100
        scene.view_settings.view_transform = "Standard"  # clips are finished pictures; do not grade them again
        strips, at = scene.sequence_editor_create().strips, 1
        for i, shot in enumerate(shots):
            channel = 2 + i % 2
            if isinstance(shot, tuple):
                s = strips.new_scene(f"Shot{i}", bpy.data.scenes[shot[0]], channel, at)
                s.left_handle_offset = max(shot[1] - bpy.data.scenes[shot[0]].frame_start, 0)
                length = shot[2] - shot[1] + 1
                s.right_handle = s.left_handle + length
            elif isinstance(shot, (list,)):
                s = strips.new_image(f"Shot{i}", shot[0], channel, at, fit_method="FIT")
                for extra in shot[1:]:
                    s.elements.append(os.path.basename(extra))
                length = len(shot)
                s.right_handle = s.left_handle + length
            else:
                s = strips.new_movie(f"Shot{i}", shot, channel, at, fit_method="FIT")
                length = s.right_handle - s.left_handle
            if fade and i:
                s.blend_type, s.blend_alpha = "ALPHA_OVER", 0.0
                s.keyframe_insert("blend_alpha", frame=at)
                s.blend_alpha = 1.0
                s.keyframe_insert("blend_alpha", frame=at + fade)
            at += int(length) - (fade if i < len(shots) - 1 else 0)
        scene.frame_start, scene.frame_end = 1, int(at) - 1
        if audio:
            strips.new_sound("Sound", audio, 1, 1)
        r.image_settings.media_type = "VIDEO"
        r.ffmpeg.format, r.ffmpeg.codec, r.ffmpeg.constant_rate_factor = "MPEG4", "H264", "HIGH"
        r.ffmpeg.audio_codec = "AAC" if audio else "NONE"
        r.filepath, r.use_file_extension = path, False
        bpy.ops.render.render(animation=True, scene=scene.name)
        frames = scene.frame_end
        rate = r.fps / r.fps_base
    finally:
        bpy.data.scenes.remove(scene)
    if not os.path.exists(path):
        raise ArsenalError("the sequencer wrote no file")
    return {
        "tool": "movie",
        "file": os.path.basename(path),
        "shots": len(shots),
        "frames": frames,
        "seconds": round(frames / rate, 3),
        "bytes": os.path.getsize(path),
    }


def screen(path, name="Screen", width=1.6, height=0.9, loop=True, sound=False):
    """A lit-from-within screen that plays a film; `sound` places its audio in the room."""
    texture = el("MovieTexture", DEF=f"{name}_Film", url=f'"{os.path.basename(path)}"', loop=str(loop).lower())
    look = el("Appearance", [el("UnlitMaterial", emissiveColor="1 1 1"), texture])
    nodes = [el("Shape", [look, el("Rectangle2D", size=nums((width, height)), solid="false")], DEF=name)]
    parts = {"Texturing": 3, "Geometry2D": 2}
    if sound:
        nodes.append(
            el(
                "Sound",
                [el("MovieTexture", USE=f"{name}_Film", containerField="source")],
                maxFront="20",
                maxBack="20",
                minFront="2",
                minBack="2",
            )
        )
        parts["Sound"] = 1
    return Fragment(name, nodes, components=parts, receipt={"tool": "screen", "file": os.path.basename(path)})


def impostor(obj, folder, size=256, samples=16, angle=0.0):
    """A photograph of obj on an upright Billboard: two triangles for the far end of an LOD, whatever the object
    weighs."""
    os.makedirs(folder, exist_ok=True)
    scene = bpy.context.scene
    points = evaluated_mesh(obj).points
    centre = (points.min(0) + points.max(0)) / 2
    half = max(float(np.linalg.norm(points[:, :2] - centre[:2], axis=1).max()), float(np.ptp(points[:, 2])) / 2) * 1.02
    name = nmtoken(obj.name)
    others = [o for o in scene.objects if o is not obj and o.type != "LIGHT" and not o.hide_render]
    for o in others:
        o.hide_render = True
    try:
        with studio(size, size, samples, transparent=True) as (scene, camera):
            camera.data.type, camera.data.ortho_scale, camera.data.clip_end = "ORTHO", 2 * half, half * 20
            out = Vector((math.sin(angle), -math.cos(angle), 0))
            camera.matrix_world = Matrix.Translation(Vector(centre) + out * half * 6) @ _look(-out, (0, 0, 1))
            file = _shoot(scene, os.path.join(folder, f"{name}_far.png"))
    finally:
        for o in others:
            o.hide_render = False
    look = el(
        "Appearance",
        [el("UnlitMaterial", emissiveColor="1 1 1"), el("ImageTexture", url=f'"{file}"')],
        alphaMode="MASK",
        alphaCutoff="0.5",
    )
    card = el(
        "Billboard",
        [el("Shape", [look, el("Rectangle2D", size=nums((2 * half, 2 * half)), solid="false")])],
        axisOfRotation="0 1 0",
    )
    return Fragment(
        name + "_Far",
        [el("Transform", [card], DEF=f"{name}_Far", translation=nums(yup(centre)))],
        components={"Geometry2D": 2, "Navigation": 3, "Shape": 5},
        receipt={"tool": "impostor", "source": obj.name, "file": file, "size_m": round(2 * half, 4)},
    )

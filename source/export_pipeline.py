# SPDX-FileCopyrightText: 2026 HagopJay
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from dataclasses import dataclass, replace
import logging
import os
from typing import Callable

import bpy
from bpy_extras.io_utils import path_reference

from .file_safety import path_reference_copy   # only regular files, within a byte budget (2.7.3)

try:
    from .extract import extract_scene
    from .inline_paths import rebase_inline_url
except ImportError:  # pragma: no cover - standalone test fallback
    from extract import extract_scene
    from inline_paths import rebase_inline_url

logger = logging.getLogger(__name__)


def resolve_texture_urls(ir_scene, export_file: str, path_mode: str, copy_set: set) -> None:
    """Fill ``IRTextureRef.url`` for every texture according to the path mode.

    Mirrors the legacy exporter: COPY places files next to the X3D file,
    RELATIVE/ABSOLUTE/STRIP/MATCH/RELATIVE_ALL follow ``path_reference``.
    Packed images with no file on disk are written next to the X3D file.
    """

    base_dst = os.path.dirname(os.path.abspath(export_file))
    base_src = os.path.dirname(bpy.data.filepath) if bpy.data.filepath else base_dst
    seen: dict[str, str] = {}
    for texture_ref in ir_scene.iter_texture_refs():
        image = bpy.data.images.get(texture_ref.image_name) if texture_ref.image_name else None
        if image is None:
            continue
        if image.name in seen:
            texture_ref.url = seen[image.name]
            continue
        filepath = bpy.path.abspath(image.filepath_raw or image.filepath, library=image.library)
        has_file = bool(filepath) and os.path.exists(filepath)
        if not has_file:
            if path_mode == "STRIP" or image.packed_file is None and not image.has_data:
                url = os.path.basename(filepath) or image.name
                texture_ref.url = url
                seen[image.name] = url
                ir_scene.diagnostics.append(f"Texture {image.name!r} has no file on disk; wrote bare name {url!r}.")
                continue
            ext = {"PNG": ".png", "JPEG": ".jpg", "BMP": ".bmp", "TARGA": ".tga", "TIFF": ".tif"}.get(
                image.file_format, ".png"
            )
            target = os.path.join(base_dst, bpy.path.clean_name(os.path.splitext(image.name)[0]) + ext)
            try:
                image.save(filepath=target, **({"quality": 92} if image.get("x3d_baked") else {}))
            except TypeError:  # older API without the filepath keyword
                previous = image.filepath_raw
                image.filepath_raw = target
                try:
                    image.save()
                finally:
                    image.filepath_raw = previous
            except RuntimeError as exc:
                ir_scene.diagnostics.append(f"Could not write packed texture {image.name!r}: {exc}")
                continue
            filepath = target
        url = path_reference(
            filepath,
            base_src,
            base_dst,
            path_mode,
            "",
            copy_set,
            image.library,
        )
        url = url.replace("\\", "/")
        texture_ref.url = url
        seen[image.name] = url


def resolve_inline_urls(ir_scene, export_file: str, path_mode: str) -> None:
    """Write every Inline's url as seen from the folder the X3D file goes to (see inline_paths.rebase_inline_url).

    The urls the import kept are relative to the folder the source file lived in; written as they are into a file in
    another folder they point at nothing. A target that cannot be found keeps its url and adds a warning to the
    export's diagnostics. Nothing is copied.
    """
    export_dir = os.path.dirname(os.path.abspath(export_file))
    blend_dir = os.path.dirname(bpy.data.filepath) if bpy.data.filepath else None
    for instance in ir_scene.iter_instances():
        inline = instance.inline
        if inline is None:
            continue
        inline.url, warning = rebase_inline_url(inline.url, export_dir, source_path=inline.source_path,
                                                blend_dir=blend_dir, path_mode=path_mode)
        if warning:
            ir_scene.diagnostics.append(warning)
            logger.warning("Export: %s", warning)


@dataclass(slots=True)
class ExportSettings:
    filepath: str
    use_selection: bool = True
    use_active_collection: bool = False
    use_visible: bool = False
    use_mesh_modifiers: bool = False
    use_triangulate: bool = False
    use_normals: bool = False
    use_compress: bool = False
    use_hierarchy: bool = True
    use_h3d: bool = False
    global_matrix: object | None = None
    path_mode: str = "COPY"
    name_decorations: bool = True
    batch_mode: str = "OFF"
    use_batch_own_dir: bool = False
    meta_creator: str | None = None
    meta_title: str | None = None
    meta_description: str | None = None
    meta_keywords: str | None = None
    meta_reference: str | None = None
    meta_license: str | None = None
    export_target: str = "AUTO"
    x3d_version: str = "X3D33"
    use_animation: bool = False
    animation_step: int = 1
    # Leave out objects hidden from renders (extract.is_render_hidden); X3D 4.0 and 4.1 only
    use_renderable: bool = False
    # How an armature's animation is written: INTERPOLATORS (one or two per joint) or MOTION (an HAnimMotion)
    armature_animation: str = "INTERPOLATORS"
    # Leave out interpolator keys that lie on the line between their neighbours
    use_key_reduction: bool = False
    # Bake node colours (OFF, IMAGE or COLOR) and the sky's nodes (bake.py), pictures of this many pixels a side
    node_colors: str = "OFF"
    use_bake_sky: bool = False
    bake_size: int = 1024
    # 'AS_IS' or 'SRGB' after resolve_export_colour_space (see extract.display_colour)
    color_space: str = "AS_IS"
    # 'AUTO' (the scene's lighting model, else physical), 'CLASSIC' or 'PHYSICAL'; see extract.resolve_material_model
    material_model: str = "AUTO"
    # Write the loss receipt's sidecar (<file>.receipt.json) beside an X3D 4.0/4.1 export (receipt.py)
    use_receipt: bool = False

    @property
    def use_modern_path(self) -> bool:
        target = (self.export_target or "AUTO").upper()
        if target in {"MODERN", "X3D40", "MODERN_SCAFFOLD"}:
            return True
        if target == "AUTO":
            return self.x3d_version.upper() in {"X3D40", "4.0", "X3D41", "4.1"}
        return False

    @property
    def document_version(self) -> str:
        """The X3D version string the modern writer puts in the document."""
        return "4.1" if self.x3d_version.upper() in {"X3D41", "4.1"} else "4.0"


def _scene_metadata(settings: ExportSettings, export_file: str) -> dict[str, str | None]:
    return {
        "filename": os.path.basename(export_file),
        "creator": settings.meta_creator,
        "title": settings.meta_title,
        "description": settings.meta_description,
        "keywords": settings.meta_keywords,
        "reference": settings.meta_reference,
        # NONE is the dialog's "no licence" choice, not a licence to write (or to put over an imported one)
        "license": None if settings.meta_license in (None, "", "NONE") else settings.meta_license,
    }


def export_filepath(path: str, use_compress: bool) -> str:
    """``path`` with the extension the compression option asks for: a trailing .x3d or .x3dz (any case) is replaced,
    anything else gets the extension appended. The export dialog always offers "<name>.x3d" (the operator's
    filename_ext), so appending gave "scene.x3d.x3dz" for every compressed export."""
    stem, extension = os.path.splitext(path)
    if extension.lower() in (".x3d", ".x3dz"):
        path = stem
    return path + (".x3dz" if use_compress else ".x3d")


def save(context, settings: ExportSettings, writer: Callable[..., None]):
    """Shared orchestration for export workflows.

    The writer callback remains responsible for actual file emission while this
    module centralizes path planning and scene-to-IR extraction.
    """

    filepath = bpy.path.ensure_ext(settings.filepath, ".x3dz" if settings.use_compress else ".x3d")
    if os.path.islink(filepath):
        # Write through a symlink: the document, its copied textures and sidecars go beside the file it points to,
        # and the link stays a link (os.replace on the link itself would swap it for a regular file).
        filepath = os.path.realpath(filepath)

    if bpy.ops.object.mode_set.poll():
        bpy.ops.object.mode_set(mode="OBJECT")

    def get_export_path(local_base_dir, name):
        export_dir = os.path.join(local_base_dir, bpy.path.clean_name(name)) if settings.use_batch_own_dir else local_base_dir
        if settings.use_batch_own_dir and not os.path.exists(export_dir):
            os.makedirs(export_dir)
        suffix = ".x3dz" if settings.use_compress else ".x3d"
        return os.path.join(export_dir, f"{bpy.path.clean_name(name)}{suffix}")

    def run_writer(export_file, depsgraph, local_scene, view_layer, settings=settings):
        cleanup = []        # what the export made in this file and has to take out again (baked pictures and meshes)
        try:
            write_file(export_file, depsgraph, local_scene, view_layer, settings, cleanup)
        finally:
            for undo in reversed(cleanup):
                undo()

    def write_file(export_file, depsgraph, local_scene, view_layer, settings, cleanup):
        ir_scene = None
        copy_set = set()
        if settings.use_modern_path:
            ir_scene = extract_scene(
                local_scene,
                view_layer=view_layer,
                depsgraph=depsgraph,
                global_matrix=settings.global_matrix,
                use_selection=settings.use_selection,
                use_active_collection=settings.use_active_collection,
                use_visible=settings.use_visible,
                use_hierarchy=settings.use_hierarchy,
                use_mesh_modifiers=settings.use_mesh_modifiers,
                use_triangulate=settings.use_triangulate,
                use_normals=settings.use_normals,
                use_animation=settings.use_animation,
                animation_step=settings.animation_step,
                use_renderable=settings.use_renderable,
                armature_animation=settings.armature_animation,
                use_key_reduction=settings.use_key_reduction,
                node_colors=settings.node_colors,
                use_bake_sky=settings.use_bake_sky,
                bake_size=settings.bake_size,
                cleanup=cleanup,
                metadata=_scene_metadata(settings, export_file),
                material_model=settings.material_model,
                colour_space=settings.color_space,
            )
            if getattr(local_scene, "x3d_behaviour_tree", None) is not None:
                from . import behaviour_nodes
                ir_scene.behaviour = behaviour_nodes.read(local_scene)
            resolve_texture_urls(ir_scene, export_file, settings.path_mode, copy_set)
            resolve_inline_urls(ir_scene, export_file, settings.path_mode)
        writer(
            export_file=export_file,
            depsgraph=depsgraph,
            scene=local_scene,
            view_layer=view_layer,
            ir_scene=ir_scene,
            settings=settings,
        )
        if copy_set:
            path_reference_copy(copy_set, report=logger.warning)

    base_dir = os.path.dirname(filepath)
    # "scene.x3dz" -> "scene" (replacing ".x3d" first left "scenez"); "scene.x3d.x3dz" from ensure_ext -> "scene"
    prefix = os.path.basename(filepath)
    for extension in (".x3dz", ".x3d"):
        if prefix.lower().endswith(extension):
            prefix = prefix[: -len(extension)]

    if settings.batch_mode == "OFF":
        run_writer(filepath, context.evaluated_depsgraph_get(), context.scene, context.view_layer)
    elif settings.batch_mode == "COLLECTION":
        # One file per top-level collection of this view layer, holding that collection and its children only: the
        # active collection decides what is written (use_active_collection was off here, so every file held the
        # whole scene), and a collection whose objects all sit in child collections is no longer skipped.
        original_collection = context.view_layer.active_layer_collection
        per_collection = replace(settings, use_active_collection=True)
        try:
            for child in context.view_layer.layer_collection.children:
                if child.exclude or not child.collection.all_objects:
                    continue
                context.view_layer.active_layer_collection = child
                export_path = get_export_path(base_dir, f"{prefix}_{child.collection.name}")
                run_writer(export_path, context.evaluated_depsgraph_get(), context.scene, context.view_layer,
                           settings=per_collection)
        finally:
            context.view_layer.active_layer_collection = original_collection
    elif settings.batch_mode == "SCENE":
        for scene in bpy.data.scenes:
            export_path = get_export_path(base_dir, f"{prefix}_{scene.name}")
            run_writer(export_path, scene.view_layers[0].depsgraph, scene, scene.view_layers[0])
    elif settings.batch_mode == "OBJECT":
        for obj in list(context.scene.objects):  # this scene's objects, not every object in the file
            if settings.use_visible and not obj.visible_get():
                continue
            if settings.use_selection and not obj.select_get():
                continue
            export_path = get_export_path(base_dir, f"{prefix}_{obj.name}")
            temp_scene = bpy.data.scenes.new(name="X3D_TempExportScene")
            try:
                temp_scene.collection.objects.link(obj)
                temp_scene.view_layers[0].update()
                run_writer(export_path, temp_scene.view_layers[0].depsgraph, temp_scene, temp_scene.view_layers[0])
            finally:
                bpy.data.scenes.remove(temp_scene)
    elif settings.batch_mode == "OBJECT_HIERARCHY":
        exported_objects = set()
        for obj in list(context.scene.objects):
            if settings.use_visible and not obj.visible_get():
                continue
            if settings.use_selection and not obj.select_get():
                continue
            if obj in exported_objects:
                continue
            top_level_parent = obj
            while top_level_parent.parent:
                top_level_parent = top_level_parent.parent
            hierarchy_objects = {top_level_parent} | set(top_level_parent.children_recursive)
            exported_objects.update(hierarchy_objects)
            export_path = get_export_path(base_dir, f"{prefix}_{top_level_parent.name}")
            temp_scene = bpy.data.scenes.new(name="X3D_TempExportScene")
            try:
                for hierarchy_obj in hierarchy_objects:
                    temp_scene.collection.objects.link(hierarchy_obj)
                temp_scene.view_layers[0].update()
                run_writer(export_path, temp_scene.view_layers[0].depsgraph, temp_scene, temp_scene.view_layers[0])
            finally:
                bpy.data.scenes.remove(temp_scene)
    else:
        run_writer(filepath, context.evaluated_depsgraph_get(), context.scene, context.view_layer)

    return {"FINISHED"}

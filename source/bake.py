# SPDX-FileCopyrightText: 2026 HagopJay
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Bake what only Blender's nodes can say into what X3D can carry: node colours and the sky.

X3D has no shader nodes. A base colour that a noise texture, a colour ramp or an attribute drives was written as the
input's own flat value, and a sky made of nodes as one colour. With the export's Node Colors option on:

* **Node colours** (``NodeBaker``): for each mesh with such a material, Cycles bakes the colour that reaches the
  Principled BSDF's Base Color (and Emission Color x Strength; or an Emission shader's colour) into one picture per
  mesh with its own UV layout, or into point colours. No light is baked, only the colour itself. A colour that turns out
  to be the same everywhere is written as a plain ``baseColor``, exactly, with no picture.
* **The sky** (``bake_sky``): six 90 degree views of the world, as the X3D Background's six pictures.

Everything happens on copies in a temporary scene: the file's own meshes, materials, UV maps and world are not touched,
and ``cleanup`` removes the copies once the export has written its files.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, replace

import bpy
import numpy as np
from mathutils import Matrix, Vector

try:
    from .ir import IRBackground, IRTextureRef
    from .material import _linked_surface_node, _select_primary_shader
except ImportError:  # pragma: no cover - standalone test fallback
    from ir import IRBackground, IRTextureRef
    from material import _linked_surface_node, _select_primary_shader

logger = logging.getLogger(__name__)

LAYER = "x3d_bake"
SAMPLES = 4                      # a colour has no noise; the samples only smooth its edges
FLAT = 1.5 / 255.0               # a baked colour that varies by less than this over the mesh is one colour
MAX_SIZE = 8192

# nodes whose value changes from object to object (so two objects cannot share one baked mesh) or with the camera
_PER_OBJECT = {"OBJECT_INFO"}
_PER_OBJECT_OUTPUTS = {"NEW_GEOMETRY": {"Position", "Normal", "True Normal", "Tangent"}}
_PER_VIEW = {"LAYER_WEIGHT", "FRESNEL", "CAMERA"}
_PER_VIEW_OUTPUTS = {"NEW_GEOMETRY": {"Incoming"}, "TEX_COORD": {"Camera", "Window", "Reflection"}}


def _upstream(socket):
    """The output socket that drives ``socket`` (through reroutes), or None."""
    seen = 0
    while socket is not None and socket.is_linked and seen < 1000:
        source = socket.links[0].from_socket
        if source.node.type != "REROUTE":
            return source
        socket = source.node.inputs[0]
        seen += 1
    return None


def _nodes_behind(socket, found=None):
    """Every (node, output name) that feeds ``socket``, into node groups too."""
    found = {} if found is None else found
    source = _upstream(socket)
    if source is None:
        return found
    key = (source.node.id_data.name, source.node.name, source.name)
    if key in found:
        return found
    found[key] = (source.node, source.name)
    for entry in source.node.inputs:
        _nodes_behind(entry, found)
    tree = getattr(source.node, "node_tree", None)
    if tree is not None:
        for node in tree.nodes:
            if node.type == "GROUP_OUTPUT":
                for entry in node.inputs:
                    _nodes_behind(entry, found)
    return found


def _socket(node, *names):
    return next((node.inputs[name] for name in names if name in node.inputs), None)


def _carried(socket, mesh):
    """The export already writes what drives ``socket``: nothing, a flat colour, an image on the mesh's UV map, or the
    colour attribute that goes into the file as point colours."""
    source = _upstream(socket)
    if source is None or source.node.type == "RGB":
        return True
    node = source.node
    if node.type == "TEX_IMAGE":
        vector = _upstream(node.inputs.get("Vector"))
        if node.projection != "FLAT":
            return False
        if vector is None or vector.node.type == "UVMAP" or (vector.node.type == "TEX_COORD" and vector.name == "UV"):
            return True
        if vector.node.type == "MAPPING":        # a TextureTransform carries it
            behind = _upstream(vector.node.inputs["Vector"])
            return behind is None or behind.node.type == "UVMAP" or behind.name == "UV"
        return False
    if node.type in {"VERTEX_COLOR", "ATTRIBUTE"} and source.name == "Color":
        if node.type == "ATTRIBUTE" and node.attribute_type != "GEOMETRY":
            return False
        active = getattr(getattr(mesh, "color_attributes", None), "active_color", None)
        name = node.layer_name if node.type == "VERTEX_COLOR" else node.attribute_name
        return active is not None and name in ("", active.name)
    return False


def _original(block):
    """The datablock itself when ``block`` is the depsgraph's evaluated copy of it."""
    return getattr(block, "original", block) if block is not None else None


@dataclass
class _Plan:
    """What to bake of one material: the shader node's names, and which channels."""

    material: object
    unlit: bool = False
    base: bool = False
    emission: bool = False
    per_object: bool = False
    per_view: bool = False
    random: bool = False


def plan_material(material, mesh) -> _Plan | None:
    """The bake ``material`` needs on ``mesh``, or None when the export carries its colours as they are."""
    tree = getattr(material, "node_tree", None)
    if tree is None:
        return None
    principled, emission = _select_primary_shader(_linked_surface_node(material))
    shader = principled or emission
    if shader is None or shader.id_data != tree:
        return None
    sockets = []
    plan = _Plan(material, unlit=principled is None)
    if principled is not None:
        base = _socket(shader, "Base Color")
        if not _carried(base, mesh):
            plan.base = True
            sockets.append(base)
        color, strength = _socket(shader, "Emission Color", "Emission"), _socket(shader, "Emission Strength")
    else:
        color, strength = _socket(shader, "Color"), _socket(shader, "Strength")
    dark = strength is not None and not strength.is_linked and strength.default_value <= 0.0
    if not dark and (not _carried(color, mesh) or _upstream(strength) is not None and strength.links[0].from_node.type != "VALUE"):
        plan.emission = True
        sockets += [color, strength]
    if not sockets:
        return None
    found = {}
    for socket in sockets:
        _nodes_behind(socket, found)
    for node, output in found.values():
        if node.type in _PER_VIEW or output in _PER_VIEW_OUTPUTS.get(node.type, ()):
            plan.per_view = True
        if (node.type in _PER_OBJECT or output in _PER_OBJECT_OUTPUTS.get(node.type, ())
                or node.type == "TEX_COORD" and node.object is not None
                or node.type == "ATTRIBUTE" and node.attribute_type != "GEOMETRY"):
            plan.per_object = True
        if node.type == "OBJECT_INFO" and output == "Random":
            plan.random = True
    return plan


@dataclass
class BakedMesh:
    """The copy of an object's mesh the export reads instead of the object's own, and its material slots."""

    mesh: object
    slots: list
    key: str                     # what its geometry is shared by: the mesh's name, or the object's
    color_slots: set | None      # the slots whose faces get point colours; None: as the mesh says


@dataclass
class _Slot:
    material: object


@dataclass
class BakedMaterial:
    """Stands in a material slot for a baked material: what the extractor reads of one, and its finished IR."""

    name: str
    use_backface_culling: bool
    x3d_ir: object


def _srgb(linear):
    linear = np.clip(linear, 0.0, 1.0)
    return np.where(linear <= 0.0031308, linear * 12.92, 1.055 * np.power(linear, 1.0 / 2.4) - 0.055)


def _in_range(rgb):
    """Colours above 1 scaled down as a whole, so they keep their hue (emit_x3d40._sfcolor)."""
    return np.maximum(rgb, 0.0) / np.maximum(rgb.max(axis=-1, keepdims=True), 1.0)


def _link(tree, shader_socket, target):
    source = _upstream(shader_socket)
    if source is not None:
        tree.links.new(source, target)
    elif shader_socket is not None:
        value = shader_socket.default_value
        target.default_value = value if isinstance(value, float) else tuple(value)


class NodeBaker:
    """Bakes the node colours of a set of objects; ``for_object`` / ``for_instance`` give the results to the extractor.

    ``analyze(material)`` gives a material's IR (extract._analyzed_material). ``mode`` is IMAGE or COLOR."""

    def __init__(self, *, mode, size, analyze, diagnostics):
        self.mode = mode
        self.size = max(16, min(int(size), MAX_SIZE))
        self.analyze = analyze
        self.diagnostics = diagnostics
        self._by_object: dict[str, BakedMesh] = {}
        self._by_instance: dict[str, BakedMesh] = {}
        self._shared: dict[tuple, BakedMesh] = {}
        self._names: dict[tuple, str] = {}
        self._used_names: set[str] = set()
        self._images: list = []
        self._meshes: list = []
        self._scene = None
        self._baked: set[str] = set()
        self._flat: set[str] = set()
        self._averaged: set[str] = set()
        self._view: set[str] = set()
        self._failed: dict[str, str] = {}

    # -- what the extractor asks for

    def for_object(self, obj):
        return self._by_object.get(obj.name)

    def for_instance(self, key):
        return self._by_instance.get(key)

    # -- the work

    def bake_object(self, obj, depsgraph, *, evaluated):
        """Bake ``obj``'s mesh, with its modifiers applied when ``evaluated``."""
        source = obj.evaluated_get(depsgraph) if evaluated and depsgraph is not None else obj
        slots = [_original(slot.material) for slot in source.material_slots]
        mesh = source.data if source.type == "MESH" else None
        plans = [plan_material(material, mesh) if material is not None else None for material in slots]
        if not any(plans):
            return
        per_object = evaluated or any(plan.per_object for plan in plans if plan)
        key = obj.name if per_object else obj.data.name
        share = None if per_object else (key, tuple(material.name if material else "" for material in slots))
        if share is not None and share in self._shared:
            self._by_object[obj.name] = self._shared[share]
            return
        copy = bpy.data.meshes.new_from_object(source, preserve_all_data_layers=True, depsgraph=depsgraph) if evaluated \
            else obj.data.copy()
        if evaluated and obj.type == "MESH":
            # Generated coordinates follow the undeformed mesh, not the evaluated copy's own bounding box
            copy.use_auto_texspace = False
            copy.texspace_location, copy.texspace_size = obj.data.texspace_location, obj.data.texspace_size
        baked = self._bake(copy, plans, slots, obj.matrix_world.copy(), key, obj)
        if baked is not None:
            self._by_object[obj.name] = baked
            if share is not None:
                self._shared[share] = baked

    def copy_instance(self, evaluated_object, depsgraph):
        """(mesh copy, its materials) of a mesh that Geometry Nodes instance, when a node colours it, else None.

        ``evaluated_object`` lives only while the depsgraph's instances are walked, so the copy is taken there and
        baked (``bake_instance``) afterwards."""
        mesh = evaluated_object.data
        slots = [_original(slot.material) for slot in evaluated_object.material_slots] \
            or [_original(material) for material in mesh.materials]
        if not any(plan_material(material, mesh) for material in slots if material is not None):
            return None
        return bpy.data.meshes.new_from_object(evaluated_object, preserve_all_data_layers=True, depsgraph=depsgraph), slots

    def bake_instance(self, key, mesh, slots, matrix):
        """Bake a mesh from ``copy_instance`` (``key``: the extractor's name for it)."""
        plans = [plan_material(material, mesh) if material is not None else None for material in slots]
        if any(plans):
            baked = self._bake(mesh, plans, slots, matrix, key, None)
            if baked is not None:
                self._by_instance[key] = baked

    def _temporary_scene(self):
        if self._scene is None:
            self._scene = scene = bpy.data.scenes.new("X3D_TempBakeScene")
            scene.render.engine = "CYCLES"
            scene.cycles.samples = SAMPLES
            scene.cycles.use_adaptive_sampling = False
            scene.cycles.use_denoising = False
            scene.cycles.device = "CPU"
            scene.tool_settings.mesh_select_mode = (False, False, True)
        return self._scene

    def _bake(self, mesh, plans, slots, matrix, key, source):
        self._meshes.append(mesh)
        names = ", ".join(sorted({plan.material.name for plan in plans if plan}))
        made, renamed = [], None
        obj = None
        try:
            scene = self._temporary_scene()
            count = len(mesh.polygons)
            index = np.zeros(count, dtype=np.int32)
            mesh.polygons.foreach_get("material_index", index)
            index = np.clip(index, 0, max(len(plans) - 1, 0))
            wanted = np.array([plan is not None for plan in plans])[index]
            if not wanted.any():
                return None
            mesh.materials.clear()          # resets the faces' material_index: they get it back below
            obj = bpy.data.objects.new("X3D_TempBakeObject", mesh)
            obj.matrix_world = matrix
            if source is not None:
                obj.color, obj.pass_index = source.color, source.pass_index
                for prop in source.keys():                     # what an Attribute node reads off the object
                    if isinstance(source[prop], (int, float)) or hasattr(source[prop], "__len__"):
                        obj[prop] = source[prop]
                if any(plan.random for plan in plans if plan):
                    # Object Info > Random is made from the object's name: the copy borrows it while it bakes
                    renamed = source.name
                    source.name = renamed[:40] + "~x3d"
                    obj.name = renamed
            scene.collection.objects.link(obj)
            channels = [name for name in ("base", "emission") if any(getattr(plan, name) for plan in plans if plan)]
            pixels = {}
            if self.mode == "IMAGE":
                self._unwrap(scene, obj, mesh, wanted)
            for channel in channels:
                materials = [self._bake_material(plan, channel, made) for plan in plans]
                mesh.materials.clear()
                for material in materials:
                    mesh.materials.append(material)
                mesh.polygons.foreach_set("material_index", index)
                pixels[channel] = self._run(scene, obj, mesh, materials, made)
            return self._finish(mesh, plans, slots, index, pixels, key)
        except (RuntimeError, AttributeError, TypeError) as exc:
            reason = str(exc).strip().splitlines()[-1] if str(exc).strip() else type(exc).__name__
            self._failed[names] = reason
            logger.warning("Node colours of %s not baked: %s", names, exc)
            return None
        finally:
            if obj is not None:
                bpy.data.objects.remove(obj)
            if renamed is not None:
                source.name = renamed
            for block in made:
                (bpy.data.images if isinstance(block, bpy.types.Image) else bpy.data.materials).remove(block)

    def _override(self, scene, obj):
        layer = scene.view_layers[0]
        layer.update()
        obj.select_set(True, view_layer=layer)
        layer.objects.active = obj
        return bpy.context.temp_override(scene=scene, view_layer=layer, object=obj, active_object=obj,
                                         selected_objects=[obj], selected_editable_objects=[obj])

    def _unwrap(self, scene, obj, mesh, wanted):
        """A UV layer of their own for the faces that are baked; the others keep the UVs they had."""
        shown = mesh.uv_layers.active
        shown_name = shown.name if shown is not None else None
        render_name = next((layer.name for layer in mesh.uv_layers if layer.active_render), None)
        while len(mesh.uv_layers) >= 8:       # Blender's limit; the one that shows and the one that renders stay
            mesh.uv_layers.remove(next(l for l in mesh.uv_layers if l.name not in (shown_name, render_name)))
        layer = mesh.uv_layers.new(name=LAYER, do_init=False)
        if layer is None:
            raise RuntimeError("no room for a UV map")
        name = layer.name
        if shown_name is not None:
            flat = np.zeros(len(mesh.loops) * 2, dtype=np.float32)
            mesh.uv_layers[shown_name].data.foreach_get("uv", flat)
            mesh.uv_layers[name].data.foreach_set("uv", flat)
        mesh.uv_layers.active = mesh.uv_layers[name]
        # nodes that read "the UV map" must still find the one that renders, not the new one
        if render_name is not None:
            mesh.uv_layers[render_name].active_render = True
        mesh.polygons.foreach_set("hide", np.zeros(len(mesh.polygons), dtype=bool))
        mesh.polygons.foreach_set("select", wanted)
        mesh.update()
        with self._override(scene, obj):
            bpy.ops.object.mode_set(mode="EDIT")
            try:
                with bpy.context.temp_override(edit_object=obj, objects_in_mode_unique_data=[obj]):
                    bpy.ops.uv.smart_project(angle_limit=math.radians(66.0), island_margin=4.0 / self.size)
            finally:
                bpy.ops.object.mode_set(mode="OBJECT")

    def _bake_material(self, plan, channel, made):
        """A copy of the material that emits the colour of ``channel``; black when it has nothing to say there."""
        wanted = plan is not None and getattr(plan, channel)
        if plan is None:
            material = bpy.data.materials.new("X3D_TempBake")
            if material.node_tree is None:       # before Blender 5 a new material has none
                material.use_nodes = True
        else:
            material = plan.material.copy()
        made.append(material)
        tree = material.node_tree
        shader = None
        if plan is not None:
            principled, emission = _select_primary_shader(_linked_surface_node(material))
            shader = principled or emission
        output = next((n for n in tree.nodes if n.type == "OUTPUT_MATERIAL" and n.is_active_output), None) \
            or tree.nodes.new("ShaderNodeOutputMaterial")
        emit = tree.nodes.new("ShaderNodeEmission")
        emit.inputs["Color"].default_value = (0.0, 0.0, 0.0, 1.0)
        if wanted and channel == "base":
            _link(tree, _socket(shader, "Base Color"), emit.inputs["Color"])
            emit.inputs["Strength"].default_value = 1.0
        elif wanted:
            _link(tree, _socket(shader, "Emission Color", "Emission", "Color"), emit.inputs["Color"])
            _link(tree, _socket(shader, "Emission Strength", "Strength"), emit.inputs["Strength"])
        for socket in output.inputs:
            for link in list(socket.links):
                tree.links.remove(link)
        tree.links.new(emit.outputs[0], output.inputs["Surface"])
        return material

    def _run(self, scene, obj, mesh, materials, made):
        """The baked colours: (size, size, 4) of the picture, or (corners, 3) for point colours."""
        if self.mode == "IMAGE":
            image = bpy.data.images.new("X3D_TempBakeImage", self.size, self.size, alpha=True, float_buffer=True)
            image.colorspace_settings.name = _linear_name()
            made.append(image)
            for material in materials:
                node = material.node_tree.nodes.new("ShaderNodeTexImage")
                node.image = image
                for other in material.node_tree.nodes:
                    other.select = False
                node.select = True
                material.node_tree.nodes.active = node
            target = "IMAGE_TEXTURES"
        else:
            old = mesh.color_attributes.get(LAYER)
            if old is None:
                old = mesh.color_attributes.new(LAYER, "FLOAT_COLOR", "CORNER")
            mesh.color_attributes.active_color = old
            target = "VERTEX_COLORS"
        with self._override(scene, obj):
            bpy.ops.object.bake(type="EMIT", target=target, margin=max(2, self.size // 64), use_clear=True,
                                use_selected_to_active=False)
        if self.mode == "IMAGE":
            flat = np.zeros(self.size * self.size * 4, dtype=np.float32)
            image.pixels.foreach_get(flat)
            return flat.reshape(self.size, self.size, 4)
        flat = np.zeros(len(mesh.loops) * 4, dtype=np.float32)
        mesh.color_attributes[LAYER].data.foreach_get("color", flat)
        return flat.reshape(-1, 4)[:, :3].copy()

    def _finish(self, mesh, plans, slots, index, pixels, key):
        loops = np.zeros(len(mesh.polygons), dtype=np.int32)
        mesh.polygons.foreach_get("loop_total", loops)
        slot_of_loop = np.repeat(index, loops)
        if self.mode == "IMAGE":
            uv = np.zeros(len(mesh.loops) * 2, dtype=np.float32)
            mesh.uv_layers.active.data.foreach_get("uv", uv)
            covered = _covered(mesh, uv.reshape(-1, 2), slot_of_loop, self.size)
        images = {}
        new_slots, color_slots = [], set()
        colors = None
        for number, (plan, material) in enumerate(zip(plans, slots)):
            if plan is None:
                new_slots.append(_Slot(material))
                continue
            here = {}
            for channel in ("base", "emission"):
                if not getattr(plan, channel):
                    continue
                if self.mode == "IMAGE":
                    values = pixels[channel][covered == number][:, :3]
                else:
                    values = pixels[channel][slot_of_loop == number]
                here[channel] = values = _in_range(values) if len(values) else np.zeros((1, 3))
            ir = self.analyze(material)
            changes = {}
            flat = True
            for channel, values in here.items():
                middle = (values.max(axis=0) + values.min(axis=0)) / 2.0
                one = bool((_srgb(values.max(axis=0)) - _srgb(values.min(axis=0)) <= FLAT).all())
                painted = "emissive" if channel == "emission" else "base"
                if not one and self.mode == "COLOR" and channel == "emission" and not plan.unlit:
                    middle, one = values.mean(axis=0), True      # point colours carry the base colour only
                    self._averaged.add(material.name)
                if one:
                    color = tuple(float(v) for v in np.median(values, axis=0)) if len(values) > 2 else tuple(map(float, middle))
                    texture = None
                else:
                    flat = False
                    color = (1.0, 1.0, 1.0)
                    texture = None
                    if self.mode == "IMAGE":
                        if channel not in images:
                            images[channel] = self._image(pixels[channel], f"{key}_{'glow' if channel == 'emission' else 'color'}")
                        image = images[channel]
                        texture = IRTextureRef(image_name=image.name, filepath=image.filepath, source=image.source,
                                               usage="emissive" if channel == "emission" else "baseColor")
                    else:
                        if colors is None:
                            colors = pixels[channel].copy()
                        colors[slot_of_loop == number] = here[channel]
                        color_slots.add(number)
                changes[f"{painted}_color"] = color + (ir.base_color[3] if len(ir.base_color) > 3 else 1.0,)
                changes[f"{painted}_color_texture" if painted == "base" else "emissive_texture"] = texture
            if plan.unlit:         # an UnlitMaterial is written from the emission; keep the two alike, as analyze does
                changes["base_color"], changes["base_color_texture"] = changes["emissive_color"], None
            name = self._name(material.name, key, flat, changes)
            ir = replace(ir, name=name, baked_from=material.name, **changes)
            new_slots.append(_Slot(BakedMaterial(name, bool(material.use_backface_culling), ir)))
            (self._flat if flat else self._baked).add(material.name)
            if plan.per_view:
                self._view.add(material.name)
        mesh.materials.clear()
        for _ in new_slots:
            mesh.materials.append(None)
        mesh.polygons.foreach_set("material_index", index)
        baked = BakedMesh(mesh, new_slots, key, None)
        attributes = mesh.color_attributes
        if self.mode == "COLOR" and colors is not None:
            attributes[LAYER].data.foreach_set("color", np.concatenate(
                [colors, np.ones((len(colors), 1), dtype=np.float32)], axis=1).astype(np.float32).ravel())
            attributes.active_color = attributes[LAYER]
            baked.color_slots = color_slots
        else:
            # the mesh's own point colours would tint the picture: only the slots that were not baked keep them
            if LAYER in attributes:
                attributes.remove(attributes[LAYER])
            baked.color_slots = {n for n, plan in enumerate(plans) if plan is None}
        return baked

    def _name(self, material, key, flat, changes):
        """A material name per look: meshes that bake to the same flat colour share one material."""
        look = (material, tuple(sorted((k, tuple(round(x, 5) for x in v)) for k, v in changes.items()
                                       if isinstance(v, tuple))) if flat else key)
        if look not in self._names:
            name = material if material not in self._used_names else f"{material} {key}"
            number = 1
            while name in self._used_names:
                number += 1
                name = f"{material} {key} {number}"
            self._used_names.add(name)
            self._names[look] = name
        return self._names[look]

    def _image(self, pixels, name):
        image = new_picture(name, pixels[:, :, :3])
        self._images.append(image)
        return image

    def report(self):
        """Say in the export's notes what was baked, and what a bake cannot carry."""
        def names(items):
            items = sorted(items)
            return ", ".join(items[:8]) + (f" and {len(items) - 8} more" if len(items) > 8 else "")
        if self._baked:
            how = f"pictures of {self.size} x {self.size}" if self.mode == "IMAGE" else "point colours"
            self.diagnostics.append(f"Node colours baked to {how}: {names(self._baked)}.")
        if self._flat - self._baked:
            self.diagnostics.append(f"Node colours that are one colour, written as it: {names(self._flat - self._baked)}.")
        if self._averaged:
            self.diagnostics.append(f"Emission that varies over the mesh written as its average (point colours carry the "
                                    f"base colour; bake to pictures to keep it): {names(self._averaged)}.")
        if self._view:
            self.diagnostics.append(f"Node colours that depend on the view, baked as seen face on: {names(self._view)}.")
        for materials, reason in sorted(self._failed.items()):
            self.diagnostics.append(f"Node colours of {materials} not baked: {reason}")

    def cleanup(self):
        """Remove every copy; call it once the export's files are written."""
        for mesh in self._meshes:
            bpy.data.meshes.remove(mesh)
        for image in self._images:
            discard_picture(image)
        if self._scene is not None:
            bpy.data.scenes.remove(self._scene)
        self._meshes, self._images, self._scene = [], [], None
        self._by_object, self._by_instance, self._shared = {}, {}, {}


def _linear_name():
    names = bpy.types.ColorManagedInputColorspaceSettings.bl_rna.properties["name"].enum_items.keys()
    return next(name for name in ("Linear Rec.709", "Linear", "Non-Color") if name in names)


def _covered(mesh, uv, slot_of_loop, size):
    """Which slot's faces cover each pixel (-1: none), sampled at the faces' corners, edge middles and centres.

    Only the texels a face shows are asked whether they are one colour; the margin around the islands and the empty
    part of the picture are not."""
    covered = np.full((size, size), -1, dtype=np.int32)
    mesh.calc_loop_triangles()
    triangles = np.zeros(len(mesh.loop_triangles) * 3, dtype=np.int32)
    mesh.loop_triangles.foreach_get("loops", triangles)
    triangles = triangles.reshape(-1, 3)
    if not len(triangles):
        return covered
    corners = uv[triangles]
    slots = slot_of_loop[triangles[:, 0]]
    longest = np.linalg.norm(corners - np.roll(corners, 1, axis=1), axis=2).max() * size
    steps = int(np.clip(math.ceil(longest), 3, 96))
    for i in range(steps + 1):
        for j in range(steps + 1 - i):
            a, b = i / steps, j / steps
            a, b = 0.02 + 0.94 * a, 0.02 + 0.94 * b         # stay inside the triangle
            point = corners[:, 0] * (1.0 - a - b) + corners[:, 1] * a + corners[:, 2] * b
            x = np.clip((point[:, 0] * size).astype(np.int64), 0, size - 1)
            y = np.clip((point[:, 1] * size).astype(np.int64), 0, size - 1)
            covered[y, x] = slots
    return covered


def new_picture(name, linear):
    """An 8 bit sRGB image datablock from linear colours (rows, columns, 3), which the export saves as a JPEG."""
    rows, columns = linear.shape[:2]
    image = bpy.data.images.new(name, columns, rows, alpha=False, float_buffer=False)
    image.colorspace_settings.name = "sRGB"
    rgba = np.ones((rows, columns, 4), dtype=np.float32)
    rgba[:, :, :3] = _srgb(_in_range(linear))
    image.pixels.foreach_set(rgba.ravel())
    image.file_format = "JPEG"
    image["x3d_baked"] = True
    image.update()
    return image


def discard_picture(image):
    bpy.data.images.remove(image)


# ---------------------------------------------------------------------------
# The sky

# X3D's six faces: the way each looks and the way up in its picture (x right, y up, looking along -z). The top picture's
# lower edge meets the front picture's upper edge, and the bottom picture's upper edge the front's lower one.
SKY_FACES = {
    "frontUrl": ((0.0, 0.0, -1.0), (0.0, 1.0, 0.0)),
    "backUrl": ((0.0, 0.0, 1.0), (0.0, 1.0, 0.0)),
    "leftUrl": ((-1.0, 0.0, 0.0), (0.0, 1.0, 0.0)),
    "rightUrl": ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0)),
    "topUrl": ((0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
    "bottomUrl": ((0.0, -1.0, 0.0), (0.0, 0.0, -1.0)),
}


def sky_needs_bake(world) -> bool:
    """The world shows more than one flat colour: a node drives its Background, or it has another shader."""
    tree = getattr(world, "node_tree", None)
    if tree is None or not getattr(world, "use_nodes", True):
        return False
    output = next((n for n in tree.nodes if n.type == "OUTPUT_WORLD" and n.is_active_output), None)
    source = _upstream(output.inputs["Surface"]) if output is not None else None
    if source is None:
        return False
    if source.node.type != "BACKGROUND":
        return True
    return any(_upstream(source.node.inputs[name]) is not None and
               _upstream(source.node.inputs[name]).node.type not in {"RGB", "VALUE"} for name in ("Color", "Strength"))


def bake_sky(scene, *, size, global_matrix, diagnostics):
    """(IRBackground with the six pictures, [image datablocks to remove after the export]), or (None, [])."""
    world = scene.world
    images, faces = [], {}
    had_result = "Render Result" in bpy.data.images
    temporary = camera = None
    size = max(16, min(int(size), MAX_SIZE))
    to_blender = Matrix.Identity(3) if global_matrix is None else global_matrix.to_3x3().normalized().inverted()
    try:
        temporary = bpy.data.scenes.new("X3D_TempSkyScene")
        temporary.world = world
        temporary.frame_set(scene.frame_current)
        temporary.render.engine = "CYCLES"
        temporary.cycles.samples = 16
        temporary.cycles.use_denoising = False
        temporary.cycles.device = "CPU"
        temporary.render.resolution_x = temporary.render.resolution_y = size
        temporary.render.resolution_percentage = 100
        temporary.render.film_transparent = False
        temporary.view_settings.view_transform = "Standard"
        temporary.view_settings.look = "None"
        temporary.render.filter_size = 0.01
        settings = temporary.render.image_settings
        if hasattr(settings, "media_type"):
            settings.media_type = "IMAGE"
        settings.file_format = "OPEN_EXR"
        settings.color_depth = "32"
        camera = bpy.data.cameras.new("X3D_TempSkyCamera")
        camera.lens_unit, camera.angle = "FOV", math.pi / 2.0
        holder = bpy.data.objects.new("X3D_TempSkyCamera", camera)
        temporary.collection.objects.link(holder)
        temporary.camera = holder
        import os
        import tempfile
        with tempfile.TemporaryDirectory(prefix="x3d_sky_") as folder:
            for face, (look, up) in SKY_FACES.items():
                back = to_blender @ -Vector(look)
                above = to_blender @ Vector(up)
                holder.matrix_world = Matrix((above.cross(back), above, back)).transposed().to_4x4()
                temporary.render.filepath = os.path.join(folder, face + ".exr")
                bpy.ops.render.render(write_still=True, scene=temporary.name)
                linear = _read_exr(temporary.render.filepath, size)
                image = new_picture(f"sky_{face[:-3]}", linear)
                images.append(image)
                faces[face] = IRTextureRef(image_name=image.name, filepath=image.filepath, source=image.source, usage=face)
                if face in ("topUrl", "bottomUrl"):
                    faces.setdefault("_ends", {})[face] = _in_range(linear).reshape(-1, 3).mean(axis=0)
    except (RuntimeError, AttributeError, TypeError) as exc:
        for image in images:
            discard_picture(image)
        diagnostics.append(f"The sky's nodes were not baked: {str(exc).strip() or type(exc).__name__}")
        logger.warning("Sky not baked: %s", exc)
        return None, []
    finally:
        if temporary is not None:
            holder_data = [obj for obj in temporary.collection.objects]
            for obj in holder_data:
                bpy.data.objects.remove(obj)
            bpy.data.scenes.remove(temporary)
        if camera is not None:
            bpy.data.cameras.remove(camera)
        if not had_result and "Render Result" in bpy.data.images:
            bpy.data.images.remove(bpy.data.images["Render Result"])
    ends = faces.pop("_ends")
    # while the pictures load (or where a browser shows none) the sky fades between its own top and bottom colours
    background = IRBackground(sky_color=[tuple(map(float, ends["topUrl"])), tuple(map(float, ends["bottomUrl"]))],
                              sky_angle=[math.pi / 2.0], faces=faces)
    diagnostics.append(f"The sky's nodes were baked to six Background pictures of {size} x {size}.")
    return background, images


def _read_exr(path, size):
    image = bpy.data.images.load(path)
    try:
        image.colorspace_settings.name = _linear_name()
        flat = np.zeros(size * size * image.channels, dtype=np.float32)
        image.pixels.foreach_get(flat)
        return flat.reshape(size, size, image.channels)[:, :, :3].copy()
    finally:
        bpy.data.images.remove(image)


__all__ = ["BakedMaterial", "BakedMesh", "NodeBaker", "bake_sky", "discard_picture", "new_picture", "plan_material", "sky_needs_bake"]

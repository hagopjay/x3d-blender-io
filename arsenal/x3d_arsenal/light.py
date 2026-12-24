# SPDX-License-Identifier: GPL-3.0-or-later
"""Cycles as a pre-processor: what a node material or a light transport solution computes, frozen into images or
colours.

bake_material  any node graph into the PBR maps PhysicalMaterial has fields for, on a copy the stock exporter carries
bake_light     full global illumination into a colour attribute, for unlit drawing or for splats
"""

import contextlib
import os

import addon_utils
import bpy
import numpy as np

from .core import ArsenalError, principled


@contextlib.contextmanager
def cycles(samples):
    if addon_utils.enable("cycles") is None:
        raise ArsenalError("this Blender was built without Cycles")
    scene = bpy.context.scene
    was = scene.render.engine, scene.cycles.samples, scene.cycles.use_denoising
    scene.render.engine, scene.cycles.samples, scene.cycles.use_denoising = "CYCLES", samples, False
    try:
        yield scene
    finally:
        scene.render.engine, scene.cycles.samples, scene.cycles.use_denoising = was


def only(obj, *also):
    """Make obj active and select it (and `also`), nothing else."""
    for o in bpy.context.view_layer.objects:
        o.select_set(o == obj or o in also)
    bpy.context.view_layer.objects.active = obj


def _image(name, size, folder, color):
    img = bpy.data.images.new(name, size, size, alpha=False)
    img.colorspace_settings.name = "sRGB" if color else "Non-Color"
    img.filepath_raw, img.file_format = os.path.join(folder, name + ".png"), "PNG"
    return img


def _pixels(img):
    out = np.empty(len(img.pixels), np.float32)
    img.pixels.foreach_get(out)
    return out.reshape(img.size[1], img.size[0], 4)


def bake_material(obj, folder, size=1024, samples=16, name=None, ao=True):
    """A copy of obj with evaluated modifiers, one UV map and an image-based Principled material.

    Colour, metallic, roughness and emission are routed through an Emission shader and baked as EMIT: a DIFFUSE bake
    would give black for metals and mix lighting assumptions in. Normals and occlusion use Cycles' own passes.
    """
    name = name or f"{obj.name}_Baked"
    os.makedirs(folder, exist_ok=True)
    mesh = bpy.data.meshes.new_from_object(
        obj.evaluated_get(bpy.context.evaluated_depsgraph_get()),
        preserve_all_data_layers=True,
        depsgraph=bpy.context.evaluated_depsgraph_get(),
    )
    out = bpy.data.objects.new(name, mesh)
    out.matrix_world = obj.matrix_world
    bpy.context.scene.collection.objects.link(out)
    sources = [m for m in mesh.materials]
    if not sources or not all(principled(m) for m in sources):
        raise ArsenalError(f"{obj.name} needs a Principled BSDF in every material slot")
    copies = [m.copy() for m in sources]
    for i, m in enumerate(copies):  # slot by slot: materials.clear() would send every face to slot 0
        mesh.materials[i] = m
    uv = mesh.uv_layers.new(name="Baked")
    mesh.uv_layers.active, uv.active_render = uv, True
    bpy.context.view_layer.update()
    only(out)
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_all(action="SELECT")
    bpy.ops.uv.smart_project(angle_limit=1.15, island_margin=0.01)
    bpy.ops.object.mode_set(mode="OBJECT")
    maps, targets = {}, []
    for m in copies:
        nodes, links = m.node_tree.nodes, m.node_tree.links
        image_node = nodes.new("ShaderNodeTexImage")
        nodes.active = image_node
        end = next(n for n in nodes if n.type == "OUTPUT_MATERIAL" and n.is_active_output)
        targets.append((m, principled(m), image_node, nodes.new("ShaderNodeEmission"), end, links))

    def bake(kind, label, color, socket=None, spp=1, **options):
        img = _image(f"{name}_{label}", size, folder, color)
        for m, bsdf, image_node, emission, end, links in targets:
            image_node.image = img
            surface = bsdf.outputs[0]
            if socket:
                source, sink = bsdf.inputs[socket], emission.inputs["Color"]
                for k in list(sink.links):
                    links.remove(k)
                if source.is_linked:
                    links.new(source.links[0].from_socket, sink)
                else:
                    v = source.default_value
                    sink.default_value = (v, v, v, 1) if isinstance(v, float) else tuple(v)
                strength = bsdf.inputs["Emission Strength"].default_value if socket == "Emission Color" else 1.0
                emission.inputs["Strength"].default_value = min(strength, 1.0)
                surface = emission.outputs[0]
            links.new(surface, end.inputs["Surface"])
        bpy.context.scene.cycles.samples = spp
        only(out)  # leaving edit mode drops the selection flag the bake operator reads
        bpy.context.view_layer.update()
        bpy.ops.object.bake(type=kind, margin=8, use_clear=True, **options)
        return img

    with cycles(samples):
        maps["base"] = bake("EMIT", "base", True, "Base Color")
        rough, metal = bake("EMIT", "rough", False, "Roughness"), bake("EMIT", "metal", False, "Metallic")
        maps["normal"] = bake("NORMAL", "normal", False)
        shade = bake("AO", "ao", False, spp=samples) if ao else None
        glows = any(b.inputs["Emission Strength"].default_value > 0 for _, b, *_ in targets)
        if glows:
            maps["emission"] = bake("EMIT", "emission", True, "Emission Color")
    orm = _image(f"{name}_orm", size, folder, False)
    occlusion = _pixels(shade)[..., 0] if ao else np.ones((size, size), np.float32)
    packed = np.stack(
        [occlusion, _pixels(rough)[..., 0], _pixels(metal)[..., 0], np.ones((size, size), np.float32)], -1
    )
    orm.pixels.foreach_set(packed.astype(np.float32).ravel())
    maps["orm"] = orm
    for img in filter(None, (rough, metal, shade)):
        bpy.data.images.remove(img)
    for img in maps.values():
        img.save()
    mesh.materials.clear()
    mesh.materials.append(_material(name, maps))
    for p in mesh.polygons:
        p.material_index = 0
    for m in copies:
        bpy.data.materials.remove(m)
    base = _pixels(maps["base"])[..., :3]
    return out, {
        "tool": "bake_material",
        "source": obj.name,
        "size": size,
        "maps": sorted(maps),
        "base_spread": round(float(base.std()), 4),
        "files": [os.path.basename(i.filepath_raw) for i in maps.values()],
    }


def _material(name, maps):
    m = bpy.data.materials.new(name)
    if m.node_tree is None:
        m.use_nodes = True
    nodes, links, bsdf = m.node_tree.nodes, m.node_tree.links, principled(m)

    def texture(key, y):
        t = nodes.new("ShaderNodeTexImage")
        t.image, t.location = maps[key], (-700, y)
        return t.outputs["Color"]

    links.new(texture("base", 300), bsdf.inputs["Base Color"])
    split = nodes.new("ShaderNodeSeparateColor")
    links.new(texture("orm", 0), split.inputs[0])
    links.new(split.outputs["Green"], bsdf.inputs["Roughness"])
    links.new(split.outputs["Blue"], bsdf.inputs["Metallic"])
    bump = nodes.new("ShaderNodeNormalMap")
    links.new(texture("normal", -300), bump.inputs["Color"])
    links.new(bump.outputs["Normal"], bsdf.inputs["Normal"])
    if "emission" in maps:
        links.new(texture("emission", -600), bsdf.inputs["Emission Color"])
        bsdf.inputs["Emission Strength"].default_value = 1.0
    return m


def bake_light(obj, samples=64, attribute="Light", exposure=1.0):
    """Direct and bounced light, shadows and colour, per vertex. obj must be a plain mesh dense enough to hold it."""
    mesh = obj.data
    if obj.modifiers:
        raise ArsenalError(f"apply {obj.name}'s modifiers first: the light is stored on its own vertices")
    layer = mesh.color_attributes.get(attribute) or mesh.color_attributes.new(attribute, "FLOAT_COLOR", "POINT")
    mesh.color_attributes.active_color = layer
    only(obj)
    with cycles(samples):
        bpy.ops.object.bake(type="COMBINED", target="VERTEX_COLORS", use_clear=True)
    values = np.empty(len(layer.data) * 4, np.float32)
    layer.data.foreach_get("color", values)
    values = values.reshape(-1, 4)
    values[:, :3] *= exposure
    values[:, 3] = 1
    layer.data.foreach_set("color", values.ravel())
    return {
        "tool": "bake_light",
        "source": obj.name,
        "samples": samples,
        "vertices": len(values),
        "mean": round(float(values[:, :3].mean()), 4),
        "clipped_share": round(float((values[:, :3] > 1).mean()), 4),
    }

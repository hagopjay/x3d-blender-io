# SPDX-License-Identifier: GPL-3.0-or-later
"""One call from a Blender scene to an X3D file, with the losses of a plain export measured first and mended.

inspect(scene)        what a stock export would drop or approximate, and which mend applies
export(path, ...)     mends on temporary copies, lets x3d-blender-io write the file, merges in what it cannot write,
                      and puts the user's scene back exactly as it was

Every mend is one the crossing census showed to be needed on Blender 5.3 with exporter 2.9.1.
"""

import contextlib
import json
import math
import os

import bpy

from . import motion, nurbs, strokes, volume
from .core import ArsenalError, World, nmtoken, principled
from .light import bake_material


def _procedural(material):
    """Does colour, metallic, roughness or normal come from nodes other than an image and its plumbing?"""
    bsdf, plain = (
        principled(material),
        {"TEX_IMAGE", "NORMAL_MAP", "UVMAP", "TEX_COORD", "MAPPING", "SEPARATE_COLOR", "REROUTE"},
    )
    if bsdf is None:
        return False
    todo = [bsdf.inputs[n] for n in ("Base Color", "Metallic", "Roughness", "Normal", "Emission Color")]
    while todo:
        for link in todo.pop().links:
            if link.from_node.type not in plain:
                return True
            todo += list(link.from_node.inputs)
    return False


def _moving(obj):
    """Deforms over time in a way no transform or armature track can carry."""
    kinds = {m.type for m in obj.modifiers}
    keys = getattr(obj.data, "shape_keys", None)
    return bool(
        kinds & {"CLOTH", "SOFT_BODY", "OCEAN", "WAVE", "MESH_CACHE", "MESH_SEQUENCE_CACHE"}
        or any(
            m.type == "NODES"
            and m.node_group
            and any(
                n.type == "SIMULATION_OUTPUT" or n.bl_idname == "GeometryNodeInputSceneTime" for n in m.node_group.nodes
            )
            for m in obj.modifiers
        )
        or (keys and keys.animation_data and (keys.animation_data.action or len(keys.animation_data.drivers)))
    )


def _custom(item):
    """User properties that no add-on owns."""
    return {
        k: v
        for k in item.keys()
        if not k.startswith(("_", "x3d_", "cycles", "ant_")) and isinstance(v := item[k], (bool, int, float, str))
    }


def inspect(scene=None):
    """[(object, finding, mend)] in scene order; an empty list means a stock export carries everything this knows
    about."""
    scene, found = scene or bpy.context.scene, []
    for o in scene.objects:
        if o.hide_render or o.get("x3d_arsenal_skip"):
            continue
        if o.type == "GREASEPENCIL":
            found.append((o, "Grease Pencil is not written", "ink"))
        elif o.type == "VOLUME" or any(m.type == "FLUID" and m.fluid_type == "DOMAIN" for m in o.modifiers):
            found.append((o, "volumes are not written", "volume"))
        elif o.type == "SURFACE" and all(s.type == "NURBS" for s in o.data.splines):
            found.append((o, "NURBS surfaces are tessellated", "nurbs"))
        elif o.type == "META" and scene.animation_data is None and o.animation_data:
            found.append((o, "metaball motion changes topology", "flipbook"))
        elif o.type == "LIGHT" and o.data.type == "AREA":
            found.append((o, "an area light becomes a DirectionalLight with no falloff", "spot"))
        elif o.type == "MESH" and _moving(o):
            found.append((o, "deformation over time is not written", "deform"))
        elif o.type in {"MESH", "CURVE", "FONT", "META"}:
            materials = [s.material for s in o.material_slots if s.material]
            if o.type == "MESH" and any(map(_procedural, materials)):
                found.append((o, "procedural material is reduced to a constant", "bake"))
            elif any(
                (b := principled(m))
                and b.inputs["Transmission Weight"].default_value > 0.01
                and b.inputs["Alpha"].default_value > 0.99
                for m in materials
            ):
                found.append((o, "transmission is not written: glass turns opaque", "glass"))
        if o.type != "LIGHT" and _custom(o) and "x3d_metadata" not in o.keys():
            found.append((o, "custom properties are not written", "metadata"))
    return found


# -- temporary mends
# ---------------------------------------------------------------------------------------------------------


def _glass(obj, undo):
    for slot in obj.material_slots:
        m, b = slot.material, principled(slot.material)
        if b and b.inputs["Transmission Weight"].default_value > 0.01:
            clear = m.copy()
            weight = b.inputs["Transmission Weight"].default_value
            c = principled(clear)
            c.inputs["Alpha"].default_value = 1 - 0.85 * weight  # some surface must stay visible to carry reflections
            slot.material = clear
            undo.append(lambda s=slot, old=m, new=clear: (setattr(s, "material", old), bpy.data.materials.remove(new)))


def _spot(obj, undo):
    """A Lambertian area light is closest to a wide spot: same watts, same direction, soft edge, real falloff."""
    old = obj.data
    new = bpy.data.lights.new(old.name + "_Spot", "SPOT")
    new.energy, new.color, new.spot_size, new.spot_blend = old.energy, old.color, math.radians(150), 1.0
    new.shadow_soft_size = max(old.size, 0.01) / 2
    obj.data = new
    undo.append(lambda: (setattr(obj, "data", old), bpy.data.lights.remove(new)))


def _metadata(obj, undo):
    members = []
    for k, v in _custom(obj).items():
        kind, text = (
            ("MetadataBoolean", str(v).lower())
            if isinstance(v, bool)
            else ("MetadataInteger", str(v))
            if isinstance(v, int)
            else ("MetadataDouble", repr(v))
            if isinstance(v, float)
            else ("MetadataString", '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"')
        )
        members.append({"node": kind, "name": k, "reference": "blender.custom_property", "value": text})
    obj["x3d_metadata"] = {
        "node": "MetadataSet",
        "name": "custom_properties",
        "reference": "https://docs.blender.org",
        "value": members,
    }
    undo.append(lambda: obj.pop("x3d_metadata", None) and None)


def _hide(obj, undo):
    was = obj.hide_viewport
    obj.hide_viewport = True
    undo.append(lambda: setattr(obj, "hide_viewport", was))


@contextlib.contextmanager
def mended(folder, seconds=None, size=1024, scene=None):
    """The scene with every mend in place. Yields (fragments, report); on exit nothing of it remains."""
    scene = scene or bpy.context.scene
    undo, fragments, report = [], [], []
    active, chosen = bpy.context.view_layer.objects.active, list(bpy.context.selected_objects)
    try:
        for obj, finding, mend in inspect(scene):
            line = {"object": obj.name, "finding": finding, "mend": mend}
            try:
                if mend in ("ink", "nurbs", "deform", "flipbook", "volume"):
                    f = {
                        "ink": lambda: strokes.ink(obj, seconds),
                        "nurbs": lambda: nurbs.patch(obj),
                        "volume": lambda: volume.volume(obj),
                        "deform": lambda: motion.deform(obj),
                        "flipbook": lambda: motion.flipbook(obj),
                    }[mend]()
                    fragments.append(f)
                    line |= {k: v for k, v in f.receipt.items() if k not in ("tool", "source")}
                    _hide(obj, undo)
                elif mend == "bake":
                    baked, receipt = bake_material(obj, folder, size, name=nmtoken(obj.name) + "_Baked")
                    undo.append(lambda b=baked: _discard(b))
                    _hide(obj, undo)
                    line |= {k: receipt[k] for k in ("maps", "files", "size")}
                else:
                    {"glass": _glass, "spot": _spot, "metadata": _metadata}[mend](obj, undo)
                line["done"] = True
            except ArsenalError as e:  # one stubborn object must not cost the user the whole export
                line |= {"done": False, "why": str(e)}
            report.append(line)
        bpy.context.view_layer.update()
        yield fragments, report
    finally:
        for step in reversed(undo):
            step()
        for o in bpy.context.view_layer.objects:
            o.select_set(o in chosen)
        bpy.context.view_layer.objects.active = active
        bpy.context.view_layer.update()


def _discard(obj):
    mesh, materials = obj.data, list(obj.data.materials)
    bpy.data.objects.remove(obj)
    bpy.data.meshes.remove(mesh)
    for m in materials:
        images = [n.image for n in m.node_tree.nodes if n.type == "TEX_IMAGE" and n.image]
        bpy.data.materials.remove(m)
        for i in images:
            if i.users == 0:
                bpy.data.images.remove(i)


def export(path, seconds=None, size=1024, extra=(), **options):
    """Export the scene through x3d-blender-io with every mend. Returns the report; it is also written beside the
    file."""
    if not hasattr(bpy.types, "EXPORT_SCENE_OT_x3d"):
        raise ArsenalError("the x3d-blender-io add-on is not enabled")
    folder = os.path.dirname(os.path.abspath(path))
    with mended(folder, seconds, size) as (fragments, report):
        done = bpy.ops.export_scene.x3d(
            filepath=path,
            **{
                "x3d_version": "X3D40",
                "use_animation": True,
                "use_normals": True,
                "use_visible": True,
                "use_selection": False,
                "path_mode": "RELATIVE",
            }
            | options,
        )
        if done != {"FINISHED"}:
            raise ArsenalError("x3d-blender-io did not finish")
        if fragments or extra:
            World("").add(*fragments, *extra).merge_into(path)
    with open(os.path.splitext(path)[0] + ".mends.json", "w", encoding="utf-8") as f:
        json.dump(report, f, indent=1)
    return report

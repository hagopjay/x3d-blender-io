# SPDX-FileCopyrightText: 2026 HagopJay
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Blender scene -> IR extraction for the X3D 4.0 export path.

Everything that touches ``bpy`` data on the export side lives here. The
emitter (``emit_x3d40``) never sees Blender objects.
"""

from __future__ import annotations

import logging
import json
import math
import os
from dataclasses import replace

try:
    from .ir import IRAnimation, IRHumanoid, IRInstance, IRJoint, IRLight, IRMeshGeometry, IRMetadata, IRMetadataHost, IRMetadataNode, IRBackground, IRFog, IRTextureRef, IRScene, IRShape, IRTransform, IRViewpoint, IRGaussianSplats, IRInlineAsset
    from .hanim_names import HANIM_JOINT_PROPERTY, HANIM_NAMES_PROPERTY, map_bones
    from .interaction import TARGET_PROPERTY, check_interactions, read_interaction, read_tour
    from .material import analyze_material, pixel_image
    from . import budget
    from . import default_uv
    from .matrix_safety import axis_scales, decompose_exact, inverted64, scale_to_children_matrix
    from .splat_io import rgb_to_sh0
    from .splat_native import extract_native_splats, is_native_splat_object
    from .viewpoint_fov import render_size, x3d_field_of_view
    from . import physics_export
except ImportError:  # pragma: no cover - standalone test fallback
    from ir import IRAnimation, IRHumanoid, IRInstance, IRJoint, IRLight, IRMeshGeometry, IRMetadata, IRMetadataHost, IRMetadataNode, IRBackground, IRFog, IRTextureRef, IRScene, IRShape, IRTransform, IRViewpoint, IRGaussianSplats, IRInlineAsset
    from hanim_names import HANIM_JOINT_PROPERTY, HANIM_NAMES_PROPERTY, map_bones
    from interaction import TARGET_PROPERTY, check_interactions, read_interaction, read_tour
    from material import analyze_material, pixel_image
    import budget
    import default_uv
    from matrix_safety import axis_scales, decompose_exact, inverted64, scale_to_children_matrix
    from splat_io import rgb_to_sh0
    from splat_native import extract_native_splats, is_native_splat_object
    from viewpoint_fov import render_size, x3d_field_of_view
    import physics_export

logger = logging.getLogger("export_x3d")


MESH_LIKE_TYPES = {"MESH", "CURVE", "SURFACE", "FONT"}

# Custom properties and point attributes that mark a mesh as Gaussian splats.
SPLAT_PROPERTY = "x3d_gaussian_splats"
SPLAT_COLOR_SPACE_PROPERTY = "x3d_splat_color_space"
SPLAT_SCALE_ATTR = "splat_scale"
SPLAT_ROTATION_ATTR = "splat_rotation"
SPLAT_OPACITY_ATTR = "splat_opacity"
SPLAT_SH_ATTR = "splat_sh{degree}_{coef}"
# A mesh's X3D ``solid`` as the file gave it (the import leaves a classic Material's surface two-sided in Blender, so the
# material's backface-culling flag cannot tell the export).
SOLID_PROPERTY = "x3d_solid"
# A line set's LineProperties linewidthScaleFactor, kept on the object by the importer (Blender draws no line width).
LINE_WIDTH_PROPERTY = "x3d_line_width"
# A point set's PointProperties fields (JSON, numbers), kept on the object by the importer (Blender draws no point size).
POINT_PROPERTIES_PROPERTY = "x3d_point_properties"
POINT_PROPERTIES_DEFAULTS = {"attenuation": [1.0, 0.0, 0.0], "pointSizeMaxValue": 1.0, "pointSizeMinValue": 1.0,
                             "pointSizeScaleFactor": 1.0}
# A CoordinateDouble's point text as the file wrote it, one token per component in the mesh's (or curve's) vertex order
# (JSON list), kept by the importer only when every vertex is that point read to float32; the export writes a
# CoordinateDouble with those tokens for every vertex that still has exactly that float32 value.
COORDINATE_DOUBLE_PROPERTY = "x3d_coordinate_double"
INLINE_URL_PROPERTY = "x3d_inline_url"
INLINE_SOURCE_PROPERTY = "x3d_inline_source"
# Where each Inline asset was found at import: the placeholder empty's ``session_uid`` -> absolute path. Kept in this
# session only (an absolute path in a custom property would travel into a glb's extras and .blend files and name the
# importing machine's folders; the portable x3d_inline_resolved_path is relative to the importing file), so the
# export can write the Inline's url relative to its own folder (export_pipeline.resolve_inline_urls). The value is the
# url the empty got at import together with the path, so a url edited afterwards is not overridden by the old location.
INLINE_SOURCE_PATHS: dict[int, tuple[str, str]] = {}
# The same paths by the url they were found for: a duplicated placeholder has no entry of its own and takes the path its
# url was imported with, when that is unambiguous.
INLINE_SOURCE_BY_URL: dict[str, set[str]] = {}


def record_inline_source(uid, url, path):
    """Remember where the Inline ``url`` of the placeholder with session id ``uid`` was found at import."""
    INLINE_SOURCE_PATHS[uid] = (url, path)
    INLINE_SOURCE_BY_URL.setdefault(url, set()).add(path)


def inline_source_path(uid, url):
    """The absolute path the import found for ``url``: the placeholder's own record while its url is unchanged, for a
    placeholder with no record (a duplicate) the single path any import found for that url, else None."""
    record = INLINE_SOURCE_PATHS.get(uid)
    if record is not None:
        return record[1] if record[0] == url else None
    paths = INLINE_SOURCE_BY_URL.get(url)
    return next(iter(paths)) if paths and len(paths) == 1 else None
# X3D light fields with no Blender setting, kept on the light data by the importer.
LIGHT_AMBIENT_INTENSITY_PROPERTY = "x3d_ambient_intensity"
LIGHT_SHADOW_INTENSITY_PROPERTY = "x3d_shadow_intensity"
# A light's X3D ``global`` field as the file gave it (X3D's default: TRUE for point and spot lights, FALSE for directional
# ones), and, for a light that is not global, whether any geometry sat in its scope (its parent's other children). Blender
# lights light the whole scene and the export puts each light in a Transform of its own, so a scoped light that lit
# geometry in the file is written global, and one that lit nothing keeps global="false".
LIGHT_GLOBAL_PROPERTY = "x3d_global"
LIGHT_SCOPE_LIT_PROPERTY = "x3d_scope_lit"
# The intensity a light had in the X3D file it was imported from; it also marks the light as imported.
LIGHT_INTENSITY_PROPERTY = "x3d_intensity"
# Blender energy per unit of X3D intensity, set by an import in X_ITE light units (see import_x3d.LIGHT_UNITS);
# without it, point and spot lights use 1.75 W per unit and sun lights 1.
LIGHT_ENERGY_PER_INTENSITY_PROPERTY = "x3d_energy_per_intensity"
# A point or spot light's X3D attenuation (a0 a1 a2), kept when the file sets it so the export writes it back.
LIGHT_ATTENUATION_PROPERTY = "x3d_attenuation"
# The distance an X_ITE-units import matched a point or spot light at (metres, see import_x3d.reference_distance).
LIGHT_REFERENCE_DISTANCE_PROPERTY = "x3d_reference_distance"
# A point or spot light's X3D radius as the file set it (in Blender units of the light's own frame; -1 is unlimited),
# so the exports write it back: Blender's cutoff distance holds the world-space range, which also scales with the
# light's Transforms and is unset for a radius of -1 or 0.
LIGHT_RADIUS_PROPERTY = "x3d_radius"
UNLIMITED_RADIUS = 1e9   # what a kept radius of -1 (unlimited in X_ITE) is written as: past any scene, in float32 range
# A light's X3D color as the file gave it, kept when the import made the Blender colour linear (a classic scene read
# as sRGB, the way X_ITE lights classic Materials), so the X3D 3.3 export can write the file's value back.
LIGHT_COLOR_PROPERTY = "x3d_color"
# The import's colour space (AS_IS or SRGB) on the scene, so the export can write colours back the same way.
COLOUR_SPACE_PROPERTY = "x3d_color_space"
COLOUR_SPACES = ('AS_IS', 'SRGB')
# How the import lit the scene (classic Phong Materials, or glTF-style PhysicalMaterials), kept on the scene; and the
# first NavigationInfo's headlight (True when the file had no NavigationInfo), so the export writes them back.
LIGHTING_MODEL_PROPERTY = "x3d_lighting_model"
HEADLIGHT_PROPERTY = "x3d_headlight"
MATERIAL_MODELS = ('classic', 'physical')
# On a material the import made from a classic Material or TwoSidedMaterial, so the export can write one back in a scene
# whose lights were fitted for PhysicalMaterials (a file that mixes both).
MATERIAL_MODEL_PROPERTY = "x3d_material_model"


def linear_to_srgb(value):
    """One linear channel in sRGB encoding (the inverse of the import's srgb_to_linear)."""
    value = max(0.0, float(value))
    return value * 12.92 if value <= 0.0031308 else 1.055 * value ** (1.0 / 2.4) - 0.055


def display_colour(rgb, colour_space):
    """A Blender (linear) colour as a classic X3D colour field holds it: sRGB-encoded under 'SRGB', the way X_ITE and
    Castle read Material, TwoSidedMaterial, UnlitMaterial and Color, or unchanged under 'AS_IS'."""
    rgb = tuple(float(c) for c in rgb)
    if colour_space != 'SRGB':
        return rgb
    return tuple(linear_to_srgb(c) for c in rgb)


def resolve_export_colour_space(value=None, scene=None, default='SRGB'):
    """The export option when given (not AUTO); else the colour space the scene was imported with
    (COLOUR_SPACE_PROPERTY); else the BLENDER_X3D_COLOR_SPACE environment variable; else `default`, 'SRGB': a scene
    made in Blender holds linear colours, and X_ITE and Castle read classic and unlit colours as sRGB values."""
    aliases = {"X_ITE": "SRGB", "XITE": "SRGB", "LINEAR": "AS_IS", "NONE": "AS_IS", "AUTO": ""}
    raw = str(value or "").strip().upper()
    raw = aliases.get(raw, raw)
    if not raw and scene is not None:
        try:
            recorded = imported_scene_property(scene, COLOUR_SPACE_PROPERTY)
        except (AttributeError, TypeError):
            recorded = None
        raw = aliases.get(str(recorded or "").strip().upper(), str(recorded or "").strip().upper())
    if not raw:
        env = os.environ.get("BLENDER_X3D_COLOR_SPACE", "").strip().upper()
        raw = aliases.get(env, env)
    return raw if raw in COLOUR_SPACES else default
# Viewpoint description read by the importer, kept on the camera object.
VIEWPOINT_DESCRIPTION_PROPERTY = "x3d_viewpoint_description"
# Head meta statements read by the importer, kept on the scene as a list of {"name", "content"}.
IMPORTED_ANIMATION_PROPERTY = "x3d_imported_animation"   # set on the scene when an X3D import made animation (interpolators, TimeSensors)
SWITCH_HIDDEN_PROPERTY = "x3d_switch_hidden"   # set by the importer on the objects of a Switch choice that is not shown (and on their descendants)
VISIBLE_FALSE_PROPERTY = "x3d_visible_false"   # set by the importer on the objects made under a node with visible="false"
LOD_HIDDEN_PROPERTY = "x3d_lod_hidden"   # set by the importer on the objects of an LOD level the first Viewpoint does not see
HEAD_META_PROPERTY = "x3d_head_meta"
# A Shape's Metadata* node read by the importer, kept on the object as nested {"node", "name", "reference", "value"}.
METADATA_PROPERTY = "x3d_metadata"
METADATA_NODE_TYPES = frozenset(
    ("MetadataBoolean", "MetadataDouble", "MetadataFloat", "MetadataInteger", "MetadataSet", "MetadataString"))
# The Metadata* node of the Transform an object stands for (the same nested form), written back as that Transform's own
# metadata field. A material's Metadata* node is kept on the Blender material under METADATA_PROPERTY.
TRANSFORM_METADATA_PROPERTY = "x3d_transform_metadata"
# Metadata* nodes of every other host (WorldInfo, a Group, a Transform no single object stands for, a Viewpoint...),
# kept on the scene as a list of {"host", "def", "path", "metadata"} (a WorldInfo also keeps "title" and "info").
# WorldInfo entries are written back; the others stay in the .blend and the export names each one it did not write.
SCENE_METADATA_PROPERTY = "x3d_scene_metadata"
# The first Background of an imported file, kept on the scene: skyColor, skyAngle, groundColor, groundAngle
# (flat lists of numbers) and transparency.
BACKGROUND_PROPERTY = "x3d_background"
# The first Fog of an imported file, kept on the scene: color, fogType and visibilityRange as the file gave them, and
# the mist falloff the import set (the export reads the distance and type back from the world's mist settings).
FOG_PROPERTY = "x3d_fog"
# A TwoSidedMaterial's back fields (JSON numbers), kept on the Blender material, which draws both sides alike.
TWO_SIDED_PROPERTY = "x3d_two_sided"
# The headlight level an import in classic light units matched (a rig and diagnostics value; the export does not read it).
HEADLIGHT_LUX_PROPERTY = "x3d_headlight_lux"
# Set by the importer on every object it makes. The scene-level properties below describe what an import brought in, so
# they stop applying when none of that content is left in the scene (scene_has_imported_content).
IMPORTED_OBJECT_PROPERTY = "x3d_imported"
SCENE_IMPORT_PROPERTIES = (COLOUR_SPACE_PROPERTY, LIGHTING_MODEL_PROPERTY, HEADLIGHT_PROPERTY, HEADLIGHT_LUX_PROPERTY,
                           IMPORTED_ANIMATION_PROPERTY, HEAD_META_PROPERTY, BACKGROUND_PROPERTY, SCENE_METADATA_PROPERTY,
                           FOG_PROPERTY)
# What marks content of a file imported before IMPORTED_OBJECT_PROPERTY existed: a DEF, USE or Inline record on the
# object, a primitive, solid, light or splat record on its data (the importer's own names; extract cannot import them).
_IMPORTED_OBJECT_MARKS = (IMPORTED_OBJECT_PROPERTY, "x3d_def", "x3d_def_path", "x3d_use", INLINE_URL_PROPERTY)
_IMPORTED_DATA_MARKS = ("x3d_def", SOLID_PROPERTY, "x3d_primitive", LIGHT_INTENSITY_PROPERTY, SPLAT_PROPERTY)


def is_imported_object(obj) -> bool:
    """True for an object the X3D import made (see IMPORTED_OBJECT_PROPERTY and the older marks above)."""
    try:
        if any(key in obj for key in _IMPORTED_OBJECT_MARKS):
            return True
        data = getattr(obj, "data", None)
        return data is not None and any(key in data for key in _IMPORTED_DATA_MARKS)
    except (TypeError, ReferenceError):
        return False


def scene_has_imported_content(scene) -> bool:
    """True while ``scene`` still holds an object an X3D import made. A stand-in without ``objects`` (not a Blender
    scene) counts as holding some: there is nothing to check, so its properties are trusted."""
    objects = getattr(scene, "objects", None)
    if objects is None:
        return True
    return any(is_imported_object(obj) for obj in objects)


def imported_scene_property(scene, key):
    """The value the import kept on ``scene`` under ``key``, or None when it was never set or the scene no longer holds
    imported content: the flags are the file's (its headlight, its lighting model, its Background), and once the imported
    objects are gone the scene is a Blender scene again, whatever it was imported from."""
    try:
        value = scene.get(key)
    except (AttributeError, TypeError):
        return None
    if value is None or not scene_has_imported_content(scene):
        return None
    return value


def clear_stale_scene_properties(scene) -> bool:
    """Drop the scene-level import properties when the scene holds no imported content, so the next import starts from
    a clean scene (a file without a Background or animation must not inherit an earlier file's). True if any were."""
    if scene is None or scene_has_imported_content(scene):
        return False
    cleared = False
    for key in SCENE_IMPORT_PROPERTIES:
        try:
            if key in scene:
                del scene[key]
                cleared = True
        except (TypeError, KeyError, ReferenceError):
            continue
    return cleared


def _line_width(obj):
    """The LineProperties linewidthScaleFactor the import kept on a line object, else None."""
    try:
        width = float(obj.get(LINE_WIDTH_PROPERTY))
    except (AttributeError, TypeError, ValueError):
        return None
    return width if math.isfinite(width) and width >= 0.0 else None


def _point_properties(obj):
    """The PointProperties fields the import kept on a point object ({name: number or [3 numbers]}), else None."""
    try:
        fields = json.loads(obj.get(POINT_PROPERTIES_PROPERTY) or "null")
    except (AttributeError, TypeError, ValueError):
        return None
    if not isinstance(fields, dict):
        return None
    out = {}
    for name, default in POINT_PROPERTIES_DEFAULTS.items():
        value = fields.get(name)
        try:
            if isinstance(default, list):
                value = [float(v) for v in value] if value is not None else None
                ok = value is not None and len(value) == 3 and all(math.isfinite(v) and v >= 0.0 for v in value)
            else:
                value = float(value) if value is not None else None
                ok = value is not None and math.isfinite(value) and value >= 0.0
        except (TypeError, ValueError):
            ok = False
        if ok:
            out[name] = value
    return out or None


def _session_uid(obj):
    try:
        return int(obj.session_uid)
    except (AttributeError, TypeError, ValueError, ReferenceError):
        return None


def resolve_material_model(value=None, scene=None, default='physical'):
    """'classic' (write X3D Materials: Phong, diffuse, specular, shininess) or 'physical' (PhysicalMaterial, glTF style).

    The export option when given (not AUTO); else the lighting model the scene was imported with
    (LIGHTING_MODEL_PROPERTY): a file lit by Materials stays lit by Materials, which X_ITE shades in display space and
    far brighter than a PhysicalMaterial of the same colour (measured: a 0.8 grey box lit by a point light draws 204
    with a Material and 130 with the PhysicalMaterial the export used to write); else `default`, 'physical': a scene
    made in Blender is a Principled BSDF scene, which is PBR."""
    raw = str(value or "").strip().lower()
    if raw in ("auto", "none"):
        raw = ""
    if not raw and scene is not None:
        try:
            raw = str(imported_scene_property(scene, LIGHTING_MODEL_PROPERTY) or "").strip().lower()
        except (AttributeError, TypeError):
            raw = ""
    return raw if raw in MATERIAL_MODELS else default


def scene_headlight(scene):
    """The headlight the import recorded for the scene (True or False), None for a scene that was not imported or no
    longer holds what was."""
    recorded = imported_scene_property(scene, HEADLIGHT_PROPERTY)
    if recorded is None:
        return None
    return bool(recorded)


def is_splat_mesh(obj) -> bool:
    data = getattr(obj, "data", None)
    return obj.type == "MESH" and data is not None and bool(data.get(SPLAT_PROPERTY))


def inline_root(obj):
    """The Inline placeholder empty this object was imported under, or None."""
    if obj.get(INLINE_SOURCE_PROPERTY) is None:
        return None
    parent = obj.parent
    while parent is not None:
        if parent.get(INLINE_URL_PROPERTY):
            return parent
        parent = parent.parent
    return None


def asset_frame(global_matrix):
    """Rotation taking a Y-up asset (glTF, X3D, splat file) into Blender's Z-up frame.

    Content under an Inline placeholder empty is laid out the way Blender's own
    importers would place it; the Inline's Transform therefore carries this
    extra rotation so the X3D browser sees the asset in its native frame.
    """
    from mathutils import Matrix

    if global_matrix is None:
        return Matrix.Identity(4)
    rotation = global_matrix.to_3x3()
    rotation.normalize()
    return rotation.inverted().to_4x4()


SPLAT_GLB_PROPERTY = "x3d_splat_glb"


def splats_to_gltf_frame(splats, global_matrix):
    """Turn a splat set into glTF's Y-up frame in place (what ``Inline`` of a glb expects), degree 0 only.

    Centres and orientations are rotated by the export's axis conversion; scales stay (they are per local axis); spherical
    harmonics above degree 0 are dropped, since they depend on the view direction and would have to be rotated too.
    Returns True when higher degrees were dropped.
    """
    from mathutils import Quaternion, Vector

    rotation = global_matrix.to_3x3() if global_matrix is not None else None
    if rotation is not None:
        rotation = rotation.copy()
        rotation.normalize()
        turn = rotation.to_quaternion()
        splats.positions = [tuple(rotation @ Vector(point)) for point in splats.positions]
        turned = []
        for x, y, z, w in splats.orientations:
            q = turn @ Quaternion((w, x, y, z))
            turned.append((q.x, q.y, q.z, q.w))
        splats.orientations = turned
    dropped = any(degree > 0 for degree, _coef in splats.sh)
    splats.sh = {key: value for key, value in splats.sh.items() if key == (0, 0)}
    return dropped


def extract_splats(mesh, *, name: str) -> IRGaussianSplats:
    """Read a splat mesh (vertices plus splat_* point attributes) into IRGaussianSplats."""
    splats = IRGaussianSplats(name=name, color_space=str(mesh.get(SPLAT_COLOR_SPACE_PROPERTY, "SRGB_REC709_DISPLAY")))
    count = len(mesh.vertices)
    # unrounded: the emitter writes float32-exact text for splat arrays
    splats.positions = [tuple(vertex.co) for vertex in mesh.vertices]
    attributes = mesh.attributes

    def vectors(attr_name, width):
        attr = attributes.get(attr_name)
        if attr is None or attr.domain != "POINT" or len(attr.data) != count:
            return None
        key = "vector" if attr.data_type == "FLOAT_VECTOR" else "color" if attr.data_type == "FLOAT_COLOR" else "value"
        return [tuple(float(c) for c in getattr(item, key)[:width]) for item in attr.data]

    scales = vectors(SPLAT_SCALE_ATTR, 3)
    splats.scales = scales if scales else [(0.01, 0.01, 0.01)] * count
    rotation = attributes.get(SPLAT_ROTATION_ATTR)
    if rotation is not None and rotation.domain == "POINT" and len(rotation.data) == count:
        if rotation.data_type == "QUATERNION":
            # Blender quaternions are (w, x, y, z); the IR and X3D carry (x, y, z, w)
            splats.orientations = [(q.value[1], q.value[2], q.value[3], q.value[0]) for q in rotation.data]
        elif rotation.data_type == "FLOAT_COLOR":
            splats.orientations = [tuple(float(c) for c in q.color[:4]) for q in rotation.data]
    if not splats.orientations:
        splats.orientations = [(0.0, 0.0, 0.0, 1.0)] * count
    opacity = attributes.get(SPLAT_OPACITY_ATTR)
    if opacity is not None and opacity.domain == "POINT" and len(opacity.data) == count:
        splats.opacities = [max(0.0, min(1.0, float(item.value))) for item in opacity.data]
    else:
        splats.opacities = [1.0] * count
    dc = vectors(SPLAT_SH_ATTR.format(degree=0, coef=0), 3)
    if dc is None:
        color_attr = attributes.get("Color") or getattr(mesh, "color_attributes", None) and mesh.color_attributes.active_color
        if color_attr is not None and color_attr.domain == "POINT" and len(color_attr.data) == count:
            dc = [rgb_to_sh0(tuple(float(c) for c in item.color[:3])) for item in color_attr.data]
    if dc:
        splats.sh[(0, 0)] = dc
    for degree in (1, 2, 3):
        for coef in range(2 * degree + 1):
            values = vectors(SPLAT_SH_ATTR.format(degree=degree, coef=coef), 3)
            if values is None:
                break
            splats.sh[(degree, coef)] = values
    return splats


_ROUND = 6


def _read_all(collection, prop, width):
    """Every ``prop`` of a Blender collection as a list of tuples, from one ``foreach_get``.

    Returns ``None`` when Blender refuses the bulk read. Reading a corner attribute one element at a time
    (``collection[i].prop``) costs time proportional to the collection's size in Blender 5.x, which made the
    export quadratic: a 66k-vertex grid took five minutes. One bulk read is linear.
    """
    count = len(collection)
    flat = [0.0] * (count * width)
    try:
        collection.foreach_get(prop, flat)
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return None
    return [tuple(flat[i : i + width]) for i in range(0, count * width, width)]


def _tuple_accessor(collection, prop, keep):
    """Return ``index -> tuple(collection[index].prop[:keep])``.

    The whole collection is read once when Blender allows it, element by element otherwise.
    """
    if len(collection):
        values = _read_all(collection, prop, len(getattr(collection[0], prop)))
        if values is not None:
            return lambda index: values[index][:keep]
    return lambda index: tuple(getattr(collection[index], prop)[:keep])


def _uv_values(mesh):
    """Return a per-loop UV accessor for the active UV layer, or None."""
    uv_layers = getattr(mesh, "uv_layers", None)
    layer = uv_layers.active if uv_layers else None
    if layer is None or default_uv.is_unchanged_default(mesh, layer):
        return None
    uv_attr = getattr(layer, "uv", None)
    if uv_attr is not None and len(uv_attr) == len(mesh.loops):
        return _tuple_accessor(uv_attr, "vector", 2)
    data = getattr(layer, "data", None)
    if data is not None:
        return _tuple_accessor(data, "uv", 2)
    return None


def _corner_normals(mesh):
    """Return a per-loop normal accessor (Blender 4.1+ ``corner_normals``)."""
    corner_normals = getattr(mesh, "corner_normals", None)
    if corner_normals is not None and len(corner_normals) == len(mesh.loops):
        return _tuple_accessor(corner_normals, "vector", 3)
    return _tuple_accessor(mesh.loops, "normal", 3)


def _color_attribute(attributes):
    """The colour attribute to export: the active one; else the render default; else the only one there is.

    An evaluated mesh (geometry nodes' Store Named Attribute) carries colour attributes with none marked active or
    default, even when the original mesh names one active; with a single colour attribute there is nothing to choose.
    With several and none marked, none is exported, as before."""
    attr = getattr(attributes, "active_color", None)
    if attr is not None:
        return attr
    index = getattr(attributes, "render_color_index", -1)
    if index is not None and 0 <= index < len(attributes):
        return attributes[index]
    return attributes[0] if len(attributes) == 1 else None


def _color_values(mesh):
    """Return (accessor, domain) for the colour attribute to export (see _color_attribute), or (None, None)."""
    attributes = getattr(mesh, "color_attributes", None)
    if not attributes:
        return None, None
    attr = _color_attribute(attributes)
    if attr is None:
        return None, None
    data = attr.data
    domain = attr.domain  # 'POINT' or 'CORNER'
    colors = _read_all(data, "color", len(data[0].color)) if len(data) else None

    def accessor(index):
        color = colors[index] if colors is not None else data[index].color
        alpha = float(color[3]) if len(color) > 3 else 1.0
        return (float(color[0]), float(color[1]), float(color[2]), alpha)

    return accessor, domain


# Set by the import on a mesh it tessellated from a Box, Sphere, Cylinder, Cone, Rectangle2D, Extrusion or ElevationGrid
# (import_x3d.mark_primitive).
PRIMITIVE_PROPERTY = "x3d_primitive"
_PRIMITIVE_NODES = frozenset(("Box", "Sphere", "Cylinder", "Cone", "Rectangle2D", "Extrusion", "ElevationGrid",
                              "GeoElevationGrid"))


def _position_signature(mesh):
    """import_x3d.position_signature: (vertex count, face count, weighted position sum)."""
    count = len(mesh.vertices)
    flat = [0.0] * (count * 3)
    mesh.vertices.foreach_get("co", flat)
    weighted = sum(value * (1 + (index % 7)) for index, value in enumerate(flat))
    return [count, len(mesh.polygons), round(weighted, 5)]


def primitive_for_mesh(mesh):
    """The X3D primitive an unedited imported mesh came from, as {"node": ..., "fields": {...}}, or None.

    None when the mesh has no record, when any vertex moved or the vertex or face count changed since the import,
    or when it gained what a primitive cannot carry (several materials, colour attributes, shape keys)."""
    import json
    try:
        raw = mesh.get(PRIMITIVE_PROPERTY)
    except (AttributeError, TypeError):
        return None
    if not raw:
        return None
    try:
        record = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if record.get("node") not in _PRIMITIVE_NODES or not isinstance(record.get("fields"), dict):
        return None
    if getattr(mesh, "shape_keys", None) is not None or len(getattr(mesh, "color_attributes", ()) or ()) \
            or len([m for m in getattr(mesh, "materials", ()) if m is not None]) > 1:
        return None
    signature = record.get("signature")
    current = _position_signature(mesh)
    if not signature or len(signature) != 3 or signature[:2] != current[:2] \
            or abs(float(signature[2]) - current[2]) > 1e-4 * max(1.0, abs(current[2])):
        return None
    return {"node": record["node"], "fields": dict(record["fields"])}


_JUSTIFY = {"LEFT": "BEGIN", "CENTER": "MIDDLE", "RIGHT": "END", "JUSTIFY": "BEGIN", "FLUSH": "BEGIN"}


def text_for_object(obj):
    """A Blender text object as the X3D Text it stands for: {"string": [...], "size", "spacing", "justify", "style"},
    or None when it has what Text cannot say (extrusion, bevel, an offset, a modifier or several materials), in which
    case the export writes the evaluated outline as a mesh, as before. The importer's own shift of the baseline
    (offset_y = -size) is the import's way of placing X3D's baseline, so it is taken as no offset."""
    data = obj.data
    if obj.type != "FONT" or not (data.body or "").strip() or len(obj.modifiers):
        return None
    shifted = abs(data.offset_y + data.size) < 1e-6        # the import's own placement of X3D's baseline
    if data.extrude or data.bevel_depth or abs(data.offset_x) > 1e-6 or not (shifted or abs(data.offset_y) < 1e-6):
        return None
    if data.size <= 0.0 or len([m for m in obj.material_slots if m.material is not None]) > 1:
        return None
    formats = list(getattr(data, "body_format", ()) or ())
    bold = bool(data.get("bold")) or any(getattr(f, "use_bold", False) for f in formats)
    italic = bool(data.get("italic")) or any(getattr(f, "use_italic", False) for f in formats)
    return {"string": data.body.split("\n"), "size": float(data.size), "spacing": float(data.space_line),
            "justify": _JUSTIFY.get(data.align_x, "BEGIN"),
            "style": "BOLDITALIC" if bold and italic else "BOLD" if bold else "ITALIC" if italic else "PLAIN"}


def _edge_polylines(edges) -> list[list[int]]:
    """Chain mesh edges (pairs of vertex indices) into polylines, endpoints first."""
    adjacent: dict[int, list[int]] = {}
    for a, b in edges:
        adjacent.setdefault(a, []).append(b)
        adjacent.setdefault(b, []).append(a)
    unused = {tuple(sorted(e)) for e in edges}
    lines: list[list[int]] = []
    starts = [v for v, n in adjacent.items() if len(n) != 2] + sorted(adjacent)
    for start in starts:
        while any(tuple(sorted((start, n))) in unused for n in adjacent[start]):
            line, current = [start], start
            while True:
                step = next((n for n in adjacent[current] if tuple(sorted((current, n))) in unused), None)
                if step is None:
                    break
                unused.discard(tuple(sorted((current, step))))
                line.append(step)
                current = step
            lines.append(line)
    return lines


def _extract_edge_lines(mesh, *, name: str, vertex_matrix=None, edges=None) -> list[IRMeshGeometry]:
    """A mesh's loose edges (all of them for a mesh without faces: an evaluated curve) become one line geometry."""
    lines = _edge_polylines(edges if edges is not None else [tuple(edge.vertices) for edge in mesh.edges])
    if not lines:
        return []
    used = sorted({v for line in lines for v in line})
    remap = {old: new for new, old in enumerate(used)}
    coord = []
    for old in used:
        point = mesh.vertices[old].co
        if vertex_matrix is not None:
            point = vertex_matrix @ point
        coord.append((float(point[0]), float(point[1]), float(point[2])))
    coord_index: list[int] = []
    for line in lines:
        coord_index.extend(remap[v] for v in line)
        coord_index.append(-1)
    # a line set's colours (the import's POINT colour attribute, one per vertex) go back as a Color / ColorRGBA node
    color_at, color_domain = _color_values(mesh)
    color = [color_at(old) for old in used] if color_at is not None and color_domain == "POINT" else []
    return [IRMeshGeometry(name=name, coord=coord, coord_index=coord_index, source_mesh=name,
                           orig_vertex_index=used, is_lines=True, color=color)]



def _extract_loose_points(mesh, *, name: str, indices, vertex_matrix=None) -> list[IRMeshGeometry]:
    """Vertices no face or edge uses become one point geometry (a PointSet), with their POINT colours."""
    coord = []
    for index in indices:
        point = mesh.vertices[index].co
        if vertex_matrix is not None:
            point = vertex_matrix @ point
        coord.append((float(point[0]), float(point[1]), float(point[2])))
    color_at, color_domain = _color_values(mesh)
    color = [color_at(index) for index in indices] if color_at is not None and color_domain == "POINT" else []
    return [IRMeshGeometry(name=name, coord=coord, source_mesh=name, orig_vertex_index=list(indices), is_points=True,
                           color=color)]


def _extract_loose_geometries(mesh, *, name: str, vertex_matrix=None, alone: bool) -> list[IRMeshGeometry]:
    """Loose edges as lines, named ``name`` when they are all the mesh has; a mesh of vertices only as points.

    Stray vertices beside faces or edges stay unwritten (suite case Z01.loose.geometry: they must not inflate the
    object's bounds); a mesh that is nothing but vertices (a point cloud kept as a mesh) has nothing else to show."""
    vertices = getattr(mesh, "vertices", None)
    if vertices is None or not len(vertices):
        return []
    used = bytearray(len(vertices))
    loops = getattr(mesh, "loops", None)
    if getattr(mesh, "polygons", None) and loops is not None and len(loops):
        corner_vertices = [0] * len(loops)
        loops.foreach_get("vertex_index", corner_vertices)
        for index in corner_vertices:
            used[index] = 1
    loose_edges = []
    edges = getattr(mesh, "edges", None)
    if edges is not None and len(edges):
        loose = [False] * len(edges)
        edges.foreach_get("is_loose", loose)
        ends = [0] * (2 * len(edges))
        edges.foreach_get("vertices", ends)
        loose_edges = [(ends[2 * i], ends[2 * i + 1]) for i, flag in enumerate(loose) if flag]
        for a, b in loose_edges:
            used[a] = used[b] = 1
    if loose_edges:
        return _extract_edge_lines(mesh, name=name if alone else f"{name}_lines", vertex_matrix=vertex_matrix,
                                   edges=loose_edges)
    if alone and not any(used):
        return _extract_loose_points(mesh, name=name, indices=range(len(vertices)), vertex_matrix=vertex_matrix)
    return []


def _crease_from_sharp_edges(mesh) -> float:
    """``creaseAngle`` for a smooth-shaded mesh: just under the smallest dihedral angle among sharp edges.

    The importer turns ``creaseAngle`` into sharp edges, so this brings the angle back (a mesh with no sharp
    edge stays fully smooth, pi). Any failure falls back to pi.
    """

    try:
        import numpy as np

        edges, polys, loops = mesh.edges, mesh.polygons, mesh.loops
        sharp = np.zeros(len(edges), dtype=bool)
        edges.foreach_get("use_edge_sharp", sharp)
        if not sharp.any():
            return math.pi
        normals = np.zeros(len(polys) * 3, dtype=np.float32)
        polys.foreach_get("normal", normals)
        normals = normals.reshape(-1, 3)
        loop_edge = np.zeros(len(loops), dtype=np.int64)
        loops.foreach_get("edge_index", loop_edge)
        loop_poly = np.zeros(len(loops), dtype=np.int64)
        for polygon in polys:
            loop_poly[polygon.loop_start:polygon.loop_start + polygon.loop_total] = polygon.index
        first = np.full(len(edges), -1, dtype=np.int64)
        second = np.full(len(edges), -1, dtype=np.int64)
        for edge_index, poly_index in zip(loop_edge, loop_poly):
            if first[edge_index] < 0:
                first[edge_index] = poly_index
            elif second[edge_index] < 0:
                second[edge_index] = poly_index
        both = sharp & (first >= 0) & (second >= 0)
        if not both.any():
            return math.pi
        dots = np.einsum("ij,ij->i", normals[first[both]], normals[second[both]])
        angles = np.arccos(np.clip(dots, -1.0, 1.0))
        return float(angles.min()) * 0.999
    except Exception:
        return math.pi

GEOMETRY_NODE_PROPERTY = "x3d_geometry"   # set by the importer on a mesh read from one of TRIANGLE_SET_NODES

# the triangle-set nodes a mesh is written back as while every face is a triangle (node board batches 2 and 5)
TRIANGLE_SET_NODES = ("IndexedTriangleSet", "TriangleSet", "TriangleFanSet", "TriangleStripSet",
                      "IndexedTriangleFanSet", "IndexedTriangleStripSet")


# the quad-set nodes a mesh is written back as while every face is a quad (node board batch 8)
QUAD_SET_NODES = ("QuadSet", "IndexedQuadSet")


def _coordinate_double_tokens(geometry, tokens):
    """The CoordinateDouble point text for ``geometry``'s coordinates, one (x, y, z) token triple per coordinate, or
    None unless every coordinate is still exactly its point read to float32 (COORDINATE_DOUBLE_PROPERTY)."""
    import struct
    if not tokens or geometry.skin_coord_def or geometry.morph_keys or not geometry.coord \
            or len(geometry.orig_vertex_index) != len(geometry.coord):
        return None
    out = []
    try:
        for point, vertex in zip(geometry.coord, geometry.orig_vertex_index):
            triple = tuple(str(t) for t in tokens[3 * vertex:3 * vertex + 3])
            if len(triple) != 3 or any(not math.isfinite(float(t))
                                       or struct.unpack("f", struct.pack("f", float(t)))[0] != float(v)
                                       for t, v in zip(triple, point)):
                return None
            out.append(triple)
    except (TypeError, ValueError, OverflowError, struct.error):
        return None
    return out


def mark_triangle_sets(geometries, mesh, use_triangulate):
    """Name the node each geometry is written back as: for faces, a triangle set when the export triangulates (an
    IndexedTriangleSet) or the mesh came from one of TRIANGLE_SET_NODES (that node), or the quad set it came from
    (QUAD_SET_NODES); for lines, a LineSet when it came from one. ``mesh`` is the object's data (a curve's too).
    Also keeps the CoordinateDouble text the import recorded, for the coordinates that still match it."""
    get = getattr(mesh, "get", None) if mesh is not None else None
    tag = get(GEOMETRY_NODE_PROPERTY) if get is not None else None
    node = tag if tag in TRIANGLE_SET_NODES or tag in QUAD_SET_NODES else None
    tokens = None
    raw = get(COORDINATE_DOUBLE_PROPERTY) if get is not None else None
    if raw:
        try:
            tokens = json.loads(raw)
        except (TypeError, ValueError):
            tokens = None
        tokens = tokens if isinstance(tokens, list) else None
    for geometry in geometries:
        if geometry.is_lines:
            geometry.geometry_node = "LineSet" if tag == "LineSet" else None
        elif not geometry.is_points:
            geometry.triangle_set = bool(use_triangulate or (node in TRIANGLE_SET_NODES))
            geometry.geometry_node = node
        geometry.coord_double = _coordinate_double_tokens(geometry, tokens)
    return geometries


def extract_mesh_geometries(
    mesh,
    *,
    name: str,
    material_slots=None,
    use_triangulate: bool = False,
    use_normals: bool = False,
    vertex_matrix=None,
    recorded_solid: bool | None = None,
    include_loose: bool = True,
    color_slots: set | None = None,
) -> list[IRMeshGeometry]:
    """Split a Blender mesh into one IRMeshGeometry per used material slot, plus its loose edges (an IndexedLineSet)
    and, for a mesh of vertices only, a PointSet, unless ``include_loose`` is off.

    ``vertex_matrix`` (optional) transforms every vertex (used to express a
    skinned mesh in its armature's space). ``color_slots``: the material slots whose faces get the mesh's colour
    attribute (None: all).

    Vertices are split on (vertex, uv, color, normal) so that all X3D arrays
    share ``coordIndex``. Normals are only exported when ``use_normals`` is
    set; otherwise ``creaseAngle`` carries the smooth/flat intent.
    """

    polygons = getattr(mesh, "polygons", None)
    vertices = getattr(mesh, "vertices", None)
    loops = getattr(mesh, "loops", None)
    if not polygons or vertices is None or loops is None:
        if not include_loose:
            return _extract_edge_lines(mesh, name=name, vertex_matrix=vertex_matrix) if getattr(mesh, "edges", None) else []
        return _extract_loose_geometries(mesh, name=name, vertex_matrix=vertex_matrix, alone=True)
    geometries = _extract_face_geometries(mesh, name=name, material_slots=material_slots,
                                          use_triangulate=use_triangulate, use_normals=use_normals,
                                          vertex_matrix=vertex_matrix, recorded_solid=recorded_solid,
                                          color_slots=color_slots)
    if include_loose:
        geometries += _extract_loose_geometries(mesh, name=name, vertex_matrix=vertex_matrix, alone=not geometries)
    return geometries


def _extract_face_geometries(mesh, *, name, material_slots, use_triangulate, use_normals, vertex_matrix,
                             recorded_solid, color_slots=None) -> list[IRMeshGeometry]:
    """The faces of ``mesh``, one IRMeshGeometry per used material slot (see extract_mesh_geometries)."""
    polygons, vertices, loops = mesh.polygons, mesh.vertices, mesh.loops

    uv_at = _uv_values(mesh)
    mesh_color_at, color_domain = _color_values(mesh)
    normal_at = _corner_normals(mesh) if use_normals else None

    tri_by_polygon: dict[int, list] = {}
    if use_triangulate:
        for tri in mesh.loop_triangles:
            tri_by_polygon.setdefault(tri.polygon_index, []).append(tri)

    def material_for_slot(slot_index):
        if not material_slots or slot_index >= len(material_slots):
            return None
        return getattr(material_slots[slot_index], "material", None)

    groups: dict[int, list] = {}
    for polygon in polygons:
        if len(polygon.vertices) < 3:
            continue
        groups.setdefault(int(polygon.material_index), []).append(polygon)

    geometries: list[IRMeshGeometry] = []
    multi = len(groups) > 1
    for slot_index in sorted(groups):
        group = groups[slot_index]
        color_at = mesh_color_at if color_slots is None or slot_index in color_slots else None
        vertex_map: dict[tuple, int] = {}
        coord: list[tuple[float, float, float]] = []
        normal: list[tuple[float, float, float]] = []
        tex_coord: list[tuple[float, float]] = []
        color: list[tuple[float, float, float, float]] = []
        coord_index: list[int] = []
        orig_index: list[int] = []
        any_smooth = False

        def emit_vertex(vertex_index, loop_index):
            key = [vertex_index]
            uv = uv_at(loop_index) if uv_at else None
            col = None
            if color_at:
                col = color_at(loop_index if color_domain == "CORNER" else vertex_index)
            nrm = normal_at(loop_index) if normal_at else None
            if nrm is not None:
                # Blender 4.5.14 gives a degenerate (zero-area) face of a text object a corner normal of length 4.8e-05;
                # X3D normals are unit vectors and a re-import normalises it, so the round trip did not converge
                # (E1 -> E2 on the suite's Z04_label). Write unit length; a zero vector stays as it is.
                length = math.sqrt(sum(float(value) * float(value) for value in nrm))
                if length > 0.0 and abs(length - 1.0) > 1e-6:
                    nrm = tuple(float(value) / length for value in nrm)
            if uv is not None:
                key.append(tuple(round(value, _ROUND) for value in uv))
            if col is not None:
                key.append(tuple(round(value, _ROUND) for value in col))
            if nrm is not None:
                key.append(tuple(round(value, _ROUND) for value in nrm))
            key = tuple(key)
            index = vertex_map.get(key)
            if index is None:
                index = len(coord)
                vertex_map[key] = index
                position = vertices[vertex_index].co
                if vertex_matrix is not None:
                    position = vertex_matrix @ position
                coord.append(tuple(float(value) for value in position[:3]))
                orig_index.append(int(vertex_index))
                if uv is not None:
                    tex_coord.append((float(uv[0]), float(uv[1])))
                if col is not None:
                    color.append(col)
                if nrm is not None:
                    normal.append(tuple(float(value) for value in nrm))
            return index

        for polygon in group:
            if getattr(polygon, "use_smooth", False):
                any_smooth = True
            if use_triangulate:
                for tri in tri_by_polygon.get(polygon.index, ()):
                    for loop_index, vertex_index in zip(tri.loops, tri.vertices):
                        coord_index.append(emit_vertex(vertex_index, loop_index))
                    coord_index.append(-1)
            else:
                for loop_index in polygon.loop_indices:
                    coord_index.append(emit_vertex(loops[loop_index].vertex_index, loop_index))
                coord_index.append(-1)

        if not coord_index:
            continue

        material = material_for_slot(slot_index)
        solid = bool(getattr(material, "use_backface_culling", False)) if material else False
        solid = solid or bool(recorded_solid)
        crease_angle = None
        if normal_at is None:
            crease_angle = _crease_from_sharp_edges(mesh) if any_smooth else 0.0

        geometries.append(
            IRMeshGeometry(
                name=f"{name}_m{slot_index}" if multi else name,
                coord=coord,
                coord_index=coord_index,
                solid=solid,
                crease_angle=crease_angle,
                normal=normal,
                tex_coord=tex_coord,
                color=color,
                material_slot=slot_index,
                source_mesh=name,
                orig_vertex_index=orig_index,
            )
        )
    return geometries


# ---------------------------------------------------------------------------
# HAnim (armatures)


def _skinned_meshes(armature, candidates):
    """Mesh objects deformed by ``armature`` through an Armature modifier or armature parenting."""
    skinned = []
    for obj in candidates:
        if obj.type != "MESH":
            continue
        if any(m.type == "ARMATURE" and m.object == armature for m in obj.modifiers):
            skinned.append(obj)
        elif obj.parent == armature and obj.parent_type == "ARMATURE":
            skinned.append(obj)
    return skinned


def _build_joint_tree(armature, diagnostics=None):
    """Return (root IRJoints, {bone name: IRJoint}) from the armature's rest bones.

    Bones that follow a known naming convention (or carry ``x3d_hanim_joint``) get their H-Anim 2.0 joint name in
    ``hanim_name``.
    """
    joints = {}
    for bone in armature.data.bones:
        head = bone.head_local
        joints[bone.name] = IRJoint(name=bone.name, center=(float(head[0]), float(head[1]), float(head[2])))
    mapping, problems = map_bones(((bone.name, bone.get(HANIM_JOINT_PROPERTY)) for bone in armature.data.bones),
                                convention=str(armature.get(HANIM_NAMES_PROPERTY) or "").lower() == "standard")
    for bone_name, joint_name in mapping.items():
        joints[bone_name].hanim_name = joint_name
    if diagnostics is not None:
        diagnostics.extend(f"Armature {armature.name!r}: {problem}." for problem in problems)
    roots = []
    for bone in armature.data.bones:
        joint = joints[bone.name]
        if bone.parent is not None and bone.parent.name in joints:
            joints[bone.parent.name].children.append(joint)
        else:
            roots.append(joint)
    return roots, joints


def _skin_source(mesh_obj, baker):
    """(mesh, material slots) a skin is read from: the object's own, or the copy its node colours were baked on."""
    baked = baker.for_object(mesh_obj) if baker is not None else None
    return (baked.mesh, baked.slots) if baked is not None else (mesh_obj.data, mesh_obj.material_slots)


def _skin_signature(armature, armature_inverse, skinned, baker):
    """What decides a humanoid's skinCoord, weights and faces, or None when it cannot be shared (shape keys)."""
    if not skinned:
        return None
    bones = tuple((bone.name, bone.parent.name if bone.parent else None, tuple(round(v, 6) for v in bone.head_local))
                  for bone in armature.data.bones)
    meshes = []
    for mesh_obj in skinned:
        mesh, slots = _skin_source(mesh_obj, baker)
        if getattr(mesh_obj.data, "shape_keys", None) is not None:
            return None
        place = armature_inverse @ mesh_obj.matrix_world
        meshes.append((mesh.name, tuple(round(v, 5) for row in place for v in row),
                       tuple(group.name for group in mesh_obj.vertex_groups),
                       tuple(bool(getattr(slot.material, "use_backface_culling", False)) for slot in slots)))
    return bones, tuple(meshes)


def extract_humanoid(armature, skinned, *, local_matrix, material_sink, use_triangulate=False, diagnostics=None,
                     baker=None, worn=None):
    """Build an HAnimHumanoid for ``armature`` with ``skinned`` meshes as skin.

    Skin vertices are expressed in armature space and pooled into one
    skinCoord list; each joint receives the vertex indices and weights of
    its vertex group. ``material_sink(material)`` registers a material and
    returns its name; ``baker`` (bake.NodeBaker) holds the meshes whose node colours were
    baked. ``worn`` remembers the skins already written: a second armature with the
    same bones and the same meshes gets the first one's skinCoord and IndexedFaceSets
    (DEF/USE), its own joints and its own materials. Returns (humanoid, skin geometries).
    """
    roots, joints = _build_joint_tree(armature, diagnostics)
    skin_geometries: list[IRMeshGeometry] = []
    humanoid = IRHumanoid(name=armature.name, transform=_matrix_transform(local_matrix), root_joints=roots,
                          standard_joint_count=sum(1 for joint in joints.values() if joint.hanim_name))
    try:
        from . import springbone_blender
        humanoid.spring_plan = springbone_blender.export_plan(armature)
    except Exception as exc:  # spring bones must never stop an export
        if diagnostics is not None:
            diagnostics.append(f"Armature {armature.name!r}: spring bones not written ({exc}).")
    skin_def = f"hanim_{_safe_key(armature.name)}_skinCoord"
    armature_inverse = inverted64(armature.matrix_world, armature.name)
    look = _skin_signature(armature, armature_inverse, skinned, baker) if worn is not None else None
    if look is not None and look in worn:
        first, parts = worn[look]
        for joint, twin in zip(humanoid.iter_joints(), first.iter_joints()):
            joint.skin_coord_index, joint.skin_coord_weight = twin.skin_coord_index, twin.skin_coord_weight
        humanoid.skin_coord = first.skin_coord
        for mesh_index, slot, geometry_name in parts:
            slots = _skin_source(skinned[mesh_index], baker)[1]
            material = slots[slot].material if slot < len(slots) else None
            humanoid.skin_shapes.append(IRShape(geometry_name=geometry_name,
                                                material_name=material_sink(material) if material else None))
        return humanoid, []
    parts = []
    displacers = {}     # shape key name -> (joint name, IRDisplacer): node board batch 11

    for mesh_index, mesh_obj in enumerate(skinned):
        baked = baker.for_object(mesh_obj) if baker is not None else None
        mesh, slots = _skin_source(mesh_obj, baker)
        if use_triangulate and hasattr(mesh, "calc_loop_triangles"):
            mesh.calc_loop_triangles()
        geometries = extract_mesh_geometries(
            mesh,
            name=f"{mesh_obj.name}_skin",
            material_slots=slots,
            use_triangulate=use_triangulate,
            use_normals=False,
            vertex_matrix=armature_inverse @ mesh_obj.matrix_world,
            include_loose=False,   # a skin shares one skinCoord; a PointSet has no index into it
            color_slots=baked.color_slots if baked is not None else None,
        )
        group_names = [group.name for group in mesh_obj.vertex_groups]
        key_offsets = _hanim_key_offsets(mesh_obj, armature_inverse)
        for geometry in geometries:
            offset = len(humanoid.skin_coord)
            humanoid.skin_coord.extend(geometry.coord)
            _hanim_collect_displacers(displacers, mesh_obj, key_offsets, geometry, offset)
            for split_index, vertex_index in enumerate(geometry.orig_vertex_index):
                for element in mesh.vertices[vertex_index].groups:
                    if element.weight <= 0.0 or element.group >= len(group_names):
                        continue
                    joint = joints.get(group_names[element.group])
                    if joint is None:
                        continue
                    joint.skin_coord_index.append(offset + split_index)
                    joint.skin_coord_weight.append(float(element.weight))
            geometry.coord_index = [index + offset if index >= 0 else -1 for index in geometry.coord_index]
            geometry.coord = []
            geometry.skin_coord_def = skin_def
            geometry.skin_coord_offset = offset
            material = slots[geometry.material_slot].material if slots and geometry.material_slot < len(slots) else None
            humanoid.skin_shapes.append(
                IRShape(geometry_name=geometry.name, material_name=material_sink(material) if material else None)
            )
            parts.append((mesh_index, geometry.material_slot, geometry.name))
        skin_geometries.extend(geometries)
    if look is not None:
        worn[look] = (humanoid, parts)
    for joint_name, displacer in displacers.values():
        target = joints.get(joint_name) or (roots[0] if roots else None)
        if target is not None:
            target.displacers.append(displacer)
    return humanoid, skin_geometries


# ---------------------------------------------------------------------------
# HAnim completion (node board batch 11): segments, sites, displacers and motions (hanim_parts.py)


def _hanim_modules():
    try:
        from . import hanim_parts
        from .ir import IRDisplacer, IRMotion, IRSegment, IRSite
    except ImportError:  # pragma: no cover - standalone test fallback
        import hanim_parts
        from ir import IRDisplacer, IRMotion, IRSegment, IRSite
    return hanim_parts, IRDisplacer, IRMotion, IRSegment, IRSite


def _hanim_key_offsets(mesh_obj, armature_inverse):
    """[(shape key, {vertex index: offset in humanoid space})] for every shape key of a skin mesh but its basis."""
    shape_keys = getattr(mesh_obj.data, "shape_keys", None)
    if shape_keys is None or not shape_keys.use_relative:
        return []
    linear = (armature_inverse @ mesh_obj.matrix_world).to_3x3()
    out = []
    for key in shape_keys.key_blocks:
        if key == shape_keys.reference_key:
            continue
        relative = key.relative_key or shape_keys.reference_key
        offsets = {}
        for index, (point, base) in enumerate(zip(key.data, relative.data)):
            delta = linear @ (point.co - base.co)
            if delta.length > 1e-7:
                offsets[index] = (float(delta[0]), float(delta[1]), float(delta[2]))
        out.append((key, offsets))
    return out


def _hanim_collect_displacers(displacers, mesh_obj, key_offsets, geometry, offset):
    """Each shape key as an HAnimDisplacer: the skinCoord indices of the split vertices it moves, and their offsets."""
    if not key_offsets:
        return
    hanim_parts, IRDisplacer, _IRMotion, _IRSegment, _IRSite = _hanim_modules()
    records = hanim_parts.load(mesh_obj.get(hanim_parts.DISPLACERS_PROPERTY), {})
    for key, offsets in key_offsets:
        record = records.get(key.name) or {}
        entry = displacers.get(key.name)
        if entry is None:
            entry = displacers[key.name] = (record.get("joint"), IRDisplacer(
                name=key.name, weight=float(key.value), fields=dict(record.get("fields") or {}),
            ))
            entry[1].fields.setdefault("_def", record.get("def") or "")
        displacer = entry[1]
        for split_index, vertex_index in enumerate(geometry.orig_vertex_index):
            moved = offsets.get(vertex_index)
            if moved is not None:
                displacer.coord_index.append(offset + split_index)
                displacer.displacements.append(moved)


def hanim_part_objects(armature, exported, skinned_names):
    """The objects bone-parented to ``armature`` that are written inside its HAnimHumanoid: meshes as segment Shapes,
    Empties as HAnimSites."""
    bones = armature.data.bones
    return [obj for obj in exported
            if obj.parent is armature and obj.parent_type == "BONE" and obj.parent_bone in bones
            and obj.name not in skinned_names and (obj.type == "EMPTY" or obj.type in MESH_LIKE_TYPES)]


def hanim_rest_matrix(obj, armature):
    """Where a bone-parented object sits in humanoid space at the rest pose (a bone's child hangs from its tail)."""
    from mathutils import Matrix
    bone = armature.data.bones[obj.parent_bone]
    return bone.matrix_local @ Matrix.Translation((0.0, bone.length, 0.0)) @ obj.matrix_parent_inverse @ obj.matrix_basis


def attach_hanim_parts(humanoid, armature, parts, build, diagnostics=None):
    """Segments (from the bones' props and the bone-parented meshes), sites (bone-parented Empties), displacers kept as
    written, and motions (the armature's HAnimMotion actions) onto ``humanoid``. ``build(obj, matrix)`` makes the
    IRInstance of a part placed at ``matrix`` (humanoid space)."""
    hanim_parts, IRDisplacer, _IRMotion, IRSegment, IRSite = _hanim_modules()
    joints = {joint.name: joint for joint in humanoid.iter_joints()}

    def segment_of(joint):
        if joint.segment is None:
            joint.segment = IRSegment(name=f"{joint.hanim_name or joint.name}_segment")
        return joint.segment

    def raw_displacer(entry):
        fields = dict(entry.get("fields") or {})
        fields.update({"_def": entry.get("def") or "", "coordIndex": entry.get("coordIndex") or "",
                       "displacements": entry.get("displacements") or ""})
        if entry.get("weight") is not None:
            fields["weight"] = entry["weight"]
        return IRDisplacer(name=entry.get("name") or "", fields=fields)

    for bone in armature.data.bones:
        joint = joints.get(bone.name)
        if joint is None:
            continue
        record = hanim_parts.load(bone.get(hanim_parts.SEGMENT_PROPERTY))
        if record:
            segment = segment_of(joint)
            segment.name = record.get("name") or segment.name
            segment.fields = dict(record.get("fields") or {})
            segment.fields["_def"] = record.get("def") or ""
            segment.displacers = [raw_displacer(entry) for entry in record.get("displacers") or ()]
        for field, width in hanim_parts.SEGMENT_NUMBERS.items():
            number = bone.get(hanim_parts.SEGMENT_NUMBER_PREFIX + field)
            if number is None:
                continue
            numbers = [float(number)] if width == 1 and not hasattr(number, "__len__") else [float(v) for v in number]
            if len(numbers) == width:
                segment_of(joint).fields[field] = numbers
        for entry in hanim_parts.load(bone.get(hanim_parts.RAW_DISPLACERS_PROPERTY), ()) or ():
            joint.displacers.append(raw_displacer(entry))
    for obj in parts:
        joint = joints.get(obj.parent_bone)
        if joint is None:
            continue
        instance = build(obj, hanim_rest_matrix(obj, armature))
        if instance is None:
            continue
        if obj.type == "EMPTY":
            record = hanim_parts.load(obj.get(hanim_parts.SITE_PROPERTY), {}) or {}
            fields = dict(record.get("fields") or {})
            segment_of(joint).sites.append(IRSite(name=record.get("name") or obj.name, instance=instance, fields=fields))
        else:
            segment_of(joint).instances.append(instance)
    humanoid.motions = extract_hanim_motions(armature, diagnostics)


def hanim_motion_actions(armature):
    """The HAnimMotion actions of ``armature`` (made by the import, hanim_parts.MOTION_PROPERTY), in file order: those
    recorded for this humanoid, and its active action when that is one."""
    import bpy
    hanim_parts = _hanim_modules()[0]
    active = armature.animation_data.action if armature.animation_data is not None else None
    found = []
    for action in bpy.data.actions:
        record = hanim_parts.load(action.get(hanim_parts.MOTION_PROPERTY))
        if record and (action == active or record.get("humanoid") == armature.name):
            found.append((record.get("order", 0), action.name, action, record))
    return [(action, record) for _, _, action, record in sorted(found, key=lambda item: (item[0], item[1]))]


def hanim_motion_active(armature) -> bool:
    """The armature's active action is an HAnimMotion: written as one, not sampled into interpolators too."""
    active = armature.animation_data.action if armature.animation_data is not None else None
    return active is not None and bool(active.get(_hanim_modules()[0].MOTION_PROPERTY))


def _hanim_action_fcurves(action):
    curves = {}
    try:
        for layer in action.layers:
            for strip in layer.strips:
                for bag in strip.channelbags:
                    for fcurve in bag.fcurves:
                        curves[(fcurve.data_path, fcurve.array_index)] = fcurve
    except AttributeError:
        pass
    for fcurve in getattr(action, "fcurves", None) or ():
        curves[(fcurve.data_path, fcurve.array_index)] = fcurve
    return curves


def extract_hanim_motions(armature, diagnostics=None):
    """An IRMotion per HAnimMotion action: the channels re-read from the action's F-curves at each frame (the joint
    transform J = L basis L^-1 about the joint centre, as _sample_joint_animation does), the fields as written."""
    from mathutils import Euler, Matrix, Quaternion, Vector
    hanim_parts, _IRDisplacer, IRMotion, _IRSegment, _IRSite = _hanim_modules()
    motions = []
    bones = armature.data.bones
    for action, record in hanim_motion_actions(armature):
        fields = dict(record.get("fields") or {})
        raw_text = record.get("values")
        raw = hanim_parts.floats(raw_text)
        groups = hanim_parts.parse_channels(fields.get("channels", ""), fields.get("joints", ""))
        width = sum(len(channels) for _, channels in groups)
        frames = len(raw) // width if width else 0
        duration = hanim_parts.floats(fields.get("frameDuration", "0.1"))
        duration = duration[0] if duration else 0.1
        start, fps = float(record.get("start", 1)), float(record.get("fps", 24.0))
        unit = hanim_parts.radians_per_unit(record)
        curves = _hanim_action_fcurves(action)
        bone_of = {}
        for bone in bones:
            bone_of.setdefault(bone.name, bone.name)
        values = list(raw[:frames * width])
        for frame_number in range(frames):
            frame = start + frame_number * duration * fps
            offset = frame_number * width
            for joint_name, channels in groups:
                cells = slice(offset, offset + len(channels))
                offset += len(channels)
                bone = bones.get(joint_name) if joint_name else None
                if bone is None:
                    continue
                path = f'pose.bones["{bone.name}"]'

                def read(prop, index, default):
                    fcurve = curves.get((f"{path}.{prop}", index))
                    return float(fcurve.evaluate(frame)) if fcurve is not None else default
                location = Vector([read("location", i, 0.0) for i in range(3)])
                if any((f"{path}.rotation_quaternion", i) in curves for i in range(4)):
                    rotation = Quaternion([read("rotation_quaternion", i, d) for i, d in enumerate((1.0, 0.0, 0.0, 0.0))])
                    rotation.normalize()
                else:
                    mode = armature.pose.bones[bone.name].rotation_mode if bone.name in armature.pose.bones else "XYZ"
                    mode = mode if mode in ("XYZ", "XZY", "YXZ", "YZX", "ZXY", "ZYX") else "XYZ"
                    rotation = Euler([read("rotation_euler", i, 0.0) for i in range(3)], mode).to_quaternion()
                scale = Vector([read("scale", i, 1.0) for i in range(3)])
                rest = bone.matrix_local
                joint_matrix = rest @ Matrix.LocRotScale(location, rotation, scale) @ rest.inverted()
                turn = joint_matrix.to_quaternion()
                center = bone.head_local
                translation = joint_matrix.to_translation() - (center - turn @ center)
                rotation_names = [name for name in channels if name in hanim_parts.ROTATION_CHANNELS]
                order = hanim_parts.euler_order(rotation_names)
                old = values[cells]
                new = list(old)
                euler = None
                if order is not None:
                    seed = {hanim_parts.ROTATION_CHANNELS[name]: value * unit for name, value in zip(channels, old)
                            if name in hanim_parts.ROTATION_CHANNELS}
                    euler = turn.to_euler(order, Euler((seed.get("X", 0.0), seed.get("Y", 0.0), seed.get("Z", 0.0)), order))
                elif rotation_names and diagnostics is not None:
                    diagnostics.append(f"HAnimMotion {action.name!r}: joint {joint_name!r} has rotation channels that "
                                       "are not three distinct axes; they are written as the import read them.")
                for index, name in enumerate(channels):
                    if name in hanim_parts.POSITION_CHANNELS:
                        new[index] = float(translation[hanim_parts.POSITION_CHANNELS[name]])
                    elif name in hanim_parts.ROTATION_CHANNELS and euler is not None:
                        new[index] = float(euler["XYZ".index(hanim_parts.ROTATION_CHANNELS[name])]) / unit
                values[cells] = new
        near = 1e-4 if unit == 1.0 else 1e-3
        unchanged = len(values) == len(raw) and all(abs(a - b) <= near for a, b in zip(values, raw))
        fields["_def"] = record.get("def") or ""
        motions.append(IRMotion(name=record.get("name") or "", fields=fields, values=values,
                                raw_values=raw_text if unchanged else None))
    return motions


def _safe_key(name: str) -> str:
    return "".join(char if (char.isalnum() or char == "_") else "_" for char in name)


def _sample_joint_animation(scene, armatures, frames, keys):
    """Per-frame HAnim joint rotation/translation relative to rest, for every bone.

    For bone b with rest matrix L_b (armature space) and posed matrix P_b,
    D_b = P_b @ L_b^-1 maps rest-space skin to posed skin. The joint's own
    transform is J_b = D_parent^-1 @ D_b, which HAnim applies about the joint
    center c: J = T(t) T(c) R T(-c), so t = J.translation - (c - R c).
    """
    samples = {}
    for frame in frames:
        scene.frame_set(frame)
        for armature in armatures:
            pose = armature.pose
            deltas = {}
            for bone in armature.data.bones:
                pose_bone = pose.bones.get(bone.name)
                if pose_bone is None:
                    continue
                deltas[bone.name] = pose_bone.matrix @ bone.matrix_local.inverted()
            for bone in armature.data.bones:
                delta = deltas.get(bone.name)
                if delta is None:
                    continue
                parent_delta = deltas.get(bone.parent.name) if bone.parent is not None else None
                joint_matrix = (parent_delta.inverted() @ delta) if parent_delta is not None else delta
                rotation = joint_matrix.to_quaternion()
                center = bone.head_local
                translation = joint_matrix.to_translation() - (center - rotation @ center)
                axis, angle = rotation.to_axis_angle()
                if abs(angle) < 1e-9:
                    axis, angle = (0.0, 0.0, 1.0), 0.0
                key = f"{armature.name}:{bone.name}"
                samples.setdefault(key, []).append(
                    (
                        (float(axis[0]), float(axis[1]), float(axis[2]), float(angle)),
                        (float(translation[0]), float(translation[1]), float(translation[2])),
                    )
                )
    animations = []
    for key, values in samples.items():
        rotations = [value[0] for value in values]
        translations = [value[1] for value in values]
        rotating = any(abs(rotation[3]) > 1e-6 for rotation in rotations)
        moving = any(max(abs(component) for component in translation) > 1e-6 for translation in translations)
        if not (rotating or moving):
            continue
        animations.append(
            IRAnimation(
                target=key,
                target_kind="joint",
                keys=list(keys),
                translations=translations if moving else [],
                rotations=rotations if rotating else [],
            )
        )
    return animations


def static_world_matrix(obj):
    """An object's world matrix from its own transform channels and its parents', not from ``matrix_world``.

    ``matrix_world`` is only refreshed for objects in a view layer; a collection kept out of the scene as an asset
    library holds whatever was last evaluated (identity for one built by script), so its members are placed from
    ``matrix_basis`` and ``matrix_parent_inverse`` instead.
    """
    matrix = obj.matrix_basis.copy()
    while obj.parent is not None:      # a loop: 1,500 parented empties raised RecursionError (chaos round 2.7.3)
        matrix = obj.parent.matrix_basis @ obj.matrix_parent_inverse @ matrix
        obj = obj.parent
    return matrix


# Matrix.decompose() squares the axis lengths in float32: beyond about 1e19 (or below about 1e-19) the square overflows
# (or underflows), the scale comes out inf or 0 and the rotation is wrong. Outside this range decompose in float64.
_DECOMPOSE_FLOAT32_LIMIT = 1e15


def _decompose64(matrix):
    """matrix_safety.decompose_exact (kept under this name for the callers here)."""
    return decompose_exact(matrix)


def canonical_axis_angle(axis, angle) -> tuple[float, float, float, float]:
    """One spelling for each rotation: angle in [0, pi], and at pi the axis whose first non-zero part is positive.

    A half turn about A is the same rotation as a half turn about -A, and Blender's float32 quaternion picks either
    one, so a light at rotation='0 0.70711 0.70711 3.14159' came back as '0 -0.70711 -0.70711 3.14159' after a round
    trip (6 of 276 scene-chaos cases, chaos round 2.7.3)."""
    x, y, z, a = float(axis[0]), float(axis[1]), float(axis[2]), float(angle)
    if abs(a) < 1e-9:
        return 0.0, 0.0, 1.0, 0.0
    if a > math.pi:                               # (A, a) is (-A, 2 pi - a)
        x, y, z, a = -x, -y, -z, 2.0 * math.pi - a
    if abs(a - math.pi) < 1e-5:
        first = next((c for c in (x, y, z) if abs(c) > 1e-6), 0.0)
        if first < 0.0:
            x, y, z = -x, -y, -z
    return x, y, z, a


def _matrix_transform(matrix) -> IRTransform:
    # an axis of length 0 too: Blender's decompose() makes up its direction, so a scale='0 1 1' Transform's rotation
    # moved by 0.04 rad per round trip (chaos round 2.7.3); _decompose64 rebuilds it from the other two axes
    # column lengths in plain Python: numpy's norm on one 3x3 was a third of a 495,600-sample animation export
    scales = [math.hypot(matrix[0][c], matrix[1][c], matrix[2][c]) for c in range(3)]
    if any(s > _DECOMPOSE_FLOAT32_LIMIT or s < 1.0 / _DECOMPOSE_FLOAT32_LIMIT for s in scales):
        loc, rot, scale = _decompose64(matrix)
    else:
        loc, rot, scale = matrix.decompose()
    axis, angle = rot.to_axis_angle()
    return IRTransform(
        translation=tuple(float(value) for value in loc[:3]),
        rotation_axis_angle=canonical_axis_angle(axis, angle),
        scale=tuple(float(value) for value in scale[:3]),
    )


GROUP_CHAIN_PROPERTY = "x3d_group_chain"   # set by the importer: the Switch and LOD nodes above an object (JSON)


def group_chain(obj):
    """The Switch / LOD chain the importer recorded on ``obj`` (outermost first), or None."""
    raw = obj.get(GROUP_CHAIN_PROPERTY)
    if not raw:
        return None
    try:
        chain = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return chain if isinstance(chain, list) and chain else None


def regrouped(obj, node):
    """True when ``obj`` or an object above it sits under a ``node`` ("Switch" or "LOD") that the X3D 4.0 writer
    writes back, so that node, not the object's own visibility, decides what is drawn."""
    while obj is not None:
        if any(entry.get("node") == node for entry in group_chain(obj) or ()):
            return True
        obj = obj.parent
    return False


CARRIED_PROPERTY = "x3d_carried"                  # set by the importer (import_x3d.place_carried), JSON list of XML
CARRIED_ROUTES_PROPERTY = "x3d_carried_routes"


def carried_of(owner, name=CARRIED_PROPERTY):
    """The XML texts carried on an object or the scene (strings only; anything else is ignored)."""
    raw = owner.get(name) if hasattr(owner, "get") else None
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return [x for x in value if isinstance(x, str)] if isinstance(value, list) else []


CAD_PROPERTY = "x3d_cad"            # set by the importer (import_x3d._record_cad), JSON
CAD_NODES = ("CADLayer", "CADAssembly", "CADPart")


def cad_of(obj):
    """The CAD record of an object (node board batch 12), checked: a node the writer knows, string fields only."""
    raw = obj.get(CAD_PROPERTY) if hasattr(obj, "get") else None
    if not raw:
        return None
    try:
        record = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(record, dict):
        return None

    def clean(part):
        fields = part.get("fields") if isinstance(part.get("fields"), dict) else {}
        return {"def": str(part.get("def") or ""), "fields": {str(k): str(v) for k, v in fields.items()
                                                             if isinstance(v, (str, int, float))}}
    out = {}
    if record.get("node") in CAD_NODES:
        out.update(clean(record), node=record["node"])
    if isinstance(record.get("face"), dict):
        out["face"] = clean(record["face"])
        if isinstance(record["face"].get("order"), int):
            out["face"]["order"] = record["face"]["order"]
    if not out:
        return None
    if isinstance(record.get("order"), int):
        out["order"] = record["order"]
    animation = getattr(obj, "animation_data", None)
    out["moves"] = bool(animation is not None and (animation.action is not None or animation.nla_tracks))
    return out


def snap_float32_residue(values):
    """Components of a translation more than a million times smaller than its largest are float32 rounding left by
    the parent's inverse (1e-8 next to 0.3): Blender's float32 holds about 7 significant digits, so they are no data,
    and they would change on every round trip. Zeroed. Relative, not absolute: a molecule at 1e-10 keeps every digit."""
    largest = max((abs(v) for v in values), default=0.0)
    return tuple(0.0 if largest and abs(v) < 1e-6 * largest else float(v) for v in values)


def _sound_bridge():
    try:
        from . import sound_bridge
    except ImportError:  # pragma: no cover - standalone test fallback
        import sound_bridge
    return sound_bridge


def _volume_bridge():
    try:
        from . import volume_bridge
    except ImportError:  # pragma: no cover - standalone test fallback
        import volume_bridge
    return volume_bridge


def is_bridged_speaker(obj) -> bool:
    """A Speaker the import made for a SpatialSound graph: written back as that graph, not as a Transform."""
    return getattr(obj, "type", None) == "SPEAKER" and isinstance(obj.get("x3d_sound_graph"), str)


RIGID_WORLD_PROPERTY = "x3d_rigid_world"   # set by the importer (import_x3d.import_rigid_bodies), JSON
RIGID_BODY_PROPERTY = "x3d_rigid_body"
RIGID_JOINT_PROPERTY = "x3d_rigid_joint"


def _record(owner, name):
    raw = owner.get(name) if hasattr(owner, "get") else None
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _frame_of(fields):
    """The matrix of a collidable's translation and rotation as the file wrote them (X3D space)."""
    from mathutils import Matrix, Quaternion, Vector

    def numbers(text, n, default):
        try:
            values = [float(v) for v in str(text).replace(",", " ").split()]
        except ValueError:
            return default
        return values if len(values) == n else default
    t = numbers(fields.get("translation", ""), 3, [0.0, 0.0, 0.0])
    r = numbers(fields.get("rotation", ""), 4, [0.0, 0.0, 1.0, 0.0])
    axis = Vector(r[:3])
    rotation = Quaternion(axis.normalized(), r[3]) if axis.length > 1e-12 else Quaternion()
    return Matrix.Translation(Vector(t)) @ rotation.to_matrix().to_4x4()


def rigid_body_of(obj, x3d_matrix, has_parent, diagnostics):
    """The RigidBody to write for ``obj`` (IRInstance.rigid_body), or None. ``x3d_matrix`` is the object's matrix in
    X3D space. Only a root object without children and at unit scale is written as a body; another keeps its Transform."""
    rb = getattr(obj, "rigid_body", None)
    if rb is None:
        return None
    if has_parent or list(getattr(obj, "children", ()) or ()):
        diagnostics.append(f"Object {obj.name!r}: a rigid body with a parent or children is written as a plain Transform.")
        return None
    scale = x3d_matrix.to_scale()
    if any(abs(v - 1.0) > 1e-5 for v in scale):
        diagnostics.append(f"Object {obj.name!r}: a rigid body at scale {tuple(round(v, 4) for v in scale)} is written as a "
                           "plain Transform (a RigidBody has no scale).")
        return None
    record = _record(obj, RIGID_BODY_PROPERTY)
    chain = list(record.get("offsets") or []) + ([record["collidable"]] if record.get("collidable") else [])
    frame = x3d_matrix.copy()
    for item in reversed(chain):            # the body is the object's frame without the collidables' own frames
        frame = frame @ _frame_of(item.get("fields") or {}).inverted()
    translation, rotation = frame.to_translation(), frame.to_quaternion()
    # the axis conversion leaves float noise (1e-8 where the file had 0), which would grow on every round trip
    translation = [0.0 if abs(v) < 1e-6 else v for v in translation]
    axis, angle = rotation.to_axis_angle()
    return {"def": record.get("def") or obj.name, "fields": record.get("fields") or {},
            "collidable": record.get("collidable"), "offsets": record.get("offsets") or [],
            "position": tuple(translation), "orientation": canonical_axis_angle(tuple(axis), angle),
            "fixed": rb.type == "PASSIVE", "mass": float(rb.mass), "enabled": bool(rb.enabled),
            "linear_damping": float(rb.linear_damping), "angular_damping": float(rb.angular_damping)}


JOINT_OF_CONSTRAINT = {"HINGE": "SingleAxisHingeJoint", "POINT": "BallJoint", "SLIDER": "SliderJoint",
                       "GENERIC": "DoubleAxisHingeJoint"}


def rigid_joint_of(obj, global_matrix):
    """The joint to write for an empty with a rigid body constraint between two objects, or None: HINGE is a
    SingleAxisHingeJoint, POINT a BallJoint, SLIDER a SliderJoint, GENERIC a DoubleAxisHingeJoint (a UniversalJoint when
    the import made it from one). The anchor, axes and limits are Blender's, in X3D space."""
    from mathutils import Vector
    con = getattr(obj, "rigid_body_constraint", None)
    if con is None or con.object1 is None or con.object2 is None or con.type not in JOINT_OF_CONSTRAINT:
        return None
    record = _record(obj, RIGID_JOINT_PROPERTY)
    node = JOINT_OF_CONSTRAINT[con.type]
    if con.type == "GENERIC" and record.get("node") == "UniversalJoint":
        node = "UniversalJoint"
    world = (global_matrix @ obj.matrix_world) if global_matrix is not None else obj.matrix_world
    clean = lambda v, eps: tuple(0.0 if abs(c) < eps else c for c in v)
    axis_of = lambda local: clean((world.to_3x3() @ Vector(local)).normalized(), 1e-9)
    joint = {"node": node, "def": record.get("def") or obj.name,
             # the fields as written belong to the joint the file had: a constraint turned into another kind drops them
             "fields": (record.get("fields") or {}) if record.get("node", node) == node else {},
             "anchor": clean(world.to_translation(), 1e-6), "body1": con.object1.name, "body2": con.object2.name,
             "enabled": bool(con.enabled)}
    if node == "SingleAxisHingeJoint":
        joint["axis"] = axis_of((0.0, 0.0, 1.0))
        if con.use_limit_ang_z:
            joint["limits"] = (float(con.limit_ang_z_lower), float(con.limit_ang_z_upper))
    elif node == "SliderJoint":
        joint["axis"] = axis_of((1.0, 0.0, 0.0))
        if con.use_limit_lin_x:
            # back from Blender's travel to X3D's separation: add how far apart the bodies start along the axis
            to_x3d = global_matrix if global_matrix is not None else None
            p1, p2 = con.object1.matrix_world.translation, con.object2.matrix_world.translation
            if to_x3d is not None:
                p1, p2 = to_x3d @ p1, to_x3d @ p2
            start = (Vector(p2) - Vector(p1)).dot(Vector(joint["axis"]))
            scale = global_matrix.to_3x3().col[0].length if global_matrix is not None else 1.0    # Blender to X3D units
            joint["separation"] = (float(con.limit_lin_x_lower) * scale + start,
                                   float(con.limit_lin_x_upper) * scale + start)
    elif node in ("DoubleAxisHingeJoint", "UniversalJoint"):
        joint["axis1"] = axis_of((0.0, 0.0, 1.0))
        joint["axis2"] = axis_of((1.0, 0.0, 0.0))
        if node == "DoubleAxisHingeJoint" and con.use_limit_ang_z:
            joint["limits"] = (float(con.limit_ang_z_lower), float(con.limit_ang_z_upper))
    return joint


def rigid_world_of(scene, global_matrix):
    """The RigidBodyCollection's own values: gravity in X3D space, iterations, and what the import kept."""
    from mathutils import Vector
    record = _record(scene, RIGID_WORLD_PROPERTY)
    gravity = Vector(scene.gravity)
    if global_matrix is not None:
        gravity = global_matrix.to_3x3().normalized() @ gravity
    world = getattr(scene, "rigidbody_world", None)
    return {"def": record.get("def") or "", "fields": record.get("fields") or {}, "collider": record.get("collider"),
            "gravity": tuple(gravity), "iterations": int(world.solver_iterations) if world is not None else 10,
            "recorded": bool(record)}

PHONG_HEADLIGHT_PROPERTY = "x3d_phong_headlight"


def is_phong_headlight(obj):
    """The sun the X3D lighting import option puts on the camera to stand for the NavigationInfo headlight (see
    x3d_phong.make_headlight): the file's headlight is written back by NavigationInfo, not as a DirectionalLight."""
    return bool(obj.get(PHONG_HEADLIGHT_PROPERTY))


def is_lod_hidden(obj):
    """An object of an LOD level the importer hid (and the user has not unhidden): written as geometry it would be
    drawn on top of the level that is shown, so neither writer exports it."""
    return obj.get(LOD_HIDDEN_PROPERTY) is not None and bool(obj.hide_render)


# what the import hid on purpose, and what is hidden as a stand-in for something else that is written: these keep their
# own rules (Switch and LOD levels, visible="false", rigid body collidables), whatever Renderable Only says
_HIDDEN_FOR_X3D = (LOD_HIDDEN_PROPERTY, SWITCH_HIDDEN_PROPERTY, VISIBLE_FALSE_PROPERTY, GROUP_CHAIN_PROPERTY,
                   "x3d_collidable_only")


def _rendered_objects(scene, view_layer):
    """The names of the objects that reach a render through a collection: neither the collection nor one above it is
    disabled in renders or excluded from the view layer. An object linked to two collections needs one of them."""
    names = set()
    root = getattr(view_layer, "layer_collection", None)
    if root is not None and root.collection == scene.collection:
        pending = [root]
        while pending:
            layer = pending.pop()
            if layer.collection.hide_render or layer.exclude and layer is not root:
                continue
            names.update(obj.name for obj in layer.collection.objects)
            pending.extend(layer.children)
        return names
    pending = [scene.collection]
    while pending:
        collection = pending.pop()
        if collection.hide_render:
            continue
        names.update(obj.name for obj in collection.objects)
        pending.extend(collection.children)
    return names


def _behaviour_objects(scene, objects):
    """The names of the objects a ROUTE may show or move: those the behaviour graph's nodes point at, and the targets of
    authored triggers (interaction.TARGET_PROPERTY). They are written even while hidden."""
    names = {str(obj.get(TARGET_PROPERTY)) for obj in objects if obj.get(TARGET_PROPERTY)}
    tree = getattr(scene, "x3d_behaviour_tree", None)
    for node in getattr(tree, "nodes", None) or ():
        for prop in ("x3d_object", "x3d_parent"):
            target = getattr(node, prop, None)
            if target is not None:
                names.add(target.name)
    return names


def is_render_hidden(obj, rendered=None) -> bool:
    """``obj`` is left out of renders by its own camera icon, or (``rendered``: _rendered_objects) by its collections'.

    Not for a camera (the switch means nothing on one), an armature (never rendered itself), a rigid body (its own
    rules, physics_export), anything the import hid (_HIDDEN_FOR_X3D), or an object whose visibility is animated."""
    if obj.type in {"CAMERA", "ARMATURE"} or getattr(obj, "rigid_body", None) is not None:
        return False
    if any(obj.get(name) is not None for name in _HIDDEN_FOR_X3D):
        return False
    if not obj.hide_render and (rendered is None or obj.name in rendered):
        return False
    animation = obj.animation_data
    if animation is not None:
        curves = list(animation.drivers) + list(_action_fcurves(animation.action) if animation.action else ())
        if any(curve.data_path == "hide_render" for curve in curves):
            return False
    return True


def _iter_export_objects(scene, view_layer, *, use_selection, use_visible, use_active_collection):
    if use_active_collection and view_layer is not None:
        objects = view_layer.active_layer_collection.collection.all_objects
    else:
        objects = scene.objects
    for obj in objects:
        if use_selection and not obj.select_get():
            continue
        if use_visible and not obj.visible_get():
            continue
        if is_lod_hidden(obj) and not regrouped(obj, "LOD"):
            # a level of a LOD the import recorded is written inside that LOD; one it did not (an older import) is
            # not written: unhide it (hide_render off) to export it
            continue
        if is_phong_headlight(obj):
            continue
        yield obj


def _direction_neg_z(matrix):
    vector = matrix.to_3x3() @ type(matrix.to_translation())((0.0, 0.0, -1.0))
    vector.normalize()
    return (float(vector[0]), float(vector[1]), float(vector[2]))


def scene_head_meta(scene) -> list[tuple[str, str]]:
    """The (name, content) pairs of the head meta the importer kept on ``scene``, in file order."""
    entries = []
    for item in imported_scene_property(scene, HEAD_META_PROPERTY) or ():
        get = getattr(item, "get", None)
        if get is None:
            continue
        name, content = get("name"), get("content")
        if isinstance(name, str) and name and isinstance(content, str):
            entries.append((name, content))
    return entries


def object_metadata(item, depth: int = 0) -> IRMetadataNode | None:
    """The Metadata* node stored in an ``x3d_metadata`` custom property, or None when it is missing or malformed.

    ``value`` is the X3D text of the field (for MetadataSet, the list of member nodes); it is written as stored.
    """
    get = getattr(item, "get", None)
    if get is None or depth > 64 or get("node") not in METADATA_NODE_TYPES:
        return None
    node = IRMetadataNode(node_type=get("node"))
    if isinstance(get("def"), str) and get("def"):
        node.def_name = get("def")
    for attribute in ("name", "reference"):
        text = get(attribute)
        if isinstance(text, str):
            setattr(node, attribute, text)
    value = get("value")
    if node.node_type == "MetadataSet":
        if value is not None and not isinstance(value, str):
            members = (object_metadata(member, depth + 1) for member in value)
            node.members = [member for member in members if member is not None]
    elif isinstance(value, str):
        node.value = value
    return node


def _analyzed_material(material):
    """``analyze_material`` plus the Metadata* node the importer kept on the Blender material."""
    baked = getattr(material, "x3d_ir", None)      # bake.BakedMaterial: its look is finished
    if baked is not None:
        return baked
    analyzed = analyze_material(material)
    if analyzed:
        try:
            analyzed.metadata = object_metadata(material.get(METADATA_PROPERTY))
        except (AttributeError, TypeError):
            pass
        analyzed.two_sided = two_sided_fields(material)
    return analyzed


_TWO_SIDED_DEFAULTS = {"backAmbientIntensity": 0.2, "backDiffuseColor": [0.8, 0.8, 0.8],
                       "backEmissiveColor": [0.0, 0.0, 0.0], "backShininess": 0.2, "backSpecularColor": [0.0, 0.0, 0.0],
                       "backTransparency": 0.0, "separateBackColor": False}


def two_sided_fields(material):
    """The TwoSidedMaterial back fields the import kept on ``material`` (TWO_SIDED_PROPERTY), checked: numbers in
    [0, 1] (colours as three of them), separateBackColor a bool; anything else in the record is dropped. None when
    the material has no record (it is not from a TwoSidedMaterial)."""
    try:
        raw = material.get(TWO_SIDED_PROPERTY)
    except (AttributeError, TypeError):
        return None
    if not isinstance(raw, str):
        return None
    try:
        record = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(record, dict):
        return None
    out = {}
    for name, default in _TWO_SIDED_DEFAULTS.items():
        value = record.get(name)
        if value is None:
            continue
        if isinstance(default, bool):
            if isinstance(value, bool):
                out[name] = value
            continue
        try:
            value = [float(v) for v in value] if isinstance(default, list) else float(value)
        except (TypeError, ValueError):
            continue
        values = value if isinstance(value, list) else [value]
        if (len(values) == (3 if isinstance(default, list) else 1)
                and all(math.isfinite(v) and 0.0 <= v <= 1.0 for v in values)):
            out[name] = value
    return out


def scene_metadata_hosts(scene) -> list[IRMetadataHost]:
    """The Metadata* nodes the importer kept on ``scene`` for hosts that have no Blender object or material."""
    hosts = []
    for item in imported_scene_property(scene, SCENE_METADATA_PROPERTY) or ():
        get = getattr(item, "get", None)
        metadata = object_metadata(get("metadata")) if get is not None else None
        if metadata is None:
            continue
        text = lambda key: get(key) if isinstance(get(key), str) else None  # noqa: E731
        hosts.append(IRMetadataHost(host=text("host") or "", def_name=text("def"), path=text("path"), metadata=metadata,
                                    title=text("title"), info=text("info")))
    return hosts


def scene_background(scene) -> IRBackground | None:
    """The Background the importer kept on ``scene``, or None when there is none (or it has no sky colour)."""
    stored = imported_scene_property(scene, BACKGROUND_PROPERTY)
    get = getattr(stored, "get", None)
    if get is None:
        return None

    def numbers(key):
        values = get(key)
        if values is None or isinstance(values, str):
            return []
        try:
            return [float(value) for value in values]
        except (TypeError, ValueError):
            return []

    def colors(key):
        flat = numbers(key)
        return [tuple(flat[index:index + 3]) for index in range(0, len(flat) - 2, 3)]

    sky_color = colors("skyColor")
    if not sky_color:
        return None
    transparency = get("transparency")
    textures = {}
    if get("node") == "TextureBackground":
        faces = get("textures")
        faces_get = getattr(faces, "get", None)
        for face in TEXTURE_BACKGROUND_FACES:
            name = faces_get(face) if faces_get is not None else None
            image = _image_named(name)
            if image is not None:
                textures[face] = IRTextureRef(image_name=image.name, filepath=image.filepath, source=image.source,
                                              usage=face, pixel_image=pixel_image(image))
    return IRBackground(
        sky_color=sky_color,
        sky_angle=numbers("skyAngle"),
        ground_color=colors("groundColor"),
        ground_angle=numbers("groundAngle"),
        transparency=float(transparency) if isinstance(transparency, (int, float)) else 0.0,
        node="TextureBackground" if get("node") == "TextureBackground" else "Background",
        textures=textures,
    )


# a TextureBackground's faces, in the order the export writes them
TEXTURE_BACKGROUND_FACES = ("backTexture", "bottomTexture", "frontTexture", "leftTexture", "rightTexture", "topTexture")


def _image_named(name):
    """The Blender image called ``name``, or None (also outside Blender)."""
    if not isinstance(name, str) or not name:
        return None
    try:
        import bpy
    except ImportError:  # pragma: no cover - plain Python
        return None
    return bpy.data.images.get(name)


# Blender's mist falloff read back as an X3D fogType: LINEAR is the same ramp, the other two curve like EXPONENTIAL
_FALLOFF_FOG_TYPE = {"LINEAR": "LINEAR", "QUADRATIC": "EXPONENTIAL", "INVERSE_QUADRATIC": "EXPONENTIAL"}


def scene_fog(scene) -> IRFog | None:
    """The Fog the importer kept on ``scene`` (FOG_PROPERTY), with its distance and type read from the world's mist
    when the scene has a world: visibilityRange is where the mist is full (start + depth), and the falloff gives the
    fogType. The colour is the record's (mist has none). None when there is no record."""
    stored = imported_scene_property(scene, FOG_PROPERTY)
    get = getattr(stored, "get", None)
    if get is None:
        return None
    try:
        color = tuple(max(0.0, min(1.0, float(v))) for v in get("color"))
    except (TypeError, ValueError):
        color = ()
    color = color if len(color) == 3 else (1.0, 1.0, 1.0)
    fog_type = get("fogType") if get("fogType") in ("LINEAR", "EXPONENTIAL") else "LINEAR"
    try:
        distance = float(get("visibilityRange"))
    except (TypeError, ValueError):
        distance = 0.0
    world = getattr(scene, "world", None)
    mist = getattr(world, "mist_settings", None) if world is not None else None
    if mist is not None and get("falloff") is not None:
        distance = float(mist.start) + float(mist.depth)
        if mist.falloff != get("falloff"):
            fog_type = _FALLOFF_FOG_TYPE.get(mist.falloff, fog_type)
    distance = distance if math.isfinite(distance) and distance > 0.0 else 0.0
    return IRFog(color=color, fog_type=fog_type, visibility_range=distance)


def _unit_interval(value, default):
    """A custom-property number clamped to [0, 1], or ``default`` when it is unset or not a number."""
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return default


def light_energy_per_intensity(data) -> float:
    """Blender energy per unit of X3D intensity: what an X_ITE-units import recorded on the light, else the
    legacy scale (point and spot 1.75 W, sun 1). Both exporters divide by it, so an imported light's intensity
    comes back as it was in the file whichever light units the import used."""
    factor = data.get(LIGHT_ENERGY_PER_INTENSITY_PROPERTY)
    try:
        factor = float(factor)
    except (TypeError, ValueError):
        factor = 0.0
    if factor > 0.0:
        return factor
    return 1.0 if data.type == "SUN" else 1.75


def light_intensity(data) -> float:
    """The X3D intensity to write for a light: its Blender energy over light_energy_per_intensity, except for a point
    or spot light the import found with ``radius`` 0. X_ITE lights nothing with such a light, so the import gives it
    energy 0; its intensity is then the file's (LIGHT_INTENSITY_PROPERTY), so the export writes the same light back.
    Once the light is given energy in Blender, the energy counts again."""
    energy = max(0.0, float(data.energy))
    if energy == 0.0 and data.type in ("POINT", "SPOT") and data.get(LIGHT_INTENSITY_PROPERTY) is not None:
        try:
            radius = float(data.get(LIGHT_RADIUS_PROPERTY))
        except (TypeError, ValueError):
            radius = None
        if radius == 0.0:
            return max(0.0, float(data[LIGHT_INTENSITY_PROPERTY]))
    return energy / light_energy_per_intensity(data)


def light_attenuation(data):
    """The X3D attenuation an import kept on a point or spot light, as three floats, else None."""
    value = data.get(LIGHT_ATTENUATION_PROPERTY)
    try:
        value = tuple(float(v) for v in value)
    except (TypeError, ValueError):
        return None
    return value if len(value) == 3 else None


def light_radius(data):
    """The X3D radius to write for a point or spot light: the file's (kept by the import), else Blender's cutoff
    distance when it is set, else X3D's default 100. None for a light made in Blender, whose spot radius the legacy
    mapping derives from the cone."""
    value = data.get(LIGHT_RADIUS_PROPERTY)
    try:
        radius = float(value)
    except (TypeError, ValueError):
        return None
    if radius < 0.0 or not math.isfinite(radius):
        # X_ITE reads radius -1 as unlimited and the import keeps it, but X3D's range is [0, inf): the export then
        # failed its own x3d.py check, so an X_ITE file could be imported and not re-exported (chaos round,
        # 22 Nov 2026). UNLIMITED_RADIUS reaches past any scene and is a legal SFFloat.
        logger.warning("light %r: radius %r (unlimited in X_ITE) is written as %g, X3D's range being [0, inf)",
                       getattr(data, "name", "?"), value, UNLIMITED_RADIUS)
        return UNLIMITED_RADIUS
    return radius


SMALLEST_BEAM_WIDTH = 0.0001     # radians; the 3.3 writer prints four decimals


def imported_spot_cone(data):
    """(beamWidth, cutOffAngle) of a spot light imported from X3D: the inverse of the import's mapping
    (spot_size = 2 cutOffAngle, inner cone = beamWidth), so the file's cone comes back. A hard-edged cone
    (beamWidth >= cutOffAngle in the file) comes back with beamWidth = cutOffAngle, which X3D draws the same. X3D
    requires beamWidth > 0, so a spot that fades from its very centre (spot_blend 1) gets the smallest beam the
    writers can print."""
    cut_off = float(data.spot_size) / 2.0
    return max(cut_off * (1.0 - float(data.spot_blend)), SMALLEST_BEAM_WIDTH), cut_off


def light_rgb(data):
    """A light's Blender colour with its colour temperature applied: Blender multiplies the colour by the blackbody
    colour of ``temperature`` (``temperature_color``, read-only RNA, Blender 4.5+) when ``use_temperature`` is on, the
    same product Blender's own glTF exporter writes (io_scene_gltf2 blender/exp/lights.py). X3D has no temperature
    field, so the product is the X3D color; a re-import gets the tinted colour back with the temperature off."""
    colour = [float(channel) for channel in data.color[:3]]
    if getattr(data, "use_temperature", False):
        tint = getattr(data, "temperature_color", None)
        if tint is not None:
            colour = [c * float(t) for c, t in zip(colour, tint[:3])]
    return colour


def light_colour(data, colour_space):
    """A light's X3D color next to classic Materials (the X3D 3.3 writer), written like their colours
    (display_colour): under 'SRGB' the file's value (LIGHT_COLOR_PROPERTY) while the Blender colour is still what the
    import made of it, else the Blender colour sRGB-encoded, the way X_ITE 16.7.1 lights a classic Material (its
    X3DMaterialNode picks X3D_COLORSPACE_SRGB when isPhysical () is false, dist/x_ite.js line 71561, and the colour
    maths runs on the color field as given); under 'AS_IS' the Blender colour unchanged. Clamped to [0, 1]."""
    colour = tuple(max(0.0, min(1.0, channel)) for channel in light_rgb(data))
    if colour_space != 'SRGB':
        return colour
    stored = data.get(LIGHT_COLOR_PROPERTY)
    if stored is not None:
        stored = tuple(float(channel) for channel in stored)[:3]
        if all(abs(srgb_to_linear(a) - b) < 1e-5 for a, b in zip(stored, colour)):
            return stored
    return display_colour(colour, colour_space)


def physical_light_colour(data):
    """A light's X3D color next to PhysicalMaterials (the X3D 4.0/4.1 writer): the Blender colour, linear, clamped to
    [0, 1]. X_ITE 16.7.1 lights a PhysicalMaterial in linear space: X3DLightNode.getColor () hands the color field to
    the shader unchanged (dist/x_ite.js lines 63900 and 82640), Punctual2.glsl's getLightIntensity returns
    intensity * light.color (line 67903 on), PBR2.glsl multiplies that by the linear baseColor (l_diffuse, line 67826)
    and ToneMapping2.glsl encodes the sum to sRGB at the end under X3D_COLORSPACE_LINEAR (line 67952), the colour space
    X3DMaterialNode picks for a PhysicalMaterial (line 71561, isPhysical () line 87646). The importer keeps a physical
    scene's light colours as given, so the colour comes back unchanged."""
    return tuple(max(0.0, min(1.0, channel)) for channel in light_rgb(data))


def srgb_to_linear(value):
    """One sRGB-encoded channel as linear (the inverse of linear_to_srgb)."""
    value = float(value)
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def _extract_light(obj, local_matrix, material_model='physical', colour_space='AS_IS') -> IRLight:
    """Mirror the legacy exporter's light mapping; values are local to the object's Transform.

    A light imported from X3D (it carries ``x3d_intensity``) is written without capping intensity at 1: the
    X3D 4.0 schema gives light intensity no upper limit, and its energy maps back to the value in the file. A
    light made in Blender keeps the [0, 1] cap: watts have no fixed X3D scale and this writer emits no
    attenuation, so a 1000 W point light (energy / 1.75 = 571) would white out the scene in a browser. The
    legacy X3D 3.x writer caps every light because the 3.x schemas limit intensity to [0, 1].
    ``shadows`` follows the light's shadow switch; ambientIntensity and shadowIntensity have no Blender
    setting and come from the custom properties the importer leaves on the light data.
    """
    data = obj.data
    light_type = {"POINT": "POINT", "SPOT": "SPOT", "SUN": "DIRECTIONAL"}.get(data.type, "DIRECTIONAL")
    intensity = light_intensity(data)
    if data.get(LIGHT_INTENSITY_PROPERTY) is None:
        intensity = min(intensity, 1.0)
    light = IRLight(
        name=obj.name,
        light_type=light_type,
        # the light's colour is read the way the Materials it lights are: sRGB values next to Materials (classic), linear
        # next to PhysicalMaterials (see light_colour and physical_light_colour)
        color=light_colour(data, colour_space) if material_model == 'classic' else physical_light_colour(data),
        intensity=intensity,
        ambient_intensity=_unit_interval(data.get(LIGHT_AMBIENT_INTENSITY_PROPERTY), 0.0),
        scoped=data.get(LIGHT_GLOBAL_PROPERTY) is not None and not data.get(LIGHT_GLOBAL_PROPERTY)
        and not data.get(LIGHT_SCOPE_LIT_PROPERTY, True),
        location=tuple(float(value) for value in local_matrix.to_translation()[:3]),
        direction=_direction_neg_z(local_matrix),
        shadows=bool(getattr(data, "use_shadow", False)),
        shadow_intensity=_unit_interval(data.get(LIGHT_SHADOW_INTENSITY_PROPERTY), None),
    )
    if light_type != "DIRECTIONAL":
        light.attenuation = light_attenuation(data)
    cutoff = float(getattr(data, "cutoff_distance", 0.0) or 0.0)
    radius = light_radius(data)
    if light_type == "POINT":
        light.radius = radius if radius is not None else (cutoff if cutoff > 0.0 else 100.0)
    elif light_type == "SPOT":
        if data.get(LIGHT_INTENSITY_PROPERTY) is not None:   # imported: the file's cone and radius
            light.beam_width, light.cut_off_angle = imported_spot_cone(data)
        else:
            light.beam_width = float(data.spot_size) * 0.37
            light.cut_off_angle = min(light.beam_width * 1.3, math.pi / 2.0)
        light.radius = radius if radius is not None else \
            ((cutoff * math.cos(light.beam_width)) if cutoff > 0.0 else 100.0)
    return light


def _world_color(world):
    """What the render shows behind the scene: the node-tree Background colour x strength when the world uses
    nodes and nothing is linked into it, else the viewport ``World.color``."""
    tree = getattr(world, "node_tree", None)
    if tree is not None and getattr(world, "use_nodes", True):
        for node in tree.nodes:
            if node.type != "BACKGROUND":
                continue
            color, strength = node.inputs.get("Color"), node.inputs.get("Strength")
            if color is None or color.is_linked or (strength is not None and strength.is_linked):
                break
            k = float(strength.default_value) if strength is not None else 1.0
            return tuple(float(c) * k for c in color.default_value[:3])
    return tuple(world.color[:3])


# Blender's default camera clip range, which the export leaves out (a Viewpoint without nearDistance and farDistance).
DEFAULT_CLIP_START = 0.1
DEFAULT_CLIP_END = 1000.0


def _clip_distances(data, distance_scale=1.0):
    """(nearDistance, farDistance) of a camera for the X3D 4.0 Viewpoint, each None while it is Blender's default.

    X_ITE 16.7.1 without a farDistance draws out to 1e5 (1e10 with a logarithmic depth buffer) at most from a
    navigation near distance of 0.125: a GeoViewpoint 2.5e7 m above a 6.4e6 m globe imported with its clip range
    (import_x3d.importGeoViewpoint_Matrix) came back from the export with none, and X_ITE drew a black frame."""
    near = far = None
    try:
        start, end = float(data.clip_start) * distance_scale, float(data.clip_end) * distance_scale
    except (AttributeError, TypeError, ValueError):
        return None, None
    if not math.isclose(start, DEFAULT_CLIP_START * distance_scale, rel_tol=1e-4) and start > 0.0:
        near = start
    if not math.isclose(end, DEFAULT_CLIP_END * distance_scale, rel_tol=1e-4) and end > 0.0:
        far = end
    if near is not None and far is not None and far <= near:
        return None, None
    return near, far


def ortho_extents(data, scene=None, distance_scale=1.0):
    """X3D OrthoViewpoint fieldOfView (minX, minY, maxX, maxY) of an orthographic Blender camera.

    ``ortho_scale`` spans the sensor-fit side of the render: the wider side under AUTO, the width under HORIZONTAL,
    the height under VERTICAL. The extents are centred: lens shift is not written (camera:shift_x/shift_y stay
    'dropped' in the mapping table and the loss receipt names them)."""
    scale = float(data.ortho_scale) * distance_scale
    width, height = render_size(scene) if scene is not None else (1.0, 1.0)
    width, height = float(width) or 1.0, float(height) or 1.0
    fit = getattr(data, "sensor_fit", "AUTO")
    horizontal = fit == "HORIZONTAL" or (fit == "AUTO" and width >= height)
    half_x, half_y = (scale / 2.0, scale / 2.0 * height / width) if horizontal else (scale / 2.0 * width / height,
                                                                                    scale / 2.0)
    return (-half_x, -half_y, half_x, half_y)


def _extract_viewpoint(obj, local_matrix, scene=None, distance_scale=1.0) -> IRViewpoint:
    """The description is the one the importer kept, or the camera's name when there is none. An orthographic camera
    becomes an X3D OrthoViewpoint (``ortho_extents``); a panoramic one is written as a perspective Viewpoint."""
    field_of_view = None
    ortho = None
    if obj.data.type == "ORTHO":
        ortho = ortho_extents(obj.data, scene, distance_scale)
    if obj.data.type == "PERSP":
        field_of_view = float(obj.data.angle)
        if scene is not None:
            # X3D measures fieldOfView across the smaller side of the view, Blender across the fitted side.
            field_of_view = x3d_field_of_view(field_of_view, obj.data.sensor_fit, *render_size(scene))
    description = obj.get(VIEWPOINT_DESCRIPTION_PROPERTY)
    near, far = _clip_distances(obj.data, distance_scale)
    return IRViewpoint(
        name=obj.name,
        description=description if isinstance(description, str) and description else obj.name,
        transform=_matrix_transform(local_matrix),
        field_of_view=field_of_view,
        near_distance=near,
        far_distance=far,
        ortho_extents=ortho,
    )


def bind_first(instances, camera_name) -> bool:
    """Move the instance whose subtree holds camera ``camera_name``'s Viewpoint to the front of its siblings, at every
    level, so that it is the first Viewpoint in the file: X3D binds the first Viewpoint it meets, and Blender's active
    camera (scene.camera) is the one a render or the viewport's camera view uses. Other siblings keep their order.
    Returns True when the camera is in ``instances`` (in place; nothing moves when it is absent or already first).

    Before (main 50a49d5) Viewpoints followed the outliner, so reordering it changed the camera a browser opened on
    (tests/test_metamorphic_bpy.py R3: 1 of 12 frozen scenes). The importer binds the first Viewpoint, so the active
    camera now survives a round trip."""
    for index, instance in enumerate(instances):
        if (instance.object_name == camera_name and instance.viewpoint is not None) or \
                bind_first(instance.children, camera_name):
            if index:
                instances.insert(0, instances.pop(index))
            return True
    return False


_STILL_REL, _STILL_ABS = 1e-6, 1e-7   # float32 noise, the same bound scene chaos calls float32-noise


def _close(a, b) -> bool:
    return all(math.isclose(x, y, rel_tol=_STILL_REL, abs_tol=_STILL_ABS) for x, y in zip(a, b))


def _moves_itself(obj) -> bool:
    """An action, NLA tracks, drivers, constraints or a rigid body: something can change this object's transform."""
    animation = getattr(obj, "animation_data", None)
    if animation is not None and (animation.action is not None or len(animation.drivers) or len(animation.nla_tracks)):
        return True
    return bool(len(getattr(obj, "constraints", ())) or getattr(obj, "rigid_body", None) is not None)


def _can_move(obj, exported_parent, use_hierarchy) -> bool:
    """The written transform can change. Without the hierarchy the world transform is written, so any ancestor
    counts. With it the transform relative to the exported parent is written: an ancestor between the two (one
    that is not exported) counts, and so does the exported parent through a bone or vertex parent."""
    seen = 0
    while obj is not None and seen < 100000:
        if _moves_itself(obj):
            return True
        if use_hierarchy and exported_parent is not None and obj.parent is exported_parent \
                and getattr(obj, "parent_type", "OBJECT") == "OBJECT":
            return False
        obj = obj.parent
        seen += 1
    return False


def _write_hanim_motions(scene, armatures, ir_scene, frame_step):
    """Give each humanoid whose armature moves an HAnimMotion of it (hanim_motion.py); return those armatures' names."""
    try:
        from .emit_x3d40 import _nmtoken
        from .hanim_motion import MotionSampler, motion_table
    except ImportError:  # pragma: no cover - standalone test fallback
        from emit_x3d40 import _nmtoken
        from hanim_motion import MotionSampler, motion_table
    *_, IRMotion, _IRSegment, _IRSite = _hanim_modules()
    fps = scene.render.fps / scene.render.fps_base
    sampled = MotionSampler(scene, frame_step).sample(armatures)
    humanoids = {humanoid.name: humanoid for humanoid in ir_scene.humanoids}
    tables: dict = {}            # armatures that share an action share its table: (joints, channels, values)
    frames, scaled_names, loops = 0, [], 0
    for armature in armatures:
        result, humanoid = sampled.get(armature.name), humanoids.get(armature.name)
        if result is None or humanoid is None:
            continue
        degrees, offsets, step, scaled, cyclic = result
        written = {joint.name: _nmtoken(joint.hanim_name or joint.name, "joint") for joint in humanoid.iter_joints()}
        names = [written[bone.name] for bone in armature.data.bones]
        key = (id(degrees), tuple(names))
        if key not in tables:
            tables[key] = motion_table(names, degrees, offsets)
            frames += len(degrees)
        joints, channels, values = tables[key]
        if not joints:           # it never leaves the rest pose
            continue
        action = armature.animation_data.action if armature.animation_data is not None else None
        # a motion of its own for each humanoid, never a USE: a browser that plays a motion joins it to one humanoid's
        # joints (X_ITE 16.9.3 moved 68 of 216 people that shared motions, all 216 with their own)
        humanoid.motions.append(IRMotion(name=action.name if action is not None else f"{armature.name}_motion", raw_values=values,
                                         fields={"loop": "true", "frameDuration": repr(round(step / fps, 7)),
                                                 "startFrame": "0", "endFrame": str(len(degrees) - 1),
                                                 "channels": channels, "joints": joints}))
        loops += cyclic
        if scaled > 1e-3:
            scaled_names.append(armature.name)
    written_count = sum(1 for armature in armatures if armature.name in humanoids and humanoids[armature.name].motions)
    if written_count:
        ir_scene.diagnostics.append(f"Armature animation: {written_count} HAnimMotion(s) from {len(tables)} sampled "
                                    f"movement(s), {frames} frames, rotation channels in degrees; {loops} loop on their own cycle.")
    if scaled_names:
        ir_scene.diagnostics.append("HAnimMotion has no scale channels; the bones' scaling was left out of: "
                                    + ", ".join(scaled_names[:8]) + ("..." if len(scaled_names) > 8 else "") + ".")
    return set(sampled)


def _own_cycle(obj, exported_parent, use_hierarchy):
    """The (action, first frame, length) of an object that only its own action moves, one marked cyclic, else None."""
    try:
        from .hanim_motion import cycle_of, plain_action
    except ImportError:  # pragma: no cover - standalone test fallback
        from hanim_motion import cycle_of, plain_action
    action = plain_action(obj)
    cycle = cycle_of(action)
    if cycle is None or len(obj.constraints) or obj.rigid_body is not None or obj.rotation_mode not in EULER_MODES:
        return None
    if obj.parent is not None and not (use_hierarchy and obj.parent is exported_parent and obj.parent_type == "OBJECT"):
        return None
    if any(abs(v) > 0.0 for v in (*obj.delta_location, *obj.delta_rotation_euler, *obj.delta_rotation_quaternion[1:])) \
            or any(v != 1.0 for v in obj.delta_scale):
        return None
    return (action, *cycle)


EULER_MODES = {"XYZ", "XZY", "YXZ", "YZX", "ZXY", "ZYX", "QUATERNION", "AXIS_ANGLE"}


def _sample_cycle(obj, own, scene, global_matrix, frame_step):
    """(keys, transforms) of one cycle of ``obj``'s action from the scene's first frame on, read off its F-curves."""
    import mathutils
    try:
        from .hanim_motion import slot_curves
    except ImportError:  # pragma: no cover - standalone test fallback
        from hanim_motion import slot_curves
    action, start, length = own
    curves = {(c.data_path, c.array_index): c for c in slot_curves(obj, action) if not c.mute}
    count = max(4, int(round(length / max(1, frame_step))))
    keys = [i / count for i in range(count + 1)]
    mode = obj.rotation_mode
    turn = {"QUATERNION": "rotation_quaternion", "AXIS_ANGLE": "rotation_axis_angle"}.get(mode, "rotation_euler")
    before = global_matrix if obj.parent is None and global_matrix is not None else mathutils.Matrix()
    if obj.parent is not None:
        before = obj.matrix_parent_inverse
    transforms = []
    for key in keys[:-1]:
        frame = start + (scene.frame_start + key * length - start) % length
        value = {prop: [curves[prop, i].evaluate(frame) if (prop, i) in curves else own_value
                        for i, own_value in enumerate(getattr(obj, prop))] for prop in ("location", turn, "scale")}
        if mode == "QUATERNION":
            rotation = mathutils.Quaternion(value[turn]).normalized()
        elif mode == "AXIS_ANGLE":
            rotation = mathutils.Quaternion(value[turn][1:], value[turn][0])
        else:
            rotation = mathutils.Euler(value[turn], mode).to_quaternion()
        transforms.append(_matrix_transform(before @ mathutils.Matrix.LocRotScale(
            mathutils.Vector(value["location"]), rotation, mathutils.Vector(value["scale"]))))
    return keys, transforms + transforms[:1]       # a cycle ends where it starts


# how far a dropped key may be from the line (or turn) between the keys that stay
_REDUCE_LENGTH, _REDUCE_ANGLE = 1e-4, math.radians(0.02)


def _turn_between(a, b):
    """The angle between rows of unit quaternions, from their distance: the arc cosine of a float32 dot product is
    already off by a twentieth of a degree for two equal ones."""
    import numpy as np
    gap = np.minimum(np.linalg.norm(a - b, axis=1), np.linalg.norm(a + b, axis=1))
    return 4.0 * np.arcsin(np.clip(gap / 2.0, 0.0, 1.0))


def _kept_keys(keys, values, turning):
    """The indices a linear interpolator needs (Ramer-Douglas-Peucker): the others lie on the line between their
    neighbours. Turns are compared as quaternions, and no two kept keys are more than a third of a circle apart."""
    import numpy as np
    keys, values = np.asarray(keys, dtype=float), np.asarray(values, dtype=float)
    if turning:
        half = values[:, 3:] / 2.0
        values = np.concatenate([np.cos(half), values[:, :3] * np.sin(half)], axis=1)
        sign = np.sign(np.einsum("ij,ij->i", values[1:], values[:-1]))
        values[1:] *= np.cumprod(np.where(sign == 0.0, 1.0, sign))[:, None]
        values /= np.linalg.norm(values, axis=1)[:, None]
        travelled = np.concatenate([[0.0], np.cumsum(_turn_between(values[1:], values[:-1]))])
    limit = _REDUCE_ANGLE if turning else _REDUCE_LENGTH * max(1.0, float(np.abs(values).max()) / 10.0)
    keep, pending = {0, len(keys) - 1}, [(0, len(keys) - 1)]
    while pending:
        first, last = pending.pop()
        if last - first < 2:
            continue
        inner = slice(first + 1, last)
        share = ((keys[inner] - keys[first]) / (keys[last] - keys[first]))[:, None]
        if turning:
            if travelled[last] - travelled[first] > 2.0 * math.pi / 3.0:
                middle = int(np.searchsorted(travelled, (travelled[first] + travelled[last]) / 2.0))
                middle = min(max(middle, first + 1), last - 1)
                keep.add(middle)
                pending += [(first, middle), (middle, last)]
                continue
            angle = math.acos(min(1.0, max(-1.0, float(values[first] @ values[last]))))
            if angle < 1e-6:
                guess = np.repeat(values[first][None], last - first - 1, axis=0)
            else:
                guess = (np.sin((1.0 - share) * angle) * values[first] + np.sin(share * angle) * values[last]) / math.sin(angle)
            off = _turn_between(guess, values[inner])
        else:
            off = np.linalg.norm(values[first] * (1.0 - share) + values[last] * share - values[inner], axis=1)
        worst = int(off.argmax())
        if off[worst] > limit:
            keep.add(first + 1 + worst)
            pending += [(first, first + 1 + worst), (first + 1 + worst, last)]
    return sorted(keep)


def _reduced(animation):
    """``animation`` as one IRAnimation per channel, each with only the keys its interpolator needs."""
    out = []
    for channel in ("translations", "rotations", "scales"):
        values = getattr(animation, channel)
        if values:
            kept = _kept_keys(animation.keys, values, channel == "rotations")
            out.append(replace(animation, keys=[animation.keys[i] for i in kept], translations=[], rotations=[], scales=[]))
            setattr(out[-1], channel, [values[i] for i in kept])
    return out


def _sample_animation(scene, objects_by_name, *, use_hierarchy, global_matrix, frame_step=1, armatures=(), reduce_keys=False):
    """Sample every exported object's local transform per frame.

    Returns (animations, cycle_interval). Objects whose transform never changes
    produce no animation. One that only its own cyclic action moves is sampled over
    exactly that cycle and loops on it (IRAnimation.cycle).
    """
    fps = scene.render.fps / scene.render.fps_base
    cycles = {}
    for name, (obj, parent) in objects_by_name.items():
        own = _own_cycle(obj, parent, use_hierarchy)
        if own is not None:
            cycles[name] = (own[2] / fps, *_sample_cycle(obj, own, scene, global_matrix, frame_step))
    looping = _moving_channels((name, keys, transforms, cycle) for name, (cycle, keys, transforms) in cycles.items())
    sampled, cycle_interval = _sample_timeline(
        scene, {name: pair for name, pair in objects_by_name.items() if name not in cycles}, fps=fps,
        use_hierarchy=use_hierarchy, global_matrix=global_matrix, frame_step=frame_step, armatures=armatures)
    animations = sampled + looping
    if reduce_keys:
        animations = [part for animation in animations for part in _reduced(animation)]
    return animations, cycle_interval


def _moving_channels(samples):
    """An IRAnimation for each (name, keys, transforms, cycle) that moves, holding the channels that do."""
    animations = []
    for name, keys, transforms, cycle in samples:
        first = transforms[0]
        # within float32 noise is still: matrix_world @ inverse rounds differently each frame, so an exact != called
        # every child of a moving parent "moving"
        moving = any(not _close(t.translation, first.translation) for t in transforms)
        rotating = any(not _close(t.rotation_axis_angle, first.rotation_axis_angle) for t in transforms)
        scaling = any(not _close(t.scale, first.scale) for t in transforms)
        if not (moving or rotating or scaling):
            continue
        animations.append(
            IRAnimation(
                target=name,
                keys=keys,
                translations=[t.translation for t in transforms] if moving else [],
                rotations=[t.rotation_axis_angle for t in transforms] if rotating else [],
                scales=[t.scale for t in transforms] if scaling else [],
                cycle=cycle,
            )
        )
    return animations


def _sample_timeline(scene, objects_by_name, *, fps, use_hierarchy, global_matrix, frame_step, armatures):
    """The objects and armatures that follow the scene's timeline: (animations, cycle interval)."""
    frame_start, frame_end = scene.frame_start, scene.frame_end
    if frame_end <= frame_start:
        return [], None
    current = scene.frame_current
    step = max(1, int(frame_step))
    limit = budget.export_sample_limit()
    if (frame_end - frame_start) // step + 1 > limit:
        # a round trip made 48 keys into 1,048,574 (chaos round 2.7.3): the import fits the timeline to cycleInterval
        wider = -(-(frame_end - frame_start) // (limit - 1))
        logger.warning("The timeline has %d frames; sampling every %d frames to stay within %d samples (set %s)",
                       frame_end - frame_start + 1, wider, limit, budget.MAX_EXPORT_SAMPLES_ENV)
        step = max(step, wider)
    frames = list(range(frame_start, frame_end + 1, step))
    if frames[-1] != frame_end:
        frames.append(frame_end)
    # Only an object that can move is sampled: 2.9.0 sampled every object at every frame and inverted the parent's
    # world matrix once per child per frame, so a 67 KB level with 5 interpolators exported as 45.5 MB with 497
    # interpolators in 49 s, and eight real scenes gave no export in 60 s (receipt-to-rule weekly run, 28 Nov 2026).
    candidates = {name: pair for name, pair in objects_by_name.items() if _can_move(pair[0], pair[1], use_hierarchy)}
    samples: dict[str, list] = {name: [] for name in candidates}
    try:
        for frame in frames:
            scene.frame_set(frame)
            inverses = {}   # one inverse per parent per frame
            for name, (obj, parent) in candidates.items():
                matrix = obj.matrix_world
                if use_hierarchy and parent is not None:
                    inverse = inverses.get(parent.name)
                    if inverse is None:
                        inverse = inverses[parent.name] = inverted64(parent.matrix_world, parent.name)
                    matrix = inverse @ matrix
                elif global_matrix is not None:
                    matrix = global_matrix @ matrix
                samples[name].append(_matrix_transform(matrix))
        span = float(frame_end - frame_start)
        keys = [(frame - frame_start) / span for frame in frames]
        joint_animations = _sample_joint_animation(scene, list(armatures), frames, keys) if armatures else []
    finally:
        scene.frame_set(current)

    return joint_animations + _moving_channels((name, keys, transforms, None) for name, transforms in samples.items()), span / fps


def _animated_by(obj) -> str | None:
    """What moves an object, if anything: its own action, a driver, or its shape keys (keyed or driven)."""
    animation = getattr(obj, "animation_data", None)
    if animation is not None and animation.action is not None:
        return "action"
    if animation is not None and len(animation.drivers):
        return "drivers"
    key = getattr(getattr(obj, "data", None), "shape_keys", None)
    key_animation = getattr(key, "animation_data", None)
    if key_animation is not None and (key_animation.action is not None or len(key_animation.drivers)):
        return "shape keys"
    return None


def _action_fcurves(action):
    """The F-curves of an action: ``fcurves`` before Blender 5, the first layered-action channel bag after."""
    fcurves = getattr(action, "fcurves", None)
    if fcurves is not None and len(fcurves):
        return fcurves
    try:
        return action.layers[0].strips[0].channelbag(action.slots[0]).fcurves
    except Exception:
        return fcurves if fcurves is not None else []


def _sample_shape_key_morphs(scene, depsgraph, sources, geometries_by_key, *, frame_step=1):
    """Sample the shape-key animation of each mesh into ``morph_keys`` / ``morph_states`` on its geometries.

    ``sources`` maps a geometry key to the mesh object that owns it. Samples sit at the shape-key keyframes
    (the interpolator is linear between them, so those are exact for LINEAR keyframes); when any keyframe
    uses another interpolation every ``frame_step`` frame is sampled too. A mesh whose evaluated vertex count
    differs from its data (a modifier changed the topology) is skipped. Returns the cycle interval in seconds
    when a morph was written, else None.
    """
    import bpy

    frame_start, frame_end = scene.frame_start, scene.frame_end
    if frame_end <= frame_start or not sources:
        return None
    fps = scene.render.fps / scene.render.fps_base
    span = float(frame_end - frame_start)
    current_frame, current_sub = scene.frame_current, scene.frame_subframe
    written = False
    try:
        for geometry_key, obj in sources.items():
            key = obj.data.shape_keys
            animation = key.animation_data if key is not None else None
            action = animation.action if animation is not None else None
            driven = animation is not None and len(animation.drivers) > 0
            if action is None and not driven:
                continue
            frames = {float(frame_start), float(frame_end)}
            linear = not driven               # a driver can follow anything: sample every frame_step frame
            for fcurve in (_action_fcurves(action) if action is not None else ()):
                if not fcurve.data_path.endswith(".value"):
                    continue
                for point in fcurve.keyframe_points:
                    frame = float(point.co[0])
                    if frame_start <= frame <= frame_end:
                        frames.add(frame)
                    linear = linear and point.interpolation == "LINEAR"
            if not linear:
                frames.update(float(f) for f in range(frame_start, frame_end + 1, max(1, int(frame_step))))
            frames = sorted(frames)
            vertex_count = len(obj.data.vertices)
            samples = []
            for frame in frames:
                whole = math.floor(frame)
                scene.frame_set(whole, subframe=frame - whole)
                evaluated = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
                mesh = evaluated.to_mesh()
                try:
                    if len(mesh.vertices) != vertex_count:
                        samples = None
                        break
                    samples.append([tuple(float(c) for c in v.co[:3]) for v in mesh.vertices])
                finally:
                    evaluated.to_mesh_clear()
            if not samples or all(state == samples[0] for state in samples):
                continue
            keys = [(frame - frame_start) / span for frame in frames]
            for geometry in geometries_by_key.get(geometry_key, []):
                if geometry.is_lines or geometry.is_points or geometry.skin_coord_def or not geometry.orig_vertex_index:
                    continue
                geometry.morph_keys = keys
                geometry.morph_states = [[state[i] for i in geometry.orig_vertex_index] for state in samples]
                written = True
    finally:
        scene.frame_set(current_frame, subframe=current_sub)
    return span / fps if written else None


def _bake_node_colors(exported, held_only, skinned_names, is_evaluated, *, depsgraph, mode, size, use_instances, diagnostics):
    """Bake the node colours of everything the export writes (bake.NodeBaker), before any of it is read."""
    from . import bake
    baker = bake.NodeBaker(mode=mode, size=size, analyze=_analyzed_material, diagnostics=diagnostics)
    pending, seen = [obj for obj in exported if obj.name not in held_only], set()
    instanced = []
    for obj in pending:              # grows while it runs: the members of the collections that are instanced
        if obj.name in seen:
            continue
        seen.add(obj.name)
        if obj.type == "EMPTY" and obj.instance_type == "COLLECTION" and obj.instance_collection is not None:
            pending.extend(obj.instance_collection.all_objects)
        elif obj.type in MESH_LIKE_TYPES and text_for_object(obj) is None:
            baker.bake_object(obj, depsgraph, evaluated=obj.name not in skinned_names and is_evaluated(obj))
            if use_instances and obj.type == "MESH" and any(m.type in {"NODES", "PARTICLE_SYSTEM"} for m in obj.modifiers):
                instanced.append(obj)
    if instanced and depsgraph is not None:
        # the same walk, and the same keys, as geometry_instances: the first instance of each mesh stands for all
        keys, copies = {}, []
        for item in depsgraph.object_instances:
            if not item.is_instance or item.parent is None or item.parent.original not in instanced:
                continue
            source = item.object
            if source.type != "MESH" or source.data is None:
                continue
            mine = keys.setdefault(item.parent.original.name, {})
            pointer = source.data.as_pointer()
            if pointer not in mine:
                mine[pointer] = f"{item.parent.original.name}.instance{len(mine)}"
                copied = baker.copy_instance(source, depsgraph)
                if copied is not None:
                    copies.append((mine[pointer], *copied, item.matrix_world.copy()))
        for key, mesh, slots, matrix in copies:
            baker.bake_instance(key, mesh, slots, matrix)
    baker.report()
    return baker


def _read_volumes(objects, diagnostics):
    """{object name: (offset, VolumeData XML, report)} for every object that evaluates to a density.

    Read before anything else is: reading a grid evaluates a small tree of its own, which rebuilds Blender's evaluated
    data and would leave a mesh or object the export already holds pointing at freed memory."""
    bridge = _volume_bridge()
    if not bridge.ready():
        return {}
    pending, by_key, found = list(objects), {}, {}
    seen = {obj.name_full for obj in pending}
    for obj in pending:
        if obj.type == "EMPTY" and obj.instance_collection is not None:
            inside = [o for o in obj.instance_collection.all_objects if o.name_full not in seen]
            seen |= {o.name_full for o in inside}
            pending.extend(inside)
            continue
        if obj.type not in bridge.KINDS:
            continue
        key = bridge.shared_key(obj)
        if key not in by_key:
            try:
                by_key[key] = bridge.describe(obj, diagnostics, {f[2]["def"] for f in by_key.values() if f})
            except (bridge.core.VolumeError, RuntimeError) as exc:
                diagnostics.append(f"Volume {obj.name!r} was not written: {exc}.")
                by_key[key] = None
        if by_key[key] is not None:
            found[obj.name_full] = by_key[key]
    return found


def extract_scene(
    scene,
    *,
    view_layer=None,
    depsgraph=None,
    global_matrix=None,
    use_selection: bool = True,
    use_active_collection: bool = False,
    use_visible: bool = False,
    use_hierarchy: bool = True,
    use_mesh_modifiers: bool = False,
    use_triangulate: bool = False,
    use_normals: bool = False,
    use_animation: bool = False,
    animation_step: int = 1,
    use_renderable: bool = False,
    armature_animation: str = "INTERPOLATORS",
    use_key_reduction: bool = False,
    node_colors: str = "OFF",
    bake_size: int = 1024,
    use_bake_sky: bool = False,
    cleanup: list | None = None,
    metadata: dict | None = None,
    material_model: str | None = None,
    colour_space: str = 'AS_IS',
) -> IRScene:
    """Build the scene IR used by the X3D 4.0 emitter.

    With ``use_hierarchy`` every exported object becomes a Transform whose
    matrix is relative to its exported parent; otherwise objects are written
    flat with world matrices. Meshes, curves, surfaces and text become
    IndexedFaceSets; lights and cameras become X3D lights and Viewpoints.

    ``node_colors`` (IMAGE or COLOR) and ``use_bake_sky`` bake what only nodes can say (bake.py); the pictures live in
    this file until the caller has written them, and then runs the functions added to ``cleanup``.
    """

    metadata = metadata or {}
    meta = IRMetadata(
        creator=metadata.get("creator"),
        title=metadata.get("title"),
        description=metadata.get("description"),
        keywords=metadata.get("keywords"),
        reference=metadata.get("reference"),
        license=metadata.get("license"),
        filename=metadata.get("filename"),
        entries=scene_head_meta(scene),
    )

    ir_scene = IRScene(name=scene.name, metadata=meta)
    ir_scene.carried_root = carried_of(scene)
    ir_scene.carried_routes = carried_of(scene, CARRIED_ROUTES_PROPERTY)
    ir_scene.material_model = resolve_material_model(material_model, scene)
    ir_scene.material_model_forced = str(material_model or "").strip().lower() in MATERIAL_MODELS
    ir_scene.headlight = scene_headlight(scene)
    # An imported Background keeps its gradient; otherwise the world's colour becomes a plain one.
    ir_scene.background = scene_background(scene)
    ir_scene.fog = scene_fog(scene)
    ir_scene.metadata_hosts = scene_metadata_hosts(scene)
    world = getattr(scene, "world", None)
    if ir_scene.background is None and world is not None and getattr(world, "color", None) is not None:
        ir_scene.background_color = tuple(max(0.0, min(1.0, float(channel))) for channel in _world_color(world)[:3])
    cleanup = cleanup if cleanup is not None else []
    if ir_scene.background is None and world is not None and use_bake_sky:
        from . import bake
        if bake.sky_needs_bake(world):
            baked_sky, pictures = bake.bake_sky(scene, size=bake_size, global_matrix=global_matrix,
                                                diagnostics=ir_scene.diagnostics)
            cleanup.append(lambda: [bake.discard_picture(picture) for picture in pictures])
            ir_scene.background = baked_sky

    exported = list(
        _iter_export_objects(
            scene,
            view_layer,
            use_selection=use_selection,
            use_visible=use_visible,
            use_active_collection=use_active_collection,
        )
    )
    # Renderable Only: an object hidden from renders (a helper, a boolean cutter, a stand-in) is left out; one that a
    # written object hangs from stays as a bare Transform, so its children keep their place
    held_only: set[str] = set()
    if use_renderable:
        rendered = _rendered_objects(scene, view_layer)
        wired = _behaviour_objects(scene, exported)
        hidden = {obj.name for obj in exported if obj.name not in wired and is_render_hidden(obj, rendered)}
        if hidden:
            for obj in exported:
                parent = obj.parent if obj.name not in hidden else None
                while parent is not None and use_hierarchy:
                    if parent.name in hidden:
                        held_only.add(parent.name)
                    parent = parent.parent
            left_out = sorted(hidden - held_only)
            exported = [obj for obj in exported if obj.name not in hidden or obj.name in held_only]
            shown = ", ".join(left_out[:8]) + (f" and {len(left_out) - 8} more" if len(left_out) > 8 else "")
            if left_out:
                ir_scene.diagnostics.append(f"Left out {len(left_out)} object(s) hidden from renders: {shown}.")
            if held_only:
                ir_scene.diagnostics.append(f"Hidden from renders, written as a bare Transform for their children: "
                                            f"{', '.join(sorted(held_only))}.")
            ir_scene.render_hidden = left_out + sorted(held_only)
    volumes = _read_volumes(exported, ir_scene.diagnostics)
    if volumes and depsgraph is not None:
        depsgraph.update()
    # the rigid body world's helpers and constraint empties are written as physics, not as Transforms
    if not scene.get(RIGID_WORLD_PROPERTY):    # (a legacy-imported world keeps the batch 6/7 writer, see below)
        # the import's hidden wire stand-ins for a body (x3d_collidable_only) are written in the RigidBody, not as Transforms
        physics_scope = [obj for obj in exported if not physics_export.is_helper(obj)]     # what physics_export may write
        exported = [obj for obj in physics_scope if not obj.get("x3d_collidable_only")]
    else:
        physics_scope = exported
    exported_names = {obj.name for obj in exported}
    # Objects imported from an Inline are represented by their placeholder empty's Inline node.
    inline_children = [obj for obj in exported if (root := inline_root(obj)) is not None and root.name in exported_names]
    if inline_children:
        exported = [obj for obj in exported if obj not in inline_children]
        exported_names = {obj.name for obj in exported}
        ir_scene.diagnostics.append(
            f"{len(inline_children)} object(s) imported from Inline assets are referenced by Inline rather than re-exported."
        )

    def exported_parent(obj):
        parent = obj.parent
        while parent is not None and parent.name not in exported_names:
            parent = parent.parent
        return parent

    source_keys: dict[str, str] = {}
    material_names: set[str] = set()
    geometries_by_key: dict[str, list[IRMeshGeometry]] = {}
    morph_sources: dict[str, object] = {}
    skipped_types: dict[str, int] = {}
    objects_by_name: dict[str, tuple] = {}
    armatures = [obj for obj in exported if obj.type == "ARMATURE"]
    skinned_by_armature = {armature.name: _skinned_meshes(armature, [obj for obj in exported if obj.name not in held_only])
                           for armature in armatures}
    skinned_names = {mesh.name for meshes in skinned_by_armature.values() for mesh in meshes}
    hanim_part_names = {part.name for armature in armatures for part in hanim_part_objects(armature, exported, skinned_names)}

    def is_shape_key_morph(obj):
        """A mesh whose only "modifier" is an animated shape key is written as its Basis plus a CoordinateInterpolator
        (see _sample_shape_key_morphs) instead of the pose at the current frame."""
        key_animation = getattr(getattr(obj.data, "shape_keys", None), "animation_data", None) if obj.type == "MESH" else None
        # keyed or driven: a shape key moved only by a driver has no action but is animated all the same (crossing census)
        return bool(use_animation and key_animation is not None and not obj.modifiers
                    and (key_animation.action is not None or len(key_animation.drivers)))

    def is_evaluated(obj):
        """Its mesh is read from the depsgraph: not a mesh, or one with modifiers to apply."""
        return obj.type != "MESH" or bool(use_mesh_modifiers and depsgraph is not None and not is_shape_key_morph(obj)
                                          and obj.is_modified(scene, "PREVIEW"))

    baker = None
    if node_colors in {"IMAGE", "COLOR"}:
        baker = _bake_node_colors(exported, held_only, skinned_names, is_evaluated, depsgraph=depsgraph, mode=node_colors,
                                  size=bake_size, use_instances=use_mesh_modifiers, diagnostics=ir_scene.diagnostics)
        cleanup.append(baker.cleanup)
        if view_layer is not None:
            view_layer.update()       # the copies came and went: the depsgraph is read again below

    def register_material(material):
        if material is None:
            return None
        if material.name not in material_names:
            analyzed = _analyzed_material(material)
            if analyzed:
                ir_scene.materials.append(analyzed)
                material_names.add(material.name)
        return material.name

    def baked_shapes(obj, baked, shape_key_morph):
        """The shapes of a mesh whose node colours were baked: read from the baked copy (bake.BakedMesh)."""
        source_key = f"{obj.type}:{baked.key}"
        source_keys.setdefault(source_key, obj.name)
        if shape_key_morph:
            morph_sources.setdefault(baked.key, obj)
        geometries = geometries_by_key.get(baked.key)
        if geometries is None:
            geometries = extract_baked(baked, recorded_solid=obj.data.get(SOLID_PROPERTY) if obj.type == "MESH" else None)
        return source_key, [IRShape(geometry_name=geometry.name, material_name=register_material(
            baked.slots[geometry.material_slot].material if geometry.material_slot < len(baked.slots) else None))
            for geometry in geometries]

    def extract_baked(baked, recorded_solid=None):
        if use_triangulate:
            baked.mesh.calc_loop_triangles()
        geometries = extract_mesh_geometries(baked.mesh, name=baked.key, material_slots=baked.slots,
                                             use_triangulate=use_triangulate, use_normals=use_normals,
                                             recorded_solid=recorded_solid, color_slots=baked.color_slots)
        mark_triangle_sets(geometries, baked.mesh, use_triangulate)
        geometries_by_key[baked.key] = geometries
        ir_scene.geometries.extend(geometries)
        return geometries

    def mesh_shapes(obj):
        """Return the IRShape list for a mesh-like object, extracting geometry on first sight."""
        shape_key_morph = is_shape_key_morph(obj)
        baked = baker.for_object(obj) if baker is not None else None
        if baked is not None:
            return baked_shapes(obj, baked, shape_key_morph)
        needs_eval = is_evaluated(obj)
        geometry_key = obj.name if needs_eval else obj.data.name
        source_key = f"{obj.type}:{geometry_key}"
        source_keys.setdefault(source_key, obj.name)

        text = text_for_object(obj)
        if text is not None:
            material = next((slot.material for slot in obj.material_slots if slot.material is not None), None)
            register_material(material)
            return source_key, [IRShape(material_name=material.name if material else None, geometry_hint="Text", text=text)]

        primitive = primitive_for_mesh(obj.data) if obj.type == "MESH" and not needs_eval else None
        if primitive is not None:
            slots = obj.material_slots
            material = next((slot.material for slot in slots if slot.material is not None), None) if slots else None
            if material and material.name not in material_names:
                analyzed = _analyzed_material(material)
                if analyzed:
                    ir_scene.materials.append(analyzed)
                    material_names.add(material.name)
            # the file's own solid (kept with the primitive) or, as before, the material's culling
            primitive["fields"]["solid"] = bool(primitive["fields"].get("solid", False)) or (
                bool(getattr(material, "use_backface_culling", False)) if material else False)
            primitive["mesh"] = obj.data.name
            return source_key, [IRShape(material_name=material.name if material else None,
                                        geometry_hint=primitive["node"], primitive=primitive)]

        # An evaluated mesh takes its materials from the evaluated object: geometry nodes can assign materials (Set
        # Material) on an object whose own slots are empty, and only the evaluated object's slots hold them. For other
        # modifiers the evaluated slots are the object's own, object-linked materials included.
        material_slots = obj.material_slots
        if needs_eval and depsgraph is not None and obj.type == "MESH":
            material_slots = obj.evaluated_get(depsgraph).material_slots

        geometries = geometries_by_key.get(geometry_key)
        if shape_key_morph and not needs_eval:
            morph_sources.setdefault(geometry_key, obj)
        if geometries is None:
            mesh = None
            owner = obj
            try:
                if needs_eval:
                    owner = obj.evaluated_get(depsgraph) if depsgraph is not None else obj
                    try:
                        mesh = owner.to_mesh(preserve_all_data_layers=True, depsgraph=depsgraph)
                    except TypeError:
                        mesh = owner.to_mesh()
                else:
                    mesh = obj.data
                if mesh is not None:
                    if use_triangulate and hasattr(mesh, "calc_loop_triangles"):
                        mesh.calc_loop_triangles()
                    geometries = extract_mesh_geometries(
                        mesh,
                        name=geometry_key,
                        material_slots=material_slots,
                        use_triangulate=use_triangulate,
                        use_normals=use_normals,
                        recorded_solid=obj.data.get(SOLID_PROPERTY) if obj.type == "MESH" else None,
                    )
                    mark_triangle_sets(geometries, obj.data, use_triangulate)   # a curve's data names a LineSet
                else:
                    geometries = []
            finally:
                if needs_eval and mesh is not None:
                    owner.to_mesh_clear()
            geometries_by_key[geometry_key] = geometries
            ir_scene.geometries.extend(geometries)

        shapes: list[IRShape] = []
        slots = material_slots
        for geometry in geometries:
            material = None
            if slots and geometry.material_slot < len(slots):
                material = slots[geometry.material_slot].material
            material_name = material.name if material else None
            if material and material.name not in material_names:
                analyzed = _analyzed_material(material)
                if analyzed:
                    ir_scene.materials.append(analyzed)
                    material_names.add(material.name)
            shapes.append(IRShape(geometry_name=geometry.name, material_name=material_name))
        return source_key, shapes

    content_frame = asset_frame(global_matrix)
    glb_objects: set[str] = set()
    try:
        distance_scale = float(global_matrix.median_scale) if global_matrix is not None else 1.0
    except (AttributeError, TypeError, ValueError):
        distance_scale = 1.0

    def collection_instance(collection):
        """Extract a collection's mesh-like objects once, in the collection's frame; return its name."""
        from mathutils import Matrix
        name = collection.name
        if name in ir_scene.collections:
            return name
        ir_scene.collections[name] = members = []        # registered first: a collection that instances itself ends
        offset = Matrix.Translation(-collection.instance_offset)
        for member in collection.all_objects:
            if member.type not in MESH_LIKE_TYPES or member.name in skinned_names or is_lod_hidden(member):
                continue
            if use_renderable and is_render_hidden(member):      # its own camera icon: the library may be out of the scene
                continue
            built = build_instance(member, None, local_override=offset @ static_world_matrix(member),
                                   name_prefix=f"{name}.")
            if built is not None:
                members.append(built)
        return name

    instance_shapes: dict[str, list[IRShape]] = {}
    worn_skins: dict = {}

    def geometry_instances(obj, name_prefix):
        """Child instances for what ``obj``'s modifiers instance (Geometry Nodes Instance on Points, ...).

        The evaluated mesh of such an object has no faces: the instances are separate entries of the depsgraph,
        each an evaluated object valid only while the iteration is on it, so its geometry is extracted there. Each
        distinct instanced mesh is written once (keyed by its data) and USE'd by the other instances."""
        from types import SimpleNamespace
        world_inverse = inverted64(obj.matrix_world, obj.name)
        keys: dict[int, str] = {}
        children: list[IRInstance] = []
        skipped = 0
        for item in depsgraph.object_instances:
            if not item.is_instance or item.parent is None or item.parent.original != obj:
                continue
            source = item.object
            if source.type != "MESH" or source.data is None:
                skipped += 1
                continue
            pointer = source.data.as_pointer()
            key = keys.get(pointer)
            if key is None:
                key = keys[pointer] = f"{name_prefix}{obj.name}.instance{len(keys)}"
                baked = baker.for_instance(key[len(name_prefix):]) if baker is not None else None
                if baked is not None:
                    instance_shapes[key] = [
                        IRShape(geometry_name=geometry.name,
                                material_name=register_material(baked.slots[geometry.material_slot].material))
                        for geometry in geometries_by_key.get(key) or extract_baked(baked)]
            if key not in instance_shapes:
                mesh = source.data
                slots = list(source.material_slots) or [SimpleNamespace(material=m) for m in mesh.materials]
                if use_triangulate and hasattr(mesh, "calc_loop_triangles"):
                    mesh.calc_loop_triangles()
                geometries = extract_mesh_geometries(mesh, name=key, material_slots=slots,
                                                     use_triangulate=use_triangulate, use_normals=use_normals)
                mark_triangle_sets(geometries, mesh, use_triangulate)
                geometries_by_key[key] = geometries
                ir_scene.geometries.extend(geometries)
                shapes = []
                for geometry in geometries:
                    material = slots[geometry.material_slot].material if geometry.material_slot < len(slots) else None
                    shapes.append(IRShape(geometry_name=geometry.name, material_name=register_material(material)))
                instance_shapes[key] = shapes
            shapes = instance_shapes[key]
            child = IRInstance(
                source_key=f"INSTANCE:{key}",
                object_name=f"{name_prefix}{obj.name}.instance{len(children)}",
                object_type="MESH",
                transform=_matrix_transform(world_inverse @ item.matrix_world.copy()),
                shapes=list(shapes),
                cast_shadow=bool(getattr(obj, "visible_shadow", True)),
            )
            if shapes:
                child.geometry_name, child.material_name = shapes[0].geometry_name, shapes[0].material_name
            else:
                child.no_faces = True
            children.append(child)
        if skipped:
            ir_scene.diagnostics.append(f"Object {obj.name!r}: {skipped} instance(s) of non-mesh data were not written.")
        return children

    def write_volume(obj, instance, local_matrix):
        """The object's density, if it has one, as VolumeData among the carried nodes of its Transform. True if written."""
        found = volumes.get(obj.name_full)
        if found is None:
            return False
        offset, xml, _report = found
        # X3D centres a volume on its node's origin; the grid's own offset goes into this Transform when nothing else is in it
        alone = not instance.shapes and not instance.children and not instance.carried and not list(obj.children)
        if alone:
            instance.transform = _matrix_transform(local_matrix @ offset)
            instance.carried = [xml]
        elif offset == offset.__class__():
            instance.carried = [*instance.carried, xml]
        else:
            instance.children.append(IRInstance(source_key=f"VOLUME:{instance.object_name}", object_name=f"{instance.object_name}.volume",
                                                object_type="VOLUME", transform=_matrix_transform(offset), carried=[xml]))
        return True

    def build_instance(obj, parent, local_override=None, name_prefix=""):
        if local_override is not None:
            local_matrix = local_override
        elif use_hierarchy and parent is not None:
            local_matrix = inverted64(parent.matrix_world, parent.name) @ obj.matrix_world
            if parent.get(INLINE_URL_PROPERTY):
                # the parent's Transform includes the asset frame; take it back out
                local_matrix = content_frame.inverted() @ local_matrix
        else:
            local_matrix = (global_matrix @ obj.matrix_world) if global_matrix is not None else obj.matrix_world
        if obj.type == "EMPTY" and obj.get(INLINE_URL_PROPERTY):
            # the import may have moved an extreme scale onto the loaded content (matrix_safety); the Inline's
            # Transform gets it back, since that content is not written
            local_matrix = local_matrix @ scale_to_children_matrix(obj) @ content_frame

        instance = IRInstance(
            source_key=f"{obj.type}:{obj.name}",
            object_name=name_prefix + obj.name,
            object_type=obj.type,
            transform=_matrix_transform(local_matrix),
        )
        instance.transform_metadata = object_metadata(obj.get(TRANSFORM_METADATA_PROPERTY))
        # only what the import hid (a Switch choice, visible="false") is written invisible; hide_render on any other object is a Blender-side
        # choice that does not reach the children, while visible="false" would hide the whole subtree
        instance.visible = not (bool(getattr(obj, "hide_render", False)) and (
            (obj.get(SWITCH_HIDDEN_PROPERTY) is not None and not regrouped(obj, "Switch"))
            or obj.get(VISIBLE_FALSE_PROPERTY) is not None))
        instance.group_chain = group_chain(obj)
        if not name_prefix:
            x3d_matrix = (global_matrix @ obj.matrix_world) if global_matrix is not None else obj.matrix_world
            instance.rigid_body = rigid_body_of(obj, x3d_matrix, use_hierarchy and parent is not None,
                                                ir_scene.diagnostics)
            instance.rigid_joint = rigid_joint_of(obj, global_matrix) if not list(obj.children) else None
            instance.carried = carried_of(obj)
            instance.cad = cad_of(obj)
            if instance.cad is not None or (parent is not None and cad_of(parent) is not None):
                instance.transform.translation = snap_float32_residue(instance.transform.translation)
            if instance.rigid_body is not None and ir_scene.rigid_world is None:
                ir_scene.rigid_world = rigid_world_of(scene, global_matrix)
            objects_by_name[obj.name] = (obj, parent if use_hierarchy else None)
            instance.interaction = read_interaction(obj, ir_scene.diagnostics)

        if obj.name in skinned_names:
            # Written as HAnim skin under its armature instead of a plain Shape.
            objects_by_name.pop(obj.name, None)
            return None
        if obj.name in hanim_part_names and local_override is None:
            # Written inside its armature's HAnimHumanoid (a segment Shape or an HAnimSite), not as a plain Transform.
            objects_by_name.pop(obj.name, None)
            return None

        if obj.name in held_only and not name_prefix:
            # hidden from renders: its Transform holds its children, no more
            instance.object_type, instance.source_key = "EMPTY", f"EMPTY:{obj.name}"
            ir_scene.object_names.append(obj.name)
        elif obj.type == "ARMATURE":
            humanoid, skin_geometries = extract_humanoid(
                obj,
                skinned_by_armature.get(obj.name, []),
                local_matrix=local_matrix,
                material_sink=register_material,
                use_triangulate=use_triangulate,
                diagnostics=ir_scene.diagnostics,
                baker=baker,
                worn=worn_skins,
            )
            ir_scene.geometries.extend(skin_geometries)

            def build_part(part, matrix):
                built = build_instance(part, None, local_override=matrix)
                objects_by_name.pop(part.name, None)
                return built
            attach_hanim_parts(humanoid, obj, hanim_part_objects(obj, exported, skinned_names), build_part,
                               ir_scene.diagnostics)
            ir_scene.humanoids.append(humanoid)
            ir_scene.object_names.append(obj.name)
            objects_by_name.pop(obj.name, None)
            instance.humanoid_name = humanoid.name
        elif is_splat_mesh(obj) or is_native_splat_object(obj):
            splats_name = obj.data.name
            if splats_name not in {splats.name for splats in ir_scene.splats}:
                reader = extract_native_splats if obj.type == "POINTCLOUD" else extract_splats
                new_splats = reader(obj.data, name=splats_name)
                if obj.get(SPLAT_GLB_PROPERTY) or obj.data.get(SPLAT_GLB_PROPERTY):
                    # written as a KHR_gaussian_splatting glb beside the file and referenced by Inline: the Inline's
                    # Transform carries the asset frame, like an imported Inline's does
                    if splats_to_gltf_frame(new_splats, global_matrix):
                        ir_scene.diagnostics.append(
                            f"Splats {splats_name!r}: spherical harmonics above degree 0 are not written to the glb "
                            "(view-dependent colour is lost; the X3D 4.1 GaussianSplats node keeps it).")
                    new_splats.glb_name = f"{_safe_key(splats_name)}.splats.glb"
                    glb_objects.add(splats_name)
                ir_scene.splats.append(new_splats)
            if splats_name in glb_objects:
                instance.transform = _matrix_transform(local_matrix @ content_frame)
            instance.source_key = f"SPLATS:{splats_name}"
            instance.splats_name = splats_name
            ir_scene.object_names.append(obj.name)
        elif obj.type in MESH_LIKE_TYPES:
            source_key, shapes = mesh_shapes(obj)
            instance.source_key = source_key
            instance.shapes = shapes
            instance.cast_shadow = bool(getattr(obj, "visible_shadow", True))
            instance.metadata = object_metadata(obj.get(METADATA_PROPERTY))
            instance.line_width = _line_width(obj)
            instance.point_properties = _point_properties(obj)
            # Geometry Nodes (and particle) instances; vertex/face instancing instances child objects, which are
            # written as objects of their own
            # (only for meshes: a curve, surface or text object's own evaluated mesh is listed as an instance of it, and
            # that mesh is already written above)
            if (use_mesh_modifiers and depsgraph is not None and obj.type == "MESH"
                    and getattr(obj, "instance_type", "NONE") not in {"VERTS", "FACES"}):
                instance.children.extend(geometry_instances(obj, name_prefix))
            if shapes:
                instance.geometry_name = shapes[0].geometry_name
                instance.material_name = shapes[0].material_name
            else:
                instance.no_faces = True
                if not write_volume(obj, instance, local_matrix) and not instance.children:
                    ir_scene.diagnostics.append(f"Object {obj.name!r} has no exportable faces.")
            if shapes:
                write_volume(obj, instance, local_matrix)
            ir_scene.object_names.append(obj.name)
        elif obj.type == "LIGHT":
            # Light values are local to the object's Transform, which carries the matrix.
            instance.light = _extract_light(obj, local_matrix.__class__(), ir_scene.material_model, colour_space)
            if instance.light.scoped:
                ir_scene.diagnostics.append(
                    f"Light {obj.name!r} was not global and lit nothing in the imported file; it is written with "
                    'global="false" again, so it still lights nothing.')
            elif obj.data.get(LIGHT_GLOBAL_PROPERTY) is not None and not obj.data.get(LIGHT_GLOBAL_PROPERTY):
                ir_scene.diagnostics.append(
                    f"Light {obj.name!r} was scoped to its group in the imported file (global=false); it is written "
                    'with global="true" because a Blender light lights the whole scene, so it now lights geometry '
                    "outside that scope too.")
            ir_scene.object_names.append(obj.name)
        elif obj.type == "CAMERA":
            instance.viewpoint = _extract_viewpoint(obj, local_matrix.__class__(), scene, distance_scale)
            ir_scene.object_names.append(obj.name)
        elif obj.type == "EMPTY" and getattr(obj, "instance_type", "NONE") == "COLLECTION" and obj.instance_collection is not None:
            instance.collection_name = collection_instance(obj.instance_collection)
            ir_scene.object_names.append(obj.name)
        elif obj.type == "EMPTY":
            inline_url = obj.get(INLINE_URL_PROPERTY)
            if inline_url:
                instance.inline = IRInlineAsset(url=str(inline_url), source_path=inline_source_path(_session_uid(obj), str(inline_url)))
            ir_scene.object_names.append(obj.name)
        elif obj.type == "VOLUME" and write_volume(obj, instance, local_matrix):
            ir_scene.object_names.append(obj.name)
        else:
            skipped_types[obj.type] = skipped_types.get(obj.type, 0) + 1
            ir_scene.skipped_objects.append((obj.name, obj.type))
            if not use_hierarchy:
                return None

        if use_hierarchy:
            for child in exported:
                if exported_parent(child) is obj and is_bridged_speaker(child):
                    graph = _sound_bridge().speaker_graph_xml(
                        child, inverted64(obj.matrix_world, obj.name) @ child.matrix_world, ir_scene.diagnostics)
                    if graph:
                        instance.carried.append(graph)       # inside this Transform, with its other carried nodes
                elif exported_parent(child) is obj:
                    child_instance = build_instance(child, obj)
                    if child_instance is not None:
                        instance.children.append(child_instance)
        return instance

    if use_hierarchy:
        roots = [obj for obj in exported if exported_parent(obj) is None]
        for obj in roots:
            if is_bridged_speaker(obj):
                continue
            instance = build_instance(obj, None)
            if instance is not None:
                ir_scene.instances.append(instance)
    else:
        for obj in exported:
            if is_bridged_speaker(obj):
                continue
            instance = build_instance(obj, None)
            if instance is not None:
                ir_scene.instances.append(instance)

    # bridged Speakers at the top of the scene (or every one, flat): their graphs among the scene's carried nodes
    for obj in exported:
        if is_bridged_speaker(obj) and (not use_hierarchy or exported_parent(obj) is None):
            matrix = (global_matrix @ obj.matrix_world) if global_matrix is not None else obj.matrix_world
            graph = _sound_bridge().speaker_graph_xml(obj, matrix, ir_scene.diagnostics)
            if graph:
                ir_scene.carried_root = [*ir_scene.carried_root, graph]

    active = getattr(scene, "camera", None)
    if active is not None:
        bind_first(ir_scene.instances, active.name)

    in_motion: set[str] = set()      # armatures whose animation is an HAnimMotion: not sampled into interpolators too
    if use_animation and armature_animation == "MOTION":
        in_motion = _write_hanim_motions(scene, [a for a in armatures if not hanim_motion_active(a)], ir_scene, animation_step)

    if use_animation and (objects_by_name or armatures):
        ir_scene.animations, ir_scene.cycle_interval = _sample_animation(
            scene,
            objects_by_name,
            use_hierarchy=use_hierarchy,
            global_matrix=global_matrix,
            frame_step=animation_step,
            armatures=[armature for armature in armatures
                       if armature.name not in in_motion and not hanim_motion_active(armature)],
            reduce_keys=use_key_reduction,
        )

    # The viewpoint tour: cameras that carry x3d_tour_order, as Viewpoint poses in the exported frame.
    def tour_transform(camera):
        matrix = (global_matrix @ camera.matrix_world) if global_matrix is not None else camera.matrix_world
        return _matrix_transform(matrix.normalized())

    cameras = [obj for obj in exported if obj.type == "CAMERA"]
    ir_scene.tour = read_tour(cameras, scene, tour_transform)
    if ir_scene.tour is not None:
        fields = {camera.name: _extract_viewpoint(camera, camera.matrix_world.__class__(), scene, distance_scale).field_of_view
                  for camera in cameras}
        for stop in ir_scene.tour.stops:
            stop.field_of_view = fields.get(stop.name)
    check_interactions(ir_scene, ir_scene.diagnostics)

    if not use_animation:
        # use_animation stays off by default (a scene built in Blender exports as the current frame), but the export
        # says so when something it considered moves: the receipt counts it and the diagnostics name it.
        for obj in exported:
            moved = _animated_by(obj)
            if moved:
                ir_scene.unsampled_animation.append((obj.name, moved))
        if ir_scene.unsampled_animation:
            kinds = {}
            for _, how in ir_scene.unsampled_animation:
                kinds[how] = kinds.get(how, 0) + 1
            moving = ", ".join(f"{count} by {how}" for how, count in sorted(kinds.items()))
            ir_scene.diagnostics.append(f"Animation not exported (the Animation option is off): objects that move: {moving}.")

    if use_animation and morph_sources:
        morph_cycle = _sample_shape_key_morphs(scene, depsgraph, morph_sources, geometries_by_key, frame_step=animation_step)
        if morph_cycle is not None and ir_scene.cycle_interval is None:
            ir_scene.cycle_interval = morph_cycle

    for object_type, count in sorted(skipped_types.items()):
        ir_scene.diagnostics.append(
            f"Skipped {count} {object_type} object(s): not yet supported by the X3D 4.0 path."
        )

    try:
        # a scene the legacy importer made (it carries x3d_rigid_world) keeps the batch 6/7 writer; every other rigid body
        # world is written by physics_export
        ir_scene.physics = None if scene.get(RIGID_WORLD_PROPERTY) else physics_export.extract(scene, physics_scope, global_matrix)
        if ir_scene.physics:
            ir_scene.diagnostics.extend(ir_scene.physics["diagnostics"])
            # one writer: physics_export writes the whole rigid body world, so the node board's batch 6 and 7 per-object
            # RigidBody and joint records (rigid_body_of, rigid_joint_of) stand down and the bodies stay plain Transforms
            ir_scene.diagnostics[:] = [d for d in ir_scene.diagnostics if "is written as a plain Transform" not in d]
            for instance in ir_scene.iter_instances():
                instance.rigid_body = None
                instance.rigid_joint = None
            ir_scene.rigid_world = None
    except Exception as exc:  # physics must never stop an export
        ir_scene.diagnostics.append(f"Rigid body physics not written: {exc}")

    if not ir_scene.object_names:
        ir_scene.diagnostics.append("No exportable objects matched the current filters.")
    else:
        instances = list(ir_scene.iter_instances())
        shared_sources = {
            source_key: owner_name
            for source_key, owner_name in source_keys.items()
            if sum(1 for instance in instances if instance.source_key == source_key) > 1
        }
        if shared_sources:
            ir_scene.diagnostics.append(
                "Reused geometry (DEF/USE): "
                + ", ".join(f"{source_key}->{owner_name}" for source_key, owner_name in sorted(shared_sources.items()))
            )

    return ir_scene

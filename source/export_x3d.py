# SPDX-FileCopyrightText: 2011-2024 Blender Foundation
#
# SPDX-License-Identifier: GPL-3.0-or-later

# Known issues:
# - Doesn't handle multiple materials (don't use material indices).
# - Doesn't handle multiple UV textures on a single mesh (create a mesh for each texture).
# - Can't get the texture array associated with material * not the UV ones.

import logging
import os
import re

logger = logging.getLogger("export_x3d")

import math


import bpy
import mathutils

from bpy_extras.io_utils import create_derived_objects

from .material_node_search import (analyze_material, imageTexture_in_material, get_diffuse_color, get_emissive_color,
                                   get_vector_mapping_properties, get_movie_texture_properties)
from . import bl_info_copy
from .viewpoint_fov import render_size, x3d_field_of_view
from . import matrix_safety
from . import default_uv
from .extract import canonical_axis_angle
from .matrix_safety import inverted64
from .extract import (LIGHT_INTENSITY_PROPERTY, display_colour, imported_spot_cone, is_lod_hidden, is_phong_headlight, light_attenuation,
                      light_colour, light_intensity, light_radius, resolve_export_colour_space)

# h3d defines
H3D_TOP_LEVEL = 'TOP_LEVEL_TI'
H3D_CAMERA_FOLLOW = 'CAMERA_FOLLOW_TRANSFORM'
H3D_VIEW_MATRIX = 'view_matrix'

# local blender export caches
media_cache = {}

def _fmt3_length(values):
    """Six decimals, or significant digits below 1e-3 where six decimals printed too few digits or 0."""
    return " ".join(("%.9g" % v) if v != 0.0 and abs(v) < 1e-3 else ("%.6f" % v) for v in (float(x) for x in values[:3]))


def clamp_color(col):
    return tuple([max(min(c, 1.0), 0.0) for c in col])


def _unit_interval(value, default):
    """``value`` clamped to [0, 1]; NaN gives ``default``."""
    value = float(value)
    return default if math.isnan(value) else max(0.0, min(1.0, value))


def matrix_direction_neg_z(matrix):
    return (matrix.to_3x3() @ mathutils.Vector((0.0, 0.0, -1.0))).normalized()[:]


def prefix_quoted_str(value, prefix):
    return value[0] + prefix + value[1:]


def suffix_quoted_str(value, suffix):
    return value[:-1] + suffix + value[-1:]


def bool_as_str(value):
    return ('false', 'true')[bool(value)]


def _clean_def_table(txt):
    # see report [#28256]
    if not txt:
        txt = "None"
    # no digit start
    if txt[0] in "1234567890+-":
        txt = "_" + txt
    return txt.translate({
        # control characters 0x0-0x1f
        # 0x00: "_",
        0x01: "_",
        0x02: "_",
        0x03: "_",
        0x04: "_",
        0x05: "_",
        0x06: "_",
        0x07: "_",
        0x08: "_",
        0x09: "_",
        0x0a: "_",
        0x0b: "_",
        0x0c: "_",
        0x0d: "_",
        0x0e: "_",
        0x0f: "_",
        0x10: "_",
        0x11: "_",
        0x12: "_",
        0x13: "_",
        0x14: "_",
        0x15: "_",
        0x16: "_",
        0x17: "_",
        0x18: "_",
        0x19: "_",
        0x1a: "_",
        0x1b: "_",
        0x1c: "_",
        0x1d: "_",
        0x1e: "_",
        0x1f: "_",

        0x7f: "_",  # 127

        0x20: "_",  # space
        0x22: "_",  # "
        0x27: "_",  # '
        0x23: "_",  # #
        0x2c: "_",  # ,
        0x2e: "_",  # .
        0x5b: "_",  # [
        0x5d: "_",  # ]
        0x5c: "_",  # \
        0x7b: "_",  # {
        0x7d: "_",  # }
        # < > & as well, as the X3D 4.0 writer does: a DEF of MA_a<b>&__c was written escaped, read back as that name,
        # and spelled MA_a_b____c by the next export (a fixed-point drift, chaos round 2.7.3)
        0x3c: "_",  # <
        0x3e: "_",  # >
        0x26: "_",  # &
    })


def clean_def(txt):
    """A DEF spelt as the X3D 4.0 writer spells it (emit_x3d40._safe_name): letters, digits and "_" only.

    The two writers spelt names differently, so a Blender name the 3.3 writer kept (a byte-order mark, "a<b>&c",
    "a-b") came back from the 3.3 file as itself, and the 4.0 export of that import renamed it; the next round trip
    changed the receipt's hash (a fixed-point drift, chaos round 2.7.3)."""
    txt = _clean_def_table(txt)
    return "".join(char if char.isalnum() or char == "_" else "_" for char in txt)


def _bulk_tuples(collection, prop, width):
    """``[tuple(item.<prop>) for item in collection]`` with one ``foreach_get`` (same float values, linear time)."""
    flat = [0.0] * (len(collection) * width)
    collection.foreach_get(prop, flat)
    return [tuple(flat[i:i + width]) for i in range(0, len(flat), width)]


def build_hierarchy(objects):
    """ returns parent child relationships, skipping
    """
    objects_set = set(objects)
    par_lookup = {}

    def test_parent(parent):
        while (parent is not None) and (parent not in objects_set):
            parent = parent.parent
        return parent

    for obj in objects:
        par_lookup.setdefault(test_parent(obj.parent), []).append((obj, []))

    for parent, children in par_lookup.items():
        for obj, subchildren in children:
            subchildren[:] = par_lookup.get(obj, [])

    return par_lookup.get(None, [])


# -----------------------------------------------------------------------------
# H3D Functions
# -----------------------------------------------------------------------------
def h3d_shader_glsl_frag_patch(filepath, scene, global_vars, frag_uniform_var_map):
    h3d_file = open(filepath, 'r', encoding='utf-8')
    lines = []

    last_transform = None

    for l in h3d_file:
        if l.startswith("void main(void)"):
            lines.append("\n")
            lines.append("// h3d custom vars begin\n")
            for v in global_vars:
                lines.append("%s\n" % v)
            lines.append("// h3d custom vars end\n")
            lines.append("\n")
        elif l.lstrip().startswith("light_visibility_other("):
            w = l.split(', ')
            last_transform = w[1] + "_transform"  # XXX - HACK!!!
            w[1] = '(view_matrix * %s_transform * vec4(%s.x, %s.y, %s.z, 1.0)).xyz' % (w[1], w[1], w[1], w[1])
            l = ", ".join(w)
        elif l.lstrip().startswith("light_visibility_sun_hemi("):
            w = l.split(', ')
            w[0] = w[0][len("light_visibility_sun_hemi(") + 1:]

            if not h3d_is_object_view(scene, frag_uniform_var_map[w[0]]):
                w[0] = '(mat3(normalize(view_matrix[0].xyz), normalize(view_matrix[1].xyz), normalize(view_matrix[2].xyz)) * -%s)' % w[0]
            else:
                w[0] = ('(mat3(normalize((view_matrix*%s)[0].xyz), normalize((view_matrix*%s)[1].xyz), normalize((view_matrix*%s)[2].xyz)) * -%s)' %
                        (last_transform, last_transform, last_transform, w[0]))

            l = "\tlight_visibility_sun_hemi(" + ", ".join(w)
        elif l.lstrip().startswith("light_visibility_spot_circle("):
            w = l.split(', ')
            w[0] = w[0][len("light_visibility_spot_circle(") + 1:]

            if not h3d_is_object_view(scene, frag_uniform_var_map[w[0]]):
                w[0] = '(mat3(normalize(view_matrix[0].xyz), normalize(view_matrix[1].xyz), normalize(view_matrix[2].xyz)) * -%s)' % w[0]
            else:
                w[0] = ('(mat3(normalize((view_matrix*%s)[0].xyz), normalize((view_matrix*%s)[1].xyz), normalize((view_matrix*%s)[2].xyz)) * %s)' %
                        (last_transform, last_transform, last_transform, w[0]))

            l = "\tlight_visibility_spot_circle(" + ", ".join(w)

        lines.append(l)

    h3d_file.close()

    h3d_file = open(filepath, 'w', encoding='utf-8')
    h3d_file.writelines(lines)
    h3d_file.close()


def h3d_is_object_view(scene, obj):
    camera = scene.camera
    parent = obj.parent
    while parent:
        if parent == camera:
            return True
        parent = parent.parent
    return False




# -----------------------------------------------------------------------------
# Functions for writing output file
# -----------------------------------------------------------------------------

def export(file,
           global_matrix,
           depsgraph,
           scene,
           view_layer,
           use_mesh_modifiers=False,
           use_selection=True,
           use_active_collection=False,
           use_visible=False,
           use_triangulate=False,
           use_normals=False,
           use_hierarchy=True,
           use_h3d=False,
           path_mode='COPY',
           name_decorations=True,
           meta_creator=None,
           meta_title=None,
           meta_description=None,
           meta_keywords=None,
           meta_reference=None,
           meta_license=None,
           color_space='AS_IS',
           ):

    if path_mode not in ("COPY", "RELATIVE", "STRIP"):
        logger.error("Path Mode %s is invalid, raising ValueError" % path_mode)
        raise ValueError("Invalid Path Mode. Valid values are RELATIVE, STRIP, COPY")
    else:
        logger.debug("export with path_mode: %r" % path_mode)
    # -------------------------------------------------------------------------
    # Global Setup
    # -------------------------------------------------------------------------
    import bpy_extras
    from bpy_extras.io_utils import unique_name
    from xml.sax.saxutils import quoteattr, escape

    if name_decorations:
        # If names are decorated, the uuid map can be split up
        # by type for efficiency of collision testing
        # since objects of different types will always have
        # different decorated names.
        uuid_cache_object = {}    # object
        uuid_cache_light = {}      # 'LA_' + object.name
        uuid_cache_view = {}      # object, different namespace
        uuid_cache_mesh = {}      # mesh
        uuid_cache_material = {}  # material
        uuid_cache_image = {}     # image
        uuid_cache_sound = {}      # sound
        uuid_cache_world = {}     # world
        CA_ = 'CA_'
        OB_ = 'OB_'
        ME_ = 'ME_'
        IM_ = 'IM_'
        SO_ = 'SO_'
        WO_ = 'WO_'
        MA_ = 'MA_'
        LA_ = 'LA_'
        group_ = 'group_'
    else:
        # If names are not decorated, it may be possible for two objects to
        # have the same name, so there has to be a unified dictionary to
        # prevent uuid collisions.
        uuid_cache = {}
        uuid_cache_object = uuid_cache           # object
        uuid_cache_light = uuid_cache             # 'LA_' + object.name
        uuid_cache_view = uuid_cache             # object, different namespace
        uuid_cache_mesh = uuid_cache             # mesh
        uuid_cache_material = uuid_cache         # material
        uuid_cache_image = uuid_cache            # image
        uuid_cache_sound = uuid_cache            # sound
        uuid_cache_world = uuid_cache            # world
        del uuid_cache
        CA_ = ''
        OB_ = ''
        ME_ = ''
        IM_ = ''
        SO_ = ''
        WO_ = ''
        MA_ = ''
        LA_ = ''
        group_ = ''

    _TRANSFORM = '_TRANSFORM'

    # store files to copy
    copy_set = set()
    import os, os.path
    if path_mode == 'COPY':
        # create a per-export temporary folder. image data which does not
        # exist on disk yet will be saved here from which it can be copied by
        # the bpy_extras.io_utils.path_reference_copy utility
        blender_tempfolder = bpy.app.tempdir
        import uuid
        temp_media_directory = os.path.join(blender_tempfolder,uuid.uuid4().hex)
        os.mkdir(temp_media_directory)
        logger.info("temp_media_directory: %s" % temp_media_directory )
    else:
        temp_media_directory = None


    # store names of newly created meshes, so we dont overlap
    mesh_name_set = set()

    fw = file.write
    base_src = os.path.dirname(bpy.data.filepath)
    base_dst = os.path.dirname(file.name)
    filename_strip = os.path.splitext(os.path.basename(file.name))[0]
    gpu_shader_cache = {}

    if use_h3d:
        import gpu
        gpu_shader_dummy_mat = bpy.data.materials.new('X3D_DYMMY_MAT')
        gpu_shader_cache[None] = gpu.export_shader(scene, gpu_shader_dummy_mat)
        h3d_material_route = []

    # -------------------------------------------------------------------------
    # File Writing Functions
    # -------------------------------------------------------------------------

    def writeHeader(ident):
        from datetime import datetime

        filepath_quoted = quoteattr(os.path.basename(file.name))
        blender_ver_quoted = quoteattr('Blender %s' % bpy.app.version_string)

        fw('%s<?xml version="1.0" encoding="UTF-8"?>\n' % ident)
        if use_h3d:
            fw('%s<X3D profile="H3DAPI" version="1.4">\n' % ident)
        else:
            fw('%s<!DOCTYPE X3D PUBLIC "ISO//Web3D//DTD X3D 3.0//EN" "http://www.web3d.org/specifications/x3d-3.0.dtd">\n' % ident)
            fw('%s<X3D version="3.0" profile="Immersive" xmlns:xsd="http://www.w3.org/2001/XMLSchema-instance" xsd:noNamespaceSchemaLocation="http://www.web3d.org/specifications/x3d-3.0.xsd">\n' % ident)

        ident += '\t'
        fw('%s<head>\n' % ident)
        ident += '\t'
        fw('%s<meta name="filename" content=%s />\n' % (ident, filepath_quoted))
        if meta_title:
            fw('%s<meta name="title" content="%s" />\n' % (ident, meta_title))
        if meta_creator:
            fw('%s<meta name="creator" content="%s" />\n' % (ident, meta_creator))
            if not meta_license or meta_license == 'NONE':
                fw('%s<meta name="copyright" content="(c) %s %s" />\n' % (ident, datetime.now().year, meta_creator))
        if meta_description:
            fw('%s<meta name="description" content="%s" />\n' % (ident, meta_description))
        if meta_keywords:
            fw('%s<meta name="keywords" content="%s" />\n' % (ident, meta_keywords))
        if meta_reference:
            fw('%s<meta name="reference" content="%s" />\n' % (ident, meta_reference))
        if meta_license and meta_license != 'NONE':
            from .translations import get_language, translate
            lang = get_language()
            license_name = translate(lang, "meta_license_%s" % meta_license).replace("meta_license_", "")
            fw('%s<meta name="license" content="%s" />\n' % (ident, license_name))
            if meta_creator:
                content = "(c) %s %s. " % (datetime.now().year, meta_creator)
                if meta_license in ['Standard_Royalty-Free', 'Extended_Commercial', 'CUSTOM']:
                    content += "All rights reserved. Licensed under %s." % license_name
                elif meta_license in ['Public_Domain']:
                    content = "No rights reserved. This work is in the public domain."
                elif meta_license in ['Unlicense']:
                    content = "This work is released under The Unlicense. No rights reserved."
                else:
                    content += "Licensed under %s." % license_name
                fw('%s<meta name="copyright" content="%s" />\n' % (ident, content))
        fw('%s<meta name="created" content="%s" />\n' % (ident, datetime.now().isoformat(sep=" ", timespec="seconds")))
        fw('%s<meta name="generator" content=%s />\n' % (ident, blender_ver_quoted))
        fw('%s<meta name="translator" content="%s v%s" />\n' %
           (ident, bl_info_copy["name"], '.'.join(map(str,bl_info_copy["version"]))))
        ident = ident[:-1]
        fw('%s</head>\n' % ident)
        fw('%s<Scene>\n' % ident)
        ident += '\t'

        if use_h3d:
            # outputs the view matrix in glModelViewMatrix field
            fw('%s<TransformInfo DEF="%s" outputGLMatrices="true" />\n' % (ident, H3D_TOP_LEVEL))

        return ident

    def writeFooter(ident):

        if use_h3d:
            # global
            for route in h3d_material_route:
                fw('%s%s\n' % (ident, route))

        ident = ident[:-1]
        fw('%s</Scene>\n' % ident)
        ident = ident[:-1]
        fw('%s</X3D>' % ident)
        return ident

    def writeViewpoint(ident, obj, matrix, scene):
        view_id = quoteattr(unique_name(obj, CA_ + obj.name, uuid_cache_view, clean_func=clean_def, sep="_"))

        loc, rot, scale = matrix.decompose()
        rot = rot.to_axis_angle()
        rot = canonical_axis_angle(rot[0].normalized(), rot[1])

        ident_step = ident + (' ' * (-len(ident) +
                                     fw('%s<Viewpoint ' % ident)))
        fw('DEF=%s\n' % view_id)
        fw(ident_step + 'centerOfRotation="0 0 0"\n')
        fw(ident_step + 'position="%3.2f %3.2f %3.2f"\n' % loc[:])
        fw(ident_step + 'orientation="%3.2f %3.2f %3.2f %3.2f"\n' % rot)
        fw(ident_step + 'fieldOfView="%.3f"\n' % x3d_field_of_view(obj.data.angle, obj.data.sensor_fit, *render_size(scene)))
        fw(ident_step + '/>\n')

    def writeFog(ident, world):
        if world:
            mtype = world.mist_settings.falloff
            mparam = world.mist_settings
        else:
            return

        if mparam.use_mist:
            ident_step = ident + (' ' * (-len(ident) +
                                         fw('%s<Fog ' % ident)))
            fw('fogType="%s"\n' % ('LINEAR' if (mtype == 'LINEAR') else 'EXPONENTIAL'))
            fw(ident_step + 'color="%.3f %.3f %.3f"\n' % clamp_color(world.horizon_color))
            fw(ident_step + 'visibilityRange="%.3f"\n' % mparam.depth)
            fw(ident_step + '/>\n')
        else:
            return

    def writeNavigationInfo(ident, scene, has_light):
        ident_step = ident + (' ' * (-len(ident) +
                                     fw('%s<NavigationInfo ' % ident)))
        fw('headlight="%s"\n' % bool_as_str(not has_light))
        fw(ident_step + 'visibilityLimit="0.0"\n')
        fw(ident_step + 'type=\'"EXAMINE", "ANY"\'\n')
        fw(ident_step + 'avatarSize="0.25, 1.75, 0.75"\n')
        fw(ident_step + '/>\n')

    def writeTransform_begin(ident, matrix, def_id):
        ident_step = ident + (' ' * (-len(ident) +
                                     fw('%s<Transform ' % ident)))
        if def_id is not None:
            fw('DEF=%s\n' % def_id)
        else:
            fw('\n')

        loc, rot, sca = (matrix_safety.decompose_exact(matrix) if matrix_safety.has_flat_axis(matrix)
                         else matrix.decompose())
        rot = rot.to_axis_angle()
        rot = canonical_axis_angle(rot[0], rot[1])

        fw(ident_step + 'translation="%s"\n' % _fmt3_length(loc[:]))
        # fw(ident_step + 'center="%.6f %.6f %.6f"\n' % (0, 0, 0))
        fw(ident_step + 'scale="%s"\n' % _fmt3_length(sca[:]))
        fw(ident_step + 'rotation="%.6f %.6f %.6f %.6f"\n' % rot)
        fw(ident_step + '>\n')
        ident += '\t'
        return ident

    def writeTransform_end(ident):
        ident = ident[:-1]
        fw('%s</Transform>\n' % ident)
        return ident

    # The colour space light colours are written in: the export's, when the file holds a classic Material for them to
    # light (X_ITE multiplies a classic Material's colours and its lights' colours in display space); else as is, since
    # a file without one re-imports as a physical scene, whose light colours the importer keeps as given.
    light_space = {'value': color_space}

    def writeSpotLight(ident, obj, matrix, light, world):
        # note, light_id is not re-used
        light_id = quoteattr(unique_name(obj, LA_ + obj.name, uuid_cache_light, clean_func=clean_def, sep="_"))

        if world and 0:
            ambi = world.ambient_color
            amb_intensity = ((ambi[0] + ambi[1] + ambi[2]) / 3.0) / 2.5
            del ambi
        else:
            amb_intensity = 0.0

        # compute cutoff and beamwidth
        intensity = min(light_intensity(light), 1.0)  # the X3D 3.x schemas limit intensity to [0, 1]
        if light.get(LIGHT_INTENSITY_PROPERTY) is not None:   # imported from X3D: the file's cone
            beamWidth, cutOffAngle = imported_spot_cone(light)
        else:
            beamWidth = light.spot_size * 0.37
            # beamWidth=((light.spotSize*math.pi)/180.0)*.37
            cutOffAngle = beamWidth * 1.3

        orientation = matrix_direction_neg_z(matrix)

        location = matrix.to_translation()[:]

        radius = light_radius(light)
        if radius is None:
            radius = light.cutoff_distance * math.cos(beamWidth)
        # radius = light.dist*math.cos(beamWidth)
        ident_step = ident + (' ' * (-len(ident) +
                                     fw('%s<SpotLight ' % ident)))
        fw('DEF=%s\n' % light_id)
        fw(ident_step + 'global="true"\n')  # light the whole scene, as Blender does, not only sibling nodes
        fw(ident_step + 'radius="%g"\n' % radius)
        fw(ident_step + 'ambientIntensity="%.4f"\n' % amb_intensity)
        fw(ident_step + 'intensity="%.4f"\n' % intensity)
        fw(ident_step + 'color="%.4f %.4f %.4f"\n' % clamp_color(light_colour(light, light_space['value'])))
        fw(ident_step + 'beamWidth="%.4f"\n' % beamWidth)
        fw(ident_step + 'cutOffAngle="%.4f"\n' % cutOffAngle)
        fw(ident_step + 'direction="%.4f %.4f %.4f"\n' % orientation)
        fw(ident_step + 'location="%.4f %.4f %.4f"\n' % location)
        if light_attenuation(light) is not None:
            fw(ident_step + 'attenuation="%s"\n' % ' '.join('%.9g' % a for a in light_attenuation(light)))
        fw(ident_step + '/>\n')

    def writeDirectionalLight(ident, obj, matrix, light, world):
        # note, light_id is not re-used
        light_id = quoteattr(unique_name(obj, LA_ + obj.name, uuid_cache_light, clean_func=clean_def, sep="_"))

        if world and 0:
            ambi = world.ambient_color
            # ambi = world.amb
            amb_intensity = ((float(ambi[0] + ambi[1] + ambi[2])) / 3.0) / 2.5
        else:
            ambi = 0
            amb_intensity = 0.0

        # sun strength is not scaled (unless an import recorded its scale), matching extract.py; the X3D 3.x
        # schemas limit intensity to [0, 1]
        intensity = min(light_intensity(light), 1.0)

        orientation = matrix_direction_neg_z(matrix)

        ident_step = ident + (' ' * (-len(ident) +
                                     fw('%s<DirectionalLight ' % ident)))
        fw('DEF=%s\n' % light_id)
        fw(ident_step + 'global="true"\n')  # light the whole scene, as Blender does, not only sibling nodes
        fw(ident_step + 'ambientIntensity="%.4f"\n' % amb_intensity)
        fw(ident_step + 'color="%.4f %.4f %.4f"\n' % clamp_color(light_colour(light, light_space['value'])))
        fw(ident_step + 'intensity="%.4f"\n' % intensity)
        fw(ident_step + 'direction="%.4f %.4f %.4f"\n' % orientation)
        fw(ident_step + '/>\n')

    def writePointLight(ident, obj, matrix, light, world):
        # note, light_id is not re-used
        light_id = quoteattr(unique_name(obj, LA_ + obj.name, uuid_cache_light, clean_func=clean_def, sep="_"))

        if world and 0:
            ambi = world.ambient_color
            # ambi = world.amb
            amb_intensity = ((float(ambi[0] + ambi[1] + ambi[2])) / 3.0) / 2.5
        else:
            ambi = 0.0
            amb_intensity = 0.0

        intensity = min(light_intensity(light), 1.0)  # the X3D 3.x schemas limit intensity to [0, 1]
        location = matrix.to_translation()[:]

        ident_step = ident + (' ' * (-len(ident) +
                                     fw('%s<PointLight ' % ident)))
        fw('DEF=%s\n' % light_id)
        fw(ident_step + 'global="true"\n')  # light the whole scene, as Blender does, not only sibling nodes
        fw(ident_step + 'ambientIntensity="%.4f"\n' % amb_intensity)
        fw(ident_step + 'color="%.4f %.4f %.4f"\n' % clamp_color(light_colour(light, light_space['value'])))

        fw(ident_step + 'intensity="%.4f"\n' % intensity)
        radius = light_radius(light)
        fw(ident_step + 'radius="%g" \n' % (radius if radius is not None else light.cutoff_distance))
        fw(ident_step + 'location="%.4f %.4f %.4f"\n' % location)
        if light_attenuation(light) is not None:
            fw(ident_step + 'attenuation="%s"\n' % ' '.join('%.9g' % a for a in light_attenuation(light)))
        fw(ident_step + '/>\n')

    def writeSpeaker(ident, obj, matrix, data, world):
        """ Write speaker object as Sound node and the loaded sound as AudioClip or MovieTexture node """
        from . import blender_version_higher_44  # hate this part...

        speaker_id = quoteattr(unique_name(obj, SO_ + obj.name, uuid_cache_sound, clean_func=clean_def, sep="_"))

        # get position, rotation
        position = obj.location
        rotation = obj.rotation_euler
        # Create a rotation matrix from the Euler angles and normalize for X3D compatibility
        rotation_matrix = rotation.to_matrix()
        local_forward = mathutils.Vector((0.0, 0.0, 0.0))
        global_direction = rotation_matrix @ local_forward
        global_direction.normalize()

        # get pitch, volume, max_distance, ref_distance
        pitch = data.pitch
        volume = data.volume
        max_distance = data.distance_max
        ref_distance = data.distance_reference

        # if the volume is animated and currently 0 (likely not intended), we want to get the max volume
        if volume == 0.0:
            volume_max = float('-inf')
            action = data.animation_data.action if data.animation_data else None
            if action:
                # blender 4.4 has new api, so support both 4.4. and 4.2 api
                for fcurve in action.layers[0].strips[0].channelbag(action.slots[0]).fcurves \
                    if blender_version_higher_44 else action.fcurves:
                    if fcurve.data_path == 'volume':
                        for keyframe in fcurve.keyframe_points:
                            volume_max = max(volume_max, keyframe.co[1])
            if volume_max > 0.0:
                volume = volume_max

        # get audio filepath
        sound_file = getSoundFilepath(data.sound) if data.sound else ""

        # write Sound node as parent
        ident_step = ident + (' ' * (-len(ident) + fw('%s<Sound ' % ident)))
        fw('DEF=%s\n' % speaker_id) # DEF doesn't really make sense as at least location is different...
        fw('%sdirection="%.3f %.3f %.3f\n"' % (ident_step, global_direction.x, global_direction.y, global_direction.z))
        fw('%sintensity="%.3f"\n' % (ident_step, volume))
        fw('%slocation="%.3f %.3f %.3f"\n' % (ident_step, position.x, position.y, position.z))
        fw('%smaxBack="%.3f"\n' % (ident_step, max_distance))
        fw('%smaxFront="%.3f"\n' % (ident_step, max_distance))
        fw('%sminBack="%.3f"\n' % (ident_step, ref_distance))
        fw('%sminFront="%.3f">\n' % (ident_step, ref_distance))
        # write source as child node
        if sound_file:
            sound_id = quoteattr(unique_name(data.sound, SO_ + sound_file, uuid_cache_sound, clean_func=clean_def, sep="_"))
            file_extension = os.path.splitext(sound_file)[1].lower()

            start_time_seconds = 0.0
            stop_time_seconds = 0.0
            fps = bpy.context.scene.render.fps
            # Retrieve startTime from NLA strip Frame Start
            nla_tracks = obj.animation_data.nla_tracks if obj.animation_data else None
            if nla_tracks:
                for track in nla_tracks:
                    for strip in track.strips:
                        frame_start = strip.frame_start_ui
                        if frame_start:
                            start_time_seconds = frame_start / fps
                            break
            # Retrieve stopTime from volume f-curve: last occurrence of volume 0 is likely the stop
            action = data.animation_data.action if data.animation_data else None
            if action:
                # blender 4.4 has new api, so support both 4.4. and 4.2 api
                for fcurve in action.layers[0].strips[0].channelbag(action.slots[0]).fcurves \
                    if blender_version_higher_44 else action.fcurves:
                    if fcurve.data_path == 'volume':
                        for keyframe in fcurve.keyframe_points:
                            if keyframe.co[1] <= 0.0:
                                stop_time_seconds = keyframe.co[0] / fps

            # unlike shader nodes we have to manually check the file extension
            if file_extension in ['.mp4', '.mpg', '.avi', '.mov', '.mkv', '.webm', '.wmv']: # MovieTexture
                ident_step_sec = ident_step + (' ' * (-len(ident_step) + fw('%s<MovieTexture ' % ident_step)))
                if data.sound.tag:
                    fw('USE=%s/>\n' % sound_id)
                    return
                fw('DEF=%s\n' % sound_id)
            else: # AudioClip
                ident_step_sec = ident_step + (' ' * (-len(ident_step) + fw('%s<AudioClip ' % ident_step)))
                if data.sound.tag:
                    fw('USE=%s/>\n' % sound_id)
                    return
                fw('DEF=%s\n' % sound_id)
                fw('%spitch="%.3f"\n' % (ident_step_sec, pitch))
            fw(ident_step_sec + "url='%s'\n" % ' '.join(['"%s"' % escape(f) for f in [sound_file]]))
            fw('%sloop="true"\n' % ident_step_sec)
            fw('%sstartTime="%.3f"\n' % (ident_step_sec, start_time_seconds))
            fw('%sstopTime="%.3f"\n' % (ident_step_sec, stop_time_seconds))
            fw(ident_step_sec + '/>\n')
            data.sound.tag = True # set tag for def/use
        fw(ident_step + '</Sound>\n')

    def writeIndexedFaceSet(ident, obj, mesh, mesh_name, matrix, world):
        obj_id = quoteattr(unique_name(obj, OB_ + obj.name, uuid_cache_object, clean_func=clean_def, sep="_"))
        mesh_id = quoteattr(unique_name(mesh, ME_ + mesh_name, uuid_cache_mesh, clean_func=clean_def, sep="_"))
        mesh_id_group = prefix_quoted_str(mesh_id, group_)
        mesh_id_coords = prefix_quoted_str(mesh_id, 'coords_')
        mesh_id_normals = prefix_quoted_str(mesh_id, 'normals_')

        # Be sure tessellated loop triangles are available!
        if use_triangulate:
            if not mesh.loop_triangles and mesh.polygons:
                mesh.calc_loop_triangles()

        use_collnode = bool([mod for mod in obj.modifiers
                             if mod.type == 'COLLISION'
                             if mod.show_viewport])

        if use_collnode:
            fw('%s<Collision enabled="true">\n' % ident)
            ident += '\t'

        # use _ifs_TRANSFORM suffix so we dont collide with transform node when
        # hierarchys are used.
        ident = writeTransform_begin(ident, matrix, suffix_quoted_str(obj_id, "_ifs" + _TRANSFORM))

        if mesh.tag:
            fw('%s<Group USE=%s />\n' % (ident, mesh_id_group))
        else:
            mesh.tag = True

            fw('%s<Group DEF=%s>\n' % (ident, mesh_id_group))
            ident += '\t'

            # the default texture coordinates the import made up stay out, as the file had them (default_uv)
            is_uv = bool(mesh.uv_layers.active) and not default_uv.is_unchanged_default(mesh, mesh.uv_layers.active)
            # is_col, defined for each material

            is_coords_written = False

            # fast access!
            mesh_vertices = mesh.vertices[:]
            mesh_loops = mesh.loops[:]
            mesh_polygons = mesh.polygons[:]
            mesh_polygons_materials = [p.material_index for p in mesh_polygons]
            mesh_polygons_vertices = [p.vertices[:] for p in mesh_polygons]

            # group faces
            polygons_groups = {}

            if mesh.materials:
                # Group faces by material
                for material_index in range(len(mesh.materials)):
                    polygons_groups[material_index] = []

                if polygons_groups:
                    last = len(mesh.materials) - 1
                    for i, material_index in enumerate(mesh_polygons_materials):
                        # an index past the slots draws with the last slot in Blender; it raised KeyError (2.7.3)
                        polygons_groups[min(max(material_index, 0), last)].append(i)
            else: # object has no material, unusual but may happen.
                polygons_groups[0] = list(range(len(mesh_polygons)))

            # Py dict are sorted now, so we can use directly polygons_groups.items()
            # and still get consistent reproducible outputs.

            is_col = mesh.vertex_colors.active
            # Corner layers read once, in bulk: in Blender 5.x ``layer.data[i]`` costs time proportional to the layer's
            # size, so reading it per corner made this writer quadratic (65,536 corners: 74 s; triangulated, 151 s).
            mesh_loops_col = _bulk_tuples(mesh.vertex_colors.active.data, "color", 4) if is_col else None
            mesh_loops_uv = _bulk_tuples(mesh.uv_layers.active.data, "uv", 2) if is_uv else None

            # Check if vertex colors can be exported in per-vertex mode.
            # Do we have just one color per vertex in every face that uses the vertex?
            if is_col:
                def calc_vertex_color():
                    vert_color = [None] * len(mesh.vertices)

                    for i, p in enumerate(mesh_polygons):
                        for lidx in p.loop_indices:
                            l = mesh_loops[lidx]
                            if vert_color[l.vertex_index] is None:
                                vert_color[l.vertex_index] = mesh_loops_col[lidx]
                            elif vert_color[l.vertex_index] != mesh_loops_col[lidx]:
                                return False, ()

                    return True, vert_color

                is_col_per_vertex, vert_color = calc_vertex_color()
                del calc_vertex_color

            # If using looptris, we need a mapping poly_index -> loop_tris_indices...
            if use_triangulate:
                polygons_to_loop_triangles_indices = [[] for i in range(len(mesh_polygons))]
                for ltri in mesh.loop_triangles:
                    polygons_to_loop_triangles_indices[ltri.polygon_index].append(ltri)

            for material_index, polygons_group in polygons_groups.items():
                if polygons_group:
                    material = None
                    if mesh.materials:
                        material = mesh.materials[material_index]

                    fw('%s<Shape>\n' % ident)
                    ident += '\t'

                    is_smooth = False

                    # kludge but as good as it gets!
                    for i in polygons_group:
                        if mesh_polygons[i].use_smooth:
                            is_smooth = True
                            break

                    # UV's and VCols split verts off which effects smoothing
                    # force writing normals in this case.
                    # Also, creaseAngle is not supported for IndexedTriangleSet,
                    # so write normals when is_smooth (otherwise
                    # IndexedTriangleSet can have only all smooth/all flat shading).
                    is_force_normals = use_triangulate and (is_smooth or is_uv or is_col)

                    if use_h3d:
                        gpu_shader = gpu_shader_cache.get(material)  # material can be 'None', uses dummy cache
                        if gpu_shader is None:
                            gpu_shader = gpu_shader_cache[material] = gpu.export_shader(scene, material)

                            if 1:  # XXX DEBUG
                                gpu_shader_tmp = gpu.export_shader(scene, material)
                                import pprint
                                print('\nWRITING MATERIAL:', material.name)
                                del gpu_shader_tmp['fragment']
                                del gpu_shader_tmp['vertex']
                                pprint.pprint(gpu_shader_tmp, width=120)
                                # pprint.pprint(val['vertex'])
                                del gpu_shader_tmp

                    fw('%s<Appearance>\n' % ident)
                    ident += '\t'

                    imageTextureNode = imageTexture_in_material(material)
                    if imageTextureNode:
                        writeImageTexture(ident, imageTextureNode)

                    if use_h3d:
                        mat_tmp = material if material else gpu_shader_dummy_mat
                        writeMaterialH3D(ident, mat_tmp, world,
                                         obj, gpu_shader)
                        del mat_tmp
                    else:
                        if material:
                            writeMaterial(ident, material, world)

                    ident = ident[:-1]
                    fw('%s</Appearance>\n' % ident)

                    # -- IndexedFaceSet or IndexedLineSet
                    if use_triangulate:
                        ident_step = ident + (' ' * (-len(ident) +
                                                     fw('%s<IndexedTriangleSet ' % ident)))

                        # --- Write IndexedTriangleSet Attributes (same as IndexedFaceSet)
                        fw('solid="%s"\n' % bool_as_str(material and material.use_backface_culling))

                        if use_normals or is_force_normals:
                            fw(ident_step + 'normalPerVertex="true"\n')
                        else:
                            # Tell X3D browser to generate flat (per-face) normals
                            fw(ident_step + 'normalPerVertex="false"\n')

                        slot_uv = None
                        slot_col = None

                        def _tuple_from_rounded_iter(it):
                            return tuple(round(v, 5) for v in it)

                        if is_uv and is_col:
                            slot_uv = 0
                            slot_col = 1

                            def vertex_key(lidx):
                                return (
                                    _tuple_from_rounded_iter(mesh_loops_uv[lidx]),
                                    _tuple_from_rounded_iter(mesh_loops_col[lidx]),
                                )
                        elif is_uv:
                            slot_uv = 0

                            def vertex_key(lidx):
                                return (
                                    _tuple_from_rounded_iter(mesh_loops_uv[lidx]),
                                )
                        elif is_col:
                            slot_col = 0

                            def vertex_key(lidx):
                                return (
                                    _tuple_from_rounded_iter(mesh_loops_col[lidx]),
                                )
                        else:
                            # ack, not especially efficient in this case
                            def vertex_key(lidx):
                                return None

                        # build a mesh mapping dict
                        vertex_hash = [{} for i in range(len(mesh.vertices))]
                        face_tri_list = [[None, None, None] for i in range(len(mesh.loop_triangles))]
                        vert_tri_list = []
                        totvert = 0
                        totface = 0
                        temp_tri = [None] * 3
                        for pidx in polygons_group:
                            for ltri in polygons_to_loop_triangles_indices[pidx]:
                                for tri_vidx, (lidx, vidx) in enumerate(zip(ltri.loops, ltri.vertices)):
                                    key = vertex_key(lidx)
                                    vh = vertex_hash[vidx]
                                    x3d_v = vh.get(key)
                                    if x3d_v is None:
                                        x3d_v = key, vidx, totvert
                                        vh[key] = x3d_v
                                        # key / original_vertex / new_vertex
                                        vert_tri_list.append(x3d_v)
                                        totvert += 1
                                    temp_tri[tri_vidx] = x3d_v

                                face_tri_list[totface][:] = temp_tri[:]
                                totface += 1

                        del vertex_key
                        del _tuple_from_rounded_iter
                        assert (len(face_tri_list) == len(mesh.loop_triangles))

                        fw(ident_step + 'index="')
                        # only this material group's triangles: the list is sized for the whole mesh, and the rows of
                        # the other groups stayed None (TypeError for a triangulated two-material mesh, chaos 2.7.3)
                        for x3d_f in face_tri_list[:totface]:
                            fw('%i %i %i ' % (x3d_f[0][2], x3d_f[1][2], x3d_f[2][2]))
                        fw('"\n')

                        # close IndexedTriangleSet
                        fw(ident_step + '>\n')
                        ident += '\t'

                        fw('%s<Coordinate ' % ident)
                        fw('point="')
                        for x3d_v in vert_tri_list:
                            fw('%.6f %.6f %.6f ' % mesh_vertices[x3d_v[1]].co[:])
                        fw('" />\n')

                        if use_normals or is_force_normals:
                            fw('%s<Normal ' % ident)
                            fw('vector="')
                            for x3d_v in vert_tri_list:
                                fw('%.6f %.6f %.6f ' % mesh_vertices[x3d_v[1]].normal[:])
                            fw('" />\n')

                        if is_uv:
                            fw('%s<TextureCoordinate point="' % ident)
                            for x3d_v in vert_tri_list:
                                fw('%.4f %.4f ' % x3d_v[0][slot_uv])
                            fw('" />\n')

                        if is_col:
                            fw('%s<ColorRGBA color="' % ident)
                            for x3d_v in vert_tri_list:
                                fw('%.3f %.3f %.3f %.3f ' % x3d_v[0][slot_col])
                            fw('" />\n')

                        if use_h3d:
                            # write attributes
                            for gpu_attr in gpu_shader['attributes']:

                                # UVs
                                if gpu_attr['type'] == gpu.CD_MTFACE:
                                    if gpu_attr['datatype'] == gpu.GPU_DATA_2F:
                                        fw('%s<FloatVertexAttribute ' % ident)
                                        fw('name="%s" ' % gpu_attr['varname'])
                                        fw('numComponents="2" ')
                                        fw('value="')
                                        for x3d_v in vert_tri_list:
                                            fw('%.4f %.4f ' % x3d_v[0][slot_uv])
                                        fw('" />\n')
                                    else:
                                        assert (0)

                                elif gpu_attr['type'] == gpu.CD_MCOL:
                                    if gpu_attr['datatype'] == gpu.GPU_DATA_4UB:
                                        pass  # XXX, H3D can't do
                                    else:
                                        assert (0)

                        ident = ident[:-1]

                        fw('%s</IndexedTriangleSet>\n' % ident)

                    else:
                        ident_step = ident + (' ' * (-len(ident) +
                                                     fw('%s<IndexedFaceSet ' % ident)))

                        # --- Write IndexedFaceSet Attributes (same as IndexedTriangleSet)
                        fw('solid="%s"\n' % bool_as_str(material and material.use_backface_culling))

                        if use_normals:
                            # currently not optional, could be made so:
                            fw(ident_step + 'normalPerVertex="true"\n')

                        # IndexedTriangleSet assumes true
                        if is_col and not is_col_per_vertex:
                            fw(ident_step + 'colorPerVertex="false"\n')

                        # for IndexedTriangleSet we use a uv per vertex so this isn't needed.
                        if is_uv:
                            fw(ident_step + 'texCoordIndex="')

                            j = 0
                            for i in polygons_group:
                                num_poly_verts = len(mesh_polygons_vertices[i])
                                fw('%s -1 ' % ' '.join((str(i) for i in range(j, j + num_poly_verts))))
                                j += num_poly_verts
                            fw('"\n')
                            # --- end texCoordIndex

                        if True:
                            fw(ident_step + 'coordIndex="')
                            for i in polygons_group:
                                poly_verts = mesh_polygons_vertices[i]
                                fw('%s -1 ' % ' '.join((str(i) for i in poly_verts)))

                            fw('"\n')
                            # --- end coordIndex

                        # close IndexedFaceSet
                        fw(ident_step + '>\n')
                        ident += '\t'

                        # --- Write IndexedFaceSet Elements
                        if True:
                            if is_coords_written:
                                fw('%s<Coordinate USE=%s />\n' % (ident, mesh_id_coords))
                                if use_normals:
                                    fw('%s<Normal USE=%s />\n' % (ident, mesh_id_normals))
                            else:
                                ident_step = ident + (' ' * (-len(ident) +
                                                             fw('%s<Coordinate ' % ident)))
                                fw('DEF=%s\n' % mesh_id_coords)
                                fw(ident_step + 'point="')
                                for v in mesh.vertices:
                                    fw('%.6f %.6f %.6f ' % v.co[:])
                                fw('"\n')
                                fw(ident_step + '/>\n')

                                is_coords_written = True

                                if use_normals:
                                    ident_step = ident + (' ' * (-len(ident) +
                                                                 fw('%s<Normal ' % ident)))
                                    fw('DEF=%s\n' % mesh_id_normals)
                                    fw(ident_step + 'vector="')
                                    for v in mesh.vertices:
                                        fw('%.6f %.6f %.6f ' % v.normal[:])
                                    fw('"\n')
                                    fw(ident_step + '/>\n')

                        if is_uv:
                            fw('%s<TextureCoordinate point="' % ident)
                            for i in polygons_group:
                                for lidx in mesh_polygons[i].loop_indices:
                                    fw('%.4f %.4f ' % mesh_loops_uv[lidx])
                            fw('" />\n')

                        if is_col:
                            # Need better logic here, dynamic determination
                            # which of the X3D coloring models fits better this mesh - per face
                            # or per vertex. Probably with an explicit fallback mode parameter.
                            fw('%s<ColorRGBA color="' % ident)
                            if is_col_per_vertex:
                                for i in range(len(mesh.vertices)):
                                    # may be None,
                                    fw('%.3f %.3f %.3f %.3f ' % (vert_color[i] or (0.0, 0.0, 0.0, 0.0)))
                            else:  # Export as colors per face.
                                # TODO: average them rather than using the first one!
                                for i in polygons_group:
                                    fw('%.3f %.3f %.3f %.3f ' % mesh_loops_col[mesh_polygons[i].loop_start])
                            fw('" />\n')

                        # --- output vertexColors

                        # --- output closing braces
                        ident = ident[:-1]

                        fw('%s</IndexedFaceSet>\n' % ident)

                    ident = ident[:-1]
                    fw('%s</Shape>\n' % ident)

                    # XXX

            # fw('%s<PythonScript DEF="PS" url="object.py" >\n' % ident)
            # fw('%s    <ShaderProgram USE="MA_Material.005" containerField="references"/>\n' % ident)
            # fw('%s</PythonScript>\n' % ident)

            ident = ident[:-1]
            fw('%s</Group>\n' % ident)

        ident = writeTransform_end(ident)

        if use_collnode:
            ident = ident[:-1]
            fw('%s</Collision>\n' % ident)

    def writeMaterial(ident, material, world):
        """
        Writes the material properties to the output, using material node tree information.

        Args:
            ident (str): Indentation for the output.
            material: The material instance.
            world: The world settings for ambient color.

        Returns:
            None
        """
        material_id = quoteattr(
            unique_name(material, MA_ + material.name, uuid_cache_material, clean_func=clean_def, sep="_"))

        # Look up material name, use it if available
        if material.tag:
            fw('%s<Material USE=%s />\n' % (ident, material_id))
        else:
            material.tag = True

            ambient = 0.0  # material.ambient / 3.0
            diffuse_color = get_diffuse_color(material) or (0.8, 0.8, 0.8, 1.0)  # Default diffuse color
            emissive_color = get_emissive_color(material) or (0.0, 0.0, 0.0, 1.0)  # Default emissive color
            analyzed = analyze_material(material)
            if analyzed is not None and analyzed.unlit:
                # X3D 3.3 has no UnlitMaterial: an unlit (Emission) material is written as a Material that draws its
                # emissiveColor only, with a black diffuseColor, as an imported UnlitMaterial always was (X_ITE 16.7.1
                # adds getEmissiveColor () to the diffuse colour times the lights, x_ite.js Material2.glsl), keeping
                # the alpha for transparency.
                diffuse_color = (0.0, 0.0, 0.0) + tuple(diffuse_color[3:])

            if world and 0:
                ambiColor = ((material.ambient * 2.0) * world.ambient_color)[:]
            else:
                ambiColor = 0.0, 0.0, 0.0

            # The emission itself (an Emission Strength times its colour), not the old ambient blend, which was
            # always 0 because ambient is 0 and so dropped every emissive colour.
            emitColor = tuple(emissive_color[:3])
            shininess = material.specular_intensity
            specColor = tuple(
                (c + 0.001) / (1.25 / (material.specular_intensity + 0.001)) for c in material.specular_color)
            # Blender holds linear colours; X_ITE and Castle read a Material's colours as sRGB values
            diffuse_color = display_colour(diffuse_color[:3], color_space) + tuple(diffuse_color[3:])
            specColor = display_colour(specColor, color_space)
            emitColor = display_colour(emitColor, color_space)
            transp = 1.0 - diffuse_color[3] # alpha only works from principled bsdf, so checking diffuse return is enough
            # transparency and shininess are [0, 1] in X3D; an Alpha of 1e39 (float32 max in Blender) wrote
            # transparency="-340282346638528859811704183484516925440.000", which x3d.py refuses, and this writer has
            # no export gate (scene chaos rng 11, chaos round 3, 23 Nov 2026). NaN reads as the default.
            transp = _unit_interval(transp, 0.0)
            shininess = _unit_interval(shininess, 0.2)

            # ~ if material.use_shadeless:
            # ~ ambient = 1.0
            # ~ shininess = 0.0
            # ~ specColor = emitColor = diffuseColor

            ident_step = ident + (' ' * (-len(ident) +
                                         fw('%s<Material ' % ident)))
            fw('DEF=%s\n' % material_id)
            fw(ident_step + 'diffuseColor="%.3f %.3f %.3f"\n' % clamp_color(diffuse_color[:3]))
            fw(ident_step + 'specularColor="%.3f %.3f %.3f"\n' % clamp_color(specColor))
            fw(ident_step + 'emissiveColor="%.3f %.3f %.3f"\n' % clamp_color(emitColor[:3]))
            fw(ident_step + 'ambientIntensity="%.3f"\n' % ambient)
            fw(ident_step + 'shininess="%.3f"\n' % shininess)
            fw(ident_step + 'transparency="%.3f"\n' % transp)
            fw(ident_step + '/>\n')

    def writeMaterialH3D(ident, material, world,
                         obj, gpu_shader):
        material_id = quoteattr(unique_name(material, 'MA_' + material.name, uuid_cache_material, clean_func=clean_def, sep="_"))

        fw('%s<Material />\n' % ident)
        if material.tag:
            fw('%s<ComposedShader USE=%s />\n' % (ident, material_id))
        else:
            material.tag = True

            # GPU_material_bind_uniforms
            # GPU_begin_object_materials

            # ~ CD_MCOL 6
            # ~ CD_MTFACE 5
            # ~ CD_ORCO 14
            # ~ CD_TANGENT 18
            # ~ GPU_DATA_16F 7
            # ~ GPU_DATA_1F 2
            # ~ GPU_DATA_1I 1
            # ~ GPU_DATA_2F 3
            # ~ GPU_DATA_3F 4
            # ~ GPU_DATA_4F 5
            # ~ GPU_DATA_4UB 8
            # ~ GPU_DATA_9F 6
            # ~ GPU_DYNAMIC_LIGHT_DYNCO 7
            # ~ GPU_DYNAMIC_LIGHT_DYNCOL 11
            # ~ GPU_DYNAMIC_LIGHT_DYNENERGY 10
            # ~ GPU_DYNAMIC_LIGHT_DYNIMAT 8
            # ~ GPU_DYNAMIC_LIGHT_DYNPERSMAT 9
            # ~ GPU_DYNAMIC_LIGHT_DYNVEC 6
            # ~ GPU_DYNAMIC_OBJECT_COLOR 5
            # ~ GPU_DYNAMIC_OBJECT_IMAT 4
            # ~ GPU_DYNAMIC_OBJECT_MAT 2
            # ~ GPU_DYNAMIC_OBJECT_VIEWIMAT 3
            # ~ GPU_DYNAMIC_OBJECT_VIEWMAT 1
            # ~ GPU_DYNAMIC_SAMPLER_2DBUFFER 12
            # ~ GPU_DYNAMIC_SAMPLER_2DIMAGE 13
            # ~ GPU_DYNAMIC_SAMPLER_2DSHADOW 14

            '''
            inline const char* typeToString( X3DType t ) {
              switch( t ) {
              case     SFFLOAT: return "SFFloat";
              case     MFFLOAT: return "MFFloat";
              case    SFDOUBLE: return "SFDouble";
              case    MFDOUBLE: return "MFDouble";
              case      SFTIME: return "SFTime";
              case      MFTIME: return "MFTime";
              case     SFINT32: return "SFInt32";
              case     MFINT32: return "MFInt32";
              case     SFVEC2F: return "SFVec2f";
              case     MFVEC2F: return "MFVec2f";
              case     SFVEC2D: return "SFVec2d";
              case     MFVEC2D: return "MFVec2d";
              case     SFVEC3F: return "SFVec3f";
              case     MFVEC3F: return "MFVec3f";
              case     SFVEC3D: return "SFVec3d";
              case     MFVEC3D: return "MFVec3d";
              case     SFVEC4F: return "SFVec4f";
              case     MFVEC4F: return "MFVec4f";
              case     SFVEC4D: return "SFVec4d";
              case     MFVEC4D: return "MFVec4d";
              case      SFBOOL: return "SFBool";
              case      MFBOOL: return "MFBool";
              case    SFSTRING: return "SFString";
              case    MFSTRING: return "MFString";
              case      SFNODE: return "SFNode";
              case      MFNODE: return "MFNode";
              case     SFCOLOR: return "SFColor";
              case     MFCOLOR: return "MFColor";
              case SFCOLORRGBA: return "SFColorRGBA";
              case MFCOLORRGBA: return "MFColorRGBA";
              case  SFROTATION: return "SFRotation";
              case  MFROTATION: return "MFRotation";
              case  SFQUATERNION: return "SFQuaternion";
              case  MFQUATERNION: return "MFQuaternion";
              case  SFMATRIX3F: return "SFMatrix3f";
              case  MFMATRIX3F: return "MFMatrix3f";
              case  SFMATRIX4F: return "SFMatrix4f";
              case  MFMATRIX4F: return "MFMatrix4f";
              case  SFMATRIX3D: return "SFMatrix3d";
              case  MFMATRIX3D: return "MFMatrix3d";
              case  SFMATRIX4D: return "SFMatrix4d";
              case  MFMATRIX4D: return "MFMatrix4d";
              case UNKNOWN_X3D_TYPE:
              default:return "UNKNOWN_X3D_TYPE";
            '''
            import gpu

            fw('%s<ComposedShader DEF=%s language="GLSL" >\n' % (ident, material_id))
            ident += '\t'

            shader_url_frag = 'shaders/%s_%s.frag' % (filename_strip, material_id[1:-1])
            shader_url_vert = 'shaders/%s_%s.vert' % (filename_strip, material_id[1:-1])

            # write files
            shader_dir = os.path.join(base_dst, 'shaders')
            if not os.path.isdir(shader_dir):
                os.mkdir(shader_dir)

            # ------------------------------------------------------
            # shader-patch
            field_descr = " <!--- H3D View Matrix Patch -->"
            fw('%s<field name="%s" type="SFMatrix4f" accessType="inputOutput" />%s\n' % (ident, H3D_VIEW_MATRIX, field_descr))
            frag_vars = ["uniform mat4 %s;" % H3D_VIEW_MATRIX]

            # annoying!, we need to track if some of the directional lamp
            # vars are children of the camera or not, since this adjusts how
            # they are patched.
            frag_uniform_var_map = {}

            h3d_material_route.append(
                '<ROUTE fromNode="%s" fromField="glModelViewMatrix" toNode=%s toField="%s" />%s' %
                (H3D_TOP_LEVEL, material_id, H3D_VIEW_MATRIX, field_descr))
            # ------------------------------------------------------

            for uniform in gpu_shader['uniforms']:
                if uniform['type'] == gpu.GPU_DYNAMIC_SAMPLER_2DIMAGE:
                    field_descr = " <!--- Dynamic Sampler 2d Image -->"
                    fw('%s<field name="%s" type="SFNode" accessType="inputOutput">%s\n' % (ident, uniform['varname'], field_descr))
                    writeImageTexture(ident + '\t', uniform['image'])
                    fw('%s</field>\n' % ident)

                elif uniform['type'] == gpu.GPU_DYNAMIC_LIGHT_DYNCO:
                    light_obj = uniform['lamp']
                    frag_uniform_var_map[uniform['varname']] = light_obj

                    if uniform['datatype'] == gpu.GPU_DATA_3F:  # should always be true!
                        light_obj_id = quoteattr(unique_name(light_obj, LA_ + light_obj.name, uuid_cache_light, clean_func=clean_def, sep="_"))
                        light_obj_transform_id = quoteattr(unique_name(light_obj, light_obj.name, uuid_cache_object, clean_func=clean_def, sep="_"))

                        value = '%.6f %.6f %.6f' % (global_matrix * light_obj.matrix_world).to_translation()[:]
                        field_descr = " <!--- Lamp DynCo '%s' -->" % light_obj.name
                        fw('%s<field name="%s" type="SFVec3f" accessType="inputOutput" value="%s" />%s\n' % (ident, uniform['varname'], value, field_descr))

                        # ------------------------------------------------------
                        # shader-patch
                        field_descr = " <!--- Lamp DynCo '%s' (shader patch) -->" % light_obj.name
                        fw('%s<field name="%s_transform" type="SFMatrix4f" accessType="inputOutput" />%s\n' % (ident, uniform['varname'], field_descr))

                        # transform
                        frag_vars.append("uniform mat4 %s_transform;" % uniform['varname'])
                        h3d_material_route.append(
                            '<ROUTE fromNode=%s fromField="accumulatedForward" toNode=%s toField="%s_transform" />%s' %
                            (suffix_quoted_str(light_obj_transform_id, _TRANSFORM), material_id, uniform['varname'], field_descr))

                        h3d_material_route.append(
                            '<ROUTE fromNode=%s fromField="location" toNode=%s toField="%s" /> %s' %
                            (light_obj_id, material_id, uniform['varname'], field_descr))
                        # ------------------------------------------------------

                    else:
                        assert (0)

                elif uniform['type'] == gpu.GPU_DYNAMIC_LIGHT_DYNCOL:
                    # odd  we have both 3, 4 types.
                    light_obj = uniform['lamp']
                    frag_uniform_var_map[uniform['varname']] = light_obj

                    lamp = light_obj.data
                    value = '%.6f %.6f %.6f' % (lamp.color * lamp.energy)[:]
                    field_descr = " <!--- Lamp DynColor '%s' -->" % light_obj.name
                    if uniform['datatype'] == gpu.GPU_DATA_3F:
                        fw('%s<field name="%s" type="SFVec3f" accessType="inputOutput" value="%s" />%s\n' % (ident, uniform['varname'], value, field_descr))
                    elif uniform['datatype'] == gpu.GPU_DATA_4F:
                        fw('%s<field name="%s" type="SFVec4f" accessType="inputOutput" value="%s 1.0" />%s\n' % (ident, uniform['varname'], value, field_descr))
                    else:
                        assert (0)

                elif uniform['type'] == gpu.GPU_DYNAMIC_LIGHT_DYNENERGY:
                    # not used ?
                    assert (0)

                elif uniform['type'] == gpu.GPU_DYNAMIC_LIGHT_DYNVEC:
                    light_obj = uniform['lamp']
                    frag_uniform_var_map[uniform['varname']] = light_obj

                    if uniform['datatype'] == gpu.GPU_DATA_3F:
                        light_obj = uniform['lamp']
                        value = '%.6f %.6f %.6f' % ((global_matrix * light_obj.matrix_world).to_quaternion() * mathutils.Vector((0.0, 0.0, 1.0))).normalized()[:]
                        field_descr = " <!--- Lamp DynDirection '%s' -->" % light_obj.name
                        fw('%s<field name="%s" type="SFVec3f" accessType="inputOutput" value="%s" />%s\n' % (ident, uniform['varname'], value, field_descr))

                        # route so we can have the lamp update the view
                        if h3d_is_object_view(scene, light_obj):
                            light_id = quoteattr(unique_name(light_obj, LA_ + light_obj.name, uuid_cache_light, clean_func=clean_def, sep="_"))
                            h3d_material_route.append(
                                '<ROUTE fromNode=%s fromField="direction" toNode=%s toField="%s" />%s' %
                                (light_id, material_id, uniform['varname'], field_descr))

                    else:
                        assert (0)

                elif uniform['type'] == gpu.GPU_DYNAMIC_OBJECT_VIEWIMAT:
                    frag_uniform_var_map[uniform['varname']] = None
                    if uniform['datatype'] == gpu.GPU_DATA_16F:
                        field_descr = " <!--- Object View Matrix Inverse '%s' -->" % obj.name
                        fw('%s<field name="%s" type="SFMatrix4f" accessType="inputOutput" />%s\n' % (ident, uniform['varname'], field_descr))

                        h3d_material_route.append(
                            '<ROUTE fromNode="%s" fromField="glModelViewMatrixInverse" toNode=%s toField="%s" />%s' %
                            (H3D_TOP_LEVEL, material_id, uniform['varname'], field_descr))
                    else:
                        assert (0)

                elif uniform['type'] == gpu.GPU_DYNAMIC_OBJECT_IMAT:
                    frag_uniform_var_map[uniform['varname']] = None
                    if uniform['datatype'] == gpu.GPU_DATA_16F:
                        value = ' '.join(['%.6f' % f for v in (global_matrix * obj.matrix_world).inverted().transposed() for f in v])
                        field_descr = " <!--- Object Invertex Matrix '%s' -->" % obj.name
                        fw('%s<field name="%s" type="SFMatrix4f" accessType="inputOutput" value="%s" />%s\n' % (ident, uniform['varname'], value, field_descr))
                    else:
                        assert (0)

                elif uniform['type'] == gpu.GPU_DYNAMIC_SAMPLER_2DSHADOW:
                    pass  # XXX, shadow buffers not supported.

                elif uniform['type'] == gpu.GPU_DYNAMIC_SAMPLER_2DBUFFER:
                    frag_uniform_var_map[uniform['varname']] = None

                    if uniform['datatype'] == gpu.GPU_DATA_1I:
                        if 1:
                            tex = uniform['texpixels']
                            value = []
                            for i in range(0, len(tex) - 1, 4):
                                col = tex[i:i + 4]
                                value.append('0x%.2x%.2x%.2x%.2x' % (col[0], col[1], col[2], col[3]))

                            field_descr = " <!--- Material Buffer -->"
                            fw('%s<field name="%s" type="SFNode" accessType="inputOutput">%s\n' % (ident, uniform['varname'], field_descr))

                            ident += '\t'

                            ident_step = ident + (' ' * (-len(ident) +
                                                         fw('%s<PixelTexture \n' % ident)))
                            fw(ident_step + 'repeatS="false"\n')
                            fw(ident_step + 'repeatT="false"\n')

                            fw(ident_step + 'image="%s 1 4 %s"\n' % (len(value), " ".join(value)))

                            fw(ident_step + '/>\n')

                            ident = ident[:-1]

                            fw('%s</field>\n' % ident)

                            # for i in range(0, 10, 4)
                            # value = ' '.join(['%d' % f for f in uniform['texpixels']])
                            # value = ' '.join(['%.6f' % (f / 256) for f in uniform['texpixels']])

                            # fw('%s<field name="%s" type="SFInt32" accessType="inputOutput" value="%s" />%s\n' % (ident, uniform['varname'], value, field_descr))
                            # print('test', len(uniform['texpixels']))
                    else:
                        assert (0)
                else:
                    print("SKIPPING", uniform['type'])

            file_frag = open(os.path.join(base_dst, shader_url_frag), 'w', encoding='utf-8')
            file_frag.write(gpu_shader['fragment'])
            file_frag.close()
            # patch it
            h3d_shader_glsl_frag_patch(os.path.join(base_dst, shader_url_frag),
                                       scene,
                                       frag_vars,
                                       frag_uniform_var_map,
                                       )

            file_vert = open(os.path.join(base_dst, shader_url_vert), 'w', encoding='utf-8')
            file_vert.write(gpu_shader['vertex'])
            file_vert.close()

            fw('%s<ShaderPart type="FRAGMENT" url=%s />\n' % (ident, quoteattr(shader_url_frag)))
            fw('%s<ShaderPart type="VERTEX" url=%s />\n' % (ident, quoteattr(shader_url_vert)))
            ident = ident[:-1]

            fw('%s</ComposedShader>\n' % ident)

    def writeImageTexture(ident, imageTextureNode):
        """ Write image or movie texture with texture transform to x3d, path mode is user dependant """

        image=imageTextureNode.image
        if image is None:                       # an Image Texture node with no image: nothing to write (chaos 2.7.3)
            return
        image_id = quoteattr(unique_name(image, IM_ + image.name, uuid_cache_image, clean_func=clean_def, sep="_"))
        logger.info("write ImageTexture X3D node for %r format %r filepath %r" % (image.name, image.file_format, image.filepath ))

        if image.tag:
            fw('%s<ImageTexture USE=%s />\n' % (ident, image_id))
            writeTextureTransform(ident, imageTextureNode)
        else:
            image.tag = True

            filepath_ref = getImageFilepath(image)
            image_urls =  [ filepath_ref ]
            logger.info("node urls: %s" % (image_urls,))

            # default value of repeatS, repeatT fields is true, so only need to
            # specify if extension value is CLIP
            x3d_supported_extension = ["CLIP", "REPEAT"]
            if imageTextureNode.extension not in x3d_supported_extension:
                logger.warning("imageTextureNode.extension value %s unsupported in X3D" % imageTextureNode.extension)

            if image_urls:
                ident_step = ident + (' ' * (-len(ident) +
                                             fw(
                                                 ('%s<MovieTexture ' if image.source == 'MOVIE' else '%s<ImageTexture ')
                                                 % ident)
                                             ))
                fw('DEF=%s\n' % image_id)
                fw(ident_step + "url='%s'\n" % ' '.join(['"%s"' % escape(f) for f in image_urls]))

                if imageTextureNode.extension == "CLIP":
                    fw(ident_step + "repeatS='false' repeatT='false'")

                if image.source == 'MOVIE':
                    writeMovieTextureProperties(ident_step, imageTextureNode)

                fw(ident_step + '/>\n')

                writeTextureTransform(ident, imageTextureNode)

    def getImageFilepath(image):
        """ Get image filepath, wrapper for getMediaFilepath() """
        return getMediaFilepath(image, {'JPEG': '.jpg', 'PNG': '.png'}, 'PNG')

    def getSoundFilepath(sound):
        """ Get sound filepath, wrapper for getMediaFilepath() """
        return getMediaFilepath(
            sound,
            {'MP3': '.mp3', 'WAV': '.wav', 'MIDI': '.midi', 'OGG': '.ogg', 'AAC': '.aac'},
            'WAV'
        )

    def getMediaFilepath(media_file, allowed_ext: dict, default_ext: str):
        """
        Get media (e.g. image/sound/movie file) filepath based on users path mode choice,
        checks also if filetype is supported.
        """
        if media_file in media_cache:
            return media_cache[media_file]

        filepath_ref = ""
        filepath = ""

        if (path_mode != 'COPY') and not media_file.filepath:
            # return when file is not packed and has no filepath to lookup
            logger.warning("no filepath available for Path Mode %s" % path_mode)
            return filepath_ref

        # setting COPY_SUBDIR to None in calls to bpy_extras.io_utils.path_reference
        # will place the file in the same directory as the exported X3D file.
        COPY_SUBDIR = None

        has_packed_file = media_file.packed_file and media_file.packed_file.size > 0
        if path_mode == 'COPY' and (has_packed_file or not media_file.filepath):
            # write to temporary folder so that bpy_extras.io_utils.path_reference_copy can
            # copy it to the final location at end of export
            use_file_format = media_file.file_format or default_ext
            try:
                # check if media type is allowed
                file_ext = allowed_ext[use_file_format]
            except KeyError:
                # we land here if the media type is not supported by the x3d standard
                # movie files will pass for later processing as all mov files can get used as texture or sound
                if media_file.source == 'MOVIE':
                    logger.debug("movie texture detected instead of image")
                    file_ext = use_file_format
                    pass
                else:
                    logger.warning("file format %r not supported" % use_file_format)
                    return filepath_ref
            else: # COPY: copy to new location and provide that as filepath
                file_base = os.path.splitext(os.path.basename(media_file.name))[0]
                filepath = os.path.join(temp_media_directory, file_base + file_ext)
                filepath_ref = temp_media_directory

                logger.info("writing media to %s" % filepath)
                media_file.save(filepath=filepath)
        else: # RELATIVE: provide relative filepath
            filepath = bpy.path.abspath(media_file.filepath, library=media_file.library)
            filepath_ref = base_src

        filepath_ref = bpy_extras.io_utils.path_reference(
            filepath,
            filepath_ref,
            base_dst,
            path_mode,
            COPY_SUBDIR,
            copy_set,
            media_file.library)

        # following replaces Windows filepath separator with slash separator for relative urls
        filepath_ref = filepath_ref.replace("\\", "/")

        media_cache[media_file] = filepath_ref
        return filepath_ref

    def writeMovieTextureProperties(ident, textureNode):
        movie_properties = get_movie_texture_properties(textureNode)
        if not movie_properties:
            return
        loop = movie_properties.get("use_cyclic", False) or movie_properties.get("use_auto_refresh", False)
        fps = bpy.context.scene.render.fps
        start = movie_properties.get("frame_start", 0) / fps
        end = movie_properties.get("frame_duration", 0) / fps

        fw('%sloop="%s" \n' % (ident, str(loop).lower()))
        fw('%sstartTime="%.3f" \n' % (ident, start))
        # with stop time set the movie won't play for whatever reason, leaving it disabled for now...
        # fw('%sstopTime="%.3f" \n' % (ident, end))

    def writeTextureTransform(ident, textureNode):
        """ Search for a vector mapping node attached to the image texture and write it's values to the x3d file """
        mapping_properties = get_vector_mapping_properties(textureNode) if textureNode else {}
        if not mapping_properties:
            return
        rotation = mapping_properties.get("rotation", None)
        scale = mapping_properties.get("scale", None)
        translation = mapping_properties.get("translation", None)
        ident_step = ident + (' ' * (-len(ident) + fw('%s<TextureTransform \n' % ident)))
        if rotation:
            fw('%srotation="%s" \n' % (ident_step, rotation[2]))
        if scale:
            fw('%sscale="%.3f %.3f" \n' % (ident_step, scale[0], scale[1]))
        if translation:
            fw('%stranslation="%.3f %.3f" \n' % (ident_step, translation[0], translation[1]))
        fw('%s/>\n' % ident_step)

    def writeBackground(ident, world):

        if world is None:
            return

        # note, not re-used
        world_id = quoteattr(unique_name(world, WO_ + world.name, uuid_cache_world, clean_func=clean_def, sep="_"))

        # XXX World changed a lot in 2.8... For now do minimal get-it-to-work job.
        # ~ blending = world.use_sky_blend, world.use_sky_paper, world.use_sky_real

        # ~ grd_triple = clamp_color(world.horizon_color)
        # ~ sky_triple = clamp_color(world.zenith_color)
        # ~ mix_triple = clamp_color((grd_triple[i] + sky_triple[i]) / 2.0 for i in range(3))

        blending = (False, False, False)

        grd_triple = clamp_color(world.color)
        sky_triple = clamp_color(world.color)
        mix_triple = clamp_color((grd_triple[i] + sky_triple[i]) / 2.0 for i in range(3))

        ident_step = ident + (' ' * (-len(ident) +
                                     fw('%s<Background ' % ident)))
        fw('DEF=%s\n' % world_id)
        # No Skytype - just Hor color
        if blending == (False, False, False):
            fw(ident_step + 'groundColor="%.3f %.3f %.3f"\n' % grd_triple)
            fw(ident_step + 'skyColor="%.3f %.3f %.3f"\n' % grd_triple)
        # Blend Gradient
        elif blending == (True, False, False):
            fw(ident_step + 'groundColor="%.3f %.3f %.3f, %.3f %.3f %.3f"\n' % (grd_triple + mix_triple))
            fw(ident_step + 'groundAngle="1.57"\n')
            fw(ident_step + 'skyColor="%.3f %.3f %.3f, %.3f %.3f %.3f"\n' % (sky_triple + mix_triple))
            fw(ident_step + 'skyAngle="1.57"\n')
        # Blend+Real Gradient Inverse
        elif blending == (True, False, True):
            fw(ident_step + 'groundColor="%.3f %.3f %.3f, %.3f %.3f %.3f"\n' % (sky_triple + grd_triple))
            fw(ident_step + 'groundAngle="1.57"\n')
            fw(ident_step + 'skyColor="%.3f %.3f %.3f, %.3f %.3f %.3f, %.3f %.3f %.3f"\n' % (sky_triple + grd_triple + sky_triple))
            fw(ident_step + 'skyAngle="1.57, 3.14159"\n')
        # Paper - just Zen Color
        elif blending == (False, False, True):
            fw(ident_step + 'groundColor="%.3f %.3f %.3f"\n' % sky_triple)
            fw(ident_step + 'skyColor="%.3f %.3f %.3f"\n' % sky_triple)
        # Blend+Real+Paper - komplex gradient
        elif blending == (True, True, True):
            fw(ident_step + 'groundColor="%.3f %.3f %.3f, %.3f %.3f %.3f"\n' % (sky_triple + grd_triple))
            fw(ident_step + 'groundAngle="1.57"\n')
            fw(ident_step + 'skyColor="%.3f %.3f %.3f, %.3f %.3f %.3f"\n' % (sky_triple + grd_triple))
            fw(ident_step + 'skyAngle="1.57"\n')
        # Any Other two colors
        else:
            fw(ident_step + 'groundColor="%.3f %.3f %.3f"\n' % grd_triple)
            fw(ident_step + 'skyColor="%.3f %.3f %.3f"\n' % sky_triple)

        for tex in bpy.data.textures:
            if tex.type == 'IMAGE' and tex.image:
                namemat = tex.name
                pic = tex.image
                basename = quoteattr(bpy.path.basename(pic.filepath))

                if namemat == 'back':
                    fw(ident_step + 'backUrl=%s\n' % basename)
                elif namemat == 'bottom':
                    fw(ident_step + 'bottomUrl=%s\n' % basename)
                elif namemat == 'front':
                    fw(ident_step + 'frontUrl=%s\n' % basename)
                elif namemat == 'left':
                    fw(ident_step + 'leftUrl=%s\n' % basename)
                elif namemat == 'right':
                    fw(ident_step + 'rightUrl=%s\n' % basename)
                elif namemat == 'top':
                    fw(ident_step + 'topUrl=%s\n' % basename)

        fw(ident_step + '/>\n')

    # -------------------------------------------------------------------------
    # Export Object Hierarchy (recursively called)
    # -------------------------------------------------------------------------
    def export_object(ident, obj_main_parent, obj_main, obj_children):
        world = scene.world
        derived_dict = create_derived_objects(depsgraph, [obj_main])
        derived = derived_dict.get(obj_main)

        if use_hierarchy:
            obj_main_matrix_world = obj_main.matrix_world
            if obj_main_parent:
                obj_main_matrix = inverted64(obj_main_parent.matrix_world, obj_main_parent.name) @ obj_main_matrix_world
            else:
                obj_main_matrix = obj_main_matrix_world
            obj_main_matrix_world_invert = inverted64(obj_main_matrix_world, obj_main.name)  # float64: scales like 1e-16

            obj_main_id = quoteattr(unique_name(obj_main, obj_main.name, uuid_cache_object, clean_func=clean_def, sep="_"))

            ident = writeTransform_begin(ident, obj_main_matrix if obj_main_parent else global_matrix @ obj_main_matrix, suffix_quoted_str(obj_main_id, _TRANSFORM))

        # Set here just incase we dont enter the loop below.
        is_dummy_tx = False

        for obj, obj_matrix in (() if derived is None else derived):
            obj_type = obj.type

            if use_hierarchy:
                # make transform node relative
                obj_matrix = obj_main_matrix_world_invert @ obj_matrix
            else:
                obj_matrix = global_matrix @ obj_matrix

            # H3D - use for writing a dummy transform parent
            is_dummy_tx = False

            if obj_type == 'CAMERA':
                writeViewpoint(ident, obj, obj_matrix, scene)

                if use_h3d and scene.camera == obj:
                    view_id = uuid_cache_view[obj]
                    fw('%s<Transform DEF="%s">\n' % (ident, H3D_CAMERA_FOLLOW))
                    h3d_material_route.extend([
                        '<ROUTE fromNode="%s" fromField="totalPosition" toNode="%s" toField="translation" />' % (view_id, H3D_CAMERA_FOLLOW),
                        '<ROUTE fromNode="%s" fromField="totalOrientation" toNode="%s" toField="rotation" />' % (view_id, H3D_CAMERA_FOLLOW),
                    ])
                    is_dummy_tx = True
                    ident += '\t'

            elif obj_type in {'MESH', 'CURVE', 'SURFACE', 'FONT'}:
                if (obj_type != 'MESH') or (use_mesh_modifiers and obj.is_modified(scene, 'PREVIEW')):
                    obj_for_mesh = obj.evaluated_get(depsgraph) if use_mesh_modifiers else obj
                    try:
                        me = obj_for_mesh.to_mesh()
                    except:
                        me = None
                    do_remove = True
                else:
                    me = obj.data
                    do_remove = False

                if me is not None:
                    # ensure unique name, we could also do this by
                    # postponing mesh removal, but clearing data - TODO
                    if do_remove:
                        me_name_new = me_name_original = obj.name.rstrip("1234567890").rstrip(".")
                        count = 0
                        while me_name_new in mesh_name_set:
                            me_name_new = "%.17s.%03d" % (me_name_original, count)
                            count += 1
                        mesh_name_set.add(me_name_new)
                        mesh_name = me_name_new
                        del me_name_new, me_name_original, count
                    else:
                        mesh_name = me.name
                    # done

                    writeIndexedFaceSet(ident, obj, me, mesh_name, obj_matrix, world)

                    # free mesh created with to_mesh()
                    if do_remove:
                        obj_for_mesh.to_mesh_clear()

            elif obj_type == 'LIGHT':
                data = obj.data
                datatype = data.type
                if datatype == 'POINT':
                    writePointLight(ident, obj, obj_matrix, data, world)
                elif datatype == 'SPOT':
                    writeSpotLight(ident, obj, obj_matrix, data, world)
                elif datatype == 'SUN':
                    writeDirectionalLight(ident, obj, obj_matrix, data, world)
                else:
                    writeDirectionalLight(ident, obj, obj_matrix, data, world)

            elif obj_type == 'SPEAKER':
                data = obj.data
                writeSpeaker(ident, obj, obj_matrix, data, world)

            else:
                # print "Info: Ignoring [%s], object type [%s] not handle yet" % (object.name,object.getType)
                pass

        # ---------------------------------------------------------------------
        # write out children recursively
        # ---------------------------------------------------------------------
        for obj_child, obj_child_children in obj_children:
            export_object(ident, obj_main, obj_child, obj_child_children)

        if is_dummy_tx:
            ident = ident[:-1]
            fw('%s</Transform>\n' % ident)
            is_dummy_tx = False

        if use_hierarchy:
            ident = writeTransform_end(ident)

    # -------------------------------------------------------------------------
    # Main Export Function
    # -------------------------------------------------------------------------
    def export_main():
        world = scene.world

        # tag un-exported IDs
        bpy.data.meshes.tag(False)
        bpy.data.materials.tag(False)
        bpy.data.images.tag(False)
        bpy.data.textures.tag(False)
        bpy.data.sounds.tag(False)
        bpy.data.speakers.tag(False)

        if use_selection:
            if use_active_collection:
                objects = [obj for obj in view_layer.active_layer_collection.collection.all_objects if obj.select_get()]
            else:
                objects = [obj for obj in view_layer.objects if obj.visible_get(view_layer=view_layer)
                            and obj.select_get(view_layer=view_layer)]
        else:
            if use_active_collection:
                objects = view_layer.active_layer_collection.collection.all_objects
            else:
                objects = [obj for obj in view_layer.objects]

        if use_visible:
            objects = tuple(obj for obj in objects if obj.visible_get())

        # an LOD level the importer hid is not written, as in the X3D 4.0 export
        objects = [obj for obj in objects if not is_lod_hidden(obj) and not is_phong_headlight(obj)]

        light_space['value'] = color_space if any(
            obj.type in {'MESH', 'CURVE', 'SURFACE', 'FONT', 'META'} and any(slot.material for slot in obj.material_slots)
            for obj in objects) else 'AS_IS'

        print('Info: starting X3D export to %r...' % file.name)
        ident = ''
        ident = writeHeader(ident)

        writeNavigationInfo(ident, scene, any(obj.type == 'LIGHT' for obj in objects))
        writeBackground(ident, world)
        writeFog(ident, world)

        ident = '\t\t'

        if use_hierarchy:
            objects_hierarchy = build_hierarchy(objects)
        else:
            objects_hierarchy = ((obj, []) for obj in objects)

        for obj_main, obj_main_children in objects_hierarchy:
            export_object(ident, None, obj_main, obj_main_children)

        ident = writeFooter(ident)

    export_main()

    # -------------------------------------------------------------------------
    # global cleanup
    # -------------------------------------------------------------------------
    file.close()

    if use_h3d:
        bpy.data.materials.remove(gpu_shader_dummy_mat)

    if copy_set:
        for c in copy_set:
            logger.info("copy_set item %r" % (c,))
        from .file_safety import path_reference_copy   # bpy_extras' copy follows /dev/zero forever (2.7.3)
        path_reference_copy(copy_set, report=logger.warning)
    else:
        logger.info("no items in copy_set")

    print('Info: finished X3D export to %r' % file.name)


##########################################################
# Callbacks, needed before Main
##########################################################


def gzip_open_utf8(filepath, mode, header_name=None):
    """Workaround for py3k only allowing binary gzip writing.

    ``header_name`` is the file name recorded in the gzip header (default: ``filepath``'s), so a document written
    to a temporary name and renamed afterwards still carries its final name."""

    import gzip

    # need to investigate encoding
    if header_name is None:
        file = gzip.open(filepath, mode)
    else:
        raw = open(filepath, mode + 'b' if 'b' not in mode else mode)
        file = gzip.GzipFile(filename=header_name, mode=mode, fileobj=raw)
        close_gzip = file.close

        def close_both():
            try:
                close_gzip()
            finally:
                raw.close()

        file.close = close_both
    write_real = file.write

    def write_wrap(data):
        return write_real(data.encode("utf-8"))

    file.write = write_wrap

    return file


_NUMBER_CHUNK = re.compile(r"^[\s0-9eE+\-.,naifNAIF]*$")
_NON_FINITE = re.compile(r"(?<![\w.])-?(?:nan|inf)(?![\w.])", re.IGNORECASE)
# a quoted attribute value made of number characters only, e.g. scale="0.010000 0.010000 inf" (a -inf object scale)
_NUMBER_VALUE = re.compile(r"""(=)(["'])([\s0-9eE+\-.,naifNAIF]*)\2""")


class _FiniteNumbers:
    """The legacy (X3D 3.3) writer's file, with ``nan`` and ``inf`` in its number runs written as 0.

    The X3D 3.3 writer has no export gate and formats Blender's floats with ``%f``: a NaN vertex became
    ``point="nan ..."``, which x3d.py accepts and no browser reads (chaos round 2.7.3). Only a chunk made of nothing
    but number characters is touched, so a DEF or a text named "nan" is left alone. ``replaced`` counts the repairs."""

    def __init__(self, file):
        self._file = file
        self.replaced = 0

    def write(self, data):
        if "nan" in data or "inf" in data:
            if _NUMBER_CHUNK.match(data):
                data, count = _NON_FINITE.subn("0", data)
                self.replaced += count
            else:                               # whole attributes, as the Transform writer writes them
                data = _NUMBER_VALUE.sub(self._value, data)
        return self._file.write(data)

    def _value(self, match):
        value, count = _NON_FINITE.subn("0", match.group(3))
        self.replaced += count
        return f"{match.group(1)}{match.group(2)}{value}{match.group(2)}"

    def __getattr__(self, attribute):
        return getattr(self._file, attribute)


class _NamedAs:
    """A file object that reports ``name`` instead of its own: the legacy writer derives the texture and shader
    folders and the ``filename`` meta from ``file.name``, and must see the target while it writes a temporary file."""

    def __init__(self, file, name):
        self._file = file
        self.name = name

    def __getattr__(self, attribute):
        return getattr(self._file, attribute)


def _write_replacing(target, use_compress, write):
    """Call ``write(file)`` on a temporary file beside ``target`` and move it over ``target`` only if it returns.

    An exception (disk full, a bug, an interrupt) removes the temporary file and leaves the previous ``target``
    byte-identical. The temporary file is in the target's folder, so the final ``os.replace`` is atomic."""
    import tempfile

    folder, base = os.path.split(os.path.abspath(target))
    handle, temporary = tempfile.mkstemp(prefix=f".{base}.", suffix=".x3d-partial", dir=folder)
    os.close(handle)
    try:
        with (gzip_open_utf8(temporary, 'w', header_name=base) if use_compress
              else open(temporary, 'w', encoding='utf-8')) as file:
            write(_NamedAs(file, target))
        if os.path.exists(target):
            try:  # keep the permissions of the file being replaced; mkstemp creates 0600
                os.chmod(temporary, os.stat(target).st_mode & 0o7777)
            except OSError:
                pass
        else:
            umask = os.umask(0)
            os.umask(umask)
            os.chmod(temporary, 0o666 & ~umask)
        os.replace(temporary, target)
    except BaseException:
        try:
            os.remove(temporary)
        except OSError:
            pass
        raise


def _publish_staged(stage, staged, target):
    """Move a staged export (sidecars first, the document last) into place as one transaction.

    Every file the export replaces is first moved into a backup folder inside ``stage``. If any step fails, the files
    already published are removed and the backups restored, so a failed export leaves the previous document *and* the
    sidecars it references byte-identical. A target path that is a directory is refused before anything is touched.
    """
    folder = os.path.dirname(target)
    names = [name for name in sorted(os.listdir(stage)) if os.path.join(stage, name) != staged]
    plan = [(os.path.join(stage, name), os.path.join(folder, name)) for name in names] + [(staged, target)]
    for _source, destination in plan:
        if os.path.isdir(destination):
            raise IsADirectoryError(f"cannot publish {destination!r}: a directory is in the way (nothing was changed)")
    backup = os.path.join(stage, ".backup")
    os.makedirs(backup)
    published, backed_up = [], []
    try:
        for source, destination in plan:
            if os.path.exists(destination):
                saved = os.path.join(backup, str(len(backed_up)))
                os.replace(destination, saved)
                backed_up.append((destination, saved))
            os.replace(source, destination)
            published.append(destination)
    except BaseException:
        for destination in published:
            try:
                os.remove(destination)
            except OSError:
                pass
        for destination, saved in backed_up:
            try:
                os.replace(saved, destination)
            except OSError:  # pragma: no cover - restoring is best effort; the backup stays in the stage folder
                logger.error("could not restore %r from %r", destination, saved)
        raise


def save(context,
         filepath,
         *,
         use_selection=True,
         use_active_collection=False,
         use_visible=False,
         use_mesh_modifiers=False,
         use_triangulate=False,
         use_normals=False,
         use_compress=False,
         use_hierarchy=True,
         use_h3d=False,
         global_matrix=None,
         path_mode='COPY',
         name_decorations=True,
         batch_mode='OFF',  # Options: 'OFF', 'COLLECTION', 'SCENE', 'OBJECT'
         use_batch_own_dir=False,  # Create separate directories for batch export
         meta_creator=None,
         meta_title=None,
         meta_description=None,
         meta_keywords=None,
         meta_reference=None,
         meta_license=None,
         x3d_version='X3D33',
         use_animation=False,
         animation_step=1,
         use_renderable=False,
         armature_animation='INTERPOLATORS',
         use_key_reduction=False,
         node_colors='OFF',
         use_bake_sky=False,
         bake_size=1024,
         color_space='AUTO',
         material_model='AUTO',
         use_receipt=False,
         ):
    from .export_pipeline import ExportSettings, export_filepath, save as pipeline_save

    logger.info("save: context %r to filepath %r" % (context, filepath))

    # The UI option decides the path; the environment variable remains as a
    # developer override for headless scripts.
    export_target = os.environ.get("BLENDER_X3D_EXPORT_TARGET", "AUTO").upper()

    settings = ExportSettings(
        filepath=export_filepath(filepath, use_compress),
        use_selection=use_selection,
        use_active_collection=use_active_collection,
        use_visible=use_visible,
        use_mesh_modifiers=use_mesh_modifiers,
        use_triangulate=use_triangulate,
        use_normals=use_normals,
        use_compress=use_compress,
        use_hierarchy=use_hierarchy,
        use_h3d=use_h3d,
        global_matrix=global_matrix,
        path_mode=path_mode,
        name_decorations=name_decorations,
        batch_mode=batch_mode,
        use_batch_own_dir=use_batch_own_dir,
        meta_creator=meta_creator,
        meta_title=meta_title,
        meta_description=meta_description,
        meta_keywords=meta_keywords,
        meta_reference=meta_reference,
        meta_license=meta_license,
        export_target=export_target,
        x3d_version=x3d_version,
        use_animation=use_animation,
        animation_step=animation_step,
        use_renderable=use_renderable,
        armature_animation=armature_animation,
        use_key_reduction=use_key_reduction,
        node_colors=node_colors,
        use_bake_sky=use_bake_sky,
        bake_size=bake_size,
        color_space=resolve_export_colour_space(color_space, getattr(context, "scene", None)),
        material_model=material_model,
        use_receipt=use_receipt,
    )
    logger.info("save: colour space %s", settings.color_space)

    def _legacy_writer(*, export_file, depsgraph, scene, view_layer, ir_scene, settings):
        del ir_scene
        logger.info("Export orchestration active; delegating current write to legacy emitter for %r", export_file)
        # Written to a temporary file and renamed, so a failure half way never truncates the previous document.
        def write(file):
            file = _FiniteNumbers(file)
            export(
                file,
                settings.global_matrix or mathutils.Matrix(),
                depsgraph,
                scene,
                view_layer,
                use_mesh_modifiers=settings.use_mesh_modifiers,
                use_selection=settings.use_selection,
                use_active_collection=settings.use_active_collection,
                use_visible=settings.use_visible,
                use_triangulate=settings.use_triangulate,
                use_normals=settings.use_normals,
                use_hierarchy=settings.use_hierarchy,
                use_h3d=settings.use_h3d,
                path_mode=settings.path_mode,
                name_decorations=settings.name_decorations,
                meta_creator=settings.meta_creator,
                meta_title=settings.meta_title,
                meta_description=settings.meta_description,
                meta_keywords=settings.meta_keywords,
                meta_reference=settings.meta_reference,
                meta_license=settings.meta_license,
                color_space=settings.color_space,
            )
            if file.replaced:
                logger.warning("The X3D 3.3 export wrote %d non-finite numbers (NaN or INF) as 0", file.replaced)

        _write_replacing(export_file, settings.use_compress, write)

    def _modern_writer(*, export_file, depsgraph, scene, view_layer, ir_scene, settings):
        del depsgraph, view_layer
        from .emit_x3d40 import export_ir_scene
        from .validate import validate_xml_file, validate_with_x3d_py
        from . import receipt as loss_receipt

        # The loss receipt (mapping/blender_rna.json rules): one stable line in the head always, the full receipt as a
        # sidecar when asked for. Computed before the write so the line is part of the validated document.
        receipt_entries = loss_receipt.for_export(ir_scene, scene)
        receipt_meta = loss_receipt.receipt_line(receipt_entries)

        logger.info("Writing X3D %s to %r", settings.document_version, export_file)
        # Stage the document and its sidecars (splat glb) in a scratch folder beside the target, validate the staged
        # bytes, and only then move them into place, so a failed export leaves the previous valid file untouched.
        import shutil
        import tempfile

        target = os.path.abspath(export_file)
        stage = tempfile.mkdtemp(prefix=".x3d-stage-", dir=os.path.dirname(target))
        try:
            staged = os.path.join(stage, os.path.basename(target))
            with (gzip_open_utf8(staged, 'w') if settings.use_compress else open(staged, 'w', encoding='utf-8')) as file:
                export_ir_scene(file, ir_scene, generator=f"{bl_info_copy['name']} v{'.'.join(map(str, bl_info_copy['version']))}",
                                version=settings.document_version, colour_space=settings.color_space,
                                receipt_meta=receipt_meta)
            for message in ir_scene.diagnostics:
                logger.info("X3D 4.0 export note: %s", message)

            validation = validate_xml_file(staged)   # reads a compressed export too
            if validation.valid:
                for warning in validation.warnings:
                    logger.warning("X3D 4.0 validation warning for %r: %s", export_file, warning)
            else:
                for error in validation.errors:
                    logger.error("X3D 4.0 validation error for %r: %s", export_file, error)
                raise ValueError(f"X3D 4.0 export validation failed for {export_file}: {'; '.join(validation.errors)}")
            semantic = validate_with_x3d_py(staged)
            if semantic is not None:
                for warning in semantic.warnings:
                    logger.warning("x3d.py: %s", warning)
                for error in semantic.errors:
                    logger.error("x3d.py: %s", error)
                if semantic.errors and os.environ.get("X3D_EXPORT_VALIDATION", "strict").lower() != "warn":
                    raise ValueError(f"X3D semantic validation failed for {export_file}: {'; '.join(semantic.errors[:5])}"
                                     " (set X3D_EXPORT_VALIDATION=warn to export anyway)")
            if loss_receipt.sidecar_requested(getattr(settings, "use_receipt", False)):
                loss_receipt.write_sidecar(staged + ".receipt.json", loss_receipt.build_receipt(
                    receipt_entries, notes=ir_scene.diagnostics, subject=loss_receipt.subject_of(staged),
                    tools={"addon": f"{bl_info_copy['name']} {'.'.join(map(str, bl_info_copy['version']))}",
                           "blender": bpy.app.version_string, "x3d_version": settings.document_version},
                    prev=loss_receipt.prev_from_meta(getattr(ir_scene.metadata, "entries", ()))))
            _publish_staged(stage, staged, target)
        finally:
            shutil.rmtree(stage, ignore_errors=True)

    writer = _modern_writer if settings.use_modern_path else _legacy_writer
    with matrix_safety.recursion_headroom():
        result = pipeline_save(context, settings, writer)
    logger.info("Export completed")
    return result

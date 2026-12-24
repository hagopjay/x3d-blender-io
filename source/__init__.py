# SPDX-FileCopyrightText: 2011-2024 Blender Foundation
#
# SPDX-License-Identifier: GPL-3.0-or-later

bl_info = {
    "name": "X3D Blender I/O",
    "description": "Import-Export X3D, Import VRML2",
    "author": "HagopJay; upstream maintainer: Bujus_Krachus",
    "version": (2, 9, 1),
    "blender": (4, 2, 0),
    "location": "",
    "warning": "",
    "doc_url": "",
    'tracker_url': "https://github.com/hagopjay/x3d-blender-io/issues",
    'support': 'COMMUNITY',
    "category": "IO",
}
bl_info_copy = bl_info.copy()


if "bpy" in locals():
    import importlib

    if "import_x3d" in locals():
        importlib.reload(import_x3d)
    if "export_x3d" in locals():
        importlib.reload(export_x3d)

import bpy
from bpy.props import (
    IntProperty,
    BoolProperty,
    EnumProperty,
    FloatProperty,
    StringProperty,
    CollectionProperty,
)
from bpy_extras.io_utils import (
    ImportHelper,
    ExportHelper,
    orientation_helper,
    axis_conversion
)
from bpy.types import (
    Operator,
    OperatorFileListElement,
)
from bpy_extras.io_utils import (
    poll_file_object_drop,
)

from .translations import get_language, translate
from .prefs import X3D_Preferences
from . import interaction_ui
from . import behaviour_activity
from . import behaviour_style
from . import behaviour_nodes
from . import behaviour_play
from . import behaviour_presets
from . import springbone_blender

blender_version = bpy.app.version
blender_version_higher_279 = blender_version[0] > 2 or (blender_version[0] == 2 and blender_version[1] >= 79)
blender_version_higher_44 = blender_version[0] > 4 and blender_version[1] >= 4

lang = get_language()

@orientation_helper(axis_forward='-Z', axis_up='Y')
class ImportX3D(bpy.types.Operator, ImportHelper):
    """Import an X3D or VRML2 file"""
    bl_idname = "import_scene.x3d"
    bl_label = translate(lang,"import")
    bl_options = {'PRESET', 'UNDO'}

    filename_ext = ".x3d"

    filter_glob: StringProperty(default="*.x3d;*.wrl;*x3dv;*.x3dz", options={'HIDDEN'})

    files: CollectionProperty(
        name="File Path",
        type=OperatorFileListElement,
    )
    directory: StringProperty(
        subtype='DIR_PATH',
    )

    def _file_unit_update(self, context):
        if self.file_unit == 'CUSTOM':
            return
        UNITS_FACTOR = {'M': 1.0, 'DM': 0.1, 'CM': 0.01, 'MM': 0.001, 'IN': 0.0254}
        self.global_scale = UNITS_FACTOR[self.file_unit]

    file_unit: EnumProperty(
        name=translate(lang, "file_unit"),
        items=(('M', translate(lang, "meter"), translate(lang, "meter_description")),
               ('DM', translate(lang,"decimeter"), translate(lang, "decimeter_description")),
               ('CM', translate(lang, "centimeter"), translate(lang, "centimeter_description")),
               ('MM', translate(lang, "milimeter"), translate(lang, "milimeter_description")),
               ('IN', translate(lang, "inch"), translate(lang, "inch_description")),
               ('CUSTOM', translate(lang, "custom"), translate(lang, "custom_description")),
               ),
        description=translate(lang, "file_unit_description"),
        default='M',
        update=_file_unit_update,
    )

    global_scale: FloatProperty(
        name=translate(lang, "scale"),
        min=0.001, max=1000.0,
        default=1.0,
        precision=4,
        step=1.0,
        description=translate(lang, "scale_description"),
    )

    use_behaviour_graph: BoolProperty(
        name="Behaviour as node graph",
        description="Build an X3D Behaviour node tree from the file's sensors, timers, interpolators and ROUTEs, "
                    "so they can be seen and rewired in the node editor (proof of concept; XML encoding only)",
        default=False,
    )
    as_collection: BoolProperty(
        name=translate(lang, "as_collection"),
        description=translate(lang, "as_collection_description"),
        default=False,
    )

    gpu_instances: BoolProperty(
        name=translate(lang, "gpu_instances"),
        description=translate(lang, "gpu_instances_description"),
        default=False,
    )

    keep_hierarchy: BoolProperty(
        name=translate(lang, "keep_hierarchy"),
        description=translate(lang, "keep_hierarchy_description"),
        default=True,
    )

    physics: BoolProperty(
        name=translate(lang, "physics"),
        description=translate(lang, "physics_description"),
        default=True,
    )

    solidify: BoolProperty(
        name=translate(lang, "solidify"),
        description=translate(lang, "solidify_description"),
        default=False,
    )

    solidify_value: FloatProperty(
        name=translate(lang, "solidify_value"),
        min=-10.0, max=10.0,
        default=0.1,
        precision=2,
        step=1.0,
        description=translate(lang, "solidify_value_description"),
    )

    circle_divisions: IntProperty(
        name=translate(lang, "circle_divisions"),
        min=0, max=512,
        default=0,
        description=translate(lang, "circle_divisions_description"),
    )

    color_space: EnumProperty(
        name=translate(lang, "color_space"),
        items=(('AUTO', translate(lang, "color_space_auto"), translate(lang, "color_space_auto_description")),
               ('AS_IS', translate(lang, "color_space_as_is"), translate(lang, "color_space_as_is_description")),
               ('SRGB', translate(lang, "color_space_srgb"), translate(lang, "color_space_srgb_description"))),
        default='AUTO',
        description=translate(lang, "color_space_description"),
    )

    light_units: EnumProperty(
        name=translate(lang, "light_units"),
        items=(('AUTO', translate(lang, "light_units_auto"), translate(lang, "light_units_auto_description")),
               ('BLENDER', translate(lang, "light_units_blender"), translate(lang, "light_units_blender_description")),
               ('X_ITE', translate(lang, "light_units_x_ite"), translate(lang, "light_units_x_ite_description"))),
        default='AUTO',
        description=translate(lang, "light_units_description"),
    )

    x3d_lighting: EnumProperty(
        name=translate(lang, "x3d_lighting"),
        items=(('AUTO', translate(lang, "x3d_lighting_auto"), translate(lang, "x3d_lighting_auto_description")),
               ('OFF', translate(lang, "x3d_lighting_off"), translate(lang, "x3d_lighting_off_description")),
               ('LINEAR_VALUES', translate(lang, "x3d_lighting_linear_values"),
                translate(lang, "x3d_lighting_linear_values_description")),
               ('DISPLAY', translate(lang, "x3d_lighting_display"), translate(lang, "x3d_lighting_display_description")),
               ('SRGB_DECODED', translate(lang, "x3d_lighting_srgb_decoded"),
                translate(lang, "x3d_lighting_srgb_decoded_description"))),
        default='AUTO',
        description=translate(lang, "x3d_lighting_description"),
    )

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        import_ui_general(layout, self)
        import_ui_transform(layout, self)
        import_ui_mesh(layout, self)
        layout.prop(self, "use_behaviour_graph")

    def execute(self, context):
        from . import import_x3d

        keywords = self.as_keywords(ignore=("axis_forward",
                                            "axis_up",
                                            "file_unit",
                                            "filter_glob",
                                            "use_behaviour_graph",
                                            ))
        global_matrix = axis_conversion(from_forward=self.axis_forward,
                                        from_up=self.axis_up,
                                        ).to_4x4()
        keywords["global_matrix"] = global_matrix
        keywords["defer_route_losses"] = self.use_behaviour_graph     # reported below, once the graph says which it kept

        from .matrix_safety import recursion_headroom
        actions_before = set(bpy.data.actions)          # the graph may drop what this import bakes, nothing older
        with recursion_headroom():      # the tree is walked by recursion: deep files need the headroom (2.7.3)
            result = import_x3d.load(context, **keywords)
        if 'CANCELLED' in result:
            for message in import_x3d.load_errors:
                self.report({'WARNING'}, message)       # ERROR would raise in a script that calls the operator
            import_x3d.deferred_route_losses.clear()
            return result
        if self.use_behaviour_graph and 'FINISHED' in result:
            made = set(bpy.data.actions) - actions_before
            for message in behaviour_nodes.import_graph(context.scene, self.filepath, new_actions=made):
                self.report({'INFO'}, message)
            _drop_losses_the_graph_kept(context.scene)
            graph = behaviour_nodes.read(context.scene) if import_x3d.deferred_route_losses else None
            import_x3d.report_deferred_route_losses(context, _kept_route_test(graph) if graph is not None else None)
            tree = getattr(context.scene, "x3d_behaviour_tree", None)
            if tree is not None:      # say where the graph went: the import used to end with nothing on screen
                area = behaviour_nodes.show_tree(context, tree)
                self.report({'INFO'}, behaviour_nodes.import_summary(tree, area))
        return result

    def invoke(self, context, event):
        return self.invoke_popup(context)

def import_ui_general(layout, operator):
    header, body = layout.panel("IMPORT_SCENE_OT_x3d_general", default_closed=False)
    header.label(text=translate(lang, "label_general"))
    if body:
        line = body.row(align=True)
        line.prop(operator, "as_collection")

        line = body.row(align=True)
        line.prop(operator, "gpu_instances")

        line = body.row(align=True)
        line.prop(operator, "keep_hierarchy")

        line = body.row(align=True)
        line.prop(operator, "physics")

def import_ui_transform(layout, operator):
    header, body = layout.panel("IMPORT_SCENE_OT_x3d_transform", default_closed=False)
    header.label(text=translate(lang, "label_transform"))
    if body:
        line = body.row(align=True)
        line.prop(operator, "file_unit")

        sub = body.row(align=True)
        sub.enabled = operator.file_unit == 'CUSTOM'
        sub.prop(operator, "global_scale")

        line = body.row(align=True)
        line.prop(operator, "axis_forward")
        line = body.row(align=True)
        line.prop(operator, "axis_up")

def import_ui_mesh(layout, operator):
    header, body = layout.panel("IMPORT_SCENE_OT_x3d_mesh", default_closed=False)
    header.label(text=translate(lang, "label_mesh"))
    if body:
        line = body.row(align=True)
        line.prop(operator, "solidify")

        sub = body.row(align=True)
        sub.enabled = operator.solidify == True
        sub.prop(operator, "solidify_value")

        line = body.row(align=True)
        line.prop(operator, "circle_divisions")

        line = body.row(align=True)
        line.prop(operator, "color_space")

        line = body.row(align=True)
        line.prop(operator, "light_units")

        line = body.row(align=True)
        line.prop(operator, "x3d_lighting")


def _kept_route_test(graph):
    """A function that is true for a "ROUTE not imported" loss record whose ROUTE is held by ``graph``."""
    from . import behaviour_graph as bg
    held = {bg._canonical_route(graph, route) for route in graph.routes}

    def kept(record):
        if record.get("kind") != "route" or record.get("detail") != "ROUTE not imported":
            return False
        try:
            source, destination = record["node"].split(" -> ")
            route = bg.Route(*source.rsplit(".", 1), *destination.rsplit(".", 1))
        except (KeyError, ValueError, TypeError):
            return False
        return bg._canonical_route(graph, route) in held
    return kept


def _drop_losses_the_graph_kept(scene):
    """The importer lists every ROUTE it did not turn into keyframes or triggers as lost, before the behaviour graph
    exists. A ROUTE that is now a link in the scene's node tree is not lost: take it out of ``x3d_import_losses``.
    A ROUTE the tree does not hold (an end that was not imported, a field the node has no socket for) stays listed."""
    import json
    raw = scene.get("x3d_import_losses")
    graph = behaviour_nodes.read(scene) if raw else None
    if graph is None:
        return
    try:
        losses = json.loads(raw)
    except ValueError:
        return
    kept = _kept_route_test(graph)
    left = [record for record in losses if not kept(record)]
    if len(left) == len(losses):
        return
    if left:
        scene["x3d_import_losses"] = json.dumps(left)
    else:
        del scene["x3d_import_losses"]


def _scene_imported_animation(scene):
    """True for a scene whose X3D import made animation and which still holds imported content."""
    from .extract import IMPORTED_ANIMATION_PROPERTY, imported_scene_property
    return bool(imported_scene_property(scene, IMPORTED_ANIMATION_PROPERTY))


@orientation_helper(axis_forward='-Z', axis_up='Y')
class ExportX3D(bpy.types.Operator, ExportHelper):
    """Export selection to Extensible 3D file (.x3d)"""
    bl_idname = "export_scene.x3d"
    bl_label = translate(lang, "export")
    bl_options = {'PRESET'}

    filename_ext = ".x3d"
    filter_glob: StringProperty(default="*.x3d", options={'HIDDEN'})

    x3d_version: EnumProperty(
        name="X3D Version",
        description="Which X3D encoding to write",
        items=(
            ('X3D33',
             "X3D 3.3 (Material, classic)",
             "Legacy exporter: Phong Material, lights, cameras, hierarchy. Widest viewer support"),
            ('X3D40',
             "X3D 4.0 (Material or PhysicalMaterial)",
             "PhysicalMaterial (PBR) or, for a scene imported from Material-lit X3D, Material (see Materials), with "
             "glTF-style textures, UVs, normals, vertex colours, DEF/USE sharing, hierarchy, lights, cameras, "
             "animation and HAnim. Gaussian splats degrade to PointSet (X3D 4.1 writes GaussianSplats)"),
            ('X3D41',
             "X3D 4.1 draft (GaussianSplats)",
             "Everything in 4.0 plus the draft GaussianSplats node for splat point clouds. "
             "No shipping browser renders the node yet"),
        ),
        default='X3D40',   # robustness plan v3, decision 1: X3D 4.0 is the default from 2.7.0
    )
    color_space: EnumProperty(
        name=translate(lang, "export_color_space"),
        items=(('AUTO', translate(lang, "color_space_auto"), translate(lang, "export_color_space_auto_description")),
               ('AS_IS', translate(lang, "color_space_as_is"), translate(lang, "export_color_space_as_is_description")),
               ('SRGB', translate(lang, "color_space_srgb"), translate(lang, "export_color_space_srgb_description"))),
        default='AUTO',
        description=translate(lang, "export_color_space_description"),
    )
    material_model: EnumProperty(
        name=translate(lang, "export_material_model"),
        items=(('AUTO', translate(lang, "material_model_auto"), translate(lang, "material_model_auto_description")),
               ('CLASSIC', translate(lang, "material_model_classic"), translate(lang, "material_model_classic_description")),
               ('PHYSICAL', translate(lang, "material_model_physical"), translate(lang, "material_model_physical_description"))),
        default='AUTO',
        description=translate(lang, "export_material_model_description"),
    )
    use_animation: BoolProperty(
        name="Animation",
        description="X3D 4.0 and 4.1 only: sample object transforms over the scene frame range into TimeSensor and interpolator nodes. "
                    "Off unless set, except for a scene imported from X3D with animation, which keeps it",
        default=False,
        # the dialog sets it for a scene imported with animation (invoke); Blender would remember that value and put it
        # on the next export's dialog, whatever the scene
        options={'SKIP_SAVE'},
    )
    animation_step: IntProperty(
        name="Frame Step",
        description="Sample every Nth frame when exporting animation",
        default=1,
        min=1,
        max=100,
    )

    armature_animation: EnumProperty(
        name=translate(lang, "armature_animation"),
        items=(('INTERPOLATORS', translate(lang, "armature_interpolators"), translate(lang, "armature_interpolators_description")),
               ('MOTION', translate(lang, "armature_motion"), translate(lang, "armature_motion_description"))),
        default='INTERPOLATORS',
        description=translate(lang, "armature_animation_description"),
    )
    use_key_reduction: BoolProperty(
        name=translate(lang, "key_reduction"),
        description=translate(lang, "key_reduction_description"),
        default=False,
    )

    def _batch_mode_update(self, context):
        if self.batch_mode == 'SCENE' or self.batch_mode == 'COLLECTION':
            self.use_visible = False
            self.use_selection = False
            self.use_active_collection = False
            return
    batch_mode: EnumProperty(
        name="Batch Mode",
        items=(('OFF',
                translate(lang, "batch_off"),
                translate(lang, "batch_off_description")),
               ('COLLECTION',
                translate(lang, "batch_collection"),
                translate(lang, "batch_collection_description")),
               ('OBJECT',
                translate(lang, "batch_object"),
                translate(lang, "batch_object_description")),
               ('OBJECT_HIERARCHY',
                translate(lang, "batch_object_hierarchy"),
                translate(lang, "batch_object_hierarchy_description")),
               ('SCENE',
                translate(lang, "batch_scene"),
                translate(lang, "batch_scene_description")),
               ),
        update=_batch_mode_update,
    )
    use_batch_own_dir: BoolProperty(
        name=translate(lang, "batch_dir"),
        description=translate(lang, "batch_dir_description"),
        default=False,
    )

    use_selection: BoolProperty(
        name=translate(lang, "selection_only"),
        description=translate(lang, "selection_only_description"),
        default=False,
    )
    use_visible: BoolProperty(
        name=translate(lang, "visible_only"),
        description=translate(lang, "visible_only_description"),
        default=False,
    )
    use_renderable: BoolProperty(
        name=translate(lang, "renderable_only"),
        description=translate(lang, "renderable_only_description"),
        default=True,
    )
    use_active_collection: BoolProperty(
        name=translate(lang, "active_collection_only"),
        description=translate(lang, "active_collection_only_description"),
        default=False,
    )
    use_mesh_modifiers: BoolProperty(
        name=translate(lang, "apply_modifiers"),
        description=translate(lang, "apply_modifiers_description"),
        default=True,
    )
    use_triangulate: BoolProperty(
        name=translate(lang, "triangulate"),
        description=translate(lang, "triangulate_description"),
        default=False,
    )
    use_normals: BoolProperty(
        name=translate(lang, "normals"),
        description=translate(lang, "normals_description"),
        default=False,
    )
    node_colors: EnumProperty(
        name=translate(lang, "node_colors"),
        items=(('OFF', translate(lang, "node_colors_off"), translate(lang, "node_colors_off_description")),
               ('IMAGE', translate(lang, "node_colors_image"), translate(lang, "node_colors_image_description")),
               ('COLOR', translate(lang, "node_colors_color"), translate(lang, "node_colors_color_description"))),
        default='OFF',
        description=translate(lang, "node_colors_description"),
    )
    use_bake_sky: BoolProperty(
        name=translate(lang, "bake_sky"),
        description=translate(lang, "bake_sky_description"),
        default=False,
    )
    bake_size: IntProperty(
        name=translate(lang, "bake_size"),
        description=translate(lang, "bake_size_description"),
        default=1024,
        min=16,
        max=8192,
        subtype='PIXEL',
    )
    use_compress: BoolProperty(
        name=translate(lang, "compress"),
        description=translate(lang, "compress_description"),
        default=False,
    )
    use_hierarchy: BoolProperty(
        name=translate(lang, "hierarchy"),
        description=translate(lang, "hierarchy_description"),
        default=True,
    )
    name_decorations: BoolProperty(
        name=translate(lang, "name_decorations"),
        description=translate(lang, "name_decorations_description"),
        default=True,
    )

    def _h3d_update(self, context):
        """Disable h3d permanently even if set programmatically"""
        if blender_version_higher_279:
            self.use_h3d = False
    use_h3d: BoolProperty(
        name=translate(lang, "h3d_extensions"),
        description=translate(lang, "h3d_extensions_description"),
        default=False,
        update=_h3d_update,
    )

    def _file_unit_update(self, context):
        if self.file_unit == 'CUSTOM':
            return
        UNITS_FACTOR = {'M': 1.0, 'DM': 10.0, 'CM': 100.0, 'MM': 1000.0, 'IN': 1.0 / 0.0254}
        self.global_scale = UNITS_FACTOR[self.file_unit]

    file_unit: EnumProperty(
        name=translate(lang, "file_unit"),
        items=(('M', translate(lang, "meter"), translate(lang, "meter_description")),
               ('DM', translate(lang, "decimeter"), translate(lang, "decimeter_description")),
               ('CM', translate(lang, "centimeter"), translate(lang, "centimeter_description")),
               ('MM', translate(lang, "milimeter"), translate(lang, "milimeter_description")),
               ('IN', translate(lang, "inch"), translate(lang, "inch_description")),
               ('CUSTOM', translate(lang, "custom"), translate(lang, "custom_description")),
               ),
        description=translate(lang, "file_unit_description"),
        default='M',
        update=_file_unit_update,
    )

    global_scale: FloatProperty(
        name="Scale",
        min=0.01, max=1000.0,
        default=1.0,
        precision=4,
        step=1.0,
        description=translate(lang, "scale_description"),
    )

    path_mode: EnumProperty(
        name=translate(lang, "path_mode_name"),
        description= translate(lang, "path_mode_description"),
        #   A subset of the items in bpy_extras.io_utils.path_reference_mode
        items=(
            ('RELATIVE', translate(lang,"relative_mode"), translate(lang, "relative_mode_description")),
            ('STRIP', translate(lang,"strip_mode"), translate(lang, "strip_mode_description")),
            ('COPY', translate(lang, "copy_mode"), translate(lang, "copy_mode_description")),
        ),
        default='COPY',
    )

    meta_creator: StringProperty(
        name=translate(lang, "meta_creator"),
        default="",
        description=translate(lang, "meta_creator_description"),
    )
    meta_title: StringProperty(
        name=translate(lang, "meta_title"),
        default="",
        description=translate(lang, "meta_title_description"),
    )
    meta_description: StringProperty(
        name=translate(lang, "meta_description"),
        default="",
        description=translate(lang, "meta_description_description"),
    )
    meta_keywords: StringProperty(
        name=translate(lang, "meta_keywords"),
        default="",
        description=translate(lang, "meta_keywords_description"),
    )
    meta_reference: StringProperty(
        name=translate(lang, "meta_reference"),
        default="",
        description=translate(lang, "meta_reference_description"),
    )

    meta_license: EnumProperty(
        name=translate(lang, "meta_license"),
        description=translate(lang, "meta_license_description"),
        items=(('NONE',
                translate(lang, "meta_license_none"),
                translate(lang, "meta_license_none_description")),
               ('CUSTOM',
                translate(lang, "custom"),
                translate(lang, "meta_license_custom_description")),
               None, # Creative Commons (CC) Licenses
               ('CC_BY_4.0',
                translate(lang, "meta_license_CC_BY_4.0"),
                translate(lang, "meta_license_CC_BY_4.0_description")),
               ('CC_BY-SA_4.0',
                translate(lang, "meta_license_CC_BY-SA_4.0"),
                translate(lang, "meta_license_CC_BY-SA_4.0_description")),
               ('CC_BY-NC_4.0',
                translate(lang, "meta_license_CC_BY-NC_4.0"),
                translate(lang, "meta_license_CC_BY-NC_4.0_description")),
               ('CC0_1.0',
                translate(lang, "meta_license_CC0_1.0"),
                translate(lang, "meta_license_CC0_1.0_description")),
               ('CC_BY-ND_4.0',
                translate(lang, "meta_license_CC_BY-ND_4.0"),
                translate(lang, "meta_license_CC_BY-ND_4.0_description")),
                None, # Open Source & Free Culture Licenses
               ('GPL_v3',
                translate(lang, "meta_license_GPL_v3"),
                translate(lang, "meta_license_GPL_v3_description")),
               ('GPL_v2',
                translate(lang, "meta_license_GPL_v2"),
                translate(lang, "meta_license_GPL_v2_description")),
               ('LGPL_v3',
                translate(lang, "meta_license_LGPL_v3"),
                translate(lang, "meta_license_LGPL_v3_description")),
               ('LGPL_v2.1',
                translate(lang, "meta_license_LGPL_v2.1"),
                translate(lang, "meta_license_LGPL_v2.1_description")),
               ('MIT_License',
                translate(lang, "meta_license_MIT_License"),
                translate(lang, "meta_license_MIT_License_description")),
               ('MIT_No_Attribution',
                translate(lang, "meta_license_MIT_No_Attribution"),
                translate(lang, "meta_license_MIT_No_Attribution_description")),
               ('Apache_2.0',
                translate(lang, "meta_license_Apache_2.0"),
                translate(lang, "meta_license_Apache_2.0_description")),
               ('BSD_3',
                translate(lang, "meta_license_BSD_3"),
                translate(lang, "meta_license_BSD_3_description")),
               ('BSD_2',
                translate(lang, "meta_license_BSD_2"),
                translate(lang, "meta_license_BSD_2_description")),
               ('BSD_1',
                translate(lang, "meta_license_BSD_1"),
                translate(lang, "meta_license_BSD_1_description")),
               ('Mozilla_2.0',
                translate(lang, "meta_license_Mozilla_2.0"),
                translate(lang, "meta_license_Mozilla_2.0_description")),
               ('Pixar',
                translate(lang, "meta_license_Pixar"),
                translate(lang, "meta_license_Pixar_description")),
               None, # Proprietary & Commercial Licenses
               ('Standard_Royalty-Free',
                translate(lang, "meta_license_Standard_Royalty-Free"),
                translate(lang, "meta_license_Standard_Royalty-Free_description")),
               ('Extended_Commercial',
                translate(lang, "meta_license_Extended_Commercial"),
                translate(lang, "meta_license_Extended_Commercial_description")),
               None, # Public Domain & Government Licenses
               ('Public_Domain',
                translate(lang, "meta_license_Public_Domain"),
                translate(lang, "meta_license_Public_Domain_description")),
               ('Unlicense',
                translate(lang, "meta_license_Unlicense"),
                translate(lang, "meta_license_Unlicense_description")),
               ('NOSA_1.3',
                translate(lang, "meta_license_NOSA_1.3"),
                translate(lang, "meta_license_NOSA_1.3_description")),
               ),
    )

    use_receipt: BoolProperty(
        name="Loss receipt",
        description="Also write <file>.receipt.json: every value this X3D 4.0 export dropped, approximated or clamped, "
                    "with its mapping row (the head always carries the receipt's hash line)",
        default=False,
    )

    def _meta_license_custom_update(self, context):
        if self.file_unit != 'CUSTOM':
            return
        self.license = self.meta_license_custom
    meta_license_custom: StringProperty(
        name=translate(lang, "meta_license_custom"),
        default="",
        description=translate(lang, "meta_license_custom_description"),
        update = _meta_license_custom_update,
    )

    def invoke(self, context, event):
        if not self.properties.is_property_set("use_animation") and _scene_imported_animation(context.scene):
            self.use_animation = True   # the dialog shows what the export will do
        return super().invoke(context, event)

    @property
    def check_extension(self):
        return self.batch_mode == 'OFF'

    def execute(self, context):
        from . import export_x3d

        from mathutils import Matrix

        keywords = self.as_keywords(ignore=("axis_forward",
                                            "axis_up",
                                            "file_unit",
                                            "global_scale",
                                            "check_existing",
                                            "filter_glob",
                                            "meta_license_custom",
                                            ))
        global_matrix = axis_conversion(to_forward=self.axis_forward,
                                        to_up=self.axis_up,
                                        ).to_4x4() @ Matrix.Scale(self.global_scale, 4)
        keywords["global_matrix"] = global_matrix
        if self.meta_license == 'CUSTOM' and self.meta_license_custom:
            keywords["meta_license"] = self.meta_license_custom
        if not self.properties.is_property_set("use_animation") and _scene_imported_animation(context.scene):
            # a scene imported from X3D with interpolators keeps its animation, unless Animation was set (off) by hand
            keywords["use_animation"] = True

        return export_x3d.save(context, **keywords)

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False

        export_ui_include(layout, self)
        export_ui_transform(layout, self)
        export_ui_mesh(layout, self)
        export_ui_external_resource(layout, self)
        export_ui_meta_data(layout, self)

def export_ui_include(layout, operator):
    header, body = layout.panel("EXPORT_SCENE_OT_x3d_include", default_closed=False)
    header.label(text=translate(lang, "label_include"))
    if body:
        body.prop(operator, "x3d_version")
        body.prop(operator, "color_space")
        sub = body.column()
        sub.enabled = operator.x3d_version in {'X3D40', 'X3D41'}
        sub.prop(operator, "material_model")
        row = body.row(align=True)
        row.prop(operator, "batch_mode")
        sub = row.row(align=True)
        sub.prop(operator, "use_batch_own_dir", text="", icon='NEWFOLDER')

        sublayout = body.column(heading="Limit to")
        sublayout.enabled = (operator.batch_mode == 'OFF' or operator.batch_mode == 'OBJECT'
                             or operator.batch_mode == 'OBJECT_HIERARCHY')
        sublayout.prop(operator, "use_selection")
        sublayout.prop(operator, "use_visible")
        sublayout.prop(operator, "use_active_collection")
        sub = body.column()
        sub.enabled = operator.x3d_version in {'X3D40', 'X3D41'}
        sub.prop(operator, "use_renderable")

        sublayout = body.column(heading="Include data")
        sublayout.enabled = True
        sublayout.prop(operator, "use_hierarchy")
        sublayout.prop(operator, "name_decorations")
        # keeping h3d disabled for now as the underlying gpu.export_shader() got removed since 2.80
        # see https://projects.blender.org/blender/blender-addons/issues/79991 for details
        # when readding it, don't forget to change the description
        # layout.prop(operator, "use_h3d")
        col = body.column()
        col.enabled = not blender_version_higher_279
        col.prop(operator, "use_h3d")

def export_ui_transform(layout, operator):
    header, body = layout.panel("EXPORT_SCENE_OT_x3d_transform", default_closed=False)
    header.label(text=translate(lang, "label_transform"))
    if body:
        line = body.row(align=True)
        line.prop(operator, "file_unit")

        sub = body.row(align=True)
        sub.enabled = operator.file_unit == 'CUSTOM'
        sub.prop(operator, "global_scale")

        line = body.row(align=True)
        line.prop(operator, "axis_forward")
        line = body.row(align=True)
        line.prop(operator, "axis_up")

def export_ui_mesh(layout, operator):
    header, body = layout.panel("EXPORT_SCENE_OT_x3d_geometry", default_closed=False)
    header.label(text=translate(lang, "label_geometry"))
    if body:
        line = body.row(align=True)
        line.prop(operator, "use_mesh_modifiers")
        line = body.row(align=True)
        line.prop(operator, "use_triangulate")
        line = body.row(align=True)
        line.prop(operator, "use_normals")
        line = body.row(align=True)
        line.prop(operator, "use_compress")
        sub = body.column()
        sub.enabled = operator.x3d_version in {'X3D40', 'X3D41'}
        sub.prop(operator, "node_colors")
        sub.prop(operator, "use_bake_sky")
        row = sub.row()
        row.enabled = operator.node_colors == 'IMAGE' or operator.use_bake_sky
        row.prop(operator, "bake_size")
        sub.prop(operator, "use_animation")
        row = sub.row()
        row.enabled = operator.use_animation
        row.prop(operator, "animation_step")
        row = sub.row()
        row.enabled = operator.use_animation
        row.prop(operator, "armature_animation")
        row = sub.row()
        row.enabled = operator.use_animation
        row.prop(operator, "use_key_reduction")

def export_ui_external_resource(layout, operator):
    header, body = layout.panel("EXPORT_SCENE_OT_x3d_external_resource", default_closed=False)
    header.label(text=translate(lang, "label_media"))
    if body:
        line = body.row(align=True)
        line.prop(operator, "path_mode")

def export_ui_meta_data(layout, operator):
    header, body = layout.panel("EXPORT_SCENE_OT_x3d_meta_data", default_closed=True)
    header.label(text=translate(lang, "label_meta_data"))
    if body:
        line = body.row(align=True)
        line.prop(operator, "meta_creator")
        line = body.row(align=True)
        line.prop(operator, "meta_title")
        line = body.row(align=True)
        line.prop(operator, "meta_description")
        line = body.row(align=True)
        line.prop(operator, "meta_keywords")
        line = body.row(align=True)
        line.prop(operator, "meta_reference")
        line = body.row(align=True)
        line.prop(operator, "meta_license")

        sub = body.row(align=True)
        sub.enabled = operator.meta_license == 'CUSTOM'
        sub.prop(operator, "meta_license_custom")
        sub = body.row(align=True)
        sub.enabled = operator.x3d_version in {'X3D40', 'X3D41'}
        sub.prop(operator, "use_receipt")


class IO_FH_X3D(bpy.types.FileHandler):
    """File Handler for drag drop import of x3d files"""
    bl_idname = "IO_FH_x3d"
    bl_label = "X3D"
    bl_import_operator = "import_scene.x3d"
    bl_export_operator = "export_scene.x3d"
    bl_file_extensions = ".x3d;.wrl;.x3dv;.x3dz"
    # officially supported: .x3d; .wrl; .x3dz
    # partially supported: .x3dv (gets parsed as vrml and thus may not fully work)

    @classmethod
    def poll_drop(cls, context):
        return poll_file_object_drop(context)


def menu_func_import(self, context):
    self.layout.operator(ImportX3D.bl_idname,
                         text="X3D Extensible 3D (.x3d/.wrl)")

def menu_func_export(self, context):
    self.layout.operator(ExportX3D.bl_idname,
                         text="X3D Extensible 3D (.x3d)")


classes = (
    ExportX3D,
    ImportX3D,
    IO_FH_X3D,
    X3D_Preferences,
    *interaction_ui.classes,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)

    behaviour_nodes.register()
    behaviour_play.register()
    behaviour_activity.register()
    behaviour_style.register()
    behaviour_presets.register()
    springbone_blender.register()
    bpy.types.TOPBAR_MT_file_import.append(menu_func_import)
    bpy.types.TOPBAR_MT_file_export.append(menu_func_export)
    from . import x3d_phong   # a turned X3D SpotLight keeps its cone where it points (X3D lighting import option)
    if x3d_phong.on_depsgraph_update not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(x3d_phong.on_depsgraph_update)


def unregister():
    from . import x3d_phong
    if x3d_phong.on_depsgraph_update in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(x3d_phong.on_depsgraph_update)
    bpy.types.TOPBAR_MT_file_import.remove(menu_func_import)
    bpy.types.TOPBAR_MT_file_export.remove(menu_func_export)

    springbone_blender.unregister()
    behaviour_presets.unregister()
    behaviour_style.unregister()
    behaviour_activity.unregister()
    behaviour_play.unregister()
    behaviour_nodes.unregister()
    for cls in classes:
        bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()

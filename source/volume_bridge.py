# SPDX-License-Identifier: GPL-3.0-or-later
"""The volume bridge in Blender: a density, wherever it came from, becomes X3D VolumeData, and VolumeData becomes a density.

Blender's wheel has no openvdb module, so both directions go through geometry nodes, voxel by voxel and without resampling:
``Grid to Points`` lists every active voxel with its index and value, and ``Field to Grid`` fills a grid of the same shape
from an attribute. Smoke, OpenVDB files and grids made by nodes are therefore read alike. Needs Blender 5.0 or later; an
older one keeps what it always did (volumes are skipped on export and carried as text on import).

A colour ramp on the density is read from and written to the material. Light scattered inside a volume has no counterpart in
OpacityMapVolumeStyle, so what is written is the colour and the opacity, and the picture is unlit.
"""

import re

import bpy
import numpy as np
from mathutils import Matrix, Vector

try:
    from . import volume_core as core
except ImportError:  # pragma: no cover - standalone test fallback
    import volume_core as core

GRID_PROPERTY = "x3d_volume_grid"           # on an imported volume object: the grid it holds
DEF_PROPERTY = "x3d_volume_def"             # on its data: the DEF the file gave its VolumeData
TABLE_PROPERTY = "x3d_volume_table"         # on its material: the 256 RGBA pixels it was made from
METADATA_PROPERTY = "x3d_metadata"          # shared with the rest of the add-on: one Metadata* node as nested properties
KINDS = {"VOLUME", "MESH", "CURVE", "CURVES", "POINTCLOUD"}     # object types that can evaluate to a grid
BIGGEST = 1 << 24                           # voxels written at full detail; above it, whole blocks are averaged


def ready():
    """Can a grid be read, and so written to X3D? Blender 5.1 and later."""
    return _has("GridToPoints", "GridVoxelize", "GridInfo", "GetNamedGrid")


def can_build():
    """Can X3D's voxels become a grid? The same versions today; where it cannot, VolumeData stays carried as written."""
    return ready() and _has("CubeGridTopology", "FieldToGrid", "InputVoxelIndex", "SetGridBackground", "SetGridTransform", "StoreNamedGrid")


def _has(*nodes):
    return all(hasattr(bpy.types, "GeometryNode" + n) for n in nodes)


# -- small node trees ------------------------------------------------------------------------------------------------------

def _tree(name):
    tree = bpy.data.node_groups.new(name, "GeometryNodeTree")
    tree.interface.new_socket("Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
    return tree, tree.nodes.new("NodeGroupOutput")


def _node(tree, kind, inputs=None, **props):
    n = tree.nodes.new(kind)
    for k, v in props.items():
        setattr(n, k, v)
    for k, v in (inputs or {}).items():
        socket = next(s for s in n.inputs if s.name == k and s.enabled)
        if isinstance(v, bpy.types.NodeSocket):
            tree.links.new(v, socket)
        else:
            socket.default_value = v
    return n


def _out(node, name=None):
    return next(s for s in node.outputs if s.enabled and (name is None or s.name == name))


class _Hosted:
    """The geometry a throwaway tree makes; the geometry set stays alive for the block."""

    def __init__(self, tree):
        self.tree = tree

    def __enter__(self):
        self.mesh = bpy.data.meshes.new("x3d_volume_probe")
        self.object = bpy.data.objects.new("x3d_volume_probe", self.mesh)
        bpy.context.scene.collection.objects.link(self.object)
        self.object.modifiers.new("probe", "NODES").node_group = self.tree
        self.geometry = self.object.evaluated_get(bpy.context.evaluated_depsgraph_get()).evaluated_geometry()
        return self.geometry

    def __exit__(self, *_):
        self.geometry = None
        bpy.data.objects.remove(self.object)
        bpy.data.meshes.remove(self.mesh)
        bpy.data.node_groups.remove(self.tree)


# -- out of Blender --------------------------------------------------------------------------------------------------------

def grids_of(obj):
    """{name: matrix from voxel index to object space} of the scalar grids an object evaluates to."""
    if not ready() or obj.type not in KINDS:
        return {}
    if obj.type != "VOLUME" and not any(m.type == "NODES" and m.show_viewport for m in obj.modifiers):
        return {}
    evaluated = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
    made = evaluated.evaluated_geometry()
    volume = made.volume
    if volume is None:
        return {}
    volume.grids.load()
    return {g.name: g.matrix_object.copy() for g in volume.grids if g.data_type in {"FLOAT", "DOUBLE", "INT", "INT64", "HALF"}}


def shared_key(obj):
    """Objects with the same key hold the same volume, so it is read and written once."""
    simple = all(m.type == "NODES" and m.node_group is not None for m in obj.modifiers)
    if not simple or obj.get(GRID_PROPERTY) is None and obj.modifiers or obj.animation_data:
        return obj.name_full
    groups = tuple(m.node_group.name_full for m in obj.modifiers)
    return (obj.data.name_full, groups, obj.get(GRID_PROPERTY), str(_metadata_xml(obj.get(METADATA_PROPERTY))),
            tuple(s.material.name_full if s.material else "" for s in obj.material_slots))


def main_grid(names):
    return next((n for n in ("density", "fog", "Density", "distance") if n in names), next(iter(names), None))


def read_grid(obj, name):
    """(values[z, y, x], first index, background) of one grid: every voxel as Blender holds it."""
    tree, out = _tree("x3d_volume_read")
    source = _node(tree, "GeometryNodeObjectInfo", {"Object": obj}, transform_space="ORIGINAL")
    grid = _node(tree, "GeometryNodeGetNamedGrid", {"Volume": _out(source, "Geometry"), "Name": name}, data_type="FLOAT")
    info = _node(tree, "GeometryNodeGridInfo", {"Grid": _out(grid, "Grid")}, data_type="FLOAT")
    fine = _node(tree, "GeometryNodeGridVoxelize", {"Grid": _out(grid, "Grid")}, data_type="FLOAT")
    points = _node(tree, "GeometryNodeGridToPoints", {"Grid": _out(fine)}, data_type="FLOAT")
    last = _out(points, "Points")
    for key, kind, value in (("v", "FLOAT", _out(points, "Value")), ("i", "INT", _out(points, "X")), ("j", "INT", _out(points, "Y")),
                             ("k", "INT", _out(points, "Z")), ("b", "FLOAT", _out(info, "Background Value"))):
        last = _out(_node(tree, "GeometryNodeStoreNamedAttribute", {"Geometry": last, "Name": key, "Value": value}, data_type=kind, domain="POINT"))
    tree.links.new(last, out.inputs[0])
    with _Hosted(tree) as geometry:
        cloud = geometry.pointcloud
        if cloud is None or not len(cloud.points):
            raise core.VolumeError(f"the grid {name!r} of {obj.name!r} has no active voxels")
        n, at = len(cloud.points), []
        value = np.empty(n, np.float32)
        cloud.attributes["v"].data.foreach_get("value", value)
        for key in "ijk":
            axis = np.empty(n, np.int32)
            cloud.attributes[key].data.foreach_get("value", axis)
            at.append(axis)
        background = float(cloud.attributes["b"].data[0].value)
    # voxels that only repeat the background say nothing: without them the box is as small as it can be, and stays so
    keep = value != np.float32(background)
    if keep.any() and not keep.all():
        value, at = value[keep], [a[keep] for a in at]
    first = [int(a.min()) for a in at]
    w, h, d = (int(a.max()) - f + 1 for a, f in zip(at, first))
    if w * h * d > core.LARGEST:
        raise core.VolumeError(f"the grid {name!r} of {obj.name!r} fills a box of {w} x {h} x {d} voxels, more than {core.LARGEST:,}")
    values = np.full((d, h, w), background, np.float32)
    values[at[2] - first[2], at[1] - first[1], at[0] - first[0]] = value
    return values, first, background


def _coarser(values, block):
    d, h, w = (-(-n // block) for n in values.shape)
    full = np.zeros((d * block, h * block, w * block), np.float32)
    full[: values.shape[0], : values.shape[1], : values.shape[2]] = values
    return full.reshape(d, block, h, block, w, block).mean((1, 3, 5))


def _frame(matrix, first, shape):
    """(offset matrix without scale, spacing): where the box's centre is, and how its axes lie."""
    columns = [Vector(matrix.col[i][:3]) for i in range(3)]
    spacing = [c.length for c in columns]
    if min(spacing) <= 0:
        raise core.VolumeError("the grid's voxels have no size")
    unit = Matrix([c / s for c, s in zip(columns, spacing)]).transposed()
    if abs(abs(unit.determinant()) - 1) > 1e-4:
        raise core.VolumeError("the grid is sheared, which X3D cannot place")
    middle = matrix @ Vector([f + (n - 1) / 2 for f, n in zip(first, reversed(shape))])
    return unit, middle, spacing


def describe(obj, notes=None, taken=()):
    """(offset matrix, VolumeData XML, report) of an object's density, or None. The XML sits at the offset, in the object."""
    names = grids_of(obj)
    if not names:
        return None
    name = obj.get(GRID_PROPERTY) if obj.get(GRID_PROPERTY) in names else main_grid(names)
    values, first, background = read_grid(obj, name)
    matrix, notes = names[name], notes if notes is not None else []
    if background:
        notes.append(f"Volume {obj.name!r}: outside its box the grid {name!r} is {background:g}; X3D has nothing outside the box.")
    block = 1
    while values.size / block**3 > BIGGEST:
        block += 1
    if block > 1:
        notes.append(f"Volume {obj.name!r}: {values.size:,} voxels are averaged in blocks of {block}; the values are not the original ones.")
        values = _coarser(values, block)
        matrix = matrix @ Matrix.Translation([f + (block - 1) / 2 for f in first]) @ Matrix.Scale(block, 4)
        first = [0, 0, 0]
    unit, middle, spacing = _frame(matrix, first, values.shape)
    if unit.determinant() < 0:                                          # a mirrored grid: turn one axis round instead
        values = values[:, :, ::-1]
        unit = unit @ Matrix.Diagonal((-1, 1, 1))
    left = sorted(set(names) - {name})
    if left:
        notes.append(f"Volume {obj.name!r}: only the grid {name!r} is written; {', '.join(map(repr, left))} stay in Blender.")
    stored, factor, offset = core.store(values)
    size = [n * g for n, g in zip(reversed(values.shape), spacing)]
    material = next((s.material for s in obj.material_slots if s.material), None) or next((m for m in getattr(obj.data, "materials", []) if m), None)
    high = core.full_scale(stored.dtype) / factor + offset
    look = _look(material, name, np.linspace(offset, high, 256), notes, obj.name)
    pixels = core.table(*look, core.plane_step(size))
    kept = material.get(TABLE_PROPERTY) if material else None           # the file's own table, while the material still draws it
    if kept is not None and len(kept) == 1024 and core.same_look(np.array(kept[:]).reshape(256, 4), pixels):
        pixels = np.array(kept[:]).reshape(256, 4)
    xml = core.volume_xml(stored, spacing, factor, offset, name, background, pixels, _def_name(obj, taken),
                          _metadata_xml(obj.get(METADATA_PROPERTY)))
    report = {"grid": name, "def": _def_name(obj, taken), "voxels": list(reversed(values.shape)), "bytes": len(xml), "averaged": block, "offset": offset, "left": left}
    return Matrix.Translation(middle) @ unit.to_4x4(), xml, report


def _def_name(obj, taken):
    """The DEF of an object's VolumeData: the file's own, or one from the data's name, unlike any in ``taken``."""
    data = obj.data if obj.data is not None else obj
    base = data.get(DEF_PROPERTY) if isinstance(data.get(DEF_PROPERTY), str) else "VO_" + re.sub(r"[^\w.-]", "_", data.name)
    name, n = base, 1
    while name in taken:
        n += 1
        name = f"{base}_{n}"
    return name


def _metadata_xml(item, depth=0):
    from xml.sax.saxutils import quoteattr
    get = getattr(item, "get", None)
    kinds = ("MetadataBoolean", "MetadataDouble", "MetadataFloat", "MetadataInteger", "MetadataSet", "MetadataString")
    if get is None or depth > 32 or get("node") not in kinds:
        return ""
    kind = get("node")
    head = "".join(f" {a}={quoteattr(get(a))}" for a in ("name", "reference") if isinstance(get(a), str))
    if kind == "MetadataSet":
        inside = get("value")
        members = "".join(_metadata_xml(m, depth + 1) for m in inside) if inside is not None and not isinstance(inside, str) else ""
        return f"<{kind}{head}>{members}</{kind}>"
    return f"<{kind}{head} value={quoteattr(get('value') if isinstance(get('value'), str) else '')}/>"


def _metadata_item(element, depth=0):
    item = {"node": element.tag}
    for a in ("name", "reference"):
        if element.get(a):
            item[a] = element.get(a)
    if element.tag == "MetadataSet":
        item["value"] = [_metadata_item(e, depth + 1) for e in element if e.tag.startswith("Metadata") and depth < 32]
    else:
        item["value"] = element.get("value", "")
    return item


# -- the look: a material as a function of the density ---------------------------------------------------------------------

class _Unread(Exception):
    pass


def _value(socket, field, grid):
    """A node socket evaluated for an array of densities: (n,) or (n, 3). Only what depends on the density alone."""
    if not socket.is_linked:
        v = socket.default_value
        return np.full(len(field), float(v)) if isinstance(v, (int, float)) else np.tile(np.array(v[:3], float), (len(field), 1))
    source = socket.links[0].from_socket
    node = source.node
    scalar = lambda s: (lambda v: v if v.ndim == 1 else v @ [0.2126, 0.7152, 0.0722])(_value(s, field, grid))  # noqa: E731
    if node.type == "REROUTE":
        return _value(node.inputs[0], field, grid)
    if node.type == "ATTRIBUTE" and node.attribute_name == grid and source == node.outputs[2]:
        return field.astype(float)
    if node.type == "VOLUME_INFO" and grid == "density" and source.name == "Density":
        return field.astype(float)
    if node.type == "VALUE":
        return np.full(len(field), float(source.default_value))
    if node.type == "RGB":
        return np.tile(np.array(source.default_value[:3], float), (len(field), 1))
    if node.type == "VALTORGB":
        x = np.clip(scalar(node.inputs[0]), 0, 1)
        rgba = np.array([node.color_ramp.evaluate(float(t)) for t in x])
        return rgba[:, 3] if source.name == "Alpha" else rgba[:, :3]
    if node.type == "MAP_RANGE" and node.data_type == "FLOAT" and node.interpolation_type == "LINEAR":
        v, a, b, c, d = (scalar(node.inputs[i]) for i in range(5))
        t = (v - a) / np.where(b == a, 1, b - a)
        return c + (np.clip(t, 0, 1) if node.clamp else t) * (d - c)
    if node.type == "MATH":
        a, b = scalar(node.inputs[0]), scalar(node.inputs[1])
        with np.errstate(all="ignore"):
            done = {"MULTIPLY": lambda: a * b, "ADD": lambda: a + b, "SUBTRACT": lambda: a - b, "DIVIDE": lambda: np.where(b == 0, 0, a / np.where(b == 0, 1, b)),
                    "POWER": lambda: np.nan_to_num(a**b), "MAXIMUM": lambda: np.maximum(a, b), "MINIMUM": lambda: np.minimum(a, b),
                    "MULTIPLY_ADD": lambda: a * b + scalar(node.inputs[2]), "GREATER_THAN": lambda: (a > b) * 1.0, "LESS_THAN": lambda: (a < b) * 1.0}.get(node.operation)
            if done is None:
                raise _Unread(f"Math {node.operation}")
            v = done()
        return np.clip(v, 0, 1) if node.use_clamp else v
    raise _Unread(node.bl_label)


def _look(material, grid, field, notes, name):
    """(linear colour (n, 3), extinction (n,)) for densities ``field``."""
    ramp = np.clip((field - field[0]) / (field[-1] - field[0] or 1), 0, 1)
    plain = np.tile([0.8, 0.86, 1.0], (len(field), 1)), np.maximum(field, 0)
    tree = material.node_tree if material else None
    out = next((n for n in tree.nodes if n.type == "OUTPUT_MATERIAL" and n.is_active_output), None) if tree else None
    link = out.inputs["Volume"].links if out else ()
    if not link:
        return plain
    node = link[0].from_node
    get = lambda key: _value(node.inputs[key], field, grid)  # noqa: E731
    grey = lambda v: v if v.ndim == 1 else v.max(1)  # noqa: E731
    try:
        if node.type == "PRINCIPLED_VOLUME":
            density = grey(get("Density"))
            named = node.inputs["Density Attribute"].default_value if "Density Attribute" in node.inputs else ""
            if named == grid and not node.inputs["Density"].is_linked:
                density = density * field
            glow, tint, color = grey(get("Emission Strength")), get("Emission Color"), get("Color")
            light = glow[:, None] * tint
            if np.any(grey(get("Blackbody Intensity")) > 0):
                notes.append(f"Volume {name!r}: blackbody light is not written.")
        elif node.type == "EMISSION":
            density, light, color = np.zeros(len(field)), grey(get("Strength"))[:, None] * get("Color"), np.zeros((len(field), 3))
        elif node.type in {"VOLUME_SCATTER", "VOLUME_ABSORPTION"}:
            density, light, color = grey(get("Density")), np.zeros((len(field), 3)), get("Color")
        else:
            raise _Unread(node.bl_label)
    except _Unread as e:
        notes.append(f"Volume {name!r}: its material uses {e}, which depends on more than the density; a plain look is written.")
        return plain
    # one unlit colour per density: what glows, beside what a white light would scatter
    density, light = np.maximum(density, 0), np.maximum(light, 0)
    both = light + density[:, None] * color
    cover = np.maximum(density, light.max(1))
    return np.clip(np.where(cover[:, None] > 0, both / np.where(cover > 0, cover, 1)[:, None], ramp[:, None] * 0), 0, 1), cover


def material_for(name, grid, field, color, extinction):
    """A volume material that draws the table: colour and opacity from ramps on the density. ``describe`` reads it back."""
    mat = bpy.data.materials.new(name)
    if hasattr(mat, "use_nodes") and mat.node_tree is None:
        mat.use_nodes = True
    tree = mat.node_tree
    tree.nodes.clear()
    new, link = tree.nodes.new, tree.links.new
    out, volume, attribute, scale, ramp, dense = (new(n) for n in ("ShaderNodeOutputMaterial", "ShaderNodeVolumePrincipled", "ShaderNodeAttribute", "ShaderNodeMapRange", "ShaderNodeValToRGB", "ShaderNodeMath"))
    for i, n in enumerate((attribute, scale, ramp, dense, volume, out)):
        n.location = (i * 260 - 900, 0)
    attribute.attribute_name = grid
    scale.inputs[1].default_value, scale.inputs[2].default_value = float(field[0]), float(field[-1])
    top = float(extinction.max()) or 1.0
    want = np.concatenate([color, (extinction / top)[:, None]], 1)
    stops = _stops(want, 32)
    elements = ramp.color_ramp.elements
    while len(elements) < len(stops):
        elements.new(0.5)
    while len(elements) > max(len(stops), 1):
        elements.remove(elements[-1])
    for e, i in zip(elements, stops):
        e.position = i / (len(field) - 1)
    for e, i in zip(elements, stops):
        e.color = want[i]
    dense.operation = "MULTIPLY"
    dense.inputs[1].default_value = top
    volume.inputs["Density"].default_value = 0.0
    if "Density Attribute" in volume.inputs:
        volume.inputs["Density Attribute"].default_value = ""
    volume.inputs["Color"].default_value = (0, 0, 0, 1)
    link(attribute.outputs[2], scale.inputs[0])
    link(scale.outputs[0], ramp.inputs[0])
    link(ramp.outputs["Alpha"], dense.inputs[0])
    link(dense.outputs[0], volume.inputs["Density"])
    link(dense.outputs[0], volume.inputs["Emission Strength"])
    link(ramp.outputs["Color"], volume.inputs["Emission Color"])
    link(volume.outputs[0], out.inputs["Volume"])
    return mat


def _stops(curve, most):
    """The few samples between which straight lines follow the curve best (greedy, largest error first)."""
    keep, x = [0, len(curve) - 1], np.arange(len(curve))
    while len(keep) < most:
        keep.sort()
        line = np.stack([np.interp(x, keep, curve[keep, c]) for c in range(curve.shape[1])], 1)
        gap = np.abs(line - curve).max(1)
        if gap.max() < 0.5 / 255:
            break
        keep.append(int(gap.argmax()))
    return sorted(set(keep))


# -- into Blender ----------------------------------------------------------------------------------------------------------

def build(name, values, spacing, grid="density", background=0.0, material=None, collection=None):
    """An object whose geometry is a volume with exactly these voxels, its box centred on the origin.

    The numbers live as an attribute on the object's own mesh, so the .blend holds them and needs no file beside it."""
    d, h, w = values.shape
    data = bpy.data.meshes.new(name)
    data.vertices.add(values.size)
    data.attributes.new("voxel", "FLOAT", "POINT").data.foreach_set("value", np.ascontiguousarray(values, np.float32).ravel())
    data.update()
    tree, out = _tree(name + " voxels")
    group_in = tree.nodes.new("NodeGroupInput")
    tree.interface.new_socket("Geometry", in_out="INPUT", socket_type="NodeSocketGeometry")
    shape = _node(tree, "GeometryNodeCubeGridTopology", {"Bounds Min": (0, 0, 0), "Bounds Max": (w - 1 or 1, h - 1 or 1, d - 1 or 1), "Resolution X": w, "Resolution Y": h, "Resolution Z": d})
    at = _node(tree, "GeometryNodeInputVoxelIndex")
    def multiply_add(a, b, c):
        n = tree.nodes.new("FunctionNodeIntegerMath")
        n.operation = "MULTIPLY_ADD"
        for socket, v in zip(n.inputs, (a, b, c)):
            if isinstance(v, bpy.types.NodeSocket):
                tree.links.new(v, socket)
            else:
                socket.default_value = v
        return n.outputs[0]
    index = multiply_add(multiply_add(_out(at, "Z"), h, _out(at, "Y")), w, _out(at, "X"))
    named = _node(tree, "GeometryNodeInputNamedAttribute", {"Name": "voxel"}, data_type="FLOAT")
    look_up = _node(tree, "GeometryNodeSampleIndex", {"Value": _out(named, "Attribute"), "Index": index}, data_type="FLOAT", domain="POINT")
    tree.links.new(group_in.outputs[0], look_up.inputs["Geometry"])
    fill = tree.nodes.new("GeometryNodeFieldToGrid")
    if not len(fill.grid_items):
        fill.grid_items.new("FLOAT", "Value")
    tree.links.new(_out(shape), fill.inputs["Topology"])
    tree.links.new(_out(look_up), next(s for s in fill.inputs if s.name == "Value"))
    made = next(s for s in fill.outputs if s.name == "Value")
    if background:
        made = _out(_node(tree, "GeometryNodeSetGridBackground", {"Grid": made, "Background": background}, data_type="FLOAT"))
    if _has("GridDeactivateVoxels"):             # 5.3: empty voxels take no room; before it they are stored, with the same values
        empty = _node(tree, "FunctionNodeCompare", {}, data_type="FLOAT", operation="EQUAL")
        a, b, e = (s for s in empty.inputs if s.enabled)
        tree.links.new(_out(look_up), a)
        b.default_value, e.default_value = background, 0.0
        made = _out(_node(tree, "GeometryNodeGridDeactivateVoxels", {"Grid": made, "Selection": _out(empty)}, data_type="FLOAT"))
    place = _node(tree, "FunctionNodeCombineMatrix", {"Column 1 Row 1": spacing[0], "Column 2 Row 2": spacing[1], "Column 3 Row 3": spacing[2],
                                                     **{f"Column 4 Row {i + 1}": -(n - 1) / 2 * g for i, (n, g) in enumerate(zip((w, h, d), spacing))}})
    made = _out(_node(tree, "GeometryNodeSetGridTransform", {"Grid": made, "Transform": _out(place)}, data_type="FLOAT"), "Grid")
    held = _node(tree, "GeometryNodeStoreNamedGrid", {"Name": grid, "Grid": made}, data_type="FLOAT")
    last = _out(held)
    if material is not None:
        last = _out(_node(tree, "GeometryNodeSetMaterial", {"Geometry": last, "Material": material}))
        data.materials.append(material)
    tree.links.new(last, out.inputs[0])
    obj = bpy.data.objects.new(name, data)
    (collection or bpy.context.scene.collection).objects.link(obj)
    obj.modifiers.new("Voxels", "NODES").node_group = tree
    obj[GRID_PROPERTY] = grid
    obj.display_type = "TEXTURED"
    return obj


def volume_object(found, name, collection=None):
    """The Blender object for what ``volume_core.read_volume`` returned."""
    size = [n * g for n, g in zip(reversed(found["values"].shape), found["spacing"])]
    top = core.full_scale(found["stored"].dtype) / found["factor"] + found["offset"]
    field = np.linspace(found["offset"], top, 256)
    if found["pixels"] is not None:
        p = found["pixels"]
        x, at = np.linspace(0, 1, 256), np.linspace(0, 1, len(p))
        p = np.stack([np.interp(x, at, p[:, c]) for c in range(4)], 1) if len(p) != 256 else p
        color, extinction = core.untable(p, core.plane_step(size))
    else:                                                               # X_ITE's own default: grey, opacity by value
        color, extinction = np.linspace(0, 1, 256)[:, None].repeat(3, 1), core.untable(np.linspace(0, 255, 256)[:, None].repeat(4, 1), core.plane_step(size))[1]
    material = material_for(name, found["grid"], field, color, extinction)
    if found["pixels"] is not None and len(found["pixels"]) == 256:
        material[TABLE_PROPERTY] = [int(v) for v in np.asarray(found["pixels"]).ravel()]
    obj = build(name, found["values"], found["spacing"], found["grid"], found["background"], material, collection)
    if found["name"].startswith("VO_"):
        obj.data.name = found["name"][3:]
    elif found["name"]:
        obj.data[DEF_PROPERTY] = found["name"]
    if found["metadata"]:
        obj[METADATA_PROPERTY] = _metadata_item(found["metadata"][0])
    return obj


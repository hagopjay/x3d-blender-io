# SPDX-License-Identifier: GPL-3.0-or-later
"""Any Blender node tree as plain JSON, and back: geometry, shader and compositor graphs that an agent can read and
write.

read(tree)   -> spec    interface, nodes, settings, socket values, zones, ramps, curves, nested groups, links
build(spec)  -> tree    the same graph in Blender
world(spec)  -> Fragment, the graph itself as an X3D scene: nodes are boxes, links are wires

Nothing here lists node types. Settings and dynamic sockets are found through Blender's own RNA, so nodes added by a new
Blender release work without a change here.
"""

import bpy
import numpy as np

from .core import ArsenalError, Fragment, el, nmtoken, nums

_BASE = set(bpy.types.Node.bl_rna.properties.keys())
_SKIP = {
    "active_index",
    "active_item",
    "active_input_index",
    "active_output_index",
    "active_generation_index",
    "active_main_index",
    "inspection_index",
    "is_active_output",
    "active_preview",
    "ui_shortcut",
    "warning_propagation",
}
_DYNAMIC = {"NodeGroupInput", "NodeGroupOutput"}


def _plain(value):
    if isinstance(value, (bool, int, float, str)) or value is None:
        return value
    if isinstance(value, bpy.types.ID):
        return {"id": value.bl_rna.identifier, "name": value.name}
    if isinstance(value, set):
        return {"set": sorted(value)}
    if hasattr(value, "to_quaternion") and hasattr(value, "order"):
        return [*value]
    try:
        return [_plain(v) for v in value]
    except TypeError:
        return None


_ID_HOME = {
    "Object": "objects",
    "Material": "materials",
    "Image": "images",
    "Collection": "collections",
    "Mesh": "meshes",
    "GeometryNodeTree": "node_groups",
    "ShaderNodeTree": "node_groups",
    "CompositorNodeTree": "node_groups",
    "Text": "texts",
    "VectorFont": "fonts",
    "Sound": "sounds",
    "Scene": "scenes",
    "Texture": "textures",
    "Mask": "masks",
    "MovieClip": "movieclips",
}


def _resolve(value, built=None):
    if isinstance(value, dict) and "id" in value:
        if built and value["name"] in built:
            return built[value["name"]]
        home = _ID_HOME.get(value["id"])
        found = getattr(bpy.data, home).get(value["name"]) if home else None
        if found is None:
            raise ArsenalError(f"the graph needs {value['id']} {value['name']!r}, which this file does not have")
        return found
    if isinstance(value, dict) and "set" in value:
        return set(value["set"])
    return value


def _item_lists(node):
    """Collections that define a node's dynamic sockets: zone states, captured attributes, menu entries, bake
    items..."""
    for p in node.bl_rna.properties:
        if p.type == "COLLECTION" and p.identifier not in _BASE and hasattr(getattr(node, p.identifier), "new"):
            yield p.identifier, getattr(node, p.identifier)


def _item(item):
    keys = [
        p.identifier
        for p in item.bl_rna.properties
        if not p.is_readonly and p.type in {"STRING", "ENUM", "BOOLEAN", "INT", "FLOAT"}
    ]
    return {k: _plain(getattr(item, k)) for k in keys}


def _fill_items(items, wanted):
    if hasattr(items, "clear"):
        items.clear()
    while len(items) > len(wanted) and hasattr(items, "remove"):
        items.remove(items[-1])
    for i, spec in enumerate(wanted):
        if i >= len(items):
            params = {p.identifier: p for p in items.bl_rna.functions["new"].parameters if not p.is_output}
            args = {
                k: spec.get(k, spec.get("data_type"))
                for k in params
                if k in spec or (k == "socket_type" and "data_type" in spec)
            }
            if "socket_type" in args and args["socket_type"] not in params["socket_type"].enum_items:
                args["socket_type"] = {
                    "FLOAT_VECTOR": "VECTOR",
                    "FLOAT_COLOR": "RGBA",
                    "QUATERNION": "ROTATION",
                    "FLOAT4X4": "MATRIX",
                }.get(args["socket_type"], args["socket_type"])
            items.new(**args)
        for k, v in spec.items():
            try:
                setattr(items[i], k, _resolve(v))
            except (AttributeError, TypeError):
                pass


def _ramp(r):
    return {
        "mode": r.color_mode,
        "interpolation": r.interpolation,
        "hue": r.hue_interpolation,
        "stops": [[e.position, *e.color] for e in r.elements],
    }


def _set_ramp(r, spec):
    r.color_mode, r.interpolation, r.hue_interpolation = spec["mode"], spec["interpolation"], spec["hue"]
    while len(r.elements) > 1:
        r.elements.remove(r.elements[-1])
    for i, (at, *rgba) in enumerate(spec["stops"]):
        e = r.elements[0] if i == 0 else r.elements.new(at)
        e.position, e.color = at, rgba


def _curves(m):
    return {
        "clip": m.use_clip,
        "extend": m.extend,
        "curves": [[[*p.location, p.handle_type] for p in c.points] for c in m.curves],
    }


def _set_curves(m, spec):
    m.use_clip, m.extend = spec["clip"], spec["extend"]
    for curve, wanted in zip(m.curves, spec["curves"]):
        while len(curve.points) > 2:
            curve.points.remove(curve.points[1])
        for i, (x, y, handle) in enumerate(wanted):
            p = curve.points[i] if i < 2 else curve.points.new(x, y)
            p.location, p.handle_type = (x, y), handle
    m.update()


def read(tree, _seen=None):
    """The tree as JSON-ready data. Nested groups come along under "groups"."""
    seen = _seen if _seen is not None else {}
    spec = {"name": tree.name, "type": tree.bl_idname, "interface": [], "nodes": [], "links": []}
    seen[tree.name] = spec
    for flag in ("is_modifier", "is_tool"):
        if hasattr(tree, flag):
            spec[flag] = getattr(tree, flag)
    for it in tree.interface.items_tree:
        if it.item_type != "SOCKET":
            continue
        row = {"name": it.name, "in_out": it.in_out, "type": it.socket_type}
        for k in (
            "default_value",
            "min_value",
            "max_value",
            "subtype",
            "default_attribute_name",
            "hide_value",
            "force_non_field",
            "structure_type",
            "default_input",
        ):
            if hasattr(it, k):
                row[k] = _plain(getattr(it, k))
        spec["interface"].append(row)
    for n in tree.nodes:
        row = {
            "id": n.name,
            "type": n.bl_idname,
            "at": [round(n.location_absolute.x, 1), round(n.location_absolute.y, 1)],
        }
        if n.label:
            row["label"] = n.label
        if n.mute:
            row["mute"] = True
        props = {}
        for p in n.bl_rna.properties:
            k = p.identifier
            if k in _BASE or k in _SKIP or p.type == "COLLECTION":
                continue
            v = getattr(n, k)
            if isinstance(v, bpy.types.ColorRamp):
                row["ramp"] = _ramp(v)
            elif isinstance(v, bpy.types.CurveMapping):
                row["curves"] = _curves(v)
            elif isinstance(v, bpy.types.NodeTree):
                props[k] = {"id": v.bl_idname, "name": v.name}
                if v.name not in seen:
                    read(v, seen)
            elif not p.is_readonly and (p.type != "POINTER" or isinstance(v, bpy.types.ID)):
                props[k] = _plain(v)
        if props:
            row["props"] = props
        items = {k: [_item(i) for i in c] for k, c in _item_lists(n)}
        if items:
            row["items"] = items
        if hasattr(n, "paired_output") and n.paired_output:
            row["zone"] = n.paired_output.name
        if items or "zone" in row or n.bl_idname in _DYNAMIC or getattr(n, "node_tree", None):
            row["sockets"] = [[s.identifier for s in n.inputs], [s.identifier for s in n.outputs]]
        values = {
            s.identifier: _plain(s.default_value)
            for s in n.inputs
            if not s.is_linked and hasattr(s, "default_value") and s.enabled
        }
        if values:
            row["inputs"] = values
        if n.bl_idname in ("ShaderNodeValue", "ShaderNodeRGB"):
            row["output"] = _plain(n.outputs[0].default_value)
        spec["nodes"].append(row)
    spec["links"] = [
        [k.from_node.name, k.from_socket.identifier, k.to_node.name, k.to_socket.identifier]
        for k in sorted(tree.links, key=lambda k: getattr(k, "multi_input_sort_id", 0))
    ]
    if _seen is None:
        groups = [s for name, s in seen.items() if name != tree.name]
        if groups:
            spec["groups"] = groups[::-1]
    return spec


def _socket(sockets, key, node):
    """By identifier, then name, then index: hand-written specs use names, read() writes identifiers."""
    if isinstance(key, int) or (
        isinstance(key, str) and key.isdigit() and not any(s.identifier == key for s in sockets)
    ):
        if int(key) < len(sockets):
            return sockets[int(key)]
    else:
        enabled = [s for s in sockets if s.enabled]
        for pool in (enabled, sockets):
            for attribute in ("identifier", "name"):
                for s in pool:
                    if getattr(s, attribute) == key:
                        return s
    raise ArsenalError(
        f"{node.name} ({node.bl_idname}) has no socket {key!r}; it has {[s.name for s in sockets if s.enabled]}"
    )


def _find(node, side, key, row):
    """Blender numbers dynamic sockets as they are created (Item_7), so those are matched by position, not by number."""
    sockets = node.inputs if side == 0 else node.outputs
    known = row.get("sockets", ((), ()))[side]
    if key in known and len(known) == len(sockets):
        return sockets[known.index(key)]
    return _socket(sockets, key, node)


def build(spec):
    """Create the graph. Unknown node types, sockets and data-blocks are refused by name, and nothing is left behind."""
    made = {}
    try:
        for part in [*spec.get("groups", []), spec]:
            made[part["name"]] = _build_one(part, made)
    except Exception:
        for t in made.values():
            bpy.data.node_groups.remove(t)
        raise
    return made[spec["name"]]


def _build_one(spec, built):
    tree = bpy.data.node_groups.new(spec["name"], spec["type"])
    try:
        for flag in ("is_modifier", "is_tool"):
            if flag in spec:
                setattr(tree, flag, spec[flag])
        for row in spec.get("interface", []):
            it = tree.interface.new_socket(row["name"], in_out=row["in_out"], socket_type=row["type"])
            order = ("subtype", "min_value", "max_value", "default_value")
            for k in sorted(set(row) - {"name", "in_out", "type"}, key=lambda k: order.index(k) if k in order else 9):
                if row[k] is not None:
                    try:
                        setattr(it, k, _resolve(row[k], built))
                    except (AttributeError, TypeError):
                        pass
        nodes = {}
        for row in spec["nodes"]:
            try:
                n = tree.nodes.new(row["type"])
            except RuntimeError as e:
                raise ArsenalError(f"{row['type']} cannot be made in a {spec['type']}: {e}") from None
            n.name = row["id"]
            nodes[row["id"]] = n
            n.label, n.mute = row.get("label", ""), row.get("mute", False)
        for row in spec["nodes"]:  # zones first: the pair defines the input's sockets
            if "zone" in row and not nodes[row["id"]].pair_with_output(nodes[row["zone"]]):
                raise ArsenalError(f"{row['id']} does not pair with {row['zone']}")
        for row in spec["nodes"]:
            n = nodes[row["id"]]
            for k, v in row.get("props", {}).items():
                if v is not None and not n.is_property_readonly(k):
                    setattr(n, k, _resolve(v, built))
            for k, wanted in row.get("items", {}).items():
                _fill_items(getattr(n, k), wanted)
            if "ramp" in row:
                _set_ramp(n.color_ramp, row["ramp"])
            if "curves" in row:
                _set_curves(n.mapping, row["curves"])
            if "output" in row:
                n.outputs[0].default_value = row["output"]
        for row in spec["nodes"]:  # after every zone item exists
            n = nodes[row["id"]]
            for k, v in row.get("inputs", {}).items():
                s = _find(n, 0, k, row)
                if v is not None:
                    s.default_value = _resolve(v, built)
        rows = {row["id"]: row for row in spec["nodes"]}
        for a, out, b, into in spec.get("links", []):
            for end in (a, b):
                if end not in nodes:
                    raise ArsenalError(f"a link names {end!r}, which is not a node of {spec['name']}")
            tree.links.new(_find(nodes[a], 1, out, rows[a]), _find(nodes[b], 0, into, rows[b]))
        if any("at" in r for r in spec["nodes"]):
            for r in spec["nodes"]:
                nodes[r["id"]].location = r.get("at", (0, 0))
        else:
            arrange(tree)
        return tree
    except Exception:
        bpy.data.node_groups.remove(tree)
        raise


def signature(spec):
    """The spec without what Blender is free to change: positions, the tree's own name and generated socket numbers."""
    tables = {n["id"]: n.get("sockets") for n in spec["nodes"]}

    def stable(node, side, key):
        table = tables.get(node)
        return table[side].index(key) if table and key in table[side] else key

    nodes = [
        {
            k: ({stable(n["id"], 0, s): v for s, v in n["inputs"].items()} if k == "inputs" else v)
            for k, v in n.items()
            if k not in ("at", "sockets")
        }
        for n in spec["nodes"]
    ]
    links = sorted([a, str(stable(a, 1, out)), b, str(stable(b, 0, into))] for a, out, b, into in spec["links"])
    return {
        "interface": spec["interface"],
        "nodes": sorted(nodes, key=lambda n: n["id"]),
        "links": links,
        "groups": [signature(g) for g in spec.get("groups", [])],
    }


def inputs(modifier):
    """The modifier's values by input name, in interface order (names can repeat, so a list of pairs)."""
    return [
        (i.name, i.identifier, getattr(modifier.properties.inputs, i.identifier).value)
        for i in modifier.node_group.interface.items_tree
        if i.item_type == "SOCKET" and i.in_out == "INPUT" and i.socket_type != "NodeSocketGeometry"
    ]


def swap(modifier, tree):
    """Give a modifier another tree, keep what the user had set by input name, and return the modifier now in use.

    Blender 5.3 stores inputs by socket number and keeps the old one's kind, so a number that was a geometry socket
    reads as unset once it becomes a float (seen on Blenderizer's G20 dome). A fresh modifier in the same place has no
    such past.
    """
    obj, name = modifier.id_data, modifier.name
    kept = {n: value for n, _, value in inputs(modifier)} if modifier.node_group else {}
    fresh = obj.modifiers.new(name, "NODES")
    fresh.show_viewport, fresh.show_render = modifier.show_viewport, modifier.show_render
    obj.modifiers.move(len(obj.modifiers) - 1, obj.modifiers.find(name))
    obj.modifiers.remove(modifier)
    fresh.name, fresh.node_group = name, tree
    bpy.context.view_layer.update()
    for n, identifier, _ in inputs(fresh):
        if n in kept:
            getattr(fresh.properties.inputs, identifier).value = kept[n]
    obj.update_tag()
    bpy.context.view_layer.update()
    return fresh


def columns(tree):
    """Longest path from a source, per node: the reading order of the graph."""
    depth = {n.name: 0 for n in tree.nodes}
    for _ in range(len(depth)):
        moved = False
        for k in tree.links:
            d = depth[k.from_node.name] + 1
            if d > depth[k.to_node.name] and d <= len(depth):
                depth[k.to_node.name], moved = d, True
        if not moved:
            break
    return depth


def arrange(tree, dx=220, dy=190):
    row = {}
    for name, d in columns(tree).items():
        tree.nodes[name].location = (d * dx, -row.get(d, 0) * dy)
        row[d] = row.get(d, 0) + 1


_FAMILY = (
    ("Simulation", (0.95, 0.35, 0.55)),
    ("Repeat", (0.95, 0.6, 0.2)),
    ("Grid", (0.25, 0.75, 0.9)),
    ("SDF", (0.25, 0.75, 0.9)),
    ("Volume", (0.25, 0.75, 0.9)),
    ("Mesh", (0.2, 0.8, 0.55)),
    ("Curve", (0.6, 0.85, 0.3)),
    ("Instance", (0.65, 0.5, 0.95)),
    ("Material", (0.9, 0.35, 0.3)),
    ("Bsdf", (0.9, 0.35, 0.3)),
    ("Tex", (0.85, 0.55, 0.3)),
    ("Math", (0.45, 0.6, 0.95)),
    ("Input", (0.9, 0.4, 0.5)),
    ("GroupOutput", (0.95, 0.95, 0.95)),
)


def world(tree, width=6.0):
    """The node editor as an X3D scene: walk around the graph that made the object beside it."""
    depth = columns(tree)
    slots = {}
    for name, d in sorted(depth.items(), key=lambda kv: -tree.nodes[kv[0]].location.y):
        slots.setdefault(d, []).append(name)
    step = width / max(len(slots), 1)
    size = np.array([step * 0.62, step * 0.2, step * 0.1])
    place = {
        n: np.array(
            [(d - (len(slots) - 1) / 2) * step, ((len(names) - 1) / 2 - i) * step * 0.34, (i % 3 - 1) * step * 0.35]
        )
        for d, names in slots.items()
        for i, n in enumerate(names)
    }
    prefix = nmtoken(tree.name) + "_Graph"
    nodes, points, counts, colors = [], [], [], []
    for name, at in place.items():
        n = tree.nodes[name]
        rgb = next((c for key, c in _FAMILY if key in n.bl_idname), (0.55, 0.58, 0.65))
        material = el(
            "PhysicalMaterial",
            baseColor=nums(rgb, 3),
            emissiveColor=nums(np.array(rgb) * 0.25, 3),
            metallic="0.2",
            roughness="0.4",
        )
        label = el(
            "Text",
            [el("FontStyle", family='"SANS"', size=nums([size[1] * 0.42]), justify='"MIDDLE" "MIDDLE"')],
            string='"' + (n.label or n.bl_label).replace('"', "'") + '"',
            length=nums([min(size[0] * 0.9, len(n.label or n.bl_label) * size[1] * 0.23)]),
        )
        nodes.append(
            el(
                "Transform",
                [
                    el("Shape", [el("Appearance", [material]), el("Box", size=nums(size))]),
                    el(
                        "Transform",
                        [
                            el(
                                "Shape",
                                [
                                    el(
                                        "Appearance",
                                        [el("Material", diffuseColor="0 0 0", emissiveColor="0.02 0.03 0.05")],
                                    ),
                                    label,
                                ],
                            )
                        ],
                        translation=nums([0, 0, size[2] * 0.52]),
                    ),
                ],
                translation=nums(at),
            )
        )
    for k in tree.links:
        a = place[k.from_node.name] + [size[0] / 2, 0, 0]
        b = place[k.to_node.name] - [size[0] / 2, 0, 0]
        reach = np.array([max(abs(b[0] - a[0]) * 0.5, step * 0.2), 0, 0])
        t = np.linspace(0, 1, 13)[:, None]
        points.append(
            (1 - t) ** 3 * a + 3 * (1 - t) ** 2 * t * (a + reach) + 3 * (1 - t) * t**2 * (b - reach) + t**3 * b
        )
        counts.append(13)
        colors.append(
            np.tile(
                tuple(k.from_socket.draw_color_simple())[:3]
                if hasattr(k.from_socket, "draw_color_simple")
                else (0.7, 0.8, 0.9),
                (13, 1),
            )
        )
    if points:
        nodes.append(
            el(
                "Shape",
                [
                    el("Appearance", [el("UnlitMaterial"), el("LineProperties", linewidthScaleFactor="2.5")]),
                    el(
                        "LineSet",
                        [
                            el("Color", color=nums(np.concatenate(colors), 3)),
                            el("Coordinate", point=nums(np.concatenate(points), 4)),
                        ],
                        vertexCount=" ".join(map(str, counts)),
                    ),
                ],
            )
        )
    return Fragment(
        prefix,
        [el("Group", nodes, DEF=prefix)],
        [],
        {"Text": 1, "Rendering": 1, "Shape": 2},
        {"tool": "graph.world", "source": tree.name, "nodes": len(place), "links": len(points)},
    )

# SPDX-License-Identifier: GPL-3.0-or-later
"""X3D itself in Blender's node editor: one Blender node per X3D node, generated from the Web3D object model (X3DUOM
4.1).

A wire into a grey socket nests a node in its parent; the same node wired twice is DEF and USE; a wire between two
coloured sockets is a ROUTE. A wire X3D would refuse (wrong field type, wrong kind of child) is removed as it is made,
with the reason. Nothing is drawn or simulated here: this is the document, and an X3D browser is its viewer.

    register()                  adds the editor type "X3D Scene"
    from_xml(text) -> tree      any X3D XML file, PROTOs and prose included
    to_xml(tree)   -> text
"""

import json
import pathlib
import xml.etree.ElementTree as ET
from copy import deepcopy

import bpy
from bpy.types import Node, NodeSocket, NodeTree

from .core import ArsenalError

NODES = json.loads((pathlib.Path(__file__).parent / "x3d_nodes.json").read_text())["nodes"]
TREE = "X3DSceneTree"
_BUSY = set()
_CLASSES = []
_HUES = {
    "Bool": (0.9, 0.3, 0.3),
    "Time": (0.95, 0.7, 0.2),
    "Float": (0.63, 0.63, 0.63),
    "Double": (0.63, 0.63, 0.63),
    "Int32": (0.35, 0.75, 0.45),
    "Vec2f": (0.35, 0.7, 0.9),
    "Vec2d": (0.35, 0.7, 0.9),
    "Vec3f": (0.39, 0.39, 0.9),
    "Vec3d": (0.39, 0.39, 0.9),
    "Rotation": (0.75, 0.4, 0.9),
    "Color": (0.9, 0.85, 0.25),
    "ColorRGBA": (0.9, 0.6, 0.25),
    "String": (0.3, 0.8, 0.8),
    "Image": (0.8, 0.5, 0.3),
    "Node": (0.85, 0.85, 0.85),
}
_SHOWN = {
    "children",
    "geometry",
    "appearance",
    "material",
    "coord",
    "color",
    "fraction_changed",
    "set_fraction",
    "value_changed",
    "key",
    "keyValue",
    "touchTime",
    "isActive",
    "isOver",
    "startTime",
    "translation",
    "rotation",
    "whichChoice",
    "bind",
    "set_bind",
}


def _hue(kind):
    dim = 0.72 if kind.startswith("MF") else 1.0
    return tuple(c * dim for c in _HUES.get(kind[2:], (0.6, 0.7, 0.7))) + (1.0,)


def _socket(kind):
    def draw(self, context, layout, node, text):
        layout.label(text=text)

    return type(
        f"X3DF_{kind}",
        (NodeSocket,),
        {
            "bl_idname": f"X3DF_{kind}",
            "bl_label": kind,
            "kind": kind,
            "draw": draw,
            "draw_color_simple": classmethod(lambda cls: _hue(kind)),
        },
    )


def accepts(parent, field, child):
    """May `child` sit in `field` of `parent`? The object model names concrete and abstract types; both are checked."""
    allowed = NODES[parent]["fields"].get(field, {}).get("accepts")
    kin = {child, *NODES[child]["bases"]}
    return not allowed or bool(kin & set(allowed)) or "ProtoInstance" == child


class _X3DNode:
    x3d = ""
    bl_width_default = 190

    @classmethod
    def poll(cls, tree):
        return tree.bl_idname == TREE

    def init(self, context):
        self["values"] = "{}"
        self.outputs.new("X3DF_SFNode", "node", identifier="node", use_multi_input=False)
        for name in NODES.get(self.x3d, {"fields": {}})["fields"]:
            if name in _SHOWN:
                self.expose(name)

    def expose(self, field, event=False):
        """Make a field's sockets. A Transform has 17 fields, and a graph where every one is a socket is unreadable (and
        slow), so a node starts with the usual ones and grows the others when a wire or the sidebar asks."""
        f = NODES[self.x3d]["fields"][field]
        kind, access = f["type"], f["access"]
        if kind in ("SFNode", "MFNode"):
            if event:  # a node can also travel along a ROUTE (pickedGeometry, contacts)
                if access != "outputOnly" and _input(self, "in:" + field) is None:
                    self.inputs.new(f"X3DF_{kind}", f"set {field}", identifier="in:" + field, use_multi_input=True)
                if access != "inputOnly" and _output(self, "out:" + field) is None:
                    self.outputs.new(f"X3DF_{kind}", field, identifier="out:" + field)
            elif access in ("inputOutput", "initializeOnly") and _input(self, "node:" + field) is None:
                s = self.inputs.new(f"X3DF_{kind}", field, identifier="node:" + field, use_multi_input=True)
                s.link_limit = 1 if kind == "SFNode" else 4095
            return
        if access in ("inputOnly", "inputOutput") and _input(self, "in:" + field) is None:
            self.inputs.new(f"X3DF_{kind}", field, identifier="in:" + field, use_multi_input=True)
        if access in ("outputOnly", "inputOutput") and _output(self, "out:" + field) is None:
            self.outputs.new(f"X3DF_{kind}", field, identifier="out:" + field)

    def values(self):
        return json.loads(self.get("values", "{}"))

    def set_value(self, field, text):
        """Field values are kept as the X3D text, so nothing is rounded on the way through Blender."""
        f = NODES[self.x3d]["fields"].get(field)
        if f is None or f["access"] in ("inputOnly", "outputOnly") or "Node" in f["type"]:
            raise ArsenalError(f"{self.x3d} has no settable field {field!r}")
        self["values"] = json.dumps({**self.values(), field: text})

    def draw_buttons(self, context, layout):
        for k, v in list(self.values().items())[:8]:
            layout.label(text=f"{k}  {v if len(v) < 28 else v[:25] + '...'}")

    def draw_label(self):
        return f"{self.name} : {self.x3d}" if self.get("def") else self.x3d


class X3DSceneTree(NodeTree):
    """The nodes and ROUTEs of an X3D document"""

    bl_idname = TREE
    bl_label = "X3D Scene"
    bl_icon = "WORLD"

    def update(self):
        if self.name in _BUSY:
            return
        for link, reason in illegal(self):
            print(f"X3D refuses {link.from_node.name} -> {link.to_node.name}: {reason}")
            self.links.remove(link)


def illegal(tree):
    out = []
    for k in tree.links:
        a, b = k.from_socket, k.to_socket
        nested = a.identifier == "node"
        if nested != b.identifier.startswith("node:"):
            out.append((k, "a node goes into a node field, an event into an event field"))
        elif nested:
            parent, child, field = getattr(k.to_node, "x3d", ""), getattr(k.from_node, "x3d", ""), b.identifier[5:]
            if parent in NODES and child in NODES and not accepts(parent, field, child):
                out.append(
                    (
                        k,
                        f"{parent}.{field} takes {' or '.join(NODES[parent]['fields'][field]['accepts'][:3])}, not {child}",
                    )
                )
        elif a.bl_idname != b.bl_idname:
            out.append((k, f"{a.bl_idname[5:]} {a.name} cannot drive {b.bl_idname[5:]} {b.name}"))
    return out


def _raw_init(self, context):
    self.outputs.new("X3DF_SFNode", "node", identifier="node")


def register():
    if _CLASSES:
        return
    kinds = {f["type"] for n in NODES.values() for f in n["fields"].values()} | {"SFNode", "MFNode"}
    _CLASSES.extend(_socket(k) for k in sorted(kinds))
    _CLASSES.append(X3DSceneTree)
    for name, n in NODES.items():
        _CLASSES.append(
            type(
                f"X3DN_{name}",
                (_X3DNode, Node),
                {"bl_idname": f"X3DN_{name}", "bl_label": name, "x3d": name, "bl_description": n["about"][:200]},
            )
        )
    root = {
        "bl_idname": "X3DN__Scene",
        "bl_label": "Scene",
        "x3d": "",
        "init": lambda self, context: (
            self.inputs.new("X3DF_MFNode", "children", identifier="node:children", use_multi_input=True),
            None,
        )[1],
    }
    _CLASSES.append(type("X3DN__Scene", (_X3DNode, Node), root))
    # PROTO declarations, instances, IS/connect, IMPORT and EXPORT are statements, not nodes: kept word for word
    _CLASSES.append(
        type(
            "X3DN__Statement",
            (_X3DNode, Node),
            {"bl_idname": "X3DN__Statement", "bl_label": "Statement", "x3d": "", "init": _raw_init},
        )
    )
    for c in _CLASSES:
        bpy.utils.register_class(c)


def unregister():
    while _CLASSES:
        bpy.utils.unregister_class(_CLASSES.pop())


# -- XML -> tree
# ---------------------------------------------------------------------------------------------------------


def _input(node, identifier):
    return next((s for s in node.inputs if s.identifier == identifier), None)


def _output(node, identifier):
    return next((s for s in node.outputs if s.identifier == identifier), None)


def _place(parent, child, container):
    """The parent's field a child element belongs in: containerField, else the only field that takes this node."""
    fields = NODES[parent]["fields"]
    if container and container in fields:
        return container
    own = NODES.get(child, {}).get("container", "children")
    if own in fields and accepts(parent, own, child):
        return own
    fits = [
        f
        for f, d in fields.items()
        if d["type"] in ("SFNode", "MFNode") and child in NODES and accepts(parent, f, child)
    ]
    if not fits:
        raise ArsenalError(f"{parent} has no field for a {child}")
    return fits[0]


def _route_end(name, prefix, fields):
    """ROUTEs may say set_x for an inputOutput x, or x_changed: the socket carries the field's own name."""
    for candidate in (
        name,
        name[4:] if name.startswith("set_") else name,
        name[:-8] if name.endswith("_changed") else name,
    ):
        if candidate in fields:
            return prefix + candidate
    return None


def from_xml(text, name="X3D Scene"):
    """An X3D XML document as a node tree. DEF names become node names; the exact head is kept on the tree."""
    register()
    root = ET.fromstring(text)
    scene = root.find("Scene") if root.tag == "X3D" else root
    tree = bpy.data.node_groups.new(name, TREE)
    _BUSY.add(tree.name)
    named, order = {}, [0]
    try:
        head = root.find("head")
        tree["x3d"] = json.dumps(
            {"attributes": dict(root.attrib), "head": ET.tostring(head, encoding="unicode") if head is not None else ""}
        )
        top = tree.nodes.new("X3DN__Scene")
        top.location = (0, 0)

        def wire(source, parent, field, extra):
            if parent.x3d:
                parent.expose(field)
            sink = _input(parent, "node:" + field)
            if sink is None:
                raise ArsenalError(f"{parent.name} has no node field {field}")
            tree.links.new(source.outputs[0], sink)
            # which file position each wire had: a multi-input socket has an order, but USE attributes need a home too
            parent["order"] = json.dumps(json.loads(parent.get("order", "[]")) + [[source.name, field, extra]])

        def visit(element, parent, depth):
            tag, attributes = element.tag, dict(element.attrib)
            container = attributes.pop("containerField", None)
            used = attributes.pop("USE", None)
            field = "children"
            if tag in NODES and parent.x3d:
                try:
                    field = _place(parent.x3d, tag, container)
                except ArsenalError as e:  # a file may be wrong; keep what it says and mark it
                    field = None
                    print(f"kept as a statement: {e}")
                if (
                    field
                    and NODES[parent.x3d]["fields"][field]["type"] == "SFNode"
                    and any(f == field for _, f, _ in json.loads(parent.get("order", "[]")))
                ):
                    field = None  # a second child for a one-node field
            if used is not None and used in named and tag in NODES and field:
                wire(named[used], parent, field, {"containerField": container} if container else {})
                return
            if tag not in NODES or used is not None or field is None:
                n = tree.nodes.new("X3DN__Statement")
                copy = deepcopy(element)
                copy.tail = None  # tostring() would append the text that follows the element
                n["xml"], n.label = ET.tostring(copy, encoding="unicode"), tag
                n["misplaced"] = field is None
                if parent.x3d:
                    fields = NODES[parent.x3d]["fields"]
                    field = (
                        container
                        if container in fields
                        else next((f for f in ("children", "geometry", "appearance", "metadata") if f in fields), None)
                    )
                for inner in copy.iter():  # a ROUTE may name what a statement defines
                    if inner.get("DEF"):
                        named.setdefault(inner.get("DEF"), n)
                parent["order"] = json.dumps(json.loads(parent.get("order", "[]")) + [[n.name, field, {}]])
                n.location = (-260 * depth, -order[0] * 60)
                order[0] += 1
                return
            n = tree.nodes.new(f"X3DN_{tag}")
            given = attributes.pop("DEF", None)
            if given:
                n.name, n["def"] = given, given
                named[given] = n
            values = {k: v for k, v in attributes.items()}
            if element.text and element.text.strip():
                n["text"] = element.text
            n["values"] = json.dumps(values)
            if container:
                n["container"] = container
            n.location = (-260 * depth, -order[0] * 60)
            order[0] += 1
            for child in element:
                if isinstance(child.tag, str):
                    visit(child, n, depth + 1)
            wire(n, parent, field, {})

        routes = []
        for element in scene:
            if element.tag == "ROUTE":
                routes.append(dict(element.attrib))
            else:
                visit(element, top, 1)
        loose = []
        for r in routes:
            a, b = named.get(r["fromNode"]), named.get(r["toNode"])
            ends = None
            if a is not None and b is not None and a.x3d and b.x3d:
                out = _route_end(r["fromField"], "out:", NODES[a.x3d]["fields"])
                into = _route_end(r["toField"], "in:", NODES[b.x3d]["fields"])
                if out and into:
                    a.expose(out[4:], event=True)
                    b.expose(into[3:], event=True)
                    ends = (_output(a, out), _input(b, into))
            if ends and all(ends):
                tree.links.new(ends[0], ends[1])
            loose.append(r)  # spelling (set_x, x_changed) and file order live here
        tree["routes"] = json.dumps(loose)
        return tree
    finally:
        _BUSY.discard(tree.name)


# -- tree -> XML
# ---------------------------------------------------------------------------------------------------------


def _children(node):
    """(source, field, extra) for every wire into a node field, file order first, then wires made since in Blender."""
    live = {}
    for s in node.inputs:
        if s.identifier.startswith("node:"):
            for k in sorted(s.links, key=lambda k: k.multi_input_sort_id):
                live.setdefault((k.from_node.name, s.identifier[5:]), 0)
                live[k.from_node.name, s.identifier[5:]] += 1
    out, tree = [], node.id_data
    for name, field, extra in json.loads(node.get("order", "[]")):
        source = tree.nodes.get(name)
        if source is not None and (source.bl_idname == "X3DN__Statement" or (name, field) in live):
            out.append((source, field, extra))
            live.pop((name, field), None) if source.bl_idname != "X3DN__Statement" else None
            live[name, field] = 0
    out += [(tree.nodes[name], field, {}) for (name, field), n in live.items() if n]
    return out


def to_xml(tree, version=None):
    """The document. A node reached twice is written once, with a DEF, and USEd after; components follow the nodes in
    use."""
    kept = json.loads(tree.get("x3d", "{}"))
    top = next((n for n in tree.nodes if n.bl_idname == "X3DN__Scene"), None)
    if top is None:
        raise ArsenalError("the tree has no Scene node")
    routes = [k for k in tree.links if k.from_socket.identifier.startswith("out:")]
    used = {}
    for n in tree.nodes:
        for source, _, _ in _children(n):
            used[source.name] = used.get(source.name, 0) + 1
    must_name = (
        {n for n, c in used.items() if c > 1} | {k.from_node.name for k in routes} | {k.to_node.name for k in routes}
    )
    taken = {n["def"] for n in tree.nodes if n.get("def")}
    written, active, highest = {}, set(), {}

    def name_of(n):
        if not n.get("def"):
            base = "".join(c if c.isalnum() or c in "_-." else "_" for c in n.name)
            base = base if base[0].isalpha() else "N" + base
            given, i = base, 1
            while given in taken:
                given, i = f"{base}_{i}", i + 1
            taken.add(given)
            n["def"] = given
        return n["def"]

    def write(n, parent, field, extra):
        if n.bl_idname == "X3DN__Statement":
            return ET.fromstring(n["xml"])
        if n.name in active:
            raise ArsenalError(f"{n.name} contains itself; X3D scenes are acyclic")
        spec = NODES[n.x3d]
        attributes = {}
        natural = _place(parent, n.x3d, None) if parent else "children"
        container = n.get("container") if n.name not in written else extra.get("containerField")
        if parent and field != natural:
            container = field
        if n.name in written:
            attributes["USE"] = name_of(n)
        else:
            if n.get("def") or n.name in must_name:
                attributes["DEF"] = name_of(n)
            attributes.update(n.values())
        if container:
            attributes["containerField"] = container
        e = ET.Element(n.x3d, attributes)
        if n.name in written:
            return e
        written[n.name] = e
        highest[spec["component"]] = max(spec["level"], highest.get(spec["component"], 0))
        e.text = n.get("text")
        active.add(n.name)
        for source, f, more in _children(n):
            e.append(write(source, n.x3d, f, more))
        active.discard(n.name)
        return e

    scene = ET.Element("Scene")
    for source, field, extra in _children(top):
        scene.append(write(source, "", field, extra))
    stated = json.loads(tree.get("routes", "[]"))
    live = {
        (k.from_node.get("def"), k.from_socket.identifier[4:], k.to_node.get("def"), k.to_socket.identifier[3:])
        for k in routes
    }

    def key(r):
        a, b = (next((n for n in tree.nodes if n.get("def") == r[e]), None) for e in ("fromNode", "toNode"))
        if a is None or b is None or not a.x3d or not b.x3d:
            return None
        out, into = (
            _route_end(r["fromField"], "out:", NODES[a.x3d]["fields"]),
            _route_end(r["toField"], "in:", NODES[b.x3d]["fields"]),
        )
        return (r["fromNode"], out[4:], r["toNode"], into[3:]) if out and into else None

    for r in stated:
        k = key(r)
        if k is None or k in live:  # a ROUTE cut in the editor is gone from the file
            scene.append(ET.Element("ROUTE", r))
            live.discard(k)
    for a, out, b, into in sorted(live):
        scene.append(ET.Element("ROUTE", {"fromNode": a, "fromField": out, "toNode": b, "toField": into}))
    head = ET.fromstring(kept["head"]) if kept.get("head") else None
    attributes = kept.get("attributes") or {"profile": "Immersive"}
    if not kept.get("attributes"):
        attributes["version"] = version or (
            "4.1" if any(NODES[n.x3d]["since"] == "4.1" for n in tree.nodes if n.x3d) else "4.0"
        )
        head = ET.Element("head")
        for c, level in sorted(highest.items()):
            ET.SubElement(head, "component", {"name": c, "level": str(level)})
        ET.SubElement(
            head, "meta", {"name": "generator", "content": f"x3d_arsenal.scaffold, Blender {bpy.app.version_string}"}
        )
    root = ET.Element("X3D", attributes)
    root.extend([head, scene] if head is not None else [scene])
    ET.indent(root, " ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"

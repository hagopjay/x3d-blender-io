# SPDX-License-Identifier: GPL-3.0-or-later
"""The workbench: one geometry node graph that people and agents edit through the same small, checked set of operations.

Every batch of operations is applied to real Blender and either works as a whole or changes nothing. A refusal says what
was wrong and what was probably meant, which is what lets a language model repair its own call.

  {"op": "add",    "id": "grid", "type": "MeshGrid", "in": {"Vertices X": 100}, "props": {...}}
  {"op": "link",   "from": "grid.Mesh", "to": "place.Points"}             "out.Geometry" is the result
  {"op": "unlink", "to": "place.Points"}
  {"op": "set",    "id": "grid", "in": {...}, "props": {...}}
  {"op": "insert", "id": "cap", "type": "Math", "props": {"operation": "MINIMUM"}, "in": {"1": 640}, "on": "size.Z"}
  splice into a wire {"op": "remove", "id": "grid"}
  {"op": "param",  "name": "Height", "to": ["grid.Size X"], "min": 1, "max": 9, "value": 4, "type": "FLOAT"}
  {"op": "material", "id": "glass", "base": [r,g,b], "metallic": 0, "roughness": 0.4, "glow": 0, "tint": true}
      usable as a Material input; tint takes each instance's Color attribute
"""

import difflib
import time

import bpy
import numpy as np

from x3d_arsenal import graph, scale
from x3d_arsenal.core import ArsenalError, evaluated_mesh

PREFIXES = ("GeometryNode", "FunctionNode", "ShaderNode")
SOCKETS = {
    "FLOAT": "NodeSocketFloat",
    "INT": "NodeSocketInt",
    "BOOLEAN": "NodeSocketBool",
    "VECTOR": "NodeSocketVector",
    "RGBA": "NodeSocketColor",
}
LIMIT_NODES, LIMIT_OPS = 400, 60


def short(bl_idname):
    return next((bl_idname[len(p) :] for p in PREFIXES if bl_idname.startswith(p)), bl_idname)


def _like(word, words):
    near = difflib.get_close_matches(word, words, 4, 0.4) or [w for w in words if word.lower() in w.lower()][:4]
    return f"; did you mean {', '.join(near)}?" if near else ""


class Catalogue:
    """Every node type this Blender will put in a geometry graph, with its sockets and choices, read from Blender
    itself."""

    def __init__(self):
        tree = bpy.data.node_groups.new("_Catalogue", "GeometryNodeTree")
        self.types, self.cards = {}, {}
        try:
            base = {p.identifier for p in bpy.types.Node.bl_rna.properties}
            for name in sorted(dir(bpy.types)):
                if not name.startswith(PREFIXES) or name in ("GeometryNodeTree", "GeometryNodeCustomGroup"):
                    continue
                try:
                    n = tree.nodes.new(name)
                except RuntimeError:
                    continue
                key = short(name)
                if key in self.types and name.startswith("ShaderNode"):
                    key = "Shader" + key
                self.types[key] = name
                self.cards[key] = {
                    "label": n.bl_label,
                    "does": n.bl_rna.description,
                    "in": {s.name: s.type for s in n.inputs if s.enabled},
                    "out": {s.name: s.type for s in n.outputs if s.enabled},
                    "props": {
                        p.identifier: [i.identifier for i in p.enum_items] if p.type == "ENUM" else p.type
                        for p in n.bl_rna.properties
                        if p.identifier not in base
                        and not p.is_readonly
                        and p.type in ("ENUM", "BOOLEAN", "INT", "FLOAT")
                    },
                }
                tree.nodes.remove(n)
        finally:
            bpy.data.node_groups.remove(tree)

    def resolve(self, name):
        name = str(name)
        if name in self.types:
            return self.types[name]
        if name in self.types.values():
            return name
        by_label = next((k for k, c in self.cards.items() if c["label"].lower() == name.lower()), None)
        if by_label:
            return self.types[by_label]
        raise ArsenalError(f"no node type {name!r}{_like(name, list(self.types))}")

    def search(self, words, limit=12):
        """Cards whose name, label or description hold the words, best first."""
        words = words.lower().split()
        scored = []
        for k, c in self.cards.items():
            text = f"{k} {c['label']} {c['does']}".lower()
            hits = sum((3 if w in k.lower() or w in c["label"].lower() else 1) for w in words if w in text)
            if hits:
                scored.append((-hits, len(k), k))
        return {k: self.cards[k] for _, _, k in sorted(scored)[:limit]}


_catalogue = None


def catalogue():
    global _catalogue
    _catalogue = _catalogue or Catalogue()
    return _catalogue


class Bench:
    def __init__(self, name="Bench"):
        self.obj = bpy.data.objects.new(name, bpy.data.meshes.new(name))
        bpy.context.scene.collection.objects.link(self.obj)
        self.obj.modifiers.new("Graph", "NODES").node_group = self._empty(name)
        self.revision = 0

    @staticmethod
    def _empty(name):
        tree = bpy.data.node_groups.new(name, "GeometryNodeTree")
        tree.interface.new_socket("Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
        tree.nodes.new("NodeGroupInput").name = "in"
        tree.nodes.new("NodeGroupOutput").name = "out"
        return tree

    @property
    def modifier(self):
        return self.obj.modifiers[0]

    @property
    def tree(self):
        return self.modifier.node_group

    # -- operations
    # ------------------------------------------------------------------------------------------------------

    def apply(self, ops):
        """All of the operations, or none. Returns the new revision number."""
        if not isinstance(ops, list) or not ops:
            raise ArsenalError("operations are a non-empty list")
        if len(ops) > LIMIT_OPS:
            raise ArsenalError(f"{len(ops)} operations in one batch; the limit is {LIMIT_OPS}")
        old = self.tree
        name = old.name
        work = old.copy()
        values = {n: v for n, _, v in graph.inputs(self.modifier)}
        try:
            for i, op in enumerate(ops):
                if not isinstance(op, dict) or op.get("op") not in self._OPS:
                    raise ArsenalError(f"operation {i}: 'op' must be one of {', '.join(self._OPS)}")
                try:
                    self._OPS[op["op"]](self, work, op, values)
                except ArsenalError as e:
                    raise ArsenalError(
                        f"operation {i} ({op['op']} {op.get('id') or op.get('to') or op.get('name') or ''}): {e}"
                    ) from None
                except (KeyError, TypeError, ValueError, AttributeError) as e:
                    raise ArsenalError(f"operation {i} ({op['op']}): {type(e).__name__}: {e}") from None
            if len(work.nodes) > LIMIT_NODES:
                raise ArsenalError(f"{len(work.nodes)} nodes; the limit is {LIMIT_NODES}")
            work.interface_update(bpy.context)
            bad = [k for k in work.links if not k.is_valid]
            if bad:
                k = bad[0]
                raise ArsenalError(
                    f"{k.from_node.name}.{k.from_socket.name} ({k.from_socket.type}) cannot drive "
                    f"{k.to_node.name}.{k.to_socket.name} ({k.to_socket.type}), or the wires form a loop"
                )
        except ArsenalError:
            bpy.data.node_groups.remove(work)
            raise
        graph.arrange(work)
        self.modifier.show_viewport = False  # nothing is computed until someone measures
        graph.swap(self.modifier, work)
        self.values(values)
        self.modifier.show_viewport = True
        bpy.data.node_groups.remove(old)
        work.name = name
        self.revision += 1
        return self.revision

    @staticmethod
    def _node(tree, name):
        n = tree.nodes.get(str(name))
        if n is None:
            raise ArsenalError(f"no node {name!r}{_like(str(name), [n.name for n in tree.nodes])}")
        return n

    def _end(self, tree, text, side):
        """'node.Socket name' to a socket. The name may itself hold dots; a number picks by position among live
        sockets."""
        if not isinstance(text, str) or "." not in text:
            raise ArsenalError(f"{text!r} is not of the form 'node.Socket'")
        name, socket = text.split(".", 1)
        n = self._node(tree, name)
        live = [
            s
            for s in (n.outputs if side == "out" else n.inputs)
            if s.enabled and not (s.bl_idname == "NodeSocketVirtual")
        ]
        for s in live:
            if s.name == socket:
                return s
        if socket.isdigit() and int(socket) < len(live):
            return live[int(socket)]
        same = [s for s in live if s.name.lower() == socket.lower()]
        if same:
            return same[0]
        raise ArsenalError(
            f"{name} has no {'output' if side == 'out' else 'input'} {socket!r}{_like(socket, [s.name for s in live])} "
            f"It has: {', '.join(s.name for s in live) or 'none'}"
        )

    def _values(self, n, op):
        props = {k: v for k, v in n.bl_rna.properties.items()}
        for k, v in (op.get("props") or {}).items():
            if k not in props or props[k].is_readonly:
                raise ArsenalError(
                    f"{short(n.bl_idname)} has no property {k!r}{_like(k, list(catalogue().cards.get(short(n.bl_idname), {}).get('props', {})))}"
                )
            if props[k].type == "ENUM" and v not in (choices := [i.identifier for i in props[k].enum_items]):
                raise ArsenalError(f"{k} cannot be {v!r}{_like(str(v), choices)}")
            setattr(n, k, v)
        for k, v in (op.get("in") or {}).items():
            s = self._end(n.id_data, f"{n.name}.{k}", "in")
            if s.type == "MATERIAL":
                m = bpy.data.materials.get(f"{self.obj.name}.{v}")
                if m is None:
                    raise ArsenalError(f"no material {v!r}; make it with a material operation first")
                s.default_value = m
                continue
            if not hasattr(s, "default_value"):
                raise ArsenalError(f"{k} takes a wire, not a value")
            if s.is_linked:
                raise ArsenalError(f"{k} is driven by a wire; unlink it first")
            was = s.default_value
            if hasattr(was, "__len__") and not isinstance(was, str):
                v = [v] * len(was) if isinstance(v, (int, float)) else list(v)
                v = v + [1.0] if len(v) == 3 and len(was) == 4 else v
                if len(v) != len(was):
                    raise ArsenalError(f"{k} takes {len(was)} numbers")
            elif isinstance(was, (int, float)) and not isinstance(was, bool) and not isinstance(v, (int, float)):
                raise ArsenalError(f"{k} takes a number, not {v!r}")
            if not np.isfinite(np.asarray(v if not isinstance(v, str) else 0, np.float64)).all():
                raise ArsenalError(f"{k} must be finite")
            s.default_value = int(v) if isinstance(was, int) and not isinstance(was, bool) else v

    def _add(self, tree, op, _):
        name = str(op["id"])
        if not name or "." in name or name in tree.nodes:
            raise ArsenalError("id must be new and hold no dot")
        n = tree.nodes.new(catalogue().resolve(op["type"]))
        n.name = n.label = name
        if n.name != name:
            raise ArsenalError("id is too long")
        self._values(n, op)

    def _insert(self, tree, op, _):
        end = self._end(tree, op["on"], "in")
        if not end.is_linked:
            raise ArsenalError(f"{op['on']} has no wire to splice into")
        source = end.links[0].from_socket
        self._add(tree, op, _)
        n = tree.nodes[str(op["id"])]
        into = next((s for s in n.inputs if s.enabled and s.type == source.type), None) or next(
            (s for s in n.inputs if s.enabled), None
        )
        out = next((s for s in n.outputs if s.enabled), None)
        if into is None or out is None:
            raise ArsenalError(f"{op['type']} cannot sit inside a wire")
        tree.links.remove(end.links[0])
        tree.links.new(source, into)
        tree.links.new(out, end)

    def _set(self, tree, op, _):
        self._values(self._node(tree, op["id"]), op)

    def _link(self, tree, op, _):
        a, b = self._end(tree, op["from"], "out"), self._end(tree, op["to"], "in")
        tree.links.new(a, b)

    def _unlink(self, tree, op, _):
        s = self._end(tree, op["to"], "in")
        if not s.is_linked:
            raise ArsenalError(f"{op['to']} has no wire")
        for k in list(s.links):
            tree.links.remove(k)

    def _remove(self, tree, op, _):
        n = self._node(tree, op["id"])
        if n.name in ("in", "out"):
            raise ArsenalError("the graph's own input and output stay")
        tree.nodes.remove(n)

    def _param(self, tree, op, values):
        name, kind = str(op["name"]), str(op.get("type", "FLOAT"))
        if kind not in SOCKETS:
            raise ArsenalError(f"type is one of {', '.join(SOCKETS)}")
        row = next(
            (
                i
                for i in tree.interface.items_tree
                if i.item_type == "SOCKET" and i.in_out == "INPUT" and i.name == name
            ),
            None,
        )
        if row is None:
            row = tree.interface.new_socket(name, in_out="INPUT", socket_type=SOCKETS[kind])
        cast = int if kind == "INT" else float
        if kind in ("FLOAT", "INT"):
            lo, hi = (
                cast(op.get("min", getattr(row, "min_value", 0))),
                cast(op.get("max", getattr(row, "max_value", 1))),
            )
            if not lo < hi:
                raise ArsenalError("min must be below max")
            value = min(max(cast(op.get("value", values.get(name, row.default_value))), lo), hi)
            row.min_value, row.max_value, row.default_value = lo, hi, value
            values[name] = value
        elif "value" in op:
            row.default_value = values[name] = op["value"]
        for to in [op["to"]] if isinstance(op.get("to"), str) else op.get("to") or []:
            tree.links.new(
                next(s for s in tree.nodes["in"].outputs if s.identifier == row.identifier), self._end(tree, to, "in")
            )

    def _material(self, tree, op, _):
        name = f"{self.obj.name}.{op['id']}"
        m = bpy.data.materials.get(name) or bpy.data.materials.new(name)
        b = next(n for n in m.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
        color = [float(np.clip(v, 0, 1)) for v in (*op.get("base", (0.8, 0.8, 0.8)), 1)][:4]
        b.inputs["Base Color"].default_value = color
        b.inputs["Metallic"].default_value, b.inputs["Roughness"].default_value = (
            float(op.get("metallic", 0)),
            float(op.get("roughness", 0.5)),
        )
        b.inputs["Emission Color"].default_value, b.inputs["Emission Strength"].default_value = (
            color,
            float(op.get("glow", 0)),
        )
        if op.get("tint") and not any(
            n.type == "ATTRIBUTE" for n in m.node_tree.nodes
        ):  # each instance's own Color, in renders too
            a = m.node_tree.nodes.new("ShaderNodeAttribute")
            a.attribute_type, a.attribute_name = "INSTANCER", "Color"
            m.node_tree.links.new(a.outputs["Color"], b.inputs["Base Color"])
            m.node_tree.links.new(a.outputs["Color"], b.inputs["Emission Color"])

    _OPS = {
        "add": _add,
        "link": _link,
        "unlink": _unlink,
        "set": _set,
        "remove": _remove,
        "insert": _insert,
        "param": _param,
        "material": _material,
    }

    # -- parameters
    # ------------------------------------------------------------------------------------------------------

    def params(self):
        rows = {
            i.identifier: i for i in self.tree.interface.items_tree if i.item_type == "SOCKET" and i.in_out == "INPUT"
        }
        return [
            {
                "name": n,
                "value": v if not hasattr(v, "__len__") else list(v),
                "min": getattr(rows[i], "min_value", None),
                "max": getattr(rows[i], "max_value", None),
                "type": rows[i].socket_type.replace("NodeSocket", "").upper(),
            }
            for n, i, v in graph.inputs(self.modifier)
        ]

    def values(self, wanted, clamp=True):
        """Set parameters by name. Values outside a parameter's declared range are brought back into it."""
        rows = {p["name"]: p for p in self.params()}
        for name, value in wanted.items():
            if name not in rows:
                raise ArsenalError(f"no parameter {name!r}{_like(name, list(rows))}")
            p = rows[name]
            if p["min"] is not None and isinstance(value, (int, float)):
                value = min(max(value, p["min"]), p["max"]) if clamp else value
                value = int(round(value)) if p["type"] == "INT" else float(value)
            identifier = next(i for n, i, _ in graph.inputs(self.modifier) if n == name)
            getattr(self.modifier.properties.inputs, identifier).value = value
        self.obj.update_tag()
        return {p["name"]: p["value"] for p in self.params()}

    # -- what is on the bench
    # ----------------------------------------------------------------------------------------------

    def picture(self):
        """The graph for an editor: positions, live sockets, values, wires."""
        out = {"revision": self.revision, "nodes": [], "links": [], "params": self.params()}
        for n in self.tree.nodes:

            def row(s):
                v = getattr(s, "default_value", None)
                if isinstance(v, bpy.types.ID):
                    v = v.name.split(".", 1)[-1]
                elif hasattr(v, "__len__") and not isinstance(v, str):
                    v = [round(float(x), 4) for x in v]
                elif isinstance(v, float):
                    v = round(v, 5)
                return {
                    "name": s.name,
                    "type": s.type,
                    "id": s.identifier,
                    "linked": s.is_linked,
                    "value": v if isinstance(v, (int, float, str, bool, list)) else None,
                }

            card = catalogue().cards.get(short(n.bl_idname), {})
            out["nodes"].append(
                {
                    "id": n.name,
                    "type": short(n.bl_idname),
                    "label": n.bl_label,
                    "at": [round(n.location.x), round(-n.location.y)],
                    "in": [row(s) for s in n.inputs if s.enabled and s.bl_idname != "NodeSocketVirtual"],
                    "out": [row(s) for s in n.outputs if s.enabled and s.bl_idname != "NodeSocketVirtual"],
                    "props": {
                        k: getattr(n, k)
                        for k in card.get("props", {})
                        if isinstance(getattr(n, k), (str, int, float, bool))
                    },
                }
            )
        out["links"] = [
            [k.from_node.name, k.from_socket.identifier, k.to_node.name, k.to_socket.identifier]
            for k in self.tree.links
        ]
        return out

    def outline(self):
        """The same graph in few tokens, for a language model."""
        lines = [f"param {p['name']} = {p['value']} in [{p['min']}, {p['max']}]" for p in self.params()]
        for n in self.tree.nodes:
            if n.name in ("in", "out"):
                continue
            values = [
                f"{s.name}={np.round(np.asarray(s.default_value, float), 4).tolist()}"
                for s in n.inputs
                if s.enabled
                and not s.is_linked
                and s.type in ("VALUE", "INT", "VECTOR", "RGBA", "BOOLEAN")
                and hasattr(s, "default_value")
            ]
            lines.append(f"node {n.name}: {short(n.bl_idname)}({', '.join(values)[:260]})")
        return "\n".join(
            lines
            + [
                f"wire {k.from_node.name}.{k.from_socket.name} -> {k.to_node.name}.{k.to_socket.name}"
                for k in self.tree.links
            ]
        )

    def cloud(self):
        return scale.cloud(self.obj)

    def solid(self):
        """The part of the result that is one mesh rather than instances, or None."""
        try:
            m = evaluated_mesh(self.obj)
        except ArsenalError:
            return None
        return (
            (
                m,
                next(
                    (s for s in self.obj.evaluated_get(bpy.context.evaluated_depsgraph_get()).data.materials if s), None
                ),
            )
            if len(m.triangles)
            else None
        )

    def measure(self, samples=48):
        """Numbers a referee can trust: read from the evaluated geometry, never from what an agent says it built."""
        start = time.perf_counter()
        self.obj.update_tag()
        bpy.context.view_layer.update()
        ms = (time.perf_counter() - start) * 1000
        m = {
            "instances": 0,
            "unique_triangles": 0,
            "drawn_triangles": 0,
            "ms": round(ms, 1),
            "nodes": len(self.tree.nodes),
            "links": len(self.tree.links),
            "warnings": [w.message for n in self.tree.nodes for w in getattr(n, "warnings", [])][:4],
        }
        low, high = [], []
        solid = None
        try:
            solid = evaluated_mesh(self.obj)
        except ArsenalError:
            pass
        if solid is not None and len(solid.triangles):
            m["unique_triangles"] += len(solid.triangles)
            m["drawn_triangles"] += len(solid.triangles)
            m["finite"] = bool(np.isfinite(solid.points).all())
            low.append(solid.points.min(0)), high.append(solid.points.max(0))
        try:
            c = self.cloud()
        except ArsenalError:
            c = None
        if c is not None and len(c):
            triangles = np.array([len(p["triangles"]) for p in c.prototypes])
            m["instances"], m["prototypes"] = len(c), len(c.prototypes)
            m["unique_triangles"] += int(triangles.sum())
            m["drawn_triangles"] += int(triangles[c.which].sum())
            m["finite"] = m.get("finite", True) and bool(np.isfinite(c.matrices).all())
            if m["finite"]:
                lo = np.array(
                    [p["points"].min(0) if len(p["points"]) else np.zeros(3) for p in c.prototypes], np.float64
                )[c.which]
                hi = np.array(
                    [p["points"].max(0) if len(p["points"]) else np.zeros(3) for p in c.prototypes], np.float64
                )[c.which]
                linear, at = c.matrices[:, :3, :3], c.matrices[:, :3, 3]
                centre = np.einsum("nij,nj->ni", linear, (lo + hi) / 2) + at  # box of each turned, scaled prototype
                half = np.einsum("nij,nj->ni", np.abs(linear), (hi - lo) / 2)
                low.append((centre - half).min(0)), high.append((centre + half).max(0))
                size = np.linalg.norm(linear, axis=1)
                m["scale_min"], m["scale_max"] = float(size.min()), float(size.max())
                volume = size.prod(1)
                m["variety"] = float(volume.std() / max(volume.mean(), 1e-12))
                m["overlap"] = self._overlap(centre, half, samples)
        if low:
            m["low"], m["high"] = np.min(low, 0).round(4).tolist(), np.max(high, 0).round(4).tolist()
        m.setdefault("finite", False)
        return m

    @staticmethod
    def _overlap(centre, half, samples):
        """Share of sampled instances whose box runs more than a quarter into a neighbour's."""
        pick = np.random.default_rng(0).choice(len(centre), min(samples, len(centre)), replace=False)
        order = np.argsort(centre[:, 0])
        c, h, hits = centre[order].astype(np.float32), half[order].astype(np.float32), 0
        widest = float(h[:, 0].max())
        for i in pick:  # only what lies in the same slab along X can touch
            a, b = np.searchsorted(c[:, 0], (c[i, 0] - h[i, 0] - widest, c[i, 0] + h[i, 0] + widest))
            depth = h[i] + h[a:b] - np.abs(c[a:b] - c[i])
            into = (depth > 0.5 * np.minimum(h[i], h[a:b]) + 1e-6).all(1)
            into[i - a] = False
            hits += bool(into.any())
        return round(hits / len(pick), 4)

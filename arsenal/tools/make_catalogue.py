# SPDX-License-Identifier: GPL-3.0-or-later
"""X3dUnifiedObjectModel-4.1.xml -> x3d_arsenal/x3d_nodes.json. Rerun when the Web3D Consortium publishes a new model.
python tools/make_catalogue.py X3dUnifiedObjectModel-4.0.xml X3dUnifiedObjectModel-4.1.xml"""

import json
import pathlib
import sys
import xml.etree.ElementTree as ET

older, newer = (ET.parse(p).getroot() for p in sys.argv[1:3])
stable = {n.get("name") for n in older.find("ConcreteNodes")}


def bases(definition):
    return [b.get("baseType") for tag in ("Inheritance", "AdditionalInheritance") for b in definition.findall(tag)]


parents = {}
for group in ("AbstractObjectTypes", "AbstractNodeTypes"):
    for t in newer.find(group):
        parents[t.get("name")] = bases(t.find("InterfaceDefinition"))


def ancestry(names):
    out, todo = [], list(names)
    while todo:
        n = todo.pop(0)
        if n and n not in out:
            out.append(n)
            todo += parents.get(n, [])
    return out


nodes = {}
for n in newer.find("ConcreteNodes"):
    d = n.find("InterfaceDefinition")
    fields = {}
    for f in d.findall("field"):
        if f.get("name") in ("DEF", "USE", "IS", "class", "id", "style"):  # XML bookkeeping, not fields of the node
            continue
        row = {"type": f.get("type"), "access": f.get("accessType")}
        for key in ("default", "acceptableNodeTypes"):
            if f.get(key) not in (None, "NULL"):
                row[{"acceptableNodeTypes": "accepts"}.get(key, key)] = (
                    f.get(key).split("|") if key != "default" else f.get(key)
                )
        fields[f.get("name")] = row
    info, holder = d.find("componentInfo"), d.find("containerField")
    nodes[n.get("name")] = {
        "component": info.get("name"),
        "level": int(info.get("level")),
        "about": d.get("appinfo", ""),
        "bases": ancestry(bases(d)),
        "container": holder.get("default") if holder is not None else "children",
        "since": "4.0" if n.get("name") in stable else "4.1",
        "fields": fields,
    }
out = pathlib.Path(__file__).resolve().parents[1] / "x3d_arsenal" / "x3d_nodes.json"
out.write_text(
    json.dumps({"model": newer.get("version"), "nodes": nodes}, separators=(",", ":"), sort_keys=True) + "\n"
)
print(len(nodes), "nodes,", sum(len(n["fields"]) for n in nodes.values()), "fields ->", out, out.stat().st_size)

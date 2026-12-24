# SPDX-License-Identifier: GPL-3.0-or-later
"""Blender for any MCP client: the Studio's checked graph operations, its referee and its exporter as tools.

  python -m studio.mcp                          its own headless Blender
  python -m studio.mcp --studio http://host:7860   the bench of a running Studio, so an agent and a person share one
  graph

JSON-RPC 2.0 over stdin and stdout, standard library only. There is deliberately no tool that runs arbitrary Python.
"""

import argparse
import contextlib
import json
import os
import sys
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
OPS = (
    'Operations, applied as a whole or not at all: {"op":"add","id","type","in":{},"props":{}}, {"op":"link","from":"id.Output","to":"id.Input"} (the result goes to '
    'out.Geometry), {"op":"unlink","to"}, {"op":"set","id","in","props"}, {"op":"insert","id","type","on":"id.Input"}, {"op":"remove","id"}, '
    '{"op":"param","name","type","min","max","value","to":[]}, {"op":"material","id","base","metallic","roughness","glow","tint"}. A refusal names the operation and what was probably meant.'
)


def tool(name, text, read_only=False, **properties):
    needed = [k for k, v in properties.items() if v.pop("needed", False)]
    return {
        "name": name,
        "description": text,
        "inputSchema": {"type": "object", "properties": properties, "required": needed, "additionalProperties": False},
        "annotations": {"readOnlyHint": read_only, "destructiveHint": False, "openWorldHint": False},
    }


TOOLS = [
    tool(
        "search_nodes",
        "Find Blender 5.3 geometry node types by words, with their sockets and choices.",
        True,
        words={"type": "string", "needed": True},
    ),
    tool("get_graph", "The node graph on the bench as short text: parameters, nodes, values and wires.", True),
    tool(
        "edit_graph",
        "Change the graph. " + OPS,
        ops={"type": "array", "items": {"type": "object"}, "needed": True},
        say={"type": "string", "description": "one sentence for the log"},
    ),
    tool(
        "set_parameters",
        "Turn the graph's own parameters. Values are held to their declared ranges.",
        values={"type": "object", "needed": True},
    ),
    tool(
        "measure",
        "Evaluate the graph in Blender and report instances, triangles, bounds, overlap, sizes and time.",
        True,
    ),
    tool(
        "attack",
        "Search the parameter ranges for settings that break a contract, shrink what is found, and bisect the safe limits.",
        True,
        contract={
            "type": "array",
            "items": {"type": "object"},
            "description": 'e.g. [{"rule":"instances","min":1,"max":1000000},{"rule":"overlap","max":0.05},{"rule":"box","half":[50,50,20]},'
            '{"rule":"scale","min":0.1,"max":9},{"rule":"download","max":5000},{"rule":"drawn","max":9000000},{"rule":"ground","depth":1},{"rule":"variety","min":0.2},{"rule":"finite"}]',
        },
    ),
    tool(
        "export",
        "Write the result as an X3D world of streamed tiles, OpenUSD, or the graph itself as X3D or JSON.",
        format={"enum": ["x3d", "usd", "graph_x3d", "graph_json"], "needed": True},
    ),
    tool("clear", "Start again with an empty bench."),
]


class Local:
    """The tools on a Blender in this process."""

    def __init__(self, folder):
        import bpy
        from studio.bench import Bench, catalogue

        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.bpy, self.catalogue, self.Bench, self.folder = bpy, catalogue, Bench, os.path.abspath(folder)
        self.bench = Bench()

    def search_nodes(self, words):
        return self.catalogue().search(words)

    def get_graph(self):
        return self.bench.outline() or "(empty)"

    def edit_graph(self, ops, say=""):
        return {"revision": self.bench.apply(ops), "nodes": len(self.bench.tree.nodes) - 2}

    def set_parameters(self, values):
        return self.bench.values(values)

    def measure(self):
        return self.bench.measure()

    def attack(self, contract=None):
        from studio import referee

        contract = contract or [{"rule": "finite"}, {"rule": "instances", "min": 1, "max": 2_000_000}]
        rows = referee.judge(self.bench.measure(), contract, everywhere=False)
        if not all(r["ok"] for r in rows):
            return {"already_broken": [r for r in rows if not r["ok"]]}
        found, tried = referee.hunt(self.bench, contract)
        return {
            "survived": found is None,
            "probes": len(tried),
            "found": found and {k: found[k] for k in ("rule", "changed", "edge")},
        }

    def export(self, format):
        from x3d_arsenal import graph, scale
        from x3d_arsenal.core import World

        os.makedirs(self.folder, exist_ok=True)
        if format == "x3d":
            path, receipt = scale.write_tiles(
                self.bench.cloud(), os.path.join(self.folder, "world"), solid=self.bench.solid()
            )
            return {"file": path, **receipt}
        path = os.path.join(
            self.folder, {"usd": "world.usda", "graph_x3d": "graph.x3d", "graph_json": "graph.json"}[format]
        )
        if format == "usd":
            scale.write_usd(self.bench.cloud(), path)
        elif format == "graph_x3d":
            World("Node graph").add(graph.world(self.bench.tree)).save(path)
        else:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(graph.read(self.bench.tree), f)
        return {"file": path, "bytes": os.path.getsize(path)}

    def clear(self):
        self.bpy.ops.wm.read_factory_settings(use_empty=True)
        self.bench = self.Bench()
        return {"revision": 0}


class Remote:
    """The same tools on a running Studio's bench, over its web interface."""

    def __init__(self, url):
        self.url, self.token = url.rstrip("/"), os.environ.get("STUDIO_OWNER_TOKEN", "")

    def __call__(self, name, arguments):
        body = json.dumps({"tool": name, "arguments": arguments}).encode()
        request = urllib.request.Request(
            self.url + "/api/tool", body, {"content-type": "application/json", "x-owner": self.token}
        )
        try:
            with urllib.request.urlopen(request, timeout=600) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            raise RuntimeError(json.load(e).get("error", str(e))) from None


def run(tools, name, arguments):
    """One tool call by name; only the tools listed above can be reached."""
    schema = next((t["inputSchema"] for t in TOOLS if t["name"] == name), None)
    if schema is None:
        raise RuntimeError(f"no tool {name!r}")
    if not isinstance(arguments, dict):
        raise RuntimeError("arguments must be an object")
    known = schema["properties"]
    wrong = [f"{k} is not an argument" for k in arguments if k not in known] + [
        f"{k} is missing" for k in schema["required"] if k not in arguments
    ]
    wrong += [
        f"{k} must be one of {', '.join(known[k]['enum'])}"
        for k in arguments
        if "enum" in known.get(k, {}) and arguments[k] not in known[k]["enum"]
    ]
    kinds = {"array": list, "object": dict, "string": str}
    wrong += [
        f"{k} must be {known[k]['type']}"
        for k in arguments
        if known.get(k, {}).get("type") in kinds and not isinstance(arguments[k], kinds[known[k]["type"]])
    ]
    if wrong:
        raise RuntimeError(f"{name}: " + "; ".join(wrong))
    return tools(name, arguments) if isinstance(tools, Remote) else getattr(tools, name)(**arguments)


def answer(tools, message):
    method, params = message.get("method"), message.get("params") or {}
    if method == "initialize":
        asked = params.get("protocolVersion")
        return {
            "protocolVersion": asked if asked in VERSIONS else VERSIONS[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "x3d-arsenal-blender", "version": "0.2.0"},
            "instructions": "Build in small batches, measure after each, then attack before you export.",
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        try:
            value = run(tools, params.get("name"), params.get("arguments") or {})
            return {
                "content": [
                    {"type": "text", "text": value if isinstance(value, str) else json.dumps(value, default=str)}
                ],
                "isError": False,
            }
        except (RuntimeError, TypeError, OSError) as e:  # the model should read this and try again
            return {"content": [{"type": "text", "text": f"{e}"}], "isError": True}
    raise LookupError(method)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--studio", help="address of a running Studio")
    p.add_argument("--folder", default="exports")
    a = p.parse_args(argv)
    out = os.fdopen(
        os.dup(1), "w", encoding="utf-8", newline="\n"
    )  # Blender prints to stdout, which belongs to the protocol
    os.dup2(2, 1)
    with contextlib.redirect_stdout(sys.stderr):
        tools = Remote(a.studio) if a.studio else Local(a.folder)
        for line in sys.stdin:
            if not line.strip():
                continue
            reply = {"jsonrpc": "2.0", "id": None}
            try:
                message = json.loads(line)
                if "id" not in message:
                    continue  # a notification wants no answer
                reply["id"] = message["id"]
                reply["result"] = answer(tools, message)
            except ValueError:
                reply["error"] = {"code": -32700, "message": "not JSON"}
            except LookupError as e:
                reply["error"] = {"code": -32601, "message": f"no method {e}"}
            except Exception as e:
                reply["error"] = {"code": -32603, "message": f"{type(e).__name__}: {e}"}
            out.write(json.dumps(reply) + "\n")
            out.flush()


if __name__ == "__main__":
    main()

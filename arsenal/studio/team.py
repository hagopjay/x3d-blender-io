# SPDX-License-Identifier: GPL-3.0-or-later
"""Builder against saboteur, with a referee that measures.

Each stage of a mission is built, measured, attacked over its whole parameter space and repaired until the attack comes
back empty. A stage counts only when the graph has survived. The output is an X3D world, the same cloud for OpenUSD, and
the log.
"""

import os
import time

import bpy
import numpy as np

from x3d_arsenal import reel, scale
from x3d_arsenal.core import ArsenalError

from . import agents, referee
from .agents import Silent


class Team:
    def __init__(self, bench, ledger, minds, on_change=None, hunt_budget=16, repairs=8, pause=0.0):
        self.bench, self.ledger, self.minds = bench, ledger, minds
        self.on_change = on_change or (lambda: None)
        self.hunt_budget, self.repairs, self.pause = hunt_budget, repairs, pause
        self.score = {"builder": 0, "saboteur": 0}
        self.breaks, self.stop = [], False

    # -- seats
    # -----------------------------------------------------------------------------------------------------------

    def _builder(self, mission, task, script):
        """Operations that Blender accepted, from the model when there is one, otherwise from the script."""
        who, refusal = self.minds.who("builder"), ""
        for attempt in range(3):
            source = who
            try:
                words = f"{mission['goal']} {task} {refusal}"
                cards = agent_cards(words, self.bench)
                move = self.minds.ask(
                    "builder",
                    agents.BUILDER,
                    f"GOAL: {mission['goal']}\nCONTRACT:\n{contract_text(mission['contract'])}\n\nGRAPH NOW:\n"
                    f"{self.bench.outline() or '(empty)'}\n\nNODE TYPES YOU MAY NEED:\n{cards}\n\nTASK: {task}\n{refusal}",
                    agents.check_ops,
                )
            except Silent as e:
                if script is None:
                    raise ArsenalError(f"the builder has no answer: {e}") from None
                if self.minds.live:
                    self.ledger.note("fallback", seat="builder", why=str(e))
                move, source = script, "script:builder"
            with self.ledger.span(
                "build", **{"studio.role": "builder", "studio.author": source, "studio.operations": len(move["ops"])}
            ) as a:
                try:
                    a["studio.revision"] = self.bench.apply(move["ops"])
                except ArsenalError as e:
                    self.ledger.fail(e)
                    self.ledger.note("refused", seat="builder", author=source, say=move["say"], why=str(e))
                    refusal = f"Blender refused your last batch: {e}. Nothing was changed."
                    if source.startswith("script"):
                        raise
                    continue
            self.ledger.note("built", author=source, say=move["say"], ops=move["ops"], revision=self.bench.revision)
            self.ledger.step(
                source, "build", say=move["say"], revision=self.bench.revision, operations=len(move["ops"])
            )
            self.on_change()
            time.sleep(self.pause)
            return move
        raise ArsenalError("the builder's operations were refused three times in a row")

    def _attack(self, contract, seed):
        rows = [p for p in self.bench.params() if p["min"] is not None]
        first, who = [], self.minds.who("saboteur")
        try:
            limits = "\n".join(
                f"{p['name']} ({p['type']}) from {p['min']} to {p['max']}, now {p['value']}" for p in rows
            )
            move = self.minds.ask(
                "saboteur",
                agents.SABOTEUR,
                f"CONTRACT, for every setting:\n{contract_text([c for c in contract if c.get('at') != 'default'])}\n\n"
                f"PARAMETERS:\n{limits}\n\nGRAPH:\n{self.bench.outline()}",
                agents.check_attacks([p["name"] for p in rows]),
            )
            first = move["attacks"]
            self.ledger.note("suspects", author=who, say=move["say"], attacks=first)
        except Silent as e:
            if self.minds.live:
                self.ledger.note("fallback", seat="saboteur", why=str(e))
            who = "search:saboteur"
        with self.ledger.span("hunt", **{"studio.role": "saboteur", "studio.author": who}) as a:
            found, tried = referee.hunt(
                self.bench,
                contract,
                self.hunt_budget,
                seed,
                first,
                on=lambda r: self.ledger.note(
                    "probe", settings=r["settings"], source=r["source"], margin=r["margin"], ms=r["measured"]["ms"]
                ),
            )
            a["studio.probes"], a["studio.found"] = len(tried), bool(found)
            a["studio.closest_margin"] = min(r["margin"] for r in tried) if tried else None
        if found:
            by = who if found["source"] == "model" else "search:saboteur"
            self.score["saboteur"] += 1
            self.breaks.append(
                {
                    "rule": found["rule"]["rule"],
                    "changed": found["changed"],
                    "by": by,
                    "revision": self.bench.revision,
                    "value": found["rule"]["value"],
                }
            )
            self.ledger.note(
                "broken",
                author=by,
                rule=found["rule"],
                changed=found["changed"],
                edge=found["edge"],
                settings=found["settings"],
                score=dict(self.score),
            )
            self.ledger.step(
                by, "break", rule=found["rule"]["rule"], settings=found["changed"], revision=self.bench.revision
            )
        else:
            self.score["builder"] += 1
            self.ledger.note(
                "survived", author=who, probes=len(tried), score=dict(self.score), revision=self.bench.revision
            )
            self.ledger.step(who, "attack", result="survived", probes=len(tried), revision=self.bench.revision)
        self.on_change()
        return found

    def measure(self, contract):
        with self.ledger.span("measure", **{"studio.role": "referee"}) as a:
            m = self.bench.measure()
            rows = referee.judge(m, contract, everywhere=False)
            a.update(
                {
                    "studio.instances": m["instances"],
                    "studio.triangles": m["unique_triangles"],
                    "studio.ms": m["ms"],
                    "studio.ok": all(r["ok"] for r in rows),
                }
            )
        self.ledger.note("measured", measured=m, rows=rows, revision=self.bench.revision)
        return m, rows

    # -- a repair the script can always make ---------------------------------------------------------------------------

    def _repair(self, mission, rule, found, used):
        for k, option in enumerate(mission.get("repairs", {}).get(rule, [])):
            if (rule, k) not in used:
                used.add((rule, k))
                return option
        if not found or not found["edge"]:
            return None
        name, edge = max(found["edge"].items(), key=lambda kv: abs(kv[1]["breaks"] - kv[1]["safe"]))
        p = next(p for p in self.bench.params() if p["name"] == name)
        room = (abs(p["value"] - edge["safe"]) * 0.05) if p["type"] == "FLOAT" else 0
        side = {"max": edge["safe"] - room} if edge["breaks"] > p["value"] else {"min": edge["safe"] + room}
        return {
            "say": f"{name} may only go as far as it was measured to be safe.",
            "ops": [
                {
                    "op": "param",
                    "name": name,
                    "type": p["type"],
                    "min": p["min"],
                    "max": p["max"],
                    "value": p["value"],
                    **side,
                }
            ],
        }

    # -- a whole mission
    # ---------------------------------------------------------------------------------------------------

    def play(self, mission, folder=None):
        contract, used = mission["contract"], set()
        early = {"instances", "variety"}  # these bind once the last stage stands
        with self.ledger.span(
            f"mission {mission['id']}", "SERVER", **{"studio.mission": mission["id"], "studio.live": self.minds.live}
        ) as a:
            self.ledger.note(
                "mission",
                id=mission["id"],
                title=mission["title"],
                goal=mission["goal"],
                contract=[c | {"says": says(c)} for c in contract],
                seats={r: self.minds.who(r) for r in agents.MODELS},
                live=self.minds.live,
            )
            survived = False
            for i, stage in enumerate(mission["stages"]):
                last = i == len(mission["stages"]) - 1
                rules = (
                    contract
                    if last
                    else [
                        c
                        for c in contract
                        if not (c["rule"] in early and c.get("at") == "default") and c["rule"] != "variety"
                    ]
                )
                with self.ledger.span(f"stage {i + 1}", **{"studio.stage": i + 1}):
                    self.ledger.note("stage", n=i + 1, of=len(mission["stages"]), say=stage["say"])
                    self._builder(mission, f"Stage {i + 1} of {len(mission['stages'])}: {stage['say']}", stage)
                    survived = False
                    for attempt in range(self.repairs):
                        if self.stop:
                            raise ArsenalError("stopped by the person at the bench")
                        _, rows = self.measure(rules)
                        wrong, found = [r for r in rows if not r["ok"]], None
                        if wrong:
                            rule, task = (
                                wrong[0]["rule"],
                                "The shipped settings fail: "
                                + "; ".join(f"{r['says']}, measured {r['value']}" for r in wrong),
                            )
                        else:
                            found = self._attack(rules, seed=i * 100 + attempt)
                            if not found:
                                survived = True
                                break
                            rule = found["rule"]["rule"]
                            task = (
                                f"The saboteur broke '{found['rule']['says']}' (measured {found['rule']['value']}) with {found['changed']}; "
                                f"limits found by bisection: {found['edge']}. Repair the graph."
                            )
                        self._builder(mission, task, self._repair(mission, rule, found, used))
                    if not survived:
                        raise ArsenalError(f"stage {i + 1} was still breakable after {self.repairs} repairs")
            a["studio.survived"], a["studio.breaks"] = survived, len(self.breaks)
            result = {"mission": mission["id"], "score": self.score, "breaks": self.breaks, "survived": survived}
            if folder:
                result |= self.deliver(mission, folder)
            self.ledger.note("done", **result)
        return result

    def photo(self, mission, path, width=640, height=360, samples=24):
        """What the world looks like, rendered by Cycles: the picture the art director sees and the log keeps."""
        scene = bpy.context.scene
        from mathutils import Matrix, Vector

        made = []
        if not any(o.type == "LIGHT" for o in scene.objects):
            sun = bpy.data.objects.new("_Sun", bpy.data.lights.new("_Sun", "SUN"))
            sun.data.energy, sun.rotation_euler = 4, (0.9, 0.25, 0.6)
            scene.collection.objects.link(sun)
            made.append(sun)
        if scene.world is None:
            scene.world = bpy.data.worlds.new("Studio")
            node = next(n for n in scene.world.node_tree.nodes if n.type == "BACKGROUND")
            node.inputs["Color"].default_value, node.inputs["Strength"].default_value = (0.012, 0.018, 0.04, 1), 1.0
        eye, look = Vector(mission["camera"]["eye"]), Vector(mission["camera"]["look"])
        try:
            with reel.studio(width, height, samples) as (scene, camera):
                camera.data.angle, camera.data.clip_end = mission["camera"].get("fov", 0.8) * 1.4, 1e5
                camera.matrix_world = (
                    Matrix.Translation(eye) @ (look - eye).to_track_quat("-Z", "Y").to_matrix().to_4x4()
                )
                scene.view_settings.view_transform = "AgX"
                scene.render.filepath = path
                bpy.ops.render.render(write_still=True)
        finally:
            for o in made:
                data = o.data
                bpy.data.objects.remove(o)
                bpy.data.lights.remove(data)
        return path

    def review(self, mission, path):
        """The art director's note on a photograph. It advises; it cannot pass or fail anything."""
        try:
            with open(path, "rb") as f:
                v = self.minds.ask("eye", agents.EYE, f"GOAL: {mission['goal']}", agents.check_eye, image=f.read())
        except Silent as e:
            self.ledger.note("no_eye", why=str(e))
            return None
        self.ledger.note("eye", author=self.minds.who("eye"), say=v["say"], score=float(np.clip(v["score"], 0, 10)))
        return v

    def deliver(self, mission, folder, tiles=8):
        with self.ledger.span("deliver", **{"studio.role": "exporter"}) as a:
            c = self.bench.cloud()
            path, receipt = scale.write_tiles(
                c, folder, mission["title"], tiles=tiles, solid=self.bench.solid(), camera=mission.get("camera")
            )
            a.update({"studio.instances": receipt["instances"], "studio.bytes": receipt["bytes"]})
        self.ledger.step(
            "exporter", "export", instances=receipt["instances"], tiles=receipt["tiles"], revision=self.bench.revision
        )
        stamped = self.ledger.stamp(path)
        self.ledger.note("delivered", file=os.path.basename(path), receipt=receipt, provenance=stamped)
        return {"world": path, "receipt": receipt, "provenance": stamped}


def says(rule):
    blank = {
        "finite": True,
        "instances": 1,
        "unique_triangles": 1,
        "drawn_triangles": 1,
        "low": [0, 0, 0],
        "high": [0, 0, 0],
        "scale_min": 1,
        "scale_max": 1,
    }
    return referee.RULES[rule["rule"]](blank, rule)[2] + (" as shipped" if rule.get("at") == "default" else "")


def contract_text(contract):
    return "\n".join("- " + says(c) for c in contract)


def agent_cards(words, bench, most=26):
    """Cards for the types in the graph, the types the task is likely about, and a plain list of the rest by name."""
    from .bench import catalogue, short

    cat, chosen = catalogue(), {}
    basics = [
        "MeshGrid",
        "MeshCube",
        "InstanceOnPoints",
        "Transform",
        "SetPosition",
        "InputPosition",
        "InputIndex",
        "Math",
        "VectorMath",
        "CombineXYZ",
        "RandomValue",
        "TexNoise",
        "SetMaterial",
        "StoreNamedAttribute",
        "JoinGeometry",
        "DistributePointsOnFaces",
        "Mix",
        "Compare",
    ]
    for k in basics + [short(n.bl_idname) for n in bench.tree.nodes]:
        if k in cat.cards:
            chosen[k] = cat.cards[k]
    for w in {w.strip(".,:;'\"()").lower() for w in words.split() if len(w) > 4}:
        if len(chosen) >= most:
            break
        chosen |= cat.search(w, 1)

    def line(k, c):
        props = "; ".join(
            f"{p}={'|'.join(v[:14])}" for p, v in c["props"].items() if isinstance(v, list) and len(v) > 1
        )
        return f"{k}: in({', '.join(f'{n}:{t}' for n, t in c['in'].items())}) out({', '.join(c['out'])})" + (
            f" props({props[:220]})" if props else ""
        )

    return (
        "\n".join(line(k, c) for k, c in list(chosen.items())[:most])
        + "\nOther types: "
        + ", ".join(k for k in cat.cards if k not in chosen)
    )

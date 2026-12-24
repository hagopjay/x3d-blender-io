# SPDX-License-Identifier: GPL-3.0-or-later
"""The Studio: Blender, the team, and a page to watch and join in, all in one process.

  python -m studio.hub [--port 7860] [--host 127.0.0.1] [--folder runs]

Blender may only be touched from the main thread, so web requests queue jobs for it and the page listens to one event
stream. Environment: NVIDIA_API_KEY makes the seats live; STUDIO_OWNER_TOKEN limits changes to whoever holds it
(visitors watch).
"""

import argparse
import hmac
import http.server
import json
import os
import queue
import re
import sys
import threading
import time
import traceback
import urllib.parse

import bpy  # noqa: F401  (before the arsenal: Blender's module must load first)
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from studio import agents, ledger, missions  # noqa: E402
from studio.bench import Bench, catalogue  # noqa: E402
from studio.team import Team, says  # noqa: E402
from x3d_arsenal import graph, scale  # noqa: E402
from x3d_arsenal.core import ArsenalError, World  # noqa: E402

PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "page")
TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript",
    ".css": "text/css",
    ".json": "application/json",
    ".x3d": "model/x3d+xml",
    ".glb": "model/gltf-binary",
    ".png": "image/png",
    ".jsonl": "text/plain; charset=utf-8",
    ".woff2": "font/woff2",
    ".wasm": "application/wasm",
    ".usda": "text/plain",
    ".svg": "image/svg+xml",
}
SHOWN = 60_000


class Studio:
    def __init__(self, folder, x_ite=None, pause=0.0):
        self.folder, self.x_ite, self.pause = os.path.abspath(folder), x_ite, pause
        os.makedirs(self.folder, exist_ok=True)
        self.jobs, self.watchers, self.lock = queue.Queue(), set(), threading.Lock()
        self.team, self.busy, self.run, self.mission, self.log = None, None, 0, None, []
        self.latest = {}
        catalogue()  # read once, here, where Blender may be touched
        self.fresh()

    # -- runs
    # ------------------------------------------------------------------------------------------------------------

    def fresh(self, mission=None):
        """A clean bench and a new book."""
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.run = (
            max([self.run, *(int(m[1]) for f in os.listdir(self.folder) if (m := re.fullmatch(r"run-(\d+)", f)))]) + 1
        )
        self.log = []
        book = ledger.Ledger(os.path.join(self.folder, f"run-{self.run:04d}"), listen=self.heard)
        self.team = Team(Bench(), book, agents.Minds(book, self.folder), on_change=self.changed, pause=self.pause)
        self.mission = mission
        self.latest = {}
        self.say(
            "run", run=self.run, live=self.team.minds.live, seats={r: self.team.minds.who(r) for r in agents.MODELS}
        )
        self.changed()

    @property
    def book(self):
        return self.team.ledger

    def heard(self, row):
        self.log.append(row)
        self.say("ledger", row=row)

    def say(self, kind, **data):
        text = f"data: {json.dumps({'kind': kind, **data}, default=str)}\n\n".encode()
        if kind in ("graph", "preview", "run"):
            self.latest[kind] = text
        with self.lock:
            for q in list(self.watchers):
                q.put(text)

    def changed(self):
        self.say("graph", graph=self.team.bench.picture())
        self.preview()

    def preview(self):
        """Up to SHOWN instances of what is on the bench, for the page's X3D view. It says how many it left out."""
        bench, rev = self.team.bench, self.team.bench.revision
        names, total, shown = [], 0, 0
        where = os.path.join(self.book.folder, "preview")
        os.makedirs(where, exist_ok=True)
        try:
            c = bench.cloud()
            if np.isfinite(c.matrices).all() and len(c):
                total, shown = len(c), min(len(c), SHOWN)
                some = (
                    np.arange(total)
                    if shown == total
                    else np.sort(np.random.default_rng(1).choice(total, shown, replace=False))
                )
                colours = scale.palette(c.colors, 12)[:2] if c.colors is not None else None
                names.append(f"{time.time_ns()}.glb")
                scale.write_glb(
                    c,
                    some,
                    os.path.join(where, names[0]),
                    colours,
                    grow=float(min((total / shown) ** 0.5, 3)) if total > shown else 1.0,
                )
        except ArsenalError:
            pass
        solid = bench.solid()
        if solid:
            names.append(f"{time.time_ns()}.solid.glb")
            scale.write_solid(solid, os.path.join(where, names[-1]))
        for old in sorted(os.listdir(where))[:-8]:
            os.remove(os.path.join(where, old))
        camera = (self.mission or {}).get("camera")
        self.say(
            "preview",
            files=[f"/runs/{os.path.basename(self.book.folder)}/preview/{n}" for n in names],
            total=total,
            shown=shown,
            revision=rev,
            camera=camera
            and {
                **camera,
                "eye": [camera["eye"][0], camera["eye"][2], -camera["eye"][1]],
                "look": [camera["look"][0], camera["look"][2], -camera["look"][1]],
            },
        )

    # -- jobs, each on Blender's own thread
    # ----------------------------------------------------------------------------------

    def play(self, name):
        mission = missions.MISSIONS.get(name)
        if not mission:
            raise ArsenalError(f"no mission {name!r}")
        self.fresh(mission)
        run = self.book.folder
        world = os.path.join(run, "world")
        try:
            result = self.team.play(mission, world)
            photo = self.team.photo(mission, os.path.join(run, "photo.png"), 960, 540, 16)
            self.say("photo", url=f"/runs/{os.path.basename(run)}/photo.png")
            self.team.review(mission, photo)
            World(mission["title"] + ", as a graph").add(graph.world(self.team.bench.tree)).save(
                os.path.join(run, "graph.x3d")
            )
            with open(os.path.join(run, "graph.json"), "w", encoding="utf-8") as f:
                json.dump(graph.read(self.team.bench.tree), f)
        finally:
            made = [
                os.path.join(run, f)
                for f in ("photo.png", "graph.x3d", "graph.json")
                if os.path.exists(os.path.join(run, f))
            ]
            for base, _, files in os.walk(world):
                made += [os.path.join(base, f) for f in files]
            done = any(r["kind"] == "done" for r in self.log)
            receipt = self.book.close(
                outputs=made,
                gates={"survived_every_attack": done, "ledger_chain": ledger.verify(self.book.path)[1] is None},
            )
        self.say(
            "receipt",
            digest=receipt["digest"],
            gates=receipt["gates"],
            files=len(receipt["files"]),
            run=f"/runs/{os.path.basename(run)}/",
        )
        return {"score": result["score"], "digest": receipt["digest"]}

    def edit(self, ops, say="edited at the bench"):
        try:
            revision = self.team.bench.apply(ops)
        except ArsenalError as e:
            self.book.note("refused", seat="person", author="person", say=say, why=str(e))
            raise
        self.book.note("built", author="person", say=str(say)[:200], ops=ops, revision=revision)
        self.book.step("person", "build", say=str(say)[:200], revision=revision, operations=len(ops))
        self.changed()
        return {"revision": revision}

    def settings(self, values):
        now = self.team.bench.values(values)
        self.book.note("set", author="person", values=now)
        self.changed()
        return {"params": now}

    def attack(self):
        contract = (self.mission or {}).get("contract") or [
            {"rule": "finite"},
            {"rule": "instances", "min": 1, "max": 2_000_000},
            {"rule": "scale", "min": 0.001, "max": 1e4},
        ]
        _, rows = self.team.measure(contract)
        if not all(r["ok"] for r in rows):
            raise ArsenalError(
                "the graph already fails as it stands, so there is nothing to sabotage; the red rows say why"
            )
        if not self.team.bench.params():
            raise ArsenalError("the saboteur turns parameters, and this graph has none yet")
        found = self.team._attack(contract, seed=int(time.time()) % 10_000)
        return {"found": found and {k: found[k] for k in ("changed", "edge", "rule")}}

    def tool(self, name, arguments):
        """An MCP client's call, on the same bench and in the same book as everyone else's."""
        from studio import mcp

        if name == "edit_graph":
            return self.edit(arguments.get("ops"), arguments.get("say") or "edited by an MCP client")
        if name == "set_parameters":
            return self.settings(arguments.get("values") or {})["params"]
        if name == "clear":
            self.fresh()
            return {"revision": 0}
        hands = object.__new__(mcp.Local)
        hands.bpy, hands.catalogue, hands.Bench, hands.folder, hands.bench = (
            bpy,
            catalogue,
            Bench,
            self.book.folder,
            self.team.bench,
        )
        value = mcp.run(hands, name, arguments)
        self.book.note("tool", name=name, arguments=arguments)
        return value

    def ask(self, words):
        """A person's wish in plain words, for a live builder."""
        self.team._builder(
            {"goal": str(words)[:600], "contract": [{"rule": "finite"}]},
            "Do what the goal asks to the graph as it stands.",
            None,
        )
        self.team.measure([{"rule": "finite"}])
        return {"revision": self.team.bench.revision}

    def loop(self, idle=0.2):
        """Blender's thread: one job at a time, forever."""
        while True:
            try:
                name, call, reply = self.jobs.get(timeout=idle)
            except queue.Empty:
                continue
            if name == "quit":
                return
            self.busy = name
            self.say("busy", job=name)
            try:
                reply.put((200, call()))
            except (ArsenalError, RuntimeError, TypeError) as e:
                reply.put((422, {"error": str(e)}))
                self.say("trouble", why=str(e))
            except Exception as e:  # the bench must outlive any one job
                traceback.print_exc()
                reply.put((500, {"error": f"{type(e).__name__}: {e}"}))
                self.say("trouble", why=f"{type(e).__name__}: {e}")
            self.busy = None
            self.say("busy", job=None)

    def submit(self, name, call, wait=120):
        reply = queue.Queue()
        self.jobs.put((name, call, reply))
        try:
            return reply.get(timeout=wait) if wait else (202, {"queued": name})
        except queue.Empty:
            return 202, {"queued": name}


def handler(studio, token):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def send(self, code, body, kind="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body, default=str).encode()
            self.send_response(code)
            self.send_header("content-type", kind)
            self.send_header("content-length", str(len(data)))
            self.send_header("cache-control", "no-store")
            self.send_header("x-content-type-options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def file(self, root, rest):
            path = os.path.realpath(os.path.join(root, rest))
            if not path.startswith(os.path.realpath(root) + os.sep) or not os.path.isfile(path):
                return self.send(404, {"error": "no such file"})
            with open(path, "rb") as f:
                self.send(200, f.read(), TYPES.get(os.path.splitext(path)[1], "application/octet-stream"))

        def do_GET(self):
            url = urllib.parse.urlparse(self.path)
            path, query = urllib.parse.unquote(url.path), urllib.parse.parse_qs(url.query)
            if path == "/":
                return self.file(PAGE, "index.html")
            if path.startswith("/page/"):
                return self.file(PAGE, path[6:])
            if path.startswith("/runs/"):
                return self.file(studio.folder, path[6:])
            if path.startswith("/x_ite/") and studio.x_ite:
                return self.file(studio.x_ite, path[7:])
            if path == "/api/state":
                return self.send(
                    200,
                    {
                        "run": studio.run,
                        "busy": studio.busy,
                        "live": studio.team.minds.live,
                        "score": studio.team.score,
                        "x_ite": bool(studio.x_ite),
                        "guarded": bool(token),
                        "missions": [
                            {
                                "id": m["id"],
                                "title": m["title"],
                                "goal": m["goal"],
                                "contract": [says(c) for c in m["contract"]],
                            }
                            for m in missions.MISSIONS.values()
                        ],
                    },
                )
            if path == "/api/catalogue":
                return self.send(200, catalogue().search(query.get("q", [""])[0], 14))
            if path == "/api/trace":
                return self.send(200, studio.book.otlp())
            if path == "/events":
                return self.events()
            self.send(404, {"error": "no such page"})

        def events(self):
            self.send_response(200)
            for k, v in (
                ("content-type", "text/event-stream"),
                ("cache-control", "no-store"),
                ("x-accel-buffering", "no"),
                ("connection", "close"),
            ):
                self.send_header(k, v)
            self.end_headers()
            q = queue.Queue()
            backlog = [studio.latest[k] for k in ("run",) if k in studio.latest]
            backlog += [
                f"data: {json.dumps({'kind': 'ledger', 'row': r, 'old': True}, default=str)}\n\n".encode()
                for r in studio.log[-400:]
            ]
            backlog += [studio.latest[k] for k in ("graph", "preview") if k in studio.latest]
            backlog.append(f"data: {json.dumps({'kind': 'busy', 'job': studio.busy})}\n\n".encode())
            with studio.lock:
                studio.watchers.add(q)
            try:
                for b in backlog:
                    self.wfile.write(b)
                self.wfile.flush()
                while True:
                    try:
                        self.wfile.write(q.get(timeout=15))
                    except queue.Empty:
                        self.wfile.write(b": still here\n\n")
                    self.wfile.flush()
            except OSError:
                pass
            finally:
                with studio.lock:
                    studio.watchers.discard(q)
                self.close_connection = True

        def do_POST(self):
            size = int(self.headers.get("content-length") or 0)
            if size > 200_000:
                self.close_connection = True
                return self.send(413, {"error": "too much at once"})
            raw = self.rfile.read(size)
            if token and not hmac.compare_digest(self.headers.get("x-owner", "").encode(), token.encode()):
                return self.send(403, {"error": "you are watching; only the owner can work at this bench"})
            if self.headers.get("content-type", "").split(";")[0] != "application/json":
                return self.send(415, {"error": "send JSON"})  # also keeps other sites' forms out
            try:
                body = json.loads(raw or b"{}")
                assert isinstance(body, dict)
            except (ValueError, AssertionError):
                return self.send(400, {"error": "send a JSON object"})
            path = urllib.parse.urlparse(self.path).path
            if path == "/api/stop":
                studio.team.stop = True
                return self.send(200, {"stopping": True})
            work = {
                "/api/play": ("play", lambda: studio.play(str(body.get("mission"))), 0),
                "/api/ops": (
                    "edit",
                    lambda: studio.edit(body.get("ops"), body.get("say") or "edited at the bench"),
                    120,
                ),
                "/api/values": ("set", lambda: studio.settings(body.get("values") or {}), 120),
                "/api/attack": ("attack", studio.attack, 0),
                "/api/tool": ("tool", lambda: studio.tool(body.get("tool"), body.get("arguments") or {}), 600),
                "/api/ask": ("ask", lambda: studio.ask(body.get("words", "")), 0),
                "/api/reset": ("reset", lambda: studio.fresh() or {"run": studio.run}, 60),
            }.get(path)
            if not work:
                return self.send(404, {"error": "no such action"})
            if studio.busy or not studio.jobs.empty():
                return self.send(
                    409, {"error": f"the bench is busy ({studio.busy or 'starting'}); try again when it is free"}
                )
            self.send(*studio.submit(*work))

    return Handler


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--port", type=int, default=int(os.environ.get("STUDIO_PORT", 7860)))
    p.add_argument("--host", default=os.environ.get("STUDIO_HOST", "127.0.0.1"))
    p.add_argument("--folder", default=os.environ.get("STUDIO_FOLDER", "runs"))
    p.add_argument(
        "--x-ite",
        default=os.environ.get("STUDIO_X_ITE"),
        help="folder with X_ITE's dist files; without it the page uses the public CDN",
    )
    p.add_argument(
        "--pause",
        type=float,
        default=float(os.environ.get("STUDIO_PAUSE", 0.8)),
        help="seconds to rest after each build, so people can follow",
    )
    p.add_argument("--play", help="start this mission right away")
    a = p.parse_args(argv)
    studio = Studio(a.folder, a.x_ite, a.pause)
    server = http.server.ThreadingHTTPServer((a.host, a.port), handler(studio, os.environ.get("STUDIO_OWNER_TOKEN")))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(
        f"Studio on http://{a.host}:{server.server_port}  Blender {bpy.app.version_string}, seats {'live' if studio.team.minds.live else 'scripted (no NVIDIA_API_KEY)'}",
        flush=True,
    )
    if a.play:
        studio.submit("play", lambda: studio.play(a.play), 0)
    try:
        studio.loop()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

# SPDX-License-Identifier: GPL-3.0-or-later
"""The adversarial team end to end: real breaks, real repairs, a log that cannot be edited quietly, and unruly
models."""

import http.server
import json
import os
import sys
import tempfile
import threading
import unittest

import bpy

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from studio import agents, ledger, missions, referee  # noqa: E402
from studio.bench import Bench  # noqa: E402
from studio.team import Team  # noqa: E402

os.environ["NIM_PER_MINUTE"] = "60000"
OUT = os.environ.get("ARSENAL_OUT") or tempfile.mkdtemp(prefix="arsenal_")


def crew(folder, **minds):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    book = ledger.Ledger(os.path.join(OUT, folder))
    return Team(Bench(), book, agents.Minds(book, book.folder, **minds)), book


class Script(unittest.TestCase):
    def play(self, name):
        team, book = crew(f"mission_{name}")
        result = team.play(missions.MISSIONS[name], os.path.join(book.folder, "world"))
        print(
            "\n",
            name,
            result["score"],
            [(b["rule"], b["changed"]) for b in result["breaks"]],
            result["receipt"],
            result["provenance"]["status"],
        )
        self.assertTrue(result["survived"])
        self.assertGreater(result["score"]["saboteur"], 0)  # the drafts really are breakable
        self.assertEqual(ledger.verify(book.path)[1], None)
        self.assertEqual(result["provenance"]["status"], "verified")
        rows = referee.judge(team.bench.measure(), missions.MISSIONS[name]["contract"], everywhere=False)
        self.assertTrue(all(r["ok"] for r in rows), rows)
        again, tried = referee.hunt(
            team.bench, missions.MISSIONS[name]["contract"], 24, seed=99
        )  # a fresh search, new seed
        self.assertIsNone(again)
        book.close(gates={"survived": result["survived"], "contract": True})
        return result, book

    def test_megacity(self):
        self.assertGreaterEqual(self.play("megacity")[0]["receipt"]["instances"], 1_000_000)

    def test_galaxy(self):
        self.assertGreaterEqual(self.play("galaxy")[0]["receipt"]["instances"], 1_000_000)

    def test_meadow(self):
        result, book = self.play("meadow")
        lines = open(book.path).read().splitlines()
        with open(book.path + ".edited", "w") as f:  # control: one quiet edit breaks the chain there
            f.write("\n".join([lines[0], lines[1].replace("Shape hills", "Shape dunes"), *lines[2:]]) + "\n")
        self.assertEqual(ledger.verify(book.path + ".edited")[1], 2)


class Nim(http.server.BaseHTTPRequestHandler):
    replies, seen = [], []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        Nim.seen.append((self.headers["authorization"], body))
        code, text = Nim.replies.pop(0) if Nim.replies else (500, "")
        self.send_response(code)
        self.end_headers()
        self.wfile.write(
            json.dumps(
                {
                    "choices": [{"message": {"content": text}}],
                    "usage": {"prompt_tokens": 9, "completion_tokens": 5, "total_tokens": 14},
                }
            ).encode()
        )

    def log_message(self, *a):
        pass


class Models(unittest.TestCase):
    """A stand-in for NVIDIA's API that behaves as badly as real models sometimes do."""

    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Nim)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        agents.API = f"http://127.0.0.1:{cls.server.server_port}/"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        Nim.replies, Nim.seen = [], []

    def test_a_model_is_corrected_until_blender_accepts(self):
        team, book = crew("models", key="nvapi-test-key-not-real")
        good = {"say": "A grid of cubes.", "ops": missions.MEGACITY["stages"][0]["ops"]}
        typo = json.loads(json.dumps(good).replace("InstanceOnPoints", "InstancesOnPoints"))
        Nim.replies = [
            (200, "Sure! Here is the graph."),
            (200, "```json\n" + json.dumps(typo) + "\n```"),
            (200, "<think>hm</think>" + json.dumps(good)),
        ]
        move = team._builder(missions.MEGACITY, "Lay the lots.", None)
        self.assertEqual(move["say"], "A grid of cubes.")
        self.assertEqual(team.bench.measure()["instances"], 1_000_000)
        kinds = [json.loads(line)["kind"] for line in open(book.path)]
        self.assertEqual(kinds, ["rejected", "model", "refused", "model", "built"])
        self.assertIn(
            "did you mean InstanceOnPoints", Nim.seen[2][1]["messages"][1]["content"]
        )  # it was told what was wrong
        self.assertNotIn("nvapi-test", open(book.path).read() + json.dumps(book.otlp()))
        spans = {s["name"] for s in book.otlp()["resourceSpans"][0]["scopeSpans"][0]["spans"]}
        self.assertIn(f"chat {agents.MODELS['builder']}", spans)

    def test_saboteur_model_lands_the_first_blow(self):
        team, book = crew("models2", key="nvapi-test-key-not-real")
        team.bench.apply(missions.MEGACITY["stages"][0]["ops"])
        Nim.replies = [
            (200, json.dumps({"say": "x", "attacks": [{"Wdth": 16}]})),
            (200, json.dumps({"say": "Wide blocks on tight lots.", "attacks": [{"Width": 16}]})),
        ]
        found = team._attack([{"rule": "overlap", "max": 0.05}], 0)
        self.assertEqual((found["rule"]["rule"], list(found["changed"])), ("overlap", ["Width"]))
        self.assertTrue(team.breaks[0]["by"].startswith("nvidia/"))
        self.assertLess(found["edge"]["Width"]["safe"], found["edge"]["Width"]["breaks"])

    def test_silence_falls_back_and_says_so(self):
        team, book = crew("models3", key="nvapi-test-key-not-real", per_run=2)
        Nim.replies = [(200, "no"), (200, "no")]
        team._builder(missions.MEGACITY, "Lay the lots.", missions.MEGACITY["stages"][0])
        rows = [json.loads(line) for line in open(book.path)]
        self.assertIn("budget spent", next(r for r in rows if r["kind"] == "fallback")["data"]["why"])
        self.assertEqual(rows[-1]["data"]["author"], "script:builder")


if __name__ == "__main__":
    unittest.main()

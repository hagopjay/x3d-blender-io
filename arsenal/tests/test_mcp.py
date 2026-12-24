# SPDX-License-Identifier: GPL-3.0-or-later
"""The MCP server as a client sees it: over pipes, alone and through a running Studio."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


class Client:
    def __init__(self, *args):
        self.p = subprocess.Popen(
            [sys.executable, "-m", "studio.mcp", *args],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        self.n = 0

    def send(self, method, **params):
        self.n += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}) + "\n")
        self.p.stdin.flush()
        reply = json.loads(self.p.stdout.readline())  # every stdout line must be protocol, whatever Blender prints
        assert reply["id"] == self.n
        return reply

    def call(self, name, **arguments):
        r = self.send("tools/call", name=name, arguments=arguments)["result"]
        return r["isError"], r["content"][0]["text"]

    def close(self):
        self.p.stdin.close()
        self.p.wait(20)
        self.p.stdout.close()


class Mcp(unittest.TestCase):
    def session(self, c):
        self.assertEqual(
            c.send(
                "initialize", protocolVersion="2025-06-18", capabilities={}, clientInfo={"name": "t", "version": "1"}
            )["result"]["protocolVersion"],
            "2025-06-18",
        )
        self.assertEqual(len(c.send("tools/list")["result"]["tools"]), 8)
        self.assertEqual(c.send("no/such")["error"]["code"], -32601)
        self.assertIn("InstanceOnPoints", c.call("search_nodes", words="instance points")[1])
        from tests.test_bench import TOWN

        bad, text = c.call("edit_graph", ops=[{"op": "add", "id": "a", "type": "MeshCubes"}])
        self.assertTrue(bad and "did you mean" in text)
        self.assertFalse(c.call("edit_graph", ops=TOWN, say="a town")[0])
        self.assertEqual(json.loads(c.call("measure")[1])["instances"], 2500)
        broke = json.loads(c.call("attack", contract=[{"rule": "instances", "min": 1, "max": 90000}])[1])
        self.assertEqual((broke["survived"], broke["found"]["edge"]["Blocks"]["safe"] <= 300), (False, True))
        bad, text = c.call("export", format="x3d")
        self.assertFalse(bad, text)
        self.assertTrue(os.path.exists(json.loads(text)["file"]))
        self.assertTrue(c.call("export", format="exe")[0])
        self.assertTrue(c.call("__init__", folder="/")[0])

    def test_alone(self):
        c = Client("--folder", tempfile.mkdtemp(prefix="mcp_"))
        self.session(c)
        c.close()

    def test_through_the_studio(self):
        hub = subprocess.Popen(
            [sys.executable, "-m", "studio.hub", "--port", "7871", "--folder", tempfile.mkdtemp(prefix="hub_")],
            cwd=ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            for _ in range(60):
                try:
                    urllib.request.urlopen("http://127.0.0.1:7871/api/state", timeout=1).close()
                    break
                except OSError:
                    time.sleep(0.25)
            c = Client("--studio", "http://127.0.0.1:7871")
            self.session(c)
            c.close()
        finally:
            hub.terminate()
            hub.wait()


if __name__ == "__main__":
    unittest.main()

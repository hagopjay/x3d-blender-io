# SPDX-License-Identifier: GPL-3.0-or-later
"""Four workers, one of them killed in the middle of a frame: every frame is there, whole, and none was kept from a dead
worker."""

import collections
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from x3d_arsenal import farm  # noqa: E402
from x3d_arsenal.core import ArsenalError  # noqa: E402

SHOTS = [(1, 9), (10, 14), (15, 40), (41, 60)]
WORKER = """
import os, sys, time
sys.path.insert(0, {root!r})
from x3d_arsenal import farm
def render(f, path):
    with open(path, "w") as o:
        o.write("half"); o.flush(); time.sleep(.02); o.write(" whole"); o.close()
    with open({log!r}, "a") as o: o.write(f"{{f}}\\n")
farm.work({shots!r}, {out!r}, lambda k: None, render, "txt")
"""


class Farm(unittest.TestCase):
    def test_kill_one(self):
        out, log = tempfile.mkdtemp(prefix="farm_"), tempfile.mktemp(prefix="farm_log_")
        code = WORKER.format(root=ROOT, log=log, shots=SHOTS, out=out)
        start = lambda: subprocess.Popen([sys.executable, "-c", code])  # noqa: E731
        crew = [start() for _ in range(4)]
        while farm.status(SHOTS, out, "txt")["done"] < 8:
            time.sleep(0.02)
        crew[0].send_signal(signal.SIGKILL)
        crew[0].wait()
        crew.append(start())
        self.assertEqual([p.wait(60) for p in crew[1:]], [0] * 4)
        s = farm.status(SHOTS, out, "txt")
        self.assertEqual((s["done"], s["workers"], farm.missing(SHOTS, out, "txt")), (60, 0, {}))
        self.assertEqual(sorted(os.listdir(out)), [f"{f:05d}.txt" for f in range(1, 61)])
        for name in os.listdir(out):
            with open(os.path.join(out, name)) as f:
                self.assertEqual(f.read(), "half whole", name)
        with open(log) as f:
            twice = [k for k, n in collections.Counter(f.read().split()).items() if n > 1]
        self.assertLessEqual(len(twice), 1)  # at most the frame that was in the dead worker's hands

    def test_many_find_one_dead_lock(self):
        """The race that a loaded machine found: several workers see the same dead lock at once, and one of them has
        already claimed it anew."""
        out = tempfile.mkdtemp(prefix="farm_")
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        lock = farm._claim(out, 0)
        old = farm._owner(lock)
        with open(os.path.join(lock, old), "w") as f:
            json.dump({"host": socket.gethostname(), "pid": gone.pid, "born": "0", "since": 0}, f)
        real, seen = farm._alive, []

        def slow(owner):  # a second worker releases and claims while the first one is thinking
            if not seen:
                seen.append(1)
                self.assertEqual(farm.release(out), [0])
                self.assertTrue(farm._claim(out, 0))
            return real(owner)

        farm._alive = slow
        try:
            self.assertEqual(farm.release(out), [])
        finally:
            farm._alive = real
        self.assertTrue(farm._owner(lock), "the new claim was taken away")

    def test_error_gives_the_shot_back(self):
        out = tempfile.mkdtemp(prefix="farm_")
        with self.assertRaises(ArsenalError):
            farm.work([(1, 3)], out, lambda k: None, lambda f, path: None, "txt")
        self.assertEqual(os.listdir(out), [])
        with self.assertRaises(ArsenalError):
            farm.work([(1, 3), (3, 5)], out, None, None)

    def test_a_limit(self):
        out = tempfile.mkdtemp(prefix="farm_")

        def render(f, path):
            with open(path, "w") as o:
                o.write("x")

        self.assertEqual(farm.work([(1, 9)], out, lambda k: None, render, "txt", limit=4), 4)
        self.assertEqual(farm.status([(1, 9)], out, "txt")["done"], 4)
        self.assertEqual(farm.work([(1, 9)], out, lambda k: None, render, "txt"), 5)


if __name__ == "__main__":
    unittest.main(verbosity=2)

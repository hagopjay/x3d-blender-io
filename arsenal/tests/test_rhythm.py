# SPDX-License-Identifier: GPL-3.0-or-later
"""The beat finder on songs made here, where every beat is known: steady, speeding up and dragging."""

import os
import sys
import tempfile
import unittest
import wave

import bpy
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from x3d_arsenal import beat, rhythm  # noqa: E402
from x3d_arsenal.core import ArsenalError  # noqa: E402

OUT = os.environ.get("ARSENAL_OUT") or tempfile.mkdtemp(prefix="arsenal_")
SR = 24000


def song(tempo, seconds=40, start=0.7):
    """Kick, snare, hats and a chord a bar at a tempo that is a function of time, with a drummer who is up to 6 ms
    off."""
    x, t, true, k, state = np.zeros(int(seconds * SR)), start, [], 0, 5

    def dice():
        nonlocal state
        state = (state * 1103515245 + 12345) % 2**31
        return state / 2**31

    noise = np.array([dice() for _ in range(6000)]) * 2 - 1
    while t < seconds - 1:
        true.append(t)
        period, n = 60 / tempo(t), np.arange(6000) / SR
        i = int((t + (dice() - 0.5) * 0.012) * SR)
        kick = 0.8 * np.sin(2 * np.pi * (55 + 60 * np.exp(-n * 40)) * n) * np.exp(-n * 18)
        x[i : i + 6000] += kick if k % 2 == 0 else 0.5 * noise * np.exp(-n * 25)
        for half in (0, 0.5):
            j = int((t + half * period) * SR)
            x[j : j + 1500] += 0.15 * np.diff(noise[:1501]) * np.exp(-n[:1500] * 120)
        j = int(t * SR)
        m = np.arange(min(int(period * SR), len(x) - j)) + j
        for q in (1, 1.5, 2):
            x[m] += 0.08 * np.sin(2 * np.pi * (220, 293.66, 329.63, 246.94)[k // 4 % 4] * q * m / SR)
        t += period
        k += 1
    return x, np.array(true)


def write(x, name):
    path = os.path.join(OUT, name)
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((np.clip(x, -1, 1) * 30000).astype("<i2").tobytes())
    return path


class Rhythm(unittest.TestCase):
    def test_known_beats(self):
        for name, tempo in (
            ("steady 93.7", lambda t: 93.7),
            ("faster", lambda t: 124 + 14 * t / 40),
            ("dragging", lambda t: 140 - 12 * t / 40),
        ):
            with self.subTest(name):
                x, true = song(tempo)
                r = rhythm.analyze(write(x, "known.wav"))
                found = np.array([b["time"] for b in r["beats"]])
                self.assertGreater((np.array([np.abs(found - t).min() for t in true]) < 0.03).mean(), 0.97)
                self.assertGreater((np.array([np.abs(true - f).min() for f in found]) < 0.03).mean(), 0.95)
                one = found[r["first_downbeat"]]
                self.assertEqual(int(np.abs(true - one).argmin()) % 4, 0, "beat one")
                at = rhythm.beat_at(r, true[4:12])
                self.assertLess(np.abs(np.diff(at) - 1).max(), 0.06)

    def test_same_bytes_and_pulse(self):
        x, _ = song(lambda t: 120, 20)
        path = write(x, "same.wav")
        r = rhythm.analyze(path)
        self.assertEqual(rhythm.dump(r), rhythm.dump(rhythm.analyze(path)))
        louder = rhythm.analyze(write(np.roll(x, 3000), "moved.wav"))
        self.assertNotEqual(rhythm.dump(r), rhythm.dump(louder))  # the comparison can fail
        f = beat.pulse(rhythm.track(r, 4, 12), "kick", "Heart")
        self.assertLess(f.receipt["keys"], f.receipt["frames"])
        self.assertTrue(os.path.getsize(rhythm.ticks(path, r, os.path.join(OUT, "ticks.wav"))))

    def test_melody(self):
        tune, at = [64, 67, 71, 76, 74, 69, 66, 59], np.arange(8) * 0.5 + 0.5
        x, n = np.zeros(int(5.5 * SR)), np.arange(11000) / SR
        for t, m in zip(at, tune):
            j = int(t * SR)
            x[j : j + 11000] += sum(
                0.3 / h * np.sin(2 * np.pi * 440 * 2 ** ((m - 69) / 12) * h * n) for h in (1, 2, 3)
            ) * np.exp(-n * 3)
        heard = rhythm._notes((x * 20000).astype("<i2"), at)
        self.assertEqual([k for t, k, _ in heard if np.abs(at - t).min() < 0.01], tune)

    def test_keyframes(self):
        x, _ = song(lambda t: 120, 12)
        r = rhythm.analyze(write(x, "keys.wav"), fps=24)
        lamp = bpy.data.objects.new("L", bpy.data.lights.new("L", "POINT"))
        bpy.context.scene.collection.objects.link(lamp)
        bpy.context.scene.render.fps = 24
        receipt = rhythm.keyframe(r, lamp.data, "energy", "kick", 100, 900)
        self.assertLess(receipt["keys"], receipt["frames"])
        want = 100 + 800 * np.array(r["curves"]["kick"])
        for f in range(0, 200, 7):
            bpy.context.scene.frame_set(f + 1)
            self.assertAlmostEqual(lamp.data.energy, want[f], delta=9)
        bpy.context.scene.render.fps = 30
        with self.assertRaises(ArsenalError):
            rhythm.keyframe(r, lamp.data, "energy")

    def test_silence(self):
        with self.assertRaises(ArsenalError):
            rhythm.analyze(write(np.zeros(10 * SR), "silence.wav"))


if __name__ == "__main__":
    unittest.main(verbosity=2)

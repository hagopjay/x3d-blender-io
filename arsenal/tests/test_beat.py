# SPDX-License-Identifier: GPL-3.0-or-later
"""The score lands on its own beat grid, measured from the written file; cuts stay in sync with sound."""

import os
import subprocess
import sys
import tempfile
import unittest

import bpy
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from x3d_arsenal import beat, reel  # noqa: E402

OUT = os.environ.get("ARSENAL_OUT") or tempfile.mkdtemp(prefix="arsenal_")


class Beat(unittest.TestCase):
    def test_onsets_on_the_grid(self):
        s = beat.score(os.path.join(OUT, "score.wav"), 16, bpm=120)
        heard = beat.listen(s["file"])
        self.assertAlmostEqual(heard["seconds"], 16, places=2)
        onsets = np.array(heard["onsets"])
        kicks = [b for b in s["beats"] if b >= s["drop"]]
        error = [np.abs(onsets - b).min() for b in kicks]
        self.assertGreater(np.mean(np.array(error) < 0.03), 0.95)
        shifted = [np.abs(onsets - b - 0.0625).min() for b in kicks]  # half a sixteenth off: the check can fail
        self.assertLess(np.mean(np.array(shifted) < 0.03), 0.5)
        f = beat.pulse(s, "kick", "Heart")
        self.assertLess(f.receipt["keys"], f.receipt["frames"])

    def test_anthem_and_varispeed(self):
        a = beat.anthem(os.path.join(OUT, "anthem.wav"), 30, bpm=132)
        heard = beat.listen(a["file"])
        drums = [b for b in a["beats"] if a["drop"] <= b < a["bars"][-1]]
        error = np.array([np.abs(np.array(heard["onsets"]) - b).min() for b in drums])
        self.assertGreater(np.mean(error < 0.035), 0.9)

        def pitch(path):  # the strongest partial between 80 and 1500 Hz
            import wave

            with wave.open(path) as f:
                x = np.frombuffer(f.readframes(f.getnframes()), "<i2").reshape(-1, 2)[:, 0].astype(float)
            m = np.abs(np.fft.rfft(x * np.hanning(len(x))))
            hz = np.fft.rfftfreq(len(x), 1 / beat.RATE)
            band = (hz > 80) & (hz < 1500)
            return hz[band][m[band].argmax()]

        tone = os.path.join(OUT, "tone.wav")
        t = np.arange(4 * beat.RATE) / beat.RATE
        beat._write(tone, np.stack([np.sin(2 * np.pi * 440 * t)] * 2, 1))
        slow, kept = os.path.join(OUT, "slow.wav"), os.path.join(OUT, "kept.wav")
        self.assertAlmostEqual(beat.varispeed(tone, slow, 0.8)["seconds"], 5, places=2)
        self.assertAlmostEqual(pitch(slow), 352, delta=1)  # tape: a fifth of the speed, a third of the way down
        self.assertAlmostEqual(beat.varispeed(tone, kept, 0.8, tape=False)["seconds"], 5, places=2)
        self.assertAlmostEqual(pitch(kept), 440, delta=2)
        half = beat.varispeed(a["file"], os.path.join(OUT, "anthem-slow.wav"), 0.75)
        points = beat.cuts(beat.listen(half["file"]), 6, least=2)
        self.assertEqual(len(points), 7)
        self.assertGreater(np.diff(points).min(), 1.99)
        self.assertLess(
            max(np.abs(np.arange(0, 45, 60 / 132 / 0.75 / 2) - p).min() for p in points[1:-1]), 0.05
        )  # cuts moved with the music

    def test_cut_with_sound(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        clips = []
        for i, c in enumerate(("red", "blue")):
            clips.append(os.path.join(OUT, f"clip{i}.mp4"))
            subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"color={c}:s=160x90:r=30:d=2", clips[-1]],
                check=True,
            )
        s = beat.score(os.path.join(OUT, "cut.wav"), 4, bpm=120)
        path = os.path.join(OUT, "cut.mp4")
        r = reel.movie(clips, path, 160, 90, fps=30, audio=s["file"])
        streams = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,duration", "-of", "csv=p=0", path],
            capture_output=True,
            text=True,
        ).stdout.split()
        print("\n", r, streams)
        self.assertEqual([x.split(",")[0] for x in streams], ["h264", "aac"])
        self.assertTrue(all(abs(float(x.split(",")[1]) - 4) < 0.06 for x in streams))

    def test_trim(self):
        whole = beat.anthem(os.path.join(OUT, "whole.wav"), 12, bpm=124)["file"]
        beat.trim(whole, os.path.join(OUT, "part.wav"), 2, 5.5)
        self.assertAlmostEqual(beat.listen(os.path.join(OUT, "part.wav"))["seconds"], 3.5, places=3)
        with self.assertRaises(beat.ArsenalError):
            beat.trim(whole, os.path.join(OUT, "part.wav"), 9, 20)


if __name__ == "__main__":
    unittest.main()

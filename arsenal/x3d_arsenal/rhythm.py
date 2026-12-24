# SPDX-License-Identifier: GPL-3.0-or-later
"""The beats of any song, found the same way every time.

analyze   beats, bars, drum hits, the loudest note of each half beat, sections and one curve per drum, from samples
          alone
dump      the report as JSON whose bytes repeat, so a cut list made from it can be checked years later
ticks     the song with a click on every beat, to judge the report by ear
track     the report in the form `beat.pulse` takes, so an X3D scene moves with the song
keyframe  one curve of the report as Blender keyframes

There is no trained model, random number or clock in it. In order: how much each frequency band jumps, 200 times a
second; the smoothest strong path through every tempo from 60 to 200 BPM, so a band that drags is followed; beats placed
by dynamic programming on the jumps; each beat slid to its exact peak; beat one found from the bass and the change of
chord.
"""

import hashlib
import json
import os
import shutil
import subprocess
import wave

import numpy as np

from .core import ArsenalError

SR, HOP, SIZE = 24000, 120, 1024
RATE = SR / HOP  # 200 measurements a second
EARLY = 0.0094  # a jump shows this much before its beat; measured on songs whose beats are known
BANDS = {"low": (30, 150), "mid": (150, 2000), "high": (5000, 11500)}
DRUMS = {
    "kick": ("low", 0.09),
    "snare": ("mid", 0.08),
    "hat": ("high", 0.04),
}  # the band it lives in, seconds to half strength
EPS = 1e-9


def decode(path):
    """Mono 24 kHz 16-bit samples: ffmpeg where there is one, else Blender's own sound engine."""
    if not os.path.exists(path):
        raise ArsenalError(f"no sound file at {path}")
    if shutil.which("ffmpeg"):
        run = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-nostdin",
                "-threads",
                "1",
                "-i",
                path,
                "-map",
                "0:a:0",
                "-ac",
                "1",
                "-ar",
                str(SR),
                "-c:a",
                "pcm_s16le",
                "-bitexact",
                "-f",
                "s16le",
                "-",
            ],
            capture_output=True,
        )
        if run.returncode:
            raise ArsenalError("could not read the song: " + run.stderr.decode(errors="replace")[:300])
        return np.frombuffer(run.stdout, "<i2")
    import aud

    samples = aud.Sound(path).rechannel(1).resample(SR, 3).data()[:, 0]
    return np.round(np.clip(samples, -1, 1) * 32767).astype("<i2")


# -- what is measured --------------------------------------------------------------------------------------------------


def _smooth(x, n):
    window = np.hanning(n + 2)[1:-1]
    return np.convolve(np.pad(x, n // 2, mode="edge"), window / window.sum(), "valid")[: len(x)]


def _spectrum(pcm):
    x, window, out = np.pad(pcm.astype(np.float64) / 32768, SIZE // 2), np.hanning(SIZE), []
    count = (len(x) - SIZE) // HOP + 1
    for a in range(0, count, 2000):  # in pieces, to stay small in memory
        at = np.arange(a, min(count, a + 2000))[:, None] * HOP + np.arange(SIZE)
        out.append(np.abs(np.fft.rfft(x[at] * window, axis=1)).astype(np.float32))
    return np.concatenate(out), np.fft.rfftfreq(SIZE, 1 / SR)


def _jumps(spectrum, hz):
    loud = np.log1p(20 * spectrum)
    rise = np.zeros_like(loud)
    rise[2:] = np.maximum(0, loud[2:] - loud[:-2])
    out = {}
    for name, (low, high) in BANDS.items():
        v = rise[:, (hz >= low) & (hz < high)].mean(1).astype(np.float64)
        v = np.maximum(0, v - _smooth(v, 201))  # against the last second's average
        out[name] = v / (np.percentile(v, 99) + EPS)
    return out


def _tempo(jumps, hint=None):
    bpm = np.round(60 * 2 ** np.arange(0, np.log2(200 / 60), 1 / 96), 4)
    lag, width, step = 60 * RATE / bpm, int(8 * RATE), int(RATE)
    padded, rows = np.pad(jumps, width // 2), []
    for c in range(0, len(jumps), step):
        s = padded[c : c + width] * np.hanning(width)
        s = s - s.mean()
        echo = np.fft.irfft(np.abs(np.fft.rfft(s, 2 * width)) ** 2)[:width]
        echo = echo / (echo[0] + EPS) / (1 - np.arange(width) / width * 0.8)
        rows.append(
            sum(
                weight * np.interp(lag * m, np.arange(width), echo)
                for m, weight in ((1, 1), (2, 0.5), (4, 0.25), (3, 0.25))
            )
        )
    score = np.maximum(0, np.array(rows)) * np.exp(-0.5 * (np.log2(bpm / (hint or 120)) / (0.25 if hint else 0.7)) ** 2)
    score /= score.max() + EPS
    away = np.abs(np.arange(len(bpm))[:, None] - np.arange(len(bpm))[None])
    cost = np.where(away <= 6, 0.02 * away, 0.02 * 6 + 0.25)  # a little drift is cheap, a leap to another tempo is not
    best, back = score[0].copy(), np.zeros(score.shape, int)
    for i in range(1, len(score)):
        options = best[None] - cost
        back[i] = options.argmax(1)
        best = options.max(1) + score[i]
    k = int(best.argmax())
    path = [k]
    for i in range(len(score) - 1, 0, -1):
        k = int(back[i][k])
        path.append(k)
    chosen = bpm[np.array(path[::-1])]
    return np.interp(np.arange(len(jumps)), np.arange(len(chosen)) * step, _smooth(chosen, 5))


def _track(jumps, bpm, tight=140.0):
    s = _smooth(jumps, 7)
    s = s / (s.std() + EPS)
    n = len(s)
    best, back = s.copy(), np.full(n, -1)
    for i in range(n):
        period = 60 * RATE / bpm[i]
        first, last = int(round(i - 2 * period)), int(round(i - period / 2))
        if last <= 0:
            continue
        j = np.arange(max(0, first), last)
        v = best[j] - tight * np.log((i - j) / period) ** 2
        k = int(v.argmax())
        best[i], back[i] = s[i] + v[k], j[k]
    tail = min(n, int(1.2 * 60 * RATE / bpm[-1]))
    i = n - tail + int(best[-tail:].argmax())
    beats = [i]
    while back[i] >= 0:
        i = int(back[i])
        beats.append(i)
    fine, weight = [], []
    for c in beats[::-1]:  # the exact peak near each beat, as a fraction of a measurement
        a, z = max(1, c - 8), min(n - 2, c + 9)
        k = a + int(s[a:z].argmax()) if z > a else c
        y0, y1, y2 = s[max(k - 1, 0)], s[k], s[min(k + 1, n - 1)]
        bend = y0 - 2 * y1 + y2
        fine.append(k + (0 if bend >= 0 else float(np.clip(0.5 * (y0 - y2) / bend, -0.5, 0.5))))
        weight.append(max(0.02, y1))
    fine, weight, out = np.array(fine), np.array(weight), []
    for i in range(len(fine)):  # a line through nine neighbours keeps the band's drift and
        j = np.arange(max(0, i - 4), min(len(fine), i + 5))  # drops one drummer's wobble
        w, x = weight[j] * np.hanning(11)[1:-1][j - i + 4], j - i
        a, b, c, d, e = w.sum(), (w * x).sum(), (w * x * x).sum(), (w * fine[j]).sum(), (w * x * fine[j]).sum()
        area = a * c - b * b
        out.append((d * c - b * e) / area if area > EPS else fine[i])
    return np.array(out) / RATE + EARLY


# -- what is made of it ------------------------------------------------------------------------------------------------


def _per_beat(v, beats, end):
    edge = np.clip((np.append(beats, end) * RATE).astype(int), 0, len(v) - 1)
    return np.array([v[a : max(a + 1, z)].mean(0) for a, z in zip(edge[:-1], edge[1:])])


def _chroma(spectrum, hz):
    heard = (hz > 65) & (hz < 2100)
    pitch = np.round(12 * np.log2(np.maximum(hz, 1) / 440)).astype(int) % 12
    return np.stack([np.sqrt(spectrum[:, heard & (pitch == k)]).sum(1) for k in range(12)], 1).astype(np.float64)


def _unit(x):
    x = x - x.mean(1, keepdims=True)
    return x / (np.linalg.norm(x, axis=1, keepdims=True) + EPS)


def _downbeat(chroma, low, beats, end, meter):
    c = _unit(_per_beat(chroma, beats, end))
    change = np.zeros(len(c))
    for i in range(2, len(c) - 1):
        a, z = c[i - 2 : i].mean(0), c[i : i + 2].mean(0)
        change[i] = 1 - a @ z / (np.linalg.norm(a) * np.linalg.norm(z) + EPS)
    at = np.clip((beats * RATE).astype(int), 0, len(low) - 1)
    bass = np.array([low[max(0, k - 8) : k + 9].max() for k in at])
    v = change / (change.std() + EPS) + 0.35 * bass / (bass.std() + EPS)
    score = np.array([v[p::meter].mean() if len(v[p::meter]) else -1 for p in range(meter)])
    top = np.sort(score)
    return int(score.argmax()), float((top[-1] - top[-2]) / (v.std() + EPS))


def _notes(pcm, beats):
    """The strongest pitch between G3 and C6 on every beat and half beat. One pitch a moment, whatever plays it: read it
    as the loudest line, not as a transcription."""
    x = np.pad(pcm.astype(np.float64) / 32768, 4096)
    hz, midi, out = np.fft.rfftfreq(8192, 1 / SR), np.arange(55, 85), []
    for t in np.sort(np.concatenate([beats, (beats[:-1] + beats[1:]) / 2])):
        i = int(round((t + 0.03) * SR)) + 4096
        piece = x[i : i + 3600]
        if len(piece) < 3600:
            break
        loud, tone = np.log1p(30 * np.abs(np.fft.rfft(piece * np.hanning(3600), 8192))), 440 * 2 ** ((midi - 69) / 12)
        s = sum(np.interp(tone * h, hz, loud) * 0.8**h for h in (1, 2, 3, 4)) - 0.5 * np.interp(tone / 2, hz, loud)
        k = int(np.round(s, 6).argmax())
        out.append([float(t), int(midi[k]), float(s[k] - np.median(s))])
    return out


def _hits(v, floor=0.18, gap=0.07):
    s, wide, out, last = _smooth(v, 5), int(0.05 * RATE), [], -9.0
    for i in range(1, len(s) - 1):
        near, around = s[max(0, i - wide) : i + wide + 1], s[max(0, i - 60) : i + 60]
        if s[i] > floor and s[i] >= near.max() and s[i] > 1.5 * around.mean() and i / RATE - last >= gap:
            last = i / RATE
            out.append([last + EARLY, min(1.0, float(s[i]))])
    return out


def _sections(spectrum, hz, jumps, chroma, beats, end, first, meter):
    """A section starts at a bar where the four bars before and the four after differ most. Bars that sound alike share
    a letter."""
    bars = beats[first::meter]
    if len(bars) < 12:
        return [{"bar": 1, "time": float(bars[0]) if len(bars) else 0.0, "label": "A"}]
    edge = np.geomspace(40, 11000, 11)
    tone = np.stack(
        [np.log(1e-2 + spectrum[:, (hz >= a) & (hz < z)].mean(1)) for a, z in zip(edge[:-1], edge[1:])], 1
    ).astype(np.float64)
    tone, drums = _per_beat(tone, bars, end), _per_beat(np.stack(list(jumps.values()), 1), bars, end)
    x = np.concatenate(
        [
            (tone - tone.mean(0)) / 10**0.5,
            3 * (drums - drums.mean(0)) / 3**0.5,
            0.8 * _unit(_per_beat(chroma, bars, end)),
        ],
        1,
    )
    n, change = len(x), np.zeros(len(x))
    spread = lambda v: np.linalg.norm(v - v.mean(0), axis=1).mean()  # noqa: E731
    for i in range(1, n):
        w = min(4, i, n - i)
        a, z = x[i - w : i], x[i : i + w]
        change[i] = np.linalg.norm(a.mean(0) - z.mean(0)) / (0.35 + 0.5 * (spread(a) + spread(z))) * (w / 4) ** 0.5
    change = np.round(change, 6)
    floor, cut = float(np.median(change)) * 1.25, [0]
    for i in np.lexsort((np.arange(n), -change)):
        if i and change[i] > floor and min(abs(int(i) - c) for c in cut) >= 4:
            cut.append(int(i))
    cut.sort()
    means = [x[a:z].mean(0) for a, z in zip(cut, cut[1:] + [n])]
    apart = [np.linalg.norm(a - b) for i, a in enumerate(means) for b in means[:i]]
    alike, names, kinds = 0.75 * float(np.median(apart)) if apart else 0, [], []
    for m in means:
        d = [np.linalg.norm(m - k) for k in kinds]
        if d and min(d) < alike:
            names.append(int(np.argmin(d)))
        else:
            kinds.append(m)
            names.append(len(kinds) - 1)
    return [{"bar": c + 1, "time": float(bars[c]), "label": chr(65 + k % 26)} for c, k in zip(cut, names)]


def _clean(v, digits=4):
    if isinstance(v, dict):
        return {k: _clean(x, digits) for k, x in v.items()}
    if isinstance(v, (list, tuple, np.ndarray)):
        return [_clean(x, digits) for x in v]
    if isinstance(v, (float, np.floating)):
        return round(float(v), digits) + 0.0
    return int(v) if isinstance(v, np.integer) else v


def analyze(path, fps=24, meter=4, bpm=None):
    """Everything about the rhythm of a file. `bpm` is a hint for when it picks double or half time."""
    pcm = decode(path)
    seconds = len(pcm) / SR
    if seconds < 6:
        raise ArsenalError("rhythm needs at least 6 seconds of sound; use beat.listen for a short one")
    spectrum, hz = _spectrum(pcm)
    jumps = _jumps(spectrum, hz)
    every = jumps["low"] + 0.8 * jumps["mid"] + 0.8 * jumps["high"]
    loud = _smooth(np.sqrt((spectrum**2).sum(1)).astype(np.float64), 81)
    if loud.max() < 1e-3:
        raise ArsenalError("the file is silent")
    beats = _track(every, _tempo(every, bpm))
    alive = np.nonzero(loud > 0.04 * np.percentile(loud, 95))[0] / RATE  # silence at either end has no beats
    beats = beats[(beats > max(0, alive[0] - 0.1)) & (beats < min(seconds, alive[-1] + 0.05))]
    if len(beats) < 2 * meter:
        raise ArsenalError("no steady beat in this sound; use beat.listen for its onsets")
    chroma = _chroma(spectrum, hz)
    first, margin = _downbeat(chroma, jumps["low"], beats, seconds, meter)
    energy = _per_beat(loud, beats, seconds)
    energy = energy / (np.percentile(energy, 95) + EPS)
    hits = {drum: _hits(jumps[band]) for drum, (band, _) in DRUMS.items()}
    struck = np.array([h[0] for v in hits.values() for h in v])
    gap = np.array([np.abs(struck - b).min() for b in beats]) if len(struck) else np.ones(len(beats))
    frames = int(np.floor(seconds * fps))
    t, curves = np.arange(frames) / fps, {}
    for drum, (_, half) in DRUMS.items():  # a hit jumps to its strength, then fades
        v = np.zeros(frames)
        for at, strength in hits[drum]:
            i = int(np.ceil(at * fps - 1e-6))
            j = np.arange(i, min(frames, i + int(8 * half * fps) + 1))
            v[j] = np.maximum(v[j], strength * 0.5 ** ((t[j] - at) / half))
        curves[drum] = v
    curves["energy"] = np.interp(t, np.arange(len(loud)) / RATE, loud / (np.percentile(loud, 95) + EPS)).clip(0, 1.2)
    period = np.diff(beats)
    return _clean(
        {
            "analyzer": "x3d_arsenal.rhythm 1",
            "seconds": seconds,
            "sha256_of_samples": hashlib.sha256(pcm.tobytes()).hexdigest(),
            "bpm": 60 / float(np.median(period)),
            "bpm_range": [60 / float(np.percentile(period, 95)), 60 / float(np.percentile(period, 5))],
            "meter": meter,
            "first_downbeat": first,
            "trust": {
                "beats_with_a_hit_within_35_ms": float((gap < 0.035).mean()),
                "median_gap_ms": float(np.median(gap)) * 1000,
                "downbeat_margin": margin,
            },
            "beats": [
                {
                    "time": float(b),
                    "beat": (i - first) % meter + 1,
                    "bar": (i - first) // meter + 1,
                    "energy": float(energy[i]),
                }
                for i, b in enumerate(beats)
            ],
            "hits": hits,
            "notes": _notes(pcm, beats),
            "sections": _sections(spectrum, hz, jumps, chroma, beats, seconds, first, meter),
            "fps": fps,
            "frames": frames,
            "curves": curves,
        }
    )


def dump(report, path=None):
    text = json.dumps(report, sort_keys=True, separators=(",", ":")) + "\n"
    if path:
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    return text


def ticks(path, report, out):
    """The song with a tick on every beat, higher on beat one."""
    x = decode(path).astype(np.float64) * 0.55
    k = np.arange(int(0.035 * SR)) / SR
    for b in report["beats"]:
        i = int(round(b["time"] * SR))
        tick = 13000 * np.sin(2 * np.pi * (1760 if b["beat"] == 1 else 1100) * k) * np.exp(-k * 120)
        x[i : i + len(k)] += tick[: len(x[i : i + len(k)])]
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(np.clip(np.round(x), -32768, 32767).astype("<i2").tobytes())
    return out


# -- what moves to it --------------------------------------------------------------------------------------------------


def track(report, start=0.0, end=None):
    """The report, or a stretch of it, as `beat.pulse` and `beat.cuts` take it."""
    fps, end = report["fps"], end or report["seconds"]
    a, z = int(round(start * fps)), int(round(end * fps))
    return {
        "seconds": (z - a) / fps,
        "levels": {k: np.array(v[a:z]) for k, v in report["curves"].items()},
        "rate": fps,
        "beats": [b["time"] - start for b in report["beats"] if start <= b["time"] < end],
    }


def beat_at(report, seconds):
    """Where in the music a moment is, in beats, between and beyond the measured ones. Motion driven by this number
    stays on the beat even when the band does not."""
    t = np.array([b["time"] for b in report["beats"]])
    n, x = np.arange(len(t), dtype=float), np.asarray(seconds, float)
    out = np.interp(x, t, n)
    out = np.where(x < t[0], (x - t[0]) / (t[1] - t[0]), out)
    return np.where(x > t[-1], n[-1] + (x - t[-1]) / (t[-1] - t[-2]), out)


def keyframe(report, owner, data_path, drum="kick", low=0.0, high=1.0, index=-1, start=1, tolerance=0.01):
    """Key any property to a drum: keyframe(report, lamp.data, "energy", "kick", 100, 900). Frames a straight line
    predicts get no key."""
    import bpy

    if abs(bpy.context.scene.render.fps / bpy.context.scene.render.fps_base - report["fps"]) > 1e-3:
        raise ArsenalError(
            f"the scene runs at {bpy.context.scene.render.fps} fps and the report at {report['fps']}; analyze again with fps="
        )
    v = np.asarray(report["curves"][drum])
    keep, last = [0], 0
    for i in range(2, len(v)):
        line = np.interp(np.arange(last, i + 1), [last, i], [v[last], v[i]])
        if np.abs(line - v[last : i + 1]).max() > tolerance:
            last = i - 1
            keep.append(last)
    keep.append(len(v) - 1)
    place, _, name = data_path.rpartition(".")
    target = owner.path_resolve(place) if place else owner
    for i in keep:
        value = low + (high - low) * v[i]
        if index >= 0:
            getattr(target, name)[index] = value
        elif hasattr(getattr(target, name), "__len__"):
            setattr(target, name, [value] * len(getattr(target, name)))
        else:
            setattr(target, name, value)
        owner.keyframe_insert(data_path, index=index, frame=start + i)
    for curve in _curves(owner):
        if curve.data_path == data_path:
            for key in curve.keyframe_points:
                key.interpolation = "LINEAR"
    return {"tool": "rhythm.keyframe", "drum": drum, "keys": len(keep), "frames": len(v)}


def _curves(owner):
    data = owner.animation_data
    if not data or not data.action:
        return []
    return [
        c
        for layer in data.action.layers
        for strip in layer.strips
        for bag in strip.channelbags
        if bag.slot == data.action_slot
        for c in bag.fcurves
    ]

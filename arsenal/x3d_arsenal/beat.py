# SPDX-License-Identifier: GPL-3.0-or-later
"""Music and picture from one clock, with Blender's own sound engine (Audaspace, module `aud`).

anthem    an original march: strings in eighths, bells, a big drum. Yours to use, slow down and speed up
trim      a stretch of any file, exactly as long as the picture that loops with it
varispeed any file slower or faster, either like tape (pitch follows) or with the pitch kept
score     a small original electronic track, rendered to a WAV, that knows its beats and how loud each voice is when
pulse     one voice's loudness as an X3D interpolator, so a scene moves with the music it plays
listen    beats and loudness measured from any sound file, for cutting to music you already have
"""

import os
import wave

import aud
import numpy as np

from .core import ArsenalError, Fragment, clock, el, nmtoken, nums, route

RATE = 48000


def _place(track, sound, at, gain=1.0):
    i = int(round(at * RATE))
    n = min(len(sound), len(track) - i)
    if n > 0:
        track[i : i + n] += gain * sound[:n]


def _filtered(signal, kind, frequency):
    buffer = aud.Sound.buffer(signal.astype(np.float32).reshape(-1, 1), RATE)
    return np.array(getattr(buffer, kind)(frequency).data(), np.float64)[:, 0]


def _env(n, attack, decay):
    t = np.arange(n) / RATE
    return np.minimum(t / attack, 1) * np.exp(-np.maximum(t - attack, 0) / decay)


def score(path, seconds, bpm=112, root=45, seed=5, drop=0.25):
    """Kick, clap, hats, bass, arpeggio and pad in a minor key. `drop` is the share of the piece before the drums
    enter."""
    beat, n = 60 / bpm, int(seconds * RATE)
    if seconds < 8 * beat:
        raise ArsenalError("a score needs at least two bars")
    r, t = np.random.default_rng(seed), np.arange(n) / RATE
    hz = lambda note: 440 * 2 ** ((note - 69) / 12)  # noqa: E731
    beats = np.arange(0, seconds, beat)
    enter = beats[int(np.ceil(drop * len(beats) / 4)) * 4 % max(len(beats), 1)]
    voices = {k: np.zeros(n) for k in ("kick", "clap", "hat", "bass", "arp", "pad")}
    k = np.arange(int(0.35 * RATE)) / RATE
    kick = np.sin(2 * np.pi * (48 * k + 26 * (1 - np.exp(-k * 28)) / 6)) * np.exp(-k * 9)
    noise = r.normal(size=int(0.2 * RATE))
    hat = _filtered(noise, "highpass", 8000) * _env(len(noise), 0.001, 0.025)
    clap = _filtered(noise, "highpass", 1200) * _env(len(noise), 0.002, 0.06)
    chords = [
        (0, 3, 7, 10),
        (-4, 0, 3, 7),
        (3, 7, 10, 14),
        (-2, 2, 5, 9),
    ]  # i7, VImaj7, IIImaj7, VII: never resolves, loops cleanly
    for i, at in enumerate(beats):
        chord = chords[i // 4 % 4]
        if at >= enter:
            _place(voices["kick"], kick, at)
            if i % 2:
                _place(voices["clap"], clap, at, 0.5)
            for h in range(2):
                _place(voices["hat"], hat, at + (h + 0.5) * beat / 2 + beat / 4, 0.25 + 0.1 * h)
        for s in range(4):
            m = int(beat / 4 * RATE)
            f = hz(root + 24 + chord[(i * 4 + s) * 3 % 4] + 12 * ((i + s) % 3 == 0))
            x = np.arange(int(beat * RATE)) / RATE
            _place(
                voices["arp"],
                np.sin(2 * np.pi * f * x + 1.6 * np.sin(4 * np.pi * f * x) * np.exp(-x * 14))
                * _env(len(x), 0.003, 0.11),
                at + s * m / RATE,
                0.16 + 0.12 * min(at / max(enter, beat), 1),
            )
            if at >= enter and s:
                b = np.arange(m) / RATE
                f = hz(root + chord[0] - 12)
                _place(
                    voices["bass"],
                    np.tanh(3 * np.sin(2 * np.pi * f * b)) * _env(m, 0.004, 0.09),
                    at + s * m / RATE,
                    0.32,
                )
    for i in range(0, len(beats), 4):
        at, m = beats[i], min(int(4 * beat * RATE), n - int(beats[i] * RATE))
        x = np.arange(m) / RATE
        saw = sum(
            2 * ((hz(root + 12 + c) * d * x + r.random()) % 1) - 1 for c in chords[i // 4 % 4] for d in (0.997, 1.003)
        )
        _place(
            voices["pad"],
            _filtered(saw, "lowpass", 500 + 1500 * min(at / max(enter, beat), 1))
            * np.minimum(1, np.minimum(x, x[-1] - x) / 0.08),
            at,
            0.055,
        )
    duck = 1 - 0.55 * np.where(t >= enter, np.exp(-(t % beat) * 11), 0)  # everything breathes around the kick
    mix = (
        voices["kick"] * 0.85 + voices["clap"] + voices["hat"] + (voices["bass"] + voices["arp"] + voices["pad"]) * duck
    )
    mix *= np.minimum(1, (seconds - t) / 0.6)
    mix = np.tanh(1.3 * mix / np.abs(mix).max())
    pan = 0.25 * np.sin(2 * np.pi * t / (8 * beat))
    stereo = np.stack([mix + pan * voices["arp"], mix - pan * voices["arp"]], 1)
    _write(path, stereo)
    hop = RATE // 60
    levels = {k: np.sqrt((v[: len(v) // hop * hop].reshape(-1, hop) ** 2).mean(1)) for k, v in voices.items()}
    return {
        "file": path,
        "seconds": seconds,
        "bpm": bpm,
        "beat": beat,
        "beats": beats.tolist(),
        "bars": beats[::4].tolist(),
        "drop": float(enter),
        "levels": {k: (v / max(v.max(), 1e-9)) for k, v in levels.items()},
        "rate": RATE / hop,
    }


def _write(path, stereo):
    with wave.open(path, "wb") as f:  # Audaspace's own WAV writer fails on some lengths
        f.setnchannels(2), f.setsampwidth(2), f.setframerate(RATE)
        f.writeframes((0.89 * 32767 * stereo / np.abs(stereo).max()).astype("<i2").tobytes())


def _room(signal, seconds=1.8, seed=0):
    """A hall: the sound once more through decaying noise, by FFT."""
    r, n = np.random.default_rng(seed), int(seconds * RATE)
    tail = r.normal(size=n) * np.exp(-np.arange(n) / RATE * 4.2 / seconds)
    size = 1 << int(np.ceil(np.log2(len(signal) + n)))
    wet = np.fft.irfft(np.fft.rfft(signal, size) * np.fft.rfft(_filtered(tail, "lowpass", 4500), size), size)[
        : len(signal)
    ]
    return wet / max(np.abs(wet).max(), 1e-9) * np.abs(signal).max()


def anthem(path, seconds=32, bpm=132, root=57, seed=11):
    """An original piece in A major, written here: I, iii, IV, V as marching strings, with a bell tune that climbs a
    step each time it returns. Layers arrive every four bars, so there is always a next thing to cut to."""
    beat, n = 60 / bpm, int(seconds * RATE)
    if seconds < 16 * beat:
        raise ArsenalError("an anthem needs at least four bars")
    r, t = np.random.default_rng(seed), np.arange(n) / RATE
    hz = lambda note: 440 * 2 ** ((note - 69) / 12)  # noqa: E731
    voices = {k: np.zeros(n + 2 * RATE) for k in ("strings", "bass", "bells", "drum", "snare", "choir")}
    bars = int(np.ceil(seconds / (4 * beat) - 1e-6))
    chords = [(0, 4, 7), (4, 7, 11), (5, 9, 12), (7, 11, 14)]
    tune = [
        (0, 12, 1.5),
        (1.5, 11, 0.5),
        (2, 7, 2),
        (4, 9, 1),
        (5, 11, 1),
        (6, 14, 2),
        (8, 16, 1.5),
        (9.5, 14, 0.5),
        (10, 12, 1),
        (11, 9, 1),
        (12, 11, 3),
    ]
    quarter = max(bars // 4, 1)

    def bow(freq, length, bite):
        """Three detuned players on one note, with the scrape at the start of the stroke."""
        x = np.arange(int(length * RATE)) / RATE
        tone = sum(2 * ((freq * d * x + r.random()) % 1) - 1 for d in (0.996, 1.0, 1.0045)) / 3
        tone = _filtered(tone + 0.25 * r.normal(size=len(x)) * np.exp(-x * 60), "lowpass", min(5200, freq * 7))
        return tone * np.minimum(x / 0.012, 1) * np.exp(-x * bite) * np.minimum(1, (x[-1] - x + 1e-4) / 0.02)

    strokes = {}
    x = np.arange(int(0.9 * RATE)) / RATE
    drum = np.sin(2 * np.pi * (52 * x + 40 * (1 - np.exp(-x * 24)) / 24 * 4)) * np.exp(-x * 5.5) + 0.12 * r.normal(
        size=len(x)
    ) * np.exp(-x * 45)
    hiss = _filtered(r.normal(size=int(0.25 * RATE)), "highpass", 1800)
    snare = hiss * _env(len(hiss), 0.001, 0.055)
    for bar in range(bars):
        at, chord, part = bar * 4 * beat, chords[bar % 4], min(bar // quarter, 3)
        last = bar == bars - 1  # home to the first chord, struck once and left to ring
        chord = chords[0] if last else chord
        for e in range(1 if last else 8):  # the march: eighths with a push on the off-beat
            loud = (1.0, 0.62, 0.8, 0.7, 0.95, 0.62, 0.85, 0.78)[e]
            for i, c in enumerate(chord):
                note = root + c + (12 if part >= 2 and i == 0 else 0)
                key = (note, e % 2)
                if key not in strokes:
                    strokes[key] = bow(hz(note), beat * 0.5, 3.2 + 1.5 * (e % 2))
                _place(voices["strings"], strokes[key], at + e * beat / 2 + r.normal() * 0.004 + 0.004, 0.17 * loud)
        if part >= 1:
            for e in range(1 if last else 4):
                y = np.arange(int(beat * RATE)) / RATE
                _place(
                    voices["bass"],
                    np.tanh(2.2 * np.sin(2 * np.pi * hz(root + chord[0] - 24) * y)) * _env(len(y), 0.01, 0.28),
                    at + e * beat,
                    0.4,
                )
                _place(voices["drum"], drum, at + e * beat, 1.0 if e == 0 else 0.6)
        if part >= 2:
            for e in () if last else (1, 3, 3.5):
                _place(voices["snare"], snare, at + e * beat, 0.5)
            y = np.arange(int(4 * beat * RATE)) / RATE
            for c in chord:
                f = hz(root + 12 + c)
                vowel = sum(
                    np.sin(2 * np.pi * f * k * y + 0.9 * np.sin(2 * np.pi * 5.1 * y + c)) / k**1.6 for k in (1, 2, 3, 4)
                )
                _place(voices["choir"], vowel * np.minimum(1, np.minimum(y / 0.25, (y[-1] - y) / 0.25)), at, 0.05)
    lap = 16 * beat
    for turn in range(int(np.ceil(seconds / lap))):
        if turn == 0 and seconds > 2 * lap:
            continue  # strings alone first
        lift = 12 + (12 if turn % 2 else 0)
        for start, step, length in tune:
            y = np.arange(int((length + 1.6) * beat * RATE)) / RATE
            f = hz(root + step + lift)
            bell = sum(
                a * np.sin(2 * np.pi * f * k * y) * np.exp(-y * d)
                for k, a, d in ((1, 1, 2.2), (2.0, 0.5, 3.4), (2.76, 0.28, 5.5), (5.4, 0.12, 9))
            )
            _place(voices["bells"], bell * np.minimum(y / 0.003, 1), turn * lap + start * beat, 0.2)
    voices = {k: v[:n] for k, v in voices.items()}
    dry = (
        voices["strings"]
        + voices["bass"] * 0.8
        + voices["bells"]
        + voices["drum"] * 0.75
        + voices["snare"]
        + voices["choir"]
    )
    dry = np.tanh(1.15 * dry / np.abs(dry).max())
    left, right = (
        dry + 0.30 * _room(dry - voices["bass"] * 0.5, seed=1),
        dry + 0.30 * _room(dry - voices["bass"] * 0.5, seed=2),
    )
    fade = np.minimum(1, (seconds - t) / min(1.5, seconds / 8))
    _write(path, np.stack([left, right], 1) * fade[:, None])
    beats, hop = np.arange(0, seconds, beat), RATE // 60
    levels = {k: np.sqrt((v[: n // hop * hop].reshape(-1, hop) ** 2).mean(1)) for k, v in voices.items()}
    return {
        "file": path,
        "seconds": seconds,
        "bpm": bpm,
        "beat": beat,
        "beats": beats.tolist(),
        "bars": beats[::4].tolist(),
        "parts": [p * quarter * 4 * beat for p in range(4) if p * quarter * 4 * beat < seconds],
        "drop": quarter * 4 * beat,
        "levels": {k: v / max(v.max(), 1e-9) for k, v in levels.items()},
        "rate": RATE / hop,
    }


def varispeed(path, out, speed=0.85, tape=True, start=0.0, seconds=None):
    """Slower or faster. tape=True lets the pitch sink or rise with it, as on a turntable; tape=False keeps the pitch.

    Works on any sound file you have. What you may publish is a separate question: a changed speed does not change whose
    recording or song it is.
    """
    if not os.path.exists(path):
        raise ArsenalError(f"no sound file at {path}")
    if not 0.25 <= speed <= 4:
        raise ArsenalError("speed runs from 0.25 to 4")
    sound = aud.Sound.file(path).rechannel(2).resample(RATE, False)
    data = np.array(sound.data(), np.float64)
    i = int(start * RATE)
    data = data[i : i + int(seconds * speed * RATE)] if seconds else data[i:]
    if not len(data):
        raise ArsenalError("nothing is left of the file after that start")
    if tape:
        at = np.arange(int(len(data) / speed)) * speed
        slow = np.stack([np.interp(at, np.arange(len(data)), data[:, c]) for c in range(2)], 1)
    else:
        slow = np.array(
            aud.Sound.buffer(data.astype(np.float32), RATE).timeStretchPitchScale(1 / speed, 1.0).data(), np.float64
        )
        slow = slow[: int(len(data) / speed)]  # the stretcher appends its own tail
    _write(out, slow)
    return {"tool": "varispeed", "file": out, "speed": speed, "tape": tape, "seconds": round(len(slow) / RATE, 3)}


def trim(path, out, start=0.0, end=None, fade=0.02):
    """A stretch of any sound file as a WAV, with ends short enough not to click, so that a loop in X3D is as long as
    its picture."""
    if not os.path.exists(path):
        raise ArsenalError(f"no sound file at {path}")
    data = np.array(aud.Sound.file(path).rechannel(2).resample(RATE, False).data(), np.float64)
    a, z = int(round(start * RATE)), int(round((end or len(data) / RATE) * RATE))
    if not 0 <= a < z <= len(data) + RATE // 10:
        raise ArsenalError(f"{path} is {len(data) / RATE:.2f} s long; {start} to {end} is not inside it")
    piece = np.zeros((z - a, 2))
    piece[: len(data[a:z])] = data[a:z]
    n = min(int(fade * RATE), len(piece) // 2)
    if n:
        ramp = np.linspace(0, 1, n)[:, None]
        piece[:n] *= ramp
        piece[-n:] *= ramp[::-1]
    _write(out, piece)
    return {"tool": "trim", "file": out, "seconds": len(piece) / RATE}


def cuts(heard, shots, least=1.0, start=0.0, end=None):
    """Cut points for a number of shots, on the strongest onsets that leave every shot at least `least` seconds."""
    end = end or heard["seconds"]
    level, rate, picked = np.asarray(heard["level"]), heard["rate"], []
    onsets = [o for o in heard["onsets"] if start + least <= o <= end - least]
    strength = {o: float(level[int(o * rate) : int(o * rate) + 6].mean()) for o in onsets}
    for k in range(1, shots):
        ideal = start + (end - start) * k / shots
        room = [o for o in onsets if all(abs(o - p) >= least for p in picked)]
        if not room:
            raise ArsenalError(f"only {len(picked) + 1} shots of {least} s fit the beats of this sound")
        picked.append(min(room, key=lambda o: abs(o - ideal) - 0.35 * strength[o] * least))
    return [start, *sorted(picked), end]


def listen(path, fps=60):
    """Loudness per frame and onset times of any file, by spectral flux: where the sound suddenly gains energy."""
    if not os.path.exists(path):
        raise ArsenalError(f"no sound file at {path}")
    data = np.array(aud.Sound.file(path).rechannel(1).resample(RATE, False).data(), np.float64)[:, 0]
    hop, size = RATE // fps, 1024
    frames = np.lib.stride_tricks.sliding_window_view(np.pad(data, (size // 2, size)), size)[::hop][: len(data) // hop]
    spectrum = np.log1p(40 * np.abs(np.fft.rfft(frames * np.hanning(size), axis=1)))
    flux = np.append(0, np.maximum(np.diff(spectrum, axis=0), 0).sum(1))
    around = np.convolve(flux, np.ones(fps // 2) / (fps // 2), "same")
    peak = (flux > 1.5 * around + 0.05 * flux.max()) & (flux >= np.roll(flux, 1)) & (flux > np.roll(flux, -1))
    level = np.sqrt((frames**2).mean(1))
    return {
        "seconds": len(data) / RATE,
        "onsets": (np.nonzero(peak)[0] / fps).tolist(),
        "level": level / max(level.max(), 1e-9),
        "rate": fps,
    }


def pulse(track, voice, target, field="scale", low=1.0, high=1.25, name=None, tolerance=0.02):
    """Drive `target` (a DEF) from one voice. A uniform scale by default; pass field="intensity" and so on for a
    scalar."""
    levels = np.asarray(track["levels"][voice] if "levels" in track else track["level"], np.float64)
    t = np.arange(len(levels)) / max(len(levels) - 1, 1)
    keep, last = [0], 0  # drop keys a straight line already predicts
    for i in range(2, len(levels)):
        line = np.interp(t[last : i + 1], [t[last], t[i]], [levels[last], levels[i]])
        if np.abs(line - levels[last : i + 1]).max() > tolerance:
            last = i - 1
            keep.append(last)
    keep.append(len(levels) - 1)
    values, vector = low + (high - low) * levels[keep], field in ("scale", "translation")
    name = name or f"{nmtoken(target)}_{voice}"
    node = el(
        "PositionInterpolator" if vector else "ScalarInterpolator",
        DEF=f"{name}_Pulse",
        key=nums(t[keep], 6),
        keyValue=nums(np.repeat(values, 3) if vector else values, 4),
    )
    return Fragment(
        name,
        [clock(f"{name}_Bar", track["seconds"]), node],
        [
            route(f"{name}_Bar", "fraction_changed", f"{name}_Pulse", "set_fraction"),
            route(f"{name}_Pulse", "value_changed", target, f"set_{field}"),
        ],
        receipt={"tool": "pulse", "voice": voice, "keys": len(keep), "frames": len(levels)},
    )

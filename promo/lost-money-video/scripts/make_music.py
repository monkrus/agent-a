"""Original soundtrack for the Agent A lost-money video, built from the
video's own timeline markers (out/markers.json), so every sound accent
lands on its frame. Fully synthesized: no samples, no licensing.

Usage:  python scripts/make_music.py out/markers.json public/music.wav
(`npm run music` runs the marker export and this script.)
"""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
from scipy.signal import butter, fftconvolve, sosfilt

SR = 48000
BPM = 96
BEAT = 60 / BPM
BAR = BEAT * 4
RNG = np.random.default_rng(7)


def midi(n):
    return 440.0 * 2 ** ((n - 69) / 12)


class Track:
    def __init__(self, seconds):
        self.buf = np.zeros(int(SR * (seconds + 3.0)))

    def add(self, sig, t, gain=1.0):
        i = int(round(t * SR))
        if i < 0 or i >= len(self.buf):
            return
        j = min(len(self.buf), i + len(sig))
        self.buf[i:j] += gain * sig[: j - i]


def env(n, a, d, s, r, hold=None):
    """ADSR in seconds; hold = sustain length (default: whatever fits)."""
    a, d, r = int(a * SR), int(d * SR), int(r * SR)
    h = max(0, n - a - d - r) if hold is None else int(hold * SR)
    e = np.concatenate([
        np.linspace(0, 1, max(a, 1), endpoint=False),
        np.linspace(1, s, max(d, 1), endpoint=False),
        np.full(h, s),
        np.linspace(s, 0, max(r, 1)),
    ])
    return np.pad(e, (0, max(0, n - len(e))))[:n]


def osc(freq, dur, kind="sine", detune=0.0, phase=0.0):
    t = np.arange(int(dur * SR)) / SR
    f = freq * (2 ** (detune / 1200))
    if np.ndim(freq):
        ph = 2 * np.pi * np.cumsum(f) / SR + phase
    else:
        ph = 2 * np.pi * f * t + phase
    if kind == "sine":
        return np.sin(ph)
    if kind == "tri":
        return 2 / np.pi * np.arcsin(np.sin(ph))
    if kind == "soft_saw":  # first 6 harmonics: warm, no aliasing
        return sum(np.sin(k * ph) / k for k in range(1, 7)) * 0.6
    raise ValueError(kind)


def lowpass(sig, cutoff, order=2):
    return sosfilt(butter(order, cutoff, "low", fs=SR, output="sos"), sig)


def highpass(sig, cutoff, order=2):
    return sosfilt(butter(order, cutoff, "high", fs=SR, output="sos"), sig)


def glide(f0, f1, dur):
    n = int(dur * SR)
    return f0 * (f1 / f0) ** (np.arange(n) / max(n - 1, 1))


# ---------------------------------------------------------------- instruments
def pad_chord(notes, dur, level=0.06, cutoff=1400):
    sig = np.zeros(int(dur * SR))
    for n in notes:
        for det in (-8, 0, 8):
            sig += osc(midi(n), dur, "soft_saw", det, RNG.uniform(0, 6.28))
    sig = lowpass(sig, cutoff) * env(len(sig), 0.5, 0.4, 0.8, 0.7)
    return sig * level / len(notes)


def bass_note(n, dur, level=0.20):
    sig = osc(midi(n), dur, "sine") + 0.25 * osc(midi(n) * 2, dur, "sine")
    return sig * env(len(sig), 0.02, 0.2, 0.7, 0.15) * level


def pluck(n, level=0.07, dur=0.28):
    sig = osc(midi(n), dur, "tri") + 0.3 * osc(midi(n) * 2, dur, "sine")
    return lowpass(sig, 4200) * env(len(sig), 0.004, 0.12, 0.25, 0.12) * level


def kick(level=0.55):
    dur = 0.32
    sig = osc(glide(140, 42, dur), dur)
    return sig * env(len(sig), 0.002, 0.08, 0.35, 0.2) * level


def hat(level=0.05):
    dur = 0.06
    sig = highpass(RNG.standard_normal(int(dur * SR)), 7000)
    return sig * env(len(sig), 0.001, 0.02, 0.2, 0.03) * level


def tick(level=0.05):
    dur = 0.015
    sig = highpass(RNG.standard_normal(int(dur * SR)), 3000)
    return sig * env(len(sig), 0.0005, 0.005, 0.2, 0.008) * level


def nope(level=0.30):  # red cross: soft falling minor-second
    dur = 0.26
    sig = osc(glide(midi(57), midi(52), dur), dur, "tri")
    return lowpass(sig, 1500) * env(len(sig), 0.004, 0.1, 0.4, 0.12) * level


def chime(n, level=0.16):  # green check
    dur = 0.9
    sig = osc(midi(n), dur) + 0.5 * osc(midi(n + 7), dur) + 0.2 * osc(midi(n) * 3.01, dur)
    return sig * env(len(sig), 0.003, 0.25, 0.25, 0.6) * level


def bell(n, level=0.14):
    dur = 1.6
    f = midi(n)
    sig = osc(f, dur) + 0.45 * osc(f * 2.0, dur) + 0.25 * osc(f * 2.76, dur) + 0.12 * osc(f * 5.4, dur)
    return sig * env(len(sig), 0.002, 0.4, 0.2, 1.1) * level


def sparkle(level=0.08):
    out = np.zeros(int(0.6 * SR))
    for k, n in enumerate((96, 100, 103, 108)):
        s = chime(n, 1.0)[: int(0.5 * SR)]
        i = int(k * 0.05 * SR)
        out[i:i + len(s)] += s[: len(out) - i]
    return out * level


def loss_blip(day, days, level=0.16):  # counter tick: falling blip, rising pitch as days pass
    dur = 0.16
    base = 60 + 12 * (day - 1) / max(days - 1, 1)
    sig = osc(glide(midi(base + 5), midi(base), dur), dur, "tri")
    return lowpass(sig, 3000) * env(len(sig), 0.002, 0.06, 0.3, 0.07) * level


def impact(level=0.7):
    dur = 1.8
    body = osc(glide(90, 30, dur), dur) * env(int(dur * SR), 0.003, 0.3, 0.3, 1.3)
    noise = lowpass(RNG.standard_normal(int(dur * SR)), 900) * env(int(dur * SR), 0.002, 0.15, 0.05, 0.5) * 0.5
    return (body + noise) * level


def riser(dur, level=0.12):
    n = int(dur * SR)
    noise = RNG.standard_normal(n)
    out = np.zeros(n)
    seg = int(0.05 * SR)
    for i in range(0, n, seg):  # sweep the filter upward
        cut = 300 + 5000 * (i / n) ** 2
        out[i:i + seg] = lowpass(noise[i:i + seg + 1], cut)[: len(out[i:i + seg])]
    return out * np.linspace(0, 1, n) ** 2 * level


def reverb(sig, seconds=1.8, wet=0.22):
    n = int(seconds * SR)
    ir = RNG.standard_normal(n) * np.exp(-np.arange(n) / (SR * seconds / 5))
    ir = lowpass(ir, 6000)
    ir /= np.sqrt(np.sum(ir ** 2))
    return sig * (1 - wet) + fftconvolve(sig, ir)[: len(sig)] * wet * 1.8


# ---------------------------------------------------------------- score
CHORDS = {
    "Am": ([57, 60, 64, 71], 45), "F": ([53, 57, 60, 64], 41), "C": ([55, 60, 64, 67], 48),
    "G": ([55, 59, 62, 67], 43), "Dm": ([53, 57, 62, 65], 50), "E": ([52, 56, 59, 64], 40),
    "Fmaj7": ([53, 57, 60, 64], 41), "Csus": ([55, 60, 65, 67], 48),
}


def build(markers_path, out_path):
    data = json.loads(Path(markers_path).read_text(encoding="utf-8"))
    meta, M = data["meta"], data["markers"]
    total = float(meta["duration"])
    first = lambda kind: next(m["time"] for m in M if m["kind"] == kind)
    each = lambda kind: [m for m in M if m["kind"] == kind]

    music, fx = Track(total), Track(total)

    # section plan: (start, end, [chords per bar], arpeggio?, drums?)
    t_agent, t_move, t_imagine = first("agent_in"), first("move"), first("imagine")
    t_days, t_stop, t_fade, t_end = first("days_start"), first("stop"), first("fade"), first("end")
    sections = [
        (0.0, t_agent, ["Am"], False, False, 0.8),
        (t_agent, t_move, ["Am", "F"], True, False, 1.0),
        (t_move, t_imagine, ["C", "G", "C", "Fmaj7"], True, False, 1.05),
        (t_imagine, t_days, ["Dm"], False, False, 0.7),
        (t_days, t_stop, ["Am", "F", "Dm", "E"], True, True, 1.0),
        (t_fade, t_end, ["Fmaj7", "C"], False, False, 0.9),
    ]
    for start, end, prog, arp, drums, lvl in sections:
        span = end - start
        if span <= 0.05:
            continue
        step = max(BAR, span / len(prog)) if len(prog) > 1 else span
        t, k = start, 0
        while t < end - 0.05:
            name = prog[k % len(prog)]
            notes, root = CHORDS[name]
            dur = min(step, end - t)
            tail = 0.6 if t + dur >= end - 0.05 else 0.0
            music.add(pad_chord(notes, dur + tail, 0.07 * lvl), t)
            music.add(bass_note(root - 12 + 12, dur + 0.05, 0.16 * lvl), t)
            if arp:
                pattern = [0, 2, 1, 3, 2, 1, 3, 2]
                x, i = t, 0
                while x < t + dur - 1e-6:
                    music.add(pluck(notes[pattern[i % 8]] + 12, 0.06 if i % 2 else 0.075), x)
                    x += BEAT / 2
                    i += 1
            t += dur
            k += 1
        if drums:
            x, b = start, 0
            while x < end - 1e-6:
                music.add(kick(0.5), x)
                music.add(hat(0.045), x + BEAT / 2)
                if b % 2 == 1:
                    music.add(hat(0.03), x + BEAT * 0.75)
                x += BEAT
                b += 1

    # gentle riser into the days, swell under "Imagine"
    music.add(riser(t_days - t_imagine, 0.10), t_imagine)

    # ---- accents (exact frames from the markers)
    ts, te, nq = first("type_start"), first("type_end"), int(meta["queryLength"])
    for i in range(nq):
        fx.add(tick(0.035), ts + (te - ts) * (i + 1) / nq)
    fx.add(chime(84, 0.06), t_agent)                       # agent appears
    for m in each("red"):
        fx.add(nope(0.32), m["time"])
    for m in each("green"):
        fx.add(chime(84 + [0, 4, 7][m.get("index", 0) % 3], 0.17), m["time"])
    t_buy = first("purchase")
    for k, n in enumerate((72, 76, 79, 84)):
        fx.add(bell(n, 0.12), t_buy + k * 0.08)
    fx.add(sparkle(0.10), first("sale"))
    for m in each("day"):
        fx.add(loss_blip(m["index"], int(meta["days"]), 0.15), m["time"])
    fx.add(impact(0.65), t_stop)
    fx.add(impact(0.35), first("total"))
    fx.add(bell(84, 0.08), first("brand"))
    fx.add(sparkle(0.07), first("qr"))

    mix = reverb(music.buf, 2.0, 0.25) + reverb(fx.buf, 1.2, 0.18)
    n_total = int(total * SR)
    mix = mix[:n_total]
    fade = int(1.6 * SR)
    mix[-fade:] *= np.linspace(1, 0, fade) ** 1.5
    mix[: int(0.02 * SR)] *= np.linspace(0, 1, int(0.02 * SR))
    # stereo: slight width via a short delay on the right channel
    right = np.concatenate([np.zeros(int(0.012 * SR)), mix])[: len(mix)]
    stereo = np.stack([mix, 0.85 * right + 0.15 * mix], axis=1)
    stereo /= max(1e-9, np.max(np.abs(stereo))) / 0.89  # peak about -1 dBFS
    pcm = (stereo * 32767).astype("<i2")

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    raw = out_path.with_suffix(".raw.wav")
    import wave
    with wave.open(str(raw), "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(SR); w.writeframes(pcm.tobytes())

    # loudness: -16 LUFS (Reels/social norm) if ffmpeg is available
    if shutil.which("ffmpeg"):
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(raw),
                        "-af", "loudnorm=I=-16:TP=-1.5:LRA=11", "-ar", str(SR), str(out_path)], check=True)
        raw.unlink()
    else:
        raw.replace(out_path)
    print(f"wrote {out_path} ({total:.2f} s, {len(M)} markers used)")


if __name__ == "__main__":
    build(sys.argv[1] if len(sys.argv) > 1 else "out/markers.json",
          sys.argv[2] if len(sys.argv) > 2 else "public/music.wav")

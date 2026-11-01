#!/usr/bin/env python3
"""After a gap in the bursts neither the decoder overlap nor the frames the upstream encoder
held back may reach the output (needs PyAV; pipeline.py imports pyalsaaudio, so run on the Pi)."""
import os
import sys
import time

import av
import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import pipeline as P  # noqa: E402

FS = 48000


def encode(sig):
    """(2, n) float -> list of AC-3 frames as IEC 61937 bursts."""
    enc = av.CodecContext.create("ac3", "w")
    enc.sample_rate, enc.layout, enc.format, enc.bit_rate = FS, "stereo", "fltp", 192000
    out = []
    for i in range(0, sig.shape[1] - 1536, 1536):
        f = av.AudioFrame.from_ndarray(sig[:, i:i + 1536].astype(np.float32), format="fltp", layout="stereo")
        f.sample_rate = FS
        f.pts = i
        out += [bytes(p) for p in enc.encode(f)]
    return out


def burst(p):
    b = p + b"\0" * (len(p) & 1)
    sw = bytearray(len(b))
    sw[0::2], sw[1::2] = b[1::2], b[0::2]
    return b"\x72\xf8\x1f\x4e\x01\x00" + (len(p) * 8).to_bytes(2, "little") + bytes(sw) + b"\0" * ((-8 - len(b)) % 6144)


t = np.arange(FS) / FS
tone = encode(np.stack([0.5 * np.sin(2 * np.pi * 1000 * t)] * 2))
hush = encode(np.zeros((2, FS // 4)))
stats = {"format": "", "codec": "", "decode_err": 0, "bursts": 0, "mode": ""}


def play(d, frames):
    out = []
    for f in frames:
        out += [y for y, _ in d.feed(burst(f))]
    return np.concatenate(out, axis=1) if out else np.zeros((6, 0))


d = P.Decoder(dict(stats))
first = play(d, tone[6:24])
n = 18 - P.AC3_HELD_FRAMES
print(f"[{'PASS' if first.shape[1] == n * 1536 else 'FAIL'}] first start drops {P.AC3_HELD_FRAMES} frames ({first.shape[1] // 1536} of 18 kept)")
fails = first.shape[1] != n * 1536

after = play(d, hush[6:9])
keep = float(np.abs(after[0]).max())
print(f"[{'PASS' if keep > 0.01 else 'FAIL'}] no gap: nothing dropped, the overlap carries on ({after.shape[1] // 1536} frames, peak {keep:.3f})")
fails |= keep <= 0.01

time.sleep(P.GAP_S + 0.05)
y = play(d, tone[6:6 + P.AC3_HELD_FRAMES])        # stand-in for the old programme it held back
ok = y.shape[1] == 0
print(f"[{'PASS' if ok else 'FAIL'}] after a gap the held frames are dropped ({y.shape[1]} samples out)")
fails |= not ok
y = play(d, tone[12:16])
ok = y.shape[1] == 4 * 1536 and abs(y[0, 0]) < 1e-6 and np.abs(y[0, 480:]).max() > 0.2
print(f"[{'PASS' if ok else 'FAIL'}] the next frames play, faded in (first {y[0, 0]:.6f}, peak {np.abs(y[0, 480:]).max():.2f})")
fails |= not ok
print("ALL PASS" if not fails else "FAILED")
sys.exit(1 if fails else 0)

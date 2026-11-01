#!/usr/bin/env python3
"""After a gap in the bursts the AC-3 decoder must not carry the old programme into the
first frame of the next one (needs PyAV; pipeline.py imports pyalsaaudio, so run on the Pi)."""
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


def first_frames(gap):
    t = np.arange(FS) / FS
    tone = encode(np.stack([0.5 * np.sin(2 * np.pi * 1000 * t)] * 2))
    hush = encode(np.zeros((2, FS // 4)))
    d = P.Decoder({"format": "", "codec": "", "decode_err": 0, "bursts": 0, "mode": ""})
    for f in tone[6:24]:
        d.feed(burst(f))
    if gap:
        time.sleep(P.GAP_S + 0.05)
    out = []
    for f in hush[6:9]:
        out += [y for y, _ in d.feed(burst(f))]
    return np.abs(np.concatenate(out, axis=1)[0]).max()


keep, cut = first_frames(False), first_frames(True)
print(f"old tone after the switch: no gap {keep:.4f}, with gap {cut:.6f}")
ok = keep > 0.01 and cut < keep * 0.01
print(f"[{'PASS' if ok else 'FAIL'}] gap clears the decoder overlap")
sys.exit(0 if ok else 1)

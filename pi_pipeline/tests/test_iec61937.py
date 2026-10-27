#!/usr/bin/env python3
"""IEC 61937 parser checks.

1. Every burst extracted from an `ffmpeg -f spdif` wrap, fed in random-sized
   chunks, concatenates to exactly the original elementary stream.
2. PCM -> AC-3 -> PCM switching: modes change, PCM is passed through unchanged,
   no burst bytes leak into PCM output.
3. (if PyAV is present) bursts decode to 6-channel audio.

usage: test_iec61937.py <ac3_spdif.raw> <orig.ac3> [<dts_spdif.raw> <orig.dts>]
"""
import os
import random
import sys

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from iec61937 import Iec61937Parser  # noqa: E402

fails = 0


def check(name, ok, info=""):
    global fails
    print(f"[{'PASS' if ok else 'FAIL'}] {name} {info}")
    fails += 0 if ok else 1


def feed_chunks(p, data, rng):
    ev = []
    i = 0
    while i < len(data):
        n = rng.randint(1, 9000)
        ev += p.feed(data[i:i + n])
        i += n
    return ev


def es_roundtrip(wrap, orig, name):
    rng = random.Random(1)
    p = Iec61937Parser()
    ev = feed_chunks(p, open(wrap, "rb").read(), rng)
    payload = b"".join(e[2] for e in ev if e[0] == "burst")
    ref = open(orig, "rb").read()
    codecs = {e[1] for e in ev if e[0] == "burst"}
    check(f"{name}: bursts concatenate to the original stream", payload == ref[: len(payload)] and len(payload) > 0,
          f"({p.bursts} bursts, {len(payload)} of {len(ref)} bytes, codecs={codecs}, pcm events="
          f"{sum(1 for e in ev if e[0] == 'pcm')})")
    return ev


def decode_check(ev, name):
    try:
        import av
    except ImportError:
        print(f"[SKIP] {name}: PyAV not installed")
        return
    codec = next(e[1] for e in ev if e[0] == "burst")
    ctx = av.CodecContext.create(codec, "r")
    n = 0
    ch = None
    for e in ev:
        if e[0] != "burst":
            continue
        for fr in ctx.decode(av.Packet(e[2])):
            n += fr.samples
            ch = (len(fr.layout.channels), fr.layout.name, fr.sample_rate, fr.format.name)
    check(f"{name}: decodes", n > 0 and ch[0] == 6, f"({n} samples, {ch})")


def switching(wrap):
    rng = random.Random(2)
    t = np.arange(48000)
    pcm = (np.stack([np.sin(2 * np.pi * 1000 * t / 48000), np.sin(2 * np.pi * 1500 * t / 48000)], 1)
           * 8000).astype("<i2")
    bits = open(wrap, "rb").read()[: 48000 * 4]
    stream = pcm.tobytes() + bits + pcm.tobytes()
    p = Iec61937Parser()
    ev = feed_chunks(p, stream, rng)
    modes = [e[1] for e in ev if e[0] == "mode"]
    out = np.concatenate([e[1] for e in ev if e[0] == "pcm"])
    # PCM seen while still deciding (idle) is dropped by design; what comes out of
    # the first segment must be a contiguous, unchanged tail of the input PCM
    starts = np.nonzero(np.all(pcm == out[0], axis=1))[0]
    ok_first = False
    for s in starts:
        n = 48000 - s
        if n > 48000 - 2 * p.pcm_after and np.array_equal(out[:n], pcm[s:]):
            ok_first = True
            break
    leaked = int(np.sum(np.all(out == [np.int16(-1934), np.int16(0x4E1F)], axis=1)))  # Pa(0xF872 as int16)/Pb pairs
    check("PCM -> bitstream -> PCM mode sequence", modes == ["pcm", "bitstream", "pcm"], f"({modes})")
    check("PCM passes through bit-exact", ok_first, f"({len(out)} PCM frames out)")
    check("no sync words leak into PCM output", leaked == 0)
    # bitstream -> PCM switch latency: frames of the second PCM segment lost before
    # PCM was recognised. The last AC-3 burst starts 1920 frames before the bitstream
    # part ends, so with a 2 x 1536 threshold at most ~1152 frames (+ one read chunk of
    # bitstream padding) may be missing; the old fixed 4096 lost ~2176.
    i_bs = next(i for i, e in enumerate(ev) if e == ("mode", "bitstream"))
    second = sum(e[1].shape[0] for e in ev[i_bs:] if e[0] == "pcm")
    lost = 48000 - second
    check("bitstream -> PCM switch within 2 AC-3 periods", lost <= 1152 + 50,
          f"({lost} PCM frames = {lost / 48:.1f} ms lost after the last burst period; threshold now {p.pcm_after} frames)")


if __name__ == "__main__":
    a = sys.argv[1:]
    ev = es_roundtrip(a[0], a[1], "AC-3")
    decode_check(ev, "AC-3")
    switching(a[0])
    if len(a) >= 4:
        ev = es_roundtrip(a[2], a[3], "DTS")
        decode_check(ev, "DTS")
    print("ALL PASS" if not fails else f"{fails} FAILED")
    sys.exit(1 if fails else 0)

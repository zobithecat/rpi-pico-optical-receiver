#!/usr/bin/env python3
"""The interface-capture input (--input spdif) against a fake ALSA capture device: AC-3 bursts
in the captured words decode, a source running at 44.1 kHz makes it reopen at 44.1 kHz, a read
error reopens, and in auto mode a Pico showing up takes over (needs PyAV; run on the Pi)."""
import os
import sys
import tempfile
import threading
import time
import types

import av
import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import pipeline as P  # noqa: E402

FS = 48000


def encode(sig):
    """(2, n) float -> list of AC-3 frames."""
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
    """AC-3 frame -> one IEC 61937 repetition period (1536 frames x 4 bytes)."""
    b = p + b"\0" * (len(p) & 1)
    sw = bytearray(len(b))
    sw[0::2], sw[1::2] = b[1::2], b[0::2]
    return b"\x72\xf8\x1f\x4e\x01\x00" + (len(p) * 8).to_bytes(2, "little") + bytes(sw) + b"\0" * ((-8 - len(b)) % 6144)


t = np.arange(4 * FS) / FS
STREAM = b"".join(burst(f) for f in encode(np.stack([0.5 * np.sin(2 * np.pi * 1000 * t)] * 2)))


class FakeAlsa(types.ModuleType):
    """Stands in for pyalsaaudio: capture delivers STREAM at `true_rate` whatever rate was asked
    for (the interface follows the incoming S/PDIF clock), `fail_after` reads then one error."""

    class ALSAAudioError(Exception):
        pass

    PCM_CAPTURE, PCM_NORMAL, PCM_FORMAT_S16_LE = 1, 0, 2

    def __init__(self, true_rate=FS, fail_after=None):
        super().__init__("alsaaudio")
        self.true_rate, self.fail_after = true_rate, fail_after
        self.opened = []
        fake = self

        class PCM:
            def __init__(self, kind, mode, device, channels, rate, format, periodsize, periods):
                fake.opened.append(rate)
                self.pos, self.n, self.reads = 0, periodsize, 0
                self.t0, self.done = time.monotonic(), 0

            def read(self):
                self.reads += 1
                if fake.fail_after is not None and self.reads == fake.fail_after:
                    fake.fail_after = None
                    return -32, b""
                self.done += self.n                 # paced by the device clock, like a real capture
                time.sleep(max(0.0, self.t0 + self.done / fake.true_rate - time.monotonic()))
                d = STREAM[self.pos:self.pos + 4 * self.n]
                self.pos = (self.pos + 4 * self.n) % len(STREAM)
                if len(d) < 4 * self.n:
                    d += STREAM[:4 * self.n - len(d)]
                return self.n, d

            def close(self):
                pass

        self.PCM = PCM


def run(seconds, source="spdif", tty=None, **fake):
    alsa = FakeAlsa(**fake)
    sys.modules["alsaaudio"] = alsa
    stats = P.collections.defaultdict(int)
    fifo = P.Fifo()
    r = P.InputReader(fifo, stats, source, tty, capture_source="none")
    r.RATE_WINDOW_S = 0.3
    r.start()
    got = []
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        got += [b for b, _ in fifo.take_all()]
        time.sleep(0.05)
    r.stop = True
    r.join(2)
    y = np.concatenate(got, axis=1) if got else np.zeros((6, 0))
    return r, stats, alsa, y


fails = False


def check(ok, msg):
    global fails
    print(f"[{'PASS' if ok else 'FAIL'}] {msg}")
    fails |= not ok


r, st, alsa, y = run(1.0)
peak = float(np.abs(y[0]).max()) if y.size else 0.0
check(st["input"] == "spdif" and st["fs_in"] == 48000 and st["format"].startswith("Dolby Digital"),
      f"capture input decodes AC-3: input={st['input']} fs_in={st['fs_in']} format={st['format']!r}")
check(0.4 < peak < 0.6 and y.shape[1] > 0.5 * FS, f"decoded tone reaches the FIFO ({y.shape[1]} frames, peak {peak:.3f})")

r, st, alsa, y = run(1.5, true_rate=44100)
check(alsa.opened[:2] == [48000, 44100] and r.cap_rate == 44100 and st["fs_in"] == 44100,
      f"a 44.1 kHz source reopens the capture at 44.1 kHz (opened {alsa.opened})")

r, st, alsa, y = run(0.5, fail_after=5)
check(st["in_xruns"] == 1 and len(alsa.opened) == 2, f"a read error reopens the capture (in_xruns={st['in_xruns']}, opens={len(alsa.opened)})")

with tempfile.TemporaryDirectory() as d:
    tty = os.path.join(d, "ttyACM0")
    threading.Timer(0.4, lambda: open(tty, "w").close()).start()
    r, st, alsa, y = run(1.2, source="auto", tty=tty)
    check(st["input"] == "pico" and len(alsa.opened) == 1, f"auto: a Pico showing up takes over from the capture (input={st['input']})")

sys.exit(1 if fails else 0)

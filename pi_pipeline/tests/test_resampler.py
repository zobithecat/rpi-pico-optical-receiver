#!/usr/bin/env python3
"""Resampler quality: resample sines in small blocks with a ratio that changes
every block, and compare against the analytically exact output.
"""
import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from resampler import VarResampler  # noqa: E402

fails = 0


def run(fs_in, fs_out, freq, ppm_wobble, blocks=400, n_out=240):
    global fails
    r = VarResampler(1)
    nominal = fs_in / fs_out
    n_in = int(blocks * n_out * nominal * 1.01) + 1000
    tin = np.arange(n_in) / fs_in
    x = (0.5 * np.sin(2 * np.pi * freq * tin)).astype(np.float32)[None, :]
    r.push(x)
    outs, times = [], []
    pos_in = r.pos - r.half              # input-sample index of the next output (buffer starts with `half` zeros)
    rng = np.random.default_rng(0)
    for b in range(blocks):
        ratio = nominal * (1 + ppm_wobble * 1e-6 * np.sin(b / 20.0) + rng.normal() * 1e-6)
        times.append(pos_in + np.arange(n_out) * ratio)
        outs.append(r.produce(n_out, ratio)[0])
        pos_in += n_out * ratio
    y = np.concatenate(outs)
    t = np.concatenate(times) / fs_in
    ref = 0.5 * np.sin(2 * np.pi * freq * t)
    skip = 200                                           # filter start-up
    err = y[skip:] - ref[skip:]
    snr = 10 * np.log10(np.mean(ref[skip:] ** 2) / np.mean(err ** 2))
    need = 80 if freq <= 18000 else 55
    ok = snr >= need
    fails += 0 if ok else 1
    print(f"[{'PASS' if ok else 'FAIL'}] {fs_in}->{fs_out} {freq:>6} Hz, ratio wobble +-{ppm_wobble} ppm: "
          f"SNR {snr:6.1f} dB (need >= {need})")


if __name__ == "__main__":
    for fs_in in (48000, 44100):
        for f in (100, 1000, 10000, 18000, 20000):
            run(fs_in, 48000, f, 500)
    r = VarResampler(6)
    r.push(np.random.randn(6, 48000 * 3).astype(np.float32))
    t0 = time.perf_counter()
    # end of stream: the tail fades out at once and nothing is left for the next sound
    d = VarResampler(2)
    d.push(np.ones((2, 1656), dtype=np.float32))
    while d.can_produce(240, 1.0):
        d.produce(240, 1.0)
    tail = d.drain(240, 1.0)
    d.push(np.zeros((2, 3000), dtype=np.float32))
    after = np.concatenate([d.produce(240, 1.0) for _ in range(6)], axis=1)
    ok = tail.shape == (2, 240) and abs(tail[0, 0]) > 0.5 and abs(tail[0, -1]) < 0.02 and np.abs(after).max() == 0
    print(f"[{'PASS' if ok else 'FAIL'}] drain: tail faded, nothing left (start {tail[0, 0]:.2f} end {tail[0, -1]:.3f}, "
          f"after {np.abs(after).max():.4f})")
    fails += 0 if ok else 1
    e = VarResampler(1)
    print(f"[{'PASS' if np.abs(e.drain(240, 1.0)).max() == 0 else 'FAIL'}] drain: empty buffer gives silence")

    n = 0
    while r.can_produce(240, 1.0003):
        r.produce(240, 1.0003)
        n += 240
    dt = time.perf_counter() - t0
    print(f"speed: 6ch, {n} output frames in {dt:.3f}s = {n / 48000 / dt:.0f}x real time")
    print("ALL PASS" if not fails else f"{fails} FAILED")
    sys.exit(1 if fails else 0)

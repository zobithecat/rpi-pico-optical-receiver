#!/usr/bin/env python3
"""Closed-loop simulation of the drift controller (no audio, frame counting only).

A source running `drift` ppm off delivers frames in chunks (AC-3: 1536-frame
bursts; PCM: small USB chunks with jitter). The output consumes 240 frames per
5 ms period at the exact nominal rate, taking ratio*240 input frames. Checks:
no underflow after start-up, converged correction ~= drift, level ~= target.
"""
import os
import sys

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from drift import DriftController  # noqa: E402

FS, PERIOD = 48000, 240
fails = 0


def sim(drift_ppm, chunk, seconds=400, target_ms=40.0, jitter_ms=2.0, seed=0):
    global fails
    rng = np.random.default_rng(seed)
    ctl = DriftController(target_ms * FS / 1000, FS)
    src_rate = FS * (1 + drift_ppm * 1e-6)
    t_nominal = 0.0                     # source clock schedule (jitter does not accumulate)
    t_arrive = 0.0
    level = 0.0
    started = False
    under = 0
    lv_hist, ppm_hist = [], []
    t = 0.0
    dt = PERIOD / FS
    while t < seconds:
        while t_arrive <= t:
            level += chunk
            t_nominal += chunk / src_rate
            t_arrive = t_nominal + rng.uniform(0, jitter_ms) * 1e-3
        if not started:
            if level >= ctl.target:
                started = True
            else:
                t += dt
                continue
        need = PERIOD * (1 + ctl.corr)
        if level < need:
            under += 1
            started = False
            ctl.reset(keep_integral=True)
        else:
            level -= need
        ctl.update(level, dt)
        lv_hist.append(level)
        ppm_hist.append(ctl.ppm)
        t += dt
    tail = slice(int(len(lv_hist) * 0.7), None)
    final_ppm = float(np.mean(ppm_hist[tail]))
    lv = np.array(lv_hist[tail]) / FS * 1000
    ok = under == 0 and abs(final_ppm - drift_ppm) < 5 and abs(lv.mean() - target_ms) < 3 and lv.min() > 2
    fails += 0 if ok else 1
    print(f"[{'PASS' if ok else 'FAIL'}] drift {drift_ppm:+5d} ppm, chunk {chunk:4d}: correction {final_ppm:+7.1f} ppm "
          f"(ripple +-{np.std(ppm_hist[tail]):.1f}), level mean {lv.mean():5.1f} ms min {lv.min():5.1f} ms, "
          f"underruns {under}")


if __name__ == "__main__":
    for d in (-800, -300, 0, 150, 500):
        sim(d, 1536)      # AC-3
    for d in (-300, 300):
        sim(d, 512)       # DTS type I
        sim(d, 64)        # PCM via USB
    print("ALL PASS" if not fails else f"{fails} FAILED")
    sys.exit(1 if fails else 0)

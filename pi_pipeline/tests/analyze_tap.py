#!/usr/bin/env python3
"""Check a pipeline output tap (float32, 6ch interleaved, 48 kHz) of the 5.1
sine test material against a reference decode of the original stream.

Per channel and per 0.25 s window: tone frequency and SINAD from a sine fit
whose frequency is refined by Gauss-Newton. Dropouts: 10 ms RMS windows more
than 3 dB below the channel median.

The test file is looped, and an encoded file does not loop seamlessly (encoder
priming/padding at its start/end). Windows where at least 4 channels collapse
(SINAD < 30 dB) and that recur at the loop period are treated as file seams
and excluded. Channels whose reference decode is not a clean tone (SINAD
< 20 dB, e.g. the DTS LFE from ffmpeg's encoder) are reported but not judged.

usage: analyze_tap.py tap.f32 orig.ac3|orig.dts [--skip-s 3] [--loop-s 20]
"""
import argparse
import sys

import numpy as np

NAMES = ["FL", "FR", "FC", "LFE", "RL", "RR"]
FS = 48000
WIN = FS // 4


def decode_ref(path):
    import av
    c = av.open(path)
    arr = [fr.to_ndarray() for fr in c.decode(audio=0)]
    return np.concatenate(arr, axis=1).astype(np.float64)


def fit_sine(seg, f0):
    """Least-squares sine fit with frequency refined by Gauss-Newton."""
    n = len(seg)
    t = (np.arange(n) - n / 2) / FS
    w = 2 * np.pi * f0
    for _ in range(6):
        s, c = np.sin(w * t), np.cos(w * t)
        m = np.stack([s, c, t * c, t * s, np.ones(n)], 1)
        (A, B, P, Q, _), *_ = np.linalg.lstsq(m, seg, rcond=None)
        dw = (P * A - Q * B) / max(A * A + B * B, 1e-30)
        w += dw
        if abs(dw) < 1e-9:
            break
    m = np.stack([np.sin(w * t), np.cos(w * t), np.ones(n)], 1)
    coef, *_ = np.linalg.lstsq(m, seg, rcond=None)
    fit = m @ coef
    res = seg - fit
    return w / (2 * np.pi), 10 * np.log10(np.sum(fit ** 2) / max(np.sum(res ** 2), 1e-30))


def window_metrics(x, win=WIN):
    out = []
    h = np.hanning(win)
    for s in range(0, len(x) - win, win):
        seg = x[s:s + win]
        sp = np.abs(np.fft.rfft(seg * h, 8 * win))
        k = int(np.argmax(sp[8:])) + 8
        f, sinad = fit_sine(seg, k * FS / (8 * win))
        out.append((f, sinad, np.sqrt(np.mean(seg ** 2))))
    return np.array(out)


def find_seams(m_all, loop_s):
    """Window indices of file seams: >= 4 channels collapsed, recurring at loop_s."""
    collapsed = np.sum(np.stack([m[:, 1] for m in m_all]) < 30, axis=0) >= 4
    idx = np.nonzero(collapsed)[0]
    if not loop_s or len(idx) == 0:
        return set()
    times = idx * WIN / FS
    seams = set()
    for i, t in zip(idx, times):
        # keep it if another collapse sits a whole number of loop periods away
        others = times[times != t]
        if len(others) and np.min(np.abs(((others - t) / loop_s) - np.round((others - t) / loop_s)) * loop_s) < 0.3:
            seams.update({i - 1, i, i + 1})
    return seams


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("tap")
    ap.add_argument("orig")
    ap.add_argument("--skip-s", type=float, default=3.0)
    ap.add_argument("--loop-s", type=float, default=20.0)
    ap.add_argument("--expect-db", default="",
                    help="expected level change vs the reference per channel, e.g. FL:-10,LFE:-0.5 (post-DSP checks)")
    a = ap.parse_args()
    expect = {k: float(v) for k, v in (p.split(":") for p in a.expect_db.split(",") if p)}

    y = np.fromfile(a.tap, dtype=np.float32).reshape(-1, 6).T.astype(np.float64)
    y = y[:, int(a.skip_s * FS):]
    ref = decode_ref(a.orig)[:, FS:FS * 15]
    print(f"tap: {y.shape[1] / FS:.1f} s analysed (after {a.skip_s} s start-up)")
    m_all = [window_metrics(y[c]) for c in range(6)]
    seams = find_seams(m_all, a.loop_s)
    if seams:
        centres = sorted({i for i in seams if i - 1 in seams and i + 1 in seams})
        print("    excluding file seams at t = " + ", ".join(f"{a.skip_s + i * WIN / FS:.2f}s" for i in centres))
    keep = np.array([i not in seams for i in range(len(m_all[0]))])

    ok = True
    for c, nm in enumerate(NAMES):
        mt = m_all[c][keep]
        mr = window_metrics(ref[c])
        r10 = np.sqrt(np.mean(y[c, : y.shape[1] // 480 * 480].reshape(-1, 480) ** 2, axis=1))
        med = np.median(r10)
        low = [i for i in np.nonzero(r10 < med * 10 ** (-3 / 20))[0] if (i * 480) // WIN not in seams]
        f_ref = np.median(mr[:, 0])
        f_dev_ppm = np.max(np.abs(mt[:, 0] / f_ref - 1)) * 1e6
        p5, p50 = np.percentile(mt[:, 1], [5, 50])
        r50 = np.median(mr[:, 1])
        level = 20 * np.log10(med * np.sqrt(2) + 1e-12)
        ref_level = 20 * np.log10(np.median(np.sqrt(np.mean(
            ref[c, : ref.shape[1] // 480 * 480].reshape(-1, 480) ** 2, axis=1))) * np.sqrt(2) + 1e-12)
        if nm in expect:
            got = level - ref_level
            good_lvl = abs(got - expect[nm]) < 0.5
            ok &= good_lvl
            print(f"  [{'OK ' if good_lvl else 'BAD'}] {nm:3s} level change {got:+6.2f} dB (expected {expect[nm]:+.2f})")
        if r50 < 20:
            print(f"  [n/a] {nm:3s}: reference is not a clean tone (ref SINAD {r50:.1f} dB); "
                  f"pipeline SINAD p50 {p50:.1f} dB, level {level:6.1f} dBFS pk")
            continue
        # pass: no dropouts, median SINAD within 5 dB of the reference decode,
        # tone frequency within 100 ppm in every 0.25 s window
        good = len(low) == 0 and p50 > r50 - 5 and f_dev_ppm < 100
        ok &= good
        if low and c == 0:
            print("    10 ms windows below -3 dB at t =", ", ".join(f"{a.skip_s + i * 0.01:.2f}s" for i in low[:10]))
        print(f"  [{'OK ' if good else 'BAD'}] {nm:3s}: tone {np.median(mt[:, 0]):8.3f} Hz (ref {f_ref:8.3f}, worst window "
              f"{f_dev_ppm:5.1f} ppm), SINAD p5/p50 {p5:5.1f}/{p50:5.1f} dB (ref p50 {r50:5.1f}), "
              f"level {level:6.1f} dBFS pk, 10 ms dropouts {len(low)}")
    print("TAP", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()

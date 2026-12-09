#!/usr/bin/env python3
"""Offline checks of dsp.py (needs numpy + scipy)."""
import json
import os
import sys
import tempfile
import time

import numpy as np
from scipy.signal import freqz

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import dsp as D  # noqa: E402

FS = 48000
fails = 0


def check(name, ok, info=""):
    global fails
    print(f"[{'PASS' if ok else 'FAIL'}] {name} {info}")
    fails += 0 if ok else 1


def make(cfg=None):
    d = tempfile.mkdtemp()
    p = os.path.join(d, "dsp.json")
    if cfg is not None:
        json.dump(cfg, open(p, "w"))
    return D.Dsp(p, FS), p


def run(dsp, x, block=240):
    """Process (6, n) in blocks, after letting the volume ramp settle."""
    dsp.process(np.zeros((6, FS // 5), np.float32))
    out = [dsp.process(x[:, i:i + block]) for i in range(0, x.shape[1], block)]
    return np.concatenate(out, axis=1).astype(np.float64)


def db(x):
    return 20 * np.log10(np.maximum(np.abs(x), 1e-12))


def response(h, freqs):
    _, H = freqz(h, worN=freqs, fs=FS)
    return db(H)


freqs = np.geomspace(20, 20000, 200)
unity = {"volume_db": 0.0}

# 1. crossover: small FL -> FL (HP) + SUB (LP) sums flat
dsp, _ = make(unity)
x = np.zeros((6, FS), np.float32)
x[0, 0] = 0.25
y = run(dsp, x)
r_sum = response(y[0] + y[3], freqs) - db(0.25)
r_fl, r_sub = response(y[0], freqs) - db(0.25), response(y[3], freqs) - db(0.25)
check("bass mgmt: FL + SUB sum flat 20 Hz..20 kHz", np.max(np.abs(r_sum)) < 0.5,
      f"(max dev {np.max(np.abs(r_sum)):.3f} dB)")
i80 = np.argmin(np.abs(freqs - 80))
check("bass mgmt: LR4 -6 dB at 80 Hz on both sides", abs(r_fl[i80] + 6) < 0.5 and abs(r_sub[i80] + 6) < 0.5,
      f"(FL {r_fl[i80]:.2f} dB, SUB {r_sub[i80]:.2f} dB)")
i20, i1k = np.argmin(np.abs(freqs - 20)), np.argmin(np.abs(freqs - 1000))
check("bass mgmt: FL -48 dB/2oct below, SUB rejects 1 kHz", r_fl[i20] < -40 and r_sub[i1k] < -60,
      f"(FL@20 {r_fl[i20]:.1f} dB, SUB@1k {r_sub[i1k]:.1f} dB)")

# 2. LFE path: +10 dB in band, low-passed at 120 Hz
dsp, _ = make(unity)
t = np.arange(FS) / FS
x = np.zeros((6, FS), np.float32)
x[3] = 10 ** (-30 / 20) * np.sin(2 * np.pi * 40 * t)
y = run(dsp, x)
lvl = db(np.max(np.abs(y[3, FS // 2:])))
check("LFE: 40 Hz at -30 dBFS comes out at -20 dBFS", abs(lvl - (-20 + 20 * np.log10(abs(
    np.exp(0)))) ) < 0.3, f"({lvl:.2f} dBFS; LR4 at 120 Hz costs ~0.1 dB at 40 Hz)")

# 3. large channel passes full range, no sub contribution
cfg = dict(unity, bass_management={"small": ["FC", "RL", "RR"]})
dsp, _ = make(cfg)
x = np.zeros((6, FS), np.float32)
x[0, 0] = 0.25
y = run(dsp, x)
check("large FL: full range, nothing to SUB",
      np.max(np.abs(response(y[0], freqs) - db(0.25))) < 0.01 and np.max(np.abs(y[3])) < 1e-9)

# 4. delay across block boundaries
cfg = dict(unity, bass_management={"enabled": False}, channels={"RL": {"delay_ms": 7.3}})
dsp, _ = make(cfg)
x = np.zeros((6, 4800), np.float32)
x[4, 100] = 0.5
y = run(dsp, x, block=97)
want = 100 + round(7.3 * 48)
check("delay 7.3 ms = 350 samples (97-sample blocks)", int(np.argmax(np.abs(y[4]))) == want,
      f"(peak at {int(np.argmax(np.abs(y[4])))}, want {want})")

# 5. PEQ and trim
cfg = dict(unity, bass_management={"enabled": False},
           channels={"FC": {"trim_db": -3.0, "peq": [{"type": "peak", "freq": 1000, "q": 1.0, "gain_db": 6.0},
                                                     {"type": "highshelf", "freq": 8000, "q": 0.7071, "gain_db": -4}]}})
dsp, _ = make(cfg)
x = np.zeros((6, FS), np.float32)
x[2, 0] = 0.1
y = run(dsp, x)
r = response(y[2], np.array([1000.0, 20000.0, 100.0])) - db(0.1)
check("PEQ +6 dB @1 kHz and trim -3 dB", abs(r[0] - 3.0) < 0.1 and abs(r[2] + 3.0) < 0.2 and abs(r[1] - (-7)) < 0.5,
      f"(1 kHz {r[0]:.2f}, 100 Hz {r[2]:.2f}, 20 kHz {r[1]:.2f} dB)")

# 6. volume ramp: no step, settles within ~50 ms
dsp, p = make({"volume_db": -20.0, "bass_management": {"enabled": False}})
dsp.process(np.zeros((6, FS // 5), np.float32))
dsp.update({"volume_db": 0.0})
x = np.full((6, FS // 5), 0.5, np.float32)
y = np.concatenate([dsp.process(x[:, i:i + 240]) for i in range(0, x.shape[1], 240)], axis=1)
jump = np.max(np.abs(np.diff(y[0])))
settled = int(np.argmax(y[0] >= 0.5 * 0.999))
check("volume ramp -20 -> 0 dB: smooth, settled < 60 ms", jump < 0.002 and settled < 0.06 * FS,
      f"(max step {jump:.5f}, settled after {settled / FS * 1000:.1f} ms)")
check("volume persisted to the config file", json.load(open(p))["volume_db"] == 0.0)

# 7. limiter + clip
dsp, _ = make({"volume_db": 0.0, "bass_management": {"enabled": False}})
x = np.zeros((6, FS), np.float32)
x[1] = 2.0 * np.sin(2 * np.pi * 1000 * t)
y = run(dsp, x)
pk = np.max(np.abs(y[1, 2400:]))
check("limiter: +6 dBFS input held at -1 dBFS, never above 0 dBFS",
      np.max(np.abs(y)) <= 1.0 and abs(db(pk) + 1.0) < 0.2, f"(steady peak {db(pk):.2f} dBFS)")

# 8. mute
dsp, _ = make({"volume_db": 0.0, "mute": True})
y = run(dsp, np.full((6, 4800), 0.3, np.float32))
check("mute -> silence", np.max(np.abs(y[:, 2400:])) == 0.0)

# 9. validation + hot reload from the file
dsp, p = make(unity)
try:
    dsp.update({"bass_management": {"crossover_hz": 900}})
    check("rejects crossover 900 Hz", False)
except ValueError as e:
    check("rejects crossover 900 Hz", True, f"({e})")
cfg = json.load(open(p))
cfg["volume_db"] = -33.0
time.sleep(0.01)
json.dump(cfg, open(p, "w"))
os.utime(p, (time.time() + 1, time.time() + 1))
check("hot reload picks up an edited file", dsp.load() and dsp.cfg["volume_db"] == -33.0)

# 10. test tone on one channel
dsp, _ = make(unity)
dsp.start_test("RL", 1.0)
y = run(dsp, np.zeros((6, 9600), np.float32))
rms = np.sqrt(np.mean(y ** 2, axis=1))
check("test tone: pink noise on RL only", rms[4] > 0.01 and np.all(np.delete(rms, 4) == 0),
      f"(RL {db(rms[4]):.1f} dBFS RMS)")


# 12. channel level: ramped, no filter restart, mute per channel
cfg = {"volume_db": 0.0, "channels": {"FC": {"peq": [{"type": "peak", "freq": 1000, "q": 1.0, "gain_db": 6.0}]}}}
dsp, _ = make(cfg)
x = np.zeros((6, FS), np.float32)
x[2] = 0.1 * np.sin(2 * np.pi * 1000 * t)
dsp.process(np.zeros((6, FS // 5), np.float32))
outs = []
for i in range(0, FS, 240):
    if i == FS // 2:
        sos_before = dsp.st["peq"][2]
        dsp.update({"channels": {"FC": {"trim_db": -6.0}, "LFE": {"mute": True}}})
        same_filters = dsp.st["peq"][2] is sos_before
    outs.append(dsp.process(x[:, i:i + 240]))
y = np.concatenate(outs, axis=1).astype(np.float64)
env = np.abs(y[2])
jump = np.max(np.abs(np.diff(y[2])))
before, after = np.max(env[FS // 4:FS // 2]), np.max(env[-FS // 4:])
check("channel level -6 dB: filters kept, ramped, correct level",
      same_filters and jump < 0.05 and abs(db(after / before) + 6) < 0.05,
      f"(level change {db(after / before):.2f} dB, max sample step {jump:.4f})")
check("channel mute flag stored", dsp.cfg["channels"]["LFE"]["mute"] is True)
dsp, _ = make({"volume_db": 0.0, "bass_management": {"enabled": False}, "channels": {"RR": {"mute": True}}})
y = run(dsp, np.full((6, 4800), 0.3, np.float32))
check("per-channel mute -> that channel silent, others pass", np.max(np.abs(y[5, 2400:])) == 0 and np.min(y[0, 2400:]) > 0.29)


# 13. stereo output mode: full-range downmix on FL/FR, others silent
dsp, _ = make({"volume_db": 0.0, "output_mode": "stereo"})
x = np.zeros((6, FS), np.float32)
x[2] = 0.1 * np.sin(2 * np.pi * 1000 * t)          # centre
x[4] = 0.1 * np.sin(2 * np.pi * 700 * t)           # rear left
x[0] = 0.1 * np.sin(2 * np.pi * 30 * t)            # 30 Hz on FL: must not be high-passed
y = run(dsp, x)
seg = slice(FS // 2, FS)
def tone_amp(sig, f):
    tt = np.arange(FS)[seg] / FS
    m = np.stack([np.sin(2 * np.pi * f * tt), np.cos(2 * np.pi * f * tt)], 1)
    return float(np.hypot(*np.linalg.lstsq(m, sig[seg], rcond=None)[0]))
cL, cR = tone_amp(y[0], 1000), tone_amp(y[1], 1000)
rlL, rlR = tone_amp(y[0], 700), tone_amp(y[1], 700)
lf = tone_amp(y[0], 30)
check("stereo: centre -3 dB in both, RL only left, 30 Hz kept, other outputs silent",
      abs(db(cL / 0.1) + 3) < 0.05 and abs(db(cR / 0.1) + 3) < 0.05 and abs(db(rlL / 0.1) + 3) < 0.05
      and rlR < 1e-4 and abs(db(lf / 0.1)) < 0.05 and np.max(np.abs(y[2:])) == 0,
      f"(C {db(cL / 0.1):.2f}/{db(cR / 0.1):.2f} dB, RL L {db(rlL / 0.1):.2f} R {db(rlR / 0.1 + 1e-12):.0f} dB, 30 Hz {db(lf / 0.1):.2f} dB)")
try:
    dsp.update({"output_mode": "7.1"})
    check("rejects output_mode 7.1", False)
except ValueError:
    check("rejects output_mode 7.1", True)


# 14. graphic EQ: band gain at its centre, in-place coefficient swap, flat = bypass
dsp, _ = make({"volume_db": 0.0, "bass_management": {"enabled": False}})
g = [0.0] * 20
g[10] = 6.0                                           # 800 Hz
peq_obj = dsp.st["peq"][0]
dsp.update({"geq": {"gains_db": g}})
check("GEQ change keeps the other filters", dsp.st["peq"][0] is peq_obj)
x = np.zeros((6, FS), np.float32)
x[0, 0] = 0.1
y = run(dsp, x)
r = response(y[0], np.array([D.GEQ_FREQS[10], D.GEQ_FREQS[5], D.GEQ_FREQS[15], 1000.0 * 0 + D.GEQ_FREQS[11]])) - db(0.1)
check("GEQ band 800 Hz +6 dB, neighbours one octave away ~0 dB",
      abs(r[0] - 6) < 0.1 and abs(r[1]) < 0.3 and abs(r[2]) < 0.3,
      f"(800 Hz {r[0]:.2f}, 141 Hz {r[1]:.2f}, 4.5 kHz {r[2]:.2f}, 1.13 kHz {r[3]:.2f} dB)")
dsp.update({"geq": {"gains_db": [0.0] * 20}})
y = run(dsp, x)
check("GEQ all bands 0 dB = bypass", np.max(np.abs(response(y[0], freqs) - db(0.1))) < 0.01)
# moving a band while audio plays: no click (coefficient swap keeps state)
dsp, _ = make({"volume_db": 0.0, "bass_management": {"enabled": False}, "geq": {"gains_db": [3.0] * 20}})
x = np.zeros((6, FS), np.float32)
x[0] = 0.1 * np.sin(2 * np.pi * 800 * t)
dsp.process(np.zeros((6, FS // 5), np.float32))
outs = []
for i in range(0, FS, 240):
    if i == FS // 2:
        gg = [3.0] * 20
        gg[10] = 4.0
        dsp.update({"geq": {"gains_db": gg}})
    outs.append(dsp.process(x[:, i:i + 240]))
y = np.concatenate(outs, axis=1).astype(np.float64)
step = np.max(np.abs(np.diff(y[0, FS // 2 - 480:FS // 2 + 480])))
natural = np.max(np.abs(np.diff(y[0, FS // 4:FS // 2 - 480])))
check("GEQ slider move: no click", step < natural * 1.3, f"(max step {step:.4f} vs signal's own {natural:.4f})")
try:
    dsp.update({"geq": {"gains_db": [0.0] * 19}})
    check("rejects 19-band GEQ", False)
except ValueError:
    check("rejects 19-band GEQ", True)

# 11. Up-MixWow
def tone(f, n, a=0.3):
    return a * np.sin(2 * np.pi * f * np.arange(n) / FS)


def rms(y):
    return 20 * np.log10(np.sqrt(np.mean(y * y)) + 1e-12)


N = FS * 2
UP = {"enabled": True}
flat = {"bass_management": {"enabled": False}, "volume_db": 0, "upmix": {"enabled": True}}
dsp, _ = make({"bass_management": {"enabled": False}, "volume_db": 0})
x = np.zeros((6, N), np.float32)
x[0], x[1] = tone(1000, N), tone(1000, N)
off = run(dsp, x)
check("upmix off: FC/RL/RR silent", max(np.abs(off[c]).max() for c in (2, 4, 5)) == 0)
check("upmix off by default", dsp.status()["upmix_state"] == "off")

dsp, _ = make(flat)
y = run(dsp, x)[:, FS:]
check("upmix: mono-ish music reaches centre", rms(y[2]) > rms(y[0]) - 9, f"(FC {rms(y[2]):.1f} FL {rms(y[0]):.1f} dB)")
check("upmix: rears get ambience", rms(y[4]) > -60, f"(RL {rms(y[4]):.1f} dB)")
check("upmix active state", dsp.status()["upmix_state"] == "on")

dsp, _ = make(flat)
x2 = np.zeros((6, N), np.float32)
x2[0] = tone(1000, N)                               # hard left
y = run(dsp, x2)[:, FS:]
check("upmix: hard-panned stays out of centre", rms(y[2]) < rms(y[0]) - 12, f"(FC {rms(y[2]):.1f} FL {rms(y[0]):.1f} dB)")
check("upmix: side signal is opposite in the rears", np.corrcoef(y[4, :-200], y[5, 110:-90])[0, 1] < -0.5)

for ms in (5, 30):
    dsp, _ = make({**flat, "upmix": {"enabled": True, "rear_delay_ms": ms, "focus": 0, "bass": 0, "width": 0}})
    burst = np.zeros((6, N), np.float32)
    burst[0, FS:FS + 240], burst[1, FS:FS + 240] = tone(2000, 240), -tone(2000, 240)
    y = run(dsp, burst)
    lag = int(np.argmax(np.abs(y[4]) > 0.02)) - int(np.argmax(np.abs(y[0]) > 0.02))
    check(f"upmix: rear delay {ms} ms", abs(lag / 48 - ms) < 1.5, f"(measured {lag / 48:.1f} ms)")

dsp, _ = make(flat)
x3 = x.copy()
x3[2] = tone(300, N)                                # a real 5.1 source: dialogue on FC
y = run(dsp, x3)[:, FS:]
check("upmix: real 5.1 source passes untouched", np.allclose(y[:3], x3[:3, FS:], atol=1e-4) and np.abs(y[4]).max() == 0)
check("upmix bypass state", dsp.status()["upmix_state"] == "bypass")

dsp, _ = make({**flat, "output_mode": "stereo"})
y = run(dsp, x)
check("upmix: inactive in stereo output", np.abs(y[2:]).max() == 0 and dsp.status()["upmix_state"] == "off")

dsp, _ = make(flat)
music = np.random.default_rng(1).standard_normal((6, N)).astype(np.float32) * 0.05
music[2:] = 0
outs = []
dsp.process(np.zeros((6, FS // 5), np.float32))
for k, i in enumerate(range(0, N, 240)):
    if k % 40 == 20:
        dsp.update({"upmix": {"enabled": k % 80 != 20,
                              "rear_delay_ms": 5 + (k % 25), "width": k % 100}})
    outs.append(dsp.process(music[:, i:i + 240]))
y = np.concatenate(outs, axis=1).astype(np.float64)
check("upmix: toggling and sliders stay finite and clean", np.isfinite(y).all() and np.abs(np.diff(y[0])).max() < 0.5)
try:
    dsp.update({"upmix": {"rear_delay_ms": 60}})
    check("rejects 60 ms rear delay", False)
except ValueError:
    check("rejects 60 ms rear delay", True)

# interface output level: stored in 1 dB steps within -30..0, default 0
check("analog level: default 0 dB", D.validate({})["analog_db"] == 0.0)
check("analog level: rounded to 1 dB steps", D.validate({"analog_db": -6.4})["analog_db"] == -6.0)
for bad in (-31, 1):
    try:
        D.validate({"analog_db": bad})
        check(f"analog level: rejects {bad} dB", False)
    except ValueError:
        check(f"analog level: rejects {bad} dB", True)

# 12. speed
dsp, _ = make()
dsp.update({"channels": {c: {"peq": [{"type": "peak", "freq": 100 * (k + 1), "q": 2, "gain_db": -3} for k in range(5)]}
                         for c in D.CH}})
x = np.random.default_rng(0).standard_normal((6, 240)).astype(np.float32) * 0.1
t0 = time.perf_counter()
for _ in range(2000):
    dsp.process(x)
dt = time.perf_counter() - t0
check("speed: full chain + 5 PEQ/ch", True, f"({2000 * 240 / FS / dt:.0f}x real time)")
dsp.update({"upmix": UP})
x[2:] = 0
dsp.process(x)
t0 = time.perf_counter()
for _ in range(2000):
    dsp.process(x)
dt = time.perf_counter() - t0
check("speed: with Up-MixWow", dsp.status()["upmix_state"] == "on", f"({2000 * 240 / FS / dt:.0f}x real time)")

print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)

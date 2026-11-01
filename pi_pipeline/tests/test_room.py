#!/usr/bin/env python3
"""Offline checks of room.py against a simulated room (needs numpy + scipy)."""
import copy
import json
import os
import sys
import tempfile

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import dsp as D  # noqa: E402
import room as R  # noqa: E402

fails = 0
F = np.array(D.GEQ_FREQS)
N = len(F)


def check(name, ok, info=""):
    global fails
    print(f"[{'PASS' if ok else 'FAIL'}] {name} {info}")
    fails += 0 if ok else 1


def config(gains=None, enabled=True):
    cfg = D.validate({"bass_management": {"crossover_hz": 130}})
    if gains:
        cfg["geq"]["gains_db"] = list(gains)
    cfg["geq"]["enabled"] = enabled
    return cfg


def room_shape():
    """A room mode at 160 Hz, a treble slope and a dip at 400 Hz."""
    return (6 * np.exp(-(np.log2(F / 160) / 0.5) ** 2) - 3 * np.exp(-(np.log2(F / 400) / 0.5) ** 2)
            - 1.0 * np.maximum(0, np.log2(F / 3000)))


def measure(offsets, floor=-90.0, shape=None):
    s = room_shape() if shape is None else shape
    out = {}
    for c, off in offsets.items():
        hi = np.where(F >= 130, s, -30.0)                      # mains: low end does not matter
        lo = np.where(F < 200, s, -30.0)                       # sub: rolls off above its range
        out[c] = list(-40 + off + (lo if c == "LFE" else hi))
    return out, [floor] * N


LEVELS = {"FL": 0, "FR": 0, "FC": 3, "LFE": -4, "RL": -5, "RR": -6}
meas, floor = measure(LEVELS)
r = R.correct(meas, floor, config())
tr = r["trims_after"]
check("mains matched to the fronts", abs(tr["FC"] + 3) < 0.6 and abs(tr["RL"] - 5) < 0.6 and abs(tr["RR"] - 6) < 0.1, str(tr))
check("fronts stay", tr["FL"] == 0 and tr["FR"] == 0)
check("sub raised, but only by the small limit", tr["LFE"] == R.SUB_RAISE, f"(LFE {tr['LFE']:+.1f} dB)")

g = np.array(r["gains_after"])
at = lambda f: int(np.argmin(np.abs(F - f)))
check("room peak is cut", g[at(160)] < -3, f"(160 Hz {g[at(160)]:+.1f} dB)")
check("dip gets a small boost only", 0 < g[at(400)] <= R.MAX_BOOST, f"(400 Hz {g[at(400)]:+.1f} dB)")
err = np.array([a - t for a, t, u in zip(r["after"], r["target"], r["used"]) if u])
before = np.array([a - t for a, t, u in zip(r["curve"], r["target"], r["used"]) if u])
check("error shrinks", np.ptp(err) < np.ptp(before) * 0.6, f"(spread {np.ptp(before):.1f} -> {np.ptp(err):.1f} dB)")
outside = [i for i in range(N) if not (R.F_MIN <= F[i] <= R.F_MAX)]
check("nothing changes outside the trusted range", all(g[i] == 0 for i in outside), f"({len(outside)} bands)")
check("whole half dB steps", all(float(v * 2).is_integer() for v in g))
low = measure({"FL": 0, "FR": 0, "LFE": 0}, shape=np.where(F < 100, -15.0, 0.0))
r_low = R.correct(low[0], low[1], config())
check("a bass rolled off by the mic is not chased", max(r_low["gains_after"][:4]) <= R.LOW_BOOST and r_low["trims_after"]["LFE"] <= R.SUB_RAISE,
      f"(bands {r_low['gains_after'][:4]}, LFE {r_low['trims_after']['LFE']:+.1f})")

hand = [7.5, 8.5, 5.5, 1.0, 0.0, 0.5, -0.5, -1.0, -1.0, 0.0, 1.0, 2.5, 2.0, 0.5, 0.5, 1.5, 0.5, 1.5, 1.5, 2.0]
r2 = R.correct(meas, floor, config(hand))
check("hand tuning below the range is kept", r2["gains_after"][:2] == hand[:2] and r2["gains_after"][-3:] == hand[-3:])
check("correction limited", all(g2 <= max(h, R.GAIN_LIMIT) for g2, h in zip(r2["gains_after"], hand)))
check("correction adds to the gains in force", r2["gains_after"][at(160)] < hand[at(160)])
r3 = R.correct(meas, floor, config(hand, enabled=False))
check("disabled EQ counts as flat", r3["gains_before"] == [0.0] * N)

flat, fl = measure({c: 0 for c in R.CH}, shape=np.array([R.target_db(f) for f in F]))
flat = {c: [v + 0.0 for v in vals] for c, vals in flat.items()}
r4 = R.correct(flat, fl, config())
check("a room on target needs next to nothing", max(abs(v) for v in r4["gains_after"]) <= 0.5, f"(max {max(abs(v) for v in r4['gains_after'])})")

loud = [-60.0] * N
loud[at(1000)] = -20
for i in (at(800), at(1100)):
    loud[i] = -20
r5 = R.correct(meas, loud, config())
check("bands under the room noise stay", r5["gains_after"][at(1000)] == 0 and any("소음" in w for w in r5["warnings"]), str(r5["warnings"]))

m2 = copy.deepcopy(meas)
m2["RL"] = [-120.0] * N
r6 = R.correct(m2, [-80.0] * N, config())
check("a dead channel is left out, with a warning", r6["trims_after"]["RL"] == 0 and any("RL" in w for w in r6["warnings"]))
try:
    R.correct(meas, [-10.0] * N, config())
    check("all noise: refused", False)
except ValueError as e:
    check("all noise: refused", True, f"({e})")
try:
    R.correct({"XX": [0.0] * N}, floor, config())
    check("unknown channel refused", False)
except ValueError:
    check("unknown channel refused", True)

p = os.path.join(tempfile.mkdtemp(), "dsp.json")
json.dump({"geq": {"gains_db": hand}, "channels": {"FC": {"trim_db": 2}}}, open(p, "w"))
d = D.Dsp(p, 48000)
r7 = R.correct(meas, floor, d.cfg)
R.apply(d, r7["gains_after"], r7["trims_after"])
check("apply stores the proposal", d.cfg["geq"]["gains_db"] == r7["gains_after"] and d.cfg["channels"]["RR"]["trim_db"] == r7["trims_after"]["RR"])
R.undo(d)
check("undo restores EQ and trims", d.cfg["geq"]["gains_db"] == hand and d.cfg["channels"]["FC"]["trim_db"] == 2 and d.cfg["channels"]["RR"]["trim_db"] == 0)
try:
    R.undo(d)
    check("second undo refused", False)
except ValueError:
    check("second undo refused", True)

# polarity and arrival time, on a recording synthesised from the same sequence
from scipy.signal import fftconvolve  # noqa: E402


def simulate(arrival_ms, flip=(), ppm=0.0, rate=48000, noise=2e-4, gain=None, delays=None, late=1.0):
    """Renders the sequence as a phone would hear it: a path delay per speaker, one wall
    reflection, a band-limiting speaker, the phone's clock off by ppm, room noise."""
    fs = 48000
    slots, length = R.sequence(fs)
    n = int((length / fs + late) * rate)
    rec = np.zeros(n)
    t0 = 0.31                                     # start of recording to start of playback
    rng = np.random.default_rng(1)
    for start, ci, s in slots:
        c = D.CH[ci]
        if gain and gain.get(c, 1.0) == 0:
            continue
        ms = arrival_ms[c] + (delays or {}).get(c, 0.0)
        at = (t0 + start / fs + ms / 1000) * (1 + ppm * 1e-6) * rate
        s2 = R.LEVEL * R.sweep(rate, *(R.SUB_BAND if c == "LFE" else R.MAIN_BAND))
        h = np.zeros(int(0.03 * rate))
        h[0], h[int(0.0173 * rate)] = 1.0, 0.45   # direct sound and a wall
        wet = fftconvolve(s2, h)
        wet *= (-1 if c in flip else 1) * (gain or {}).get(c, 1.0)
        i = int(round(at))
        rec[i:i + len(wet)] += wet[: max(0, n - i)]
    return rec + noise * rng.standard_normal(n)


CFG = config()
PATH = {"FL": 3.0, "FR": 3.4, "FC": 2.2, "LFE": 4.0, "RL": 1.1, "RR": 6.5}

a = R.align(simulate(PATH), 48000, CFG)
ch = a["channels"]
ok = all(abs(ch[c]["ms"] - (PATH[c] - PATH["FL"])) < 0.1 for c in R.CH if c != "LFE")
check("arrival times found", ok, str({c: ch[c]["ms"] for c in R.CH}))
check("no polarity alarm", all(ch[c].get("polarity", 1) == 1 and ch[c].get("sure", True) for c in R.CH))
check("sub arrival found too", abs(ch["LFE"]["ms"] - 1.0) < 1.0, f"({ch['LFE']['ms']} ms)")
late = max(PATH[c] for c in R.CH if c != "LFE")
want = {c: late - PATH[c] for c in R.CH if c != "LFE"}
check("delays line the mains up with the latest", all(abs(a["delays_after"][c] - want[c]) < 0.15 for c in want), str(a["delays_after"]))
check("reported in cm", abs(ch["RR"]["cm"] - 120) < 5, f"(RR {ch['RR']['cm']} cm)")

a = R.align(simulate(PATH, flip=("RR",)), 48000, CFG)
check("flipped speaker found", a["channels"]["RR"]["polarity"] == -1 and a["channels"]["RR"]["sure"]
      and all(a["channels"][c]["polarity"] == 1 for c in ("FR", "FC", "RL")) and any("RR" in w and "반대" in w for w in a["warnings"]), str(a["warnings"]))

check("flip proposed for that speaker only", a["inverts_after"] == {**a["inverts_before"], "RR": True}, str(a["inverts_after"]))

a = R.align(simulate(PATH, flip=("FL",)), 48000, CFG)
check("FL itself flipped: the majority wins", a["channels"]["FL"]["polarity"] == -1 and a["channels"]["FR"]["polarity"] == 1
      and a["inverts_after"]["FL"] and not a["inverts_after"]["FR"], str(a["warnings"]))
a = R.align(simulate(PATH, flip=("FL", "FR", "FC", "RL", "RR", "LFE")), 48000, CFG)
check("everything flipped together is no fault", not any(a["inverts_after"].values()) and not a["warnings"], str(a["warnings"]))
fcfg = copy.deepcopy(CFG)
fcfg["channels"]["RR"]["invert"] = True
a = R.align(simulate(PATH, flip=("RR",)), 48000, fcfg)
check("an inverted channel that measures wrong is switched back", a["inverts_after"]["RR"] is False)

a = R.align(simulate(PATH, ppm=120), 48000, CFG)
check("phone clock 120 ppm off: corrected", abs(a["clock_ppm"] - 120) < 15 and abs(a["channels"]["RR"]["ms"] - 3.5) < 0.1,
      f"(found {a['clock_ppm']} ppm, RR {a['channels']['RR']['ms']} ms)")

a = R.align(simulate(PATH, rate=44100), 44100, CFG)
check("44.1 kHz phone", abs(a["channels"]["RR"]["ms"] - 3.5) < 0.1, f"(RR {a['channels']['RR']['ms']} ms)")

same = {c: 3.0 for c in R.CH}
a = R.align(simulate(same), 48000, CFG)
check("aligned room: nothing proposed", a["aligned"] and all(a["delays_after"][c] == 0 for c in R.CH), f"(spread {a['spread_ms']} ms)")

base = R.align(simulate(same), 48000, CFG)["sub_phase_deg"]
flip = R.align(simulate(same, flip=("LFE",)), 48000, CFG)
check("flipped sub: phase moves by 180, warns, flip proposed", abs(abs(flip["sub_phase_deg"]) - 180) < 40 and abs(base) < 40
      and any("상쇄" in w for w in flip["warnings"]) and flip["inverts_after"]["LFE"],
      f"({base} -> {flip['sub_phase_deg']} deg)")

dcfg = copy.deepcopy(CFG)
dcfg["channels"]["RR"]["delay_ms"] = 12.0
a = R.align(simulate(PATH, delays={"RR": 12.0}), 48000, dcfg)
check("set delays are included", abs(a["channels"]["RR"]["ms"] - 15.5) < 0.1 and a["delays_after"]["RR"] == 12.0, f"(RR {a['channels']['RR']['ms']} ms)")

a = R.align(simulate(PATH, gain={"RL": 0}), 48000, CFG)
check("silent speaker reported", a["channels"]["RL"] == {"ok": False} and any("RL" in w for w in a["warnings"]))
for name, rec in (("silence", 1e-4 * np.random.default_rng(2).standard_normal(48000 * 9)), ("too short", np.zeros(4800))):
    try:
        R.align(rec, 48000, CFG)
        check(f"{name}: refused", False)
    except ValueError as e:
        check(f"{name}: refused", True, f"({e})")

d = D.Dsp(os.path.join(tempfile.mkdtemp(), "d.json"), 48000)
d.update({"volume_db": 0, "bass_management": {"enabled": False}, "channels": {"RR": {"invert": True}}})
d.process(np.zeros((6, 48000), np.float32))
y = np.concatenate([d.process(np.ones((6, 240), np.float32) * 0.1) for _ in range(40)], axis=1)
check("invert flips the sign of that output only", y[5, -1] < -0.09 and y[4, -1] > 0.09, f"(RR {y[5, -1]:.3f}, RL {y[4, -1]:.3f})")
d.update({"channels": {"RR": {"invert": False}}})
y = np.concatenate([d.process(np.ones((6, 240), np.float32) * 0.1) for _ in range(40)], axis=1)
check("switching polarity ramps through zero", np.abs(np.diff(y[5])).max() < 0.002 and y[5, -1] > 0.09, f"(max step {np.abs(np.diff(y[5])).max():.4f})")
R.apply(d, delays={"FL": 1.0}, inverts={"FR": True})
check("apply: delays and inverts", d.cfg["channels"]["FL"]["delay_ms"] == 1.0 and d.cfg["channels"]["FR"]["invert"])
R.undo(d)
check("undo: delays and inverts", d.cfg["channels"]["FL"]["delay_ms"] == 0 and not d.cfg["channels"]["FR"]["invert"])

d = D.Dsp(os.path.join(tempfile.mkdtemp(), "d.json"), 48000)
d.update({"volume_db": 0, "bass_management": {"enabled": False}})
d.process(np.zeros((6, 9600), np.float32))
slots, length = R.sequence(48000)
d.start_sequence(slots, length)
out = np.concatenate([d.process(np.ones((6, 240), np.float32) * 0.1) for _ in range(length // 240 + 2)], axis=1)
first = [int(np.argmax(np.abs(out[c]) > 1e-3)) for c in range(6)]
check("sequence: frame exact on each channel", first[:3] == [s[0] + 2 for s in slots[:3]] or abs(first[1] - first[0] - 48000) <= 1,
      f"(first frames {first})")
check("sequence replaces the programme, then it returns", d.seq is None and abs(float(out[0, -1]) - 0.1) < 0.02 and np.abs(out[0, :1000]).max() < 1e-6)
d = D.Dsp(os.path.join(tempfile.mkdtemp(), "d.json"), 48000)
rec = np.arange(4, dtype=np.float32)
R.save_last(d, "align", {"error": "x"}, rec)
R.save_last(d, "response", {"result": {"a": 1}})
top = os.path.dirname(d.path)
last = json.load(open(os.path.join(top, "room-last.json")))
check("measurements are kept", last["align"]["error"] == "x" and last["response"]["result"] == {"a": 1} and "time" in last["align"]
      and np.array_equal(np.fromfile(os.path.join(top, "room-last.f32"), dtype=np.float32), rec))
d = D.Dsp(os.path.join(tempfile.mkdtemp(), "d.json"), 48000)
rng = np.random.default_rng(3)
rec = 1e-4 * rng.standard_normal(48000 * 6)
rec[48000:48000 * 5] += 0.03 * rng.standard_normal(48000 * 4)
rec = rec.astype(np.float32)
index = R.save_rec(d, "FL", "RL", 48000.0, rec)
one = index["FL@RL"]
check("recording kept, room and noise told apart", abs(one["noise_db"] + 30.5) < 1 and abs(one["room_db"] + 80) < 1 and len(one["bands_db"]) == N,
      f"(noise {one['noise_db']}, room {one['room_db']})")
R.save_rec(d, "FL", "seat", 48000.0, rec)
check("recordings add up, same pair replaced", set(R.recs(d)) == {"FL@RL", "FL@seat"})
back = np.fromfile(os.path.join(os.path.dirname(d.path), "room-rec", "FL@RL.f32"), dtype=np.float32)
check("raw samples stored", np.array_equal(back, rec))
for ch_, at_ in (("../x", "seat"), ("FL", "../x")):
    try:
        R.save_rec(d, ch_, at_, 48000.0, rec)
        check("bad name refused", False)
    except ValueError:
        check("bad name refused", True)

# per-channel analysis of a recording
import room_report as Q  # noqa: E402
from scipy.signal import lfilter as _lfilter, sosfilt as _sosfilt  # noqa: E402


def pink_room(seconds=6, peaks=(), seed=4, ripple=True):
    """A recording: 1 s of room noise, then pink noise through a broad room shape."""
    fs = 48000
    rng = np.random.default_rng(seed)
    n = fs * seconds
    x = _lfilter(D.PINK_B, D.PINK_A, rng.standard_normal(n)) * 0.2
    if peaks:
        x = _sosfilt(np.array([D.biquad("peak", f, fs, q, g) for f, q, g in peaks]), x)
    if ripple:                                   # a wall: narrow combing, the kind to leave alone
        lag = int(0.0023 * fs)
        x[lag:] += 0.35 * x[:-lag]
    x[: fs] = 0
    x[fs * 5:] = 0
    return (x + 2e-5 * rng.standard_normal(n)).astype(np.float32)


def report_for(recs, cfg=None):
    d = D.Dsp(os.path.join(tempfile.mkdtemp(), "d.json"), 48000)
    d.update(cfg or {"bass_management": {"crossover_hz": 200}})
    for (c, at), r in recs.items():
        R.save_rec(d, c, at, 48000.0, r)
    return d, {x["key"]: x for x in Q.report(d)["recs"]}


SHAPE = [(350, 1.2, 7.0), (2500, 1.0, -5.0)]
d, rep = report_for({("FL", "seat"): pink_room(peaks=SHAPE)})
x = rep["FL@seat"]
fs_ = [f["freq"] for f in x["filters"]]
check("broad room shape found", any(280 <= f <= 440 and p["gain_db"] < 0 for f, p in zip(fs_, x["filters"]))
      and any(2000 <= f <= 3200 and p["gain_db"] > 0 for f, p in zip(fs_, x["filters"])), str([(f["freq"], f["gain_db"], f["q"]) for f in x["filters"]]))
check("flatness improves", x["rms_after"] < x["rms_before"] * 0.7, f"(±{x['rms_before']} -> ±{x['rms_after']})")
check("filters stay broad", all(f["q"] <= Q.Q_MAX for f in x["filters"]) and len(x["filters"]) <= Q.MAX_FILTERS)
check("curve kept at 240 points", len(x["fine"]) == 240 and len(x["smooth"]) == 240)

d, rep = report_for({("FL", "seat"): pink_room()})
check("flat speaker with ripple: nothing much to do", len(rep["FL@seat"]["filters"]) <= 1, str([(f["freq"], f["gain_db"]) for f in rep["FL@seat"]["filters"]]))

d, rep = report_for({("FL", "RL"): pink_room(peaks=SHAPE)})
check("elsewhere than the seat: analysed, not corrected", rep["FL@RL"]["ok"] and not rep["FL@RL"]["filters"] and rep["FL@RL"]["warnings"])
try:
    Q.apply(d, ["FL@RL"])
    check("apply refused away from the seat", False)
except ValueError:
    check("apply refused away from the seat", True)

d, rep = report_for({("LFE", "seat"): pink_room(peaks=[(80, 1.5, 8.0)]), ("FL", "seat"): pink_room(peaks=SHAPE)},
                    {"bass_management": {"crossover_hz": 200},
                     "channels": {"LFE": {"peq": [{"type": "highpass", "freq": 32, "q": 0.7071}], "trim_db": -0.5},
                                  "FC": {"trim_db": 2.0}}})
check("sub is fitted below the crossover", all(f["freq"] <= 180 for f in rep["LFE@seat"]["filters"]) and rep["LFE@seat"]["filters"])
check("mains above it", all(f["freq"] >= 220 for f in rep["FL@seat"]["filters"]))
out, done = Q.apply(d, ["FL@seat", "LFE@seat"])
peq = d.cfg["channels"]["LFE"]["peq"]
check("hand-set high-pass stays, fitted filters added", peq[0]["type"] == "highpass" and all(p.get("auto") for p in peq[1:]) and len(peq) > 1)
check("levels are not touched", d.cfg["channels"]["LFE"]["trim_db"] == -0.5 and d.cfg["channels"]["FC"]["trim_db"] == 2.0 and not d.cfg["mute"], str(done))
check("other channels untouched", d.cfg["channels"]["FR"]["peq"] == [])

first = [p["freq"] for p in d.cfg["channels"]["FL"]["peq"]]
fixed = _sosfilt(np.array([D.biquad("peak", p["freq"], 48000, p["q"], p["gain_db"]) for p in d.cfg["channels"]["FL"]["peq"]]), pink_room(peaks=SHAPE)).astype(np.float32)
R.save_rec(d, "FL", "seat", 48000.0, fixed)
y = {r["key"]: r for r in Q.report(d)["recs"]}["FL@seat"]
check("recorded through the filters: they are taken back out", abs(y["rms_before"] - x["rms_before"]) < 0.5 and y["filters"], f"(±{y['rms_before']}, {len(y['filters'])} filters)")
Q.apply(d, ["FL@seat"])
check("fitting again replaces, not piles up", len(d.cfg["channels"]["FL"]["peq"]) <= Q.MAX_FILTERS)
Q.apply(d, ["LFE@seat"])
R.undo(d)
check("undo restores the filters", len(d.cfg["channels"]["LFE"]["peq"]) > 1 and all("freq" in p for p in d.cfg["channels"]["LFE"]["peq"]))
print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)

"""Clumsy room correction with a phone: the /room page plays pink noise on one speaker at
a time (POST /api/test), measures it with the phone's microphone in the 20 half-octave
bands of the graphic EQ and posts the band levels here. Pink noise has equal power per
band, so the measured curve is the speaker + room response directly.

  correct()  band levels -> proposed channel trims and graphic EQ gains
  apply()    stores them, keeping the previous values for undo()

The graphic EQ is shared by all outputs, so it can only fix what the speakers have in
common: above the crossover the average of the mains, below it the subwoofer. Phone
microphones are uncalibrated and roll off at both ends, hence the narrow range, the
limited boost and the bands that are left alone when the noise did not clear the floor.
"""

import json
import math
import os
import time
from time import sleep  # noqa: F401  (room_report waits around a filter change)

import numpy as np
from scipy.signal import welch

from dsp import CH, GEQ_FREQS

F_MIN, F_MAX = 50.0, 8000.0     # outside this a phone microphone says little about the room
MAX_CUT, MAX_BOOST = -9.0, 4.0  # one pass; a dip is often a null that boosting cannot fill
GAIN_LIMIT = 6.0                # no band is pushed above this by the correction
# phone microphones read low in the bass, so raising it on their word would only load the woofer
LOW_F, LOW_BOOST = 100.0, 2.0   # boost limit below LOW_F
SUB_RAISE = 2.0                 # sub trim, one pass; cuts are not limited
SNR_MIN = 10.0                  # dB the test noise must clear the room's own noise by
LEVEL_BAND = (200.0, 4000.0)    # where mains levels are compared
TRIM_MIN, TRIM_MAX = -12.0, 6.0
SMOOTH = (0.25, 0.5, 0.25)      # across neighbouring bands: half octaves are a coarse view anyway


def target_db(f):
    """House curve: +3 dB of bass shelf, flat mids, -0.6 dB/oct above 2 kHz."""
    return 1.5 * (1 - math.tanh(2 * math.log2(f / 120.0))) - 0.6 * max(0.0, math.log2(f / 2000.0))


def _half(x):
    return round(float(x) * 2) / 2


def correct(meas, floor, cfg):
    """meas: {channel: 20 band levels in dB}, floor: 20 band levels of the room without
    test noise, cfg: the DSP config in force during the measurement."""
    freqs = np.array(GEQ_FREQS)
    n = len(freqs)
    unknown = set(meas) - set(CH)
    if unknown or not meas:
        raise ValueError(f"bad channels {sorted(unknown) or 'none'}")
    m = {c: np.array(v, dtype=np.float64) for c, v in meas.items()}
    fl = np.array(floor, dtype=np.float64)
    if len(fl) != n or any(len(v) != n for v in m.values()):
        raise ValueError(f"need {n} band levels")

    good = {c: v - fl >= SNR_MIN for c, v in m.items()}
    in_range = (freqs >= F_MIN) & (freqs <= F_MAX)
    mid = (freqs >= LEVEL_BAND[0]) & (freqs <= LEVEL_BAND[1])
    bm = cfg["bass_management"]
    xo = float(bm["crossover_hz"]) if bm["enabled"] else 0.0
    sub_band = (freqs >= F_MIN) & (freqs < max(xo, 1.0))
    warnings = []

    def level(c, band):
        ok = band & good[c]
        return float(np.mean(m[c][ok])) if ok.sum() >= 3 else None

    mains = {c: level(c, mid) for c in m if c != "LFE"}
    for c in [c for c, v in mains.items() if v is None]:
        warnings.append(f"{c}: 노이즈가 주변 소음에 묻혀 제외했습니다")
        del mains[c]
    if not mains:
        raise ValueError("노이즈가 주변 소음보다 충분히 크지 않습니다. 볼륨을 올려 다시 측정하세요")
    front = [mains[c] for c in ("FL", "FR") if c in mains]
    ref = float(np.mean(front or list(mains.values())))

    old_trim = {c: float(cfg["channels"][c]["trim_db"]) for c in CH}
    new_trim = dict(old_trim)
    for c, v in mains.items():
        new_trim[c] = _half(np.clip(old_trim[c] + ref - v, TRIM_MIN, TRIM_MAX))
    sub = None
    if "LFE" in m and xo:
        sub = level("LFE", sub_band)
        if sub is None:
            warnings.append("LFE: 저역에서 노이즈가 충분히 크지 않아 레벨을 그대로 둡니다")
        else:
            want = ref + float(np.mean([target_db(f) for f in freqs[sub_band]]))
            new_trim["LFE"] = _half(np.clip(old_trim["LFE"] + min(want - sub, SUB_RAISE), TRIM_MIN, TRIM_MAX))

    # the common curve: each speaker as it will be after its trim, power-averaged
    curve = np.full(n, np.nan)
    for i in range(n):
        if xo and freqs[i] < xo:
            use = ["LFE"] if sub is not None and good["LFE"][i] else []
        else:
            use = [c for c in mains if good[c][i]]
        if use:
            p = [10 ** ((m[c][i] + new_trim[c] - old_trim[c]) / 10) for c in use]
            curve[i] = 10 * math.log10(float(np.mean(p)))
    usable = in_range & ~np.isnan(curve)
    if usable.sum() < 6:
        raise ValueError("쓸 수 있는 밴드가 너무 적습니다. 볼륨을 올려 다시 측정하세요")
    target = np.array([target_db(f) for f in freqs])
    ref_band = usable & mid
    offset = float(np.mean((curve - target)[ref_band])) if ref_band.any() else float(np.mean((curve - target)[usable]))
    error = target + offset - curve

    fill = np.where(usable, error, 0.0)
    smooth = fill.copy()
    for i in range(n):
        if usable[i]:
            near = [(j, w) for j, w in zip((i - 1, i, i + 1), SMOOTH)
                    if 0 <= j < n and usable[j] and (freqs[j] < xo) == (freqs[i] < xo)]
            smooth[i] = sum(fill[j] * w for j, w in near) / sum(w for _, w in near)

    geq = cfg["geq"]
    old_gain = [float(g) for g in geq["gains_db"]] if geq["enabled"] else [0.0] * n
    new_gain = list(old_gain)
    for i in range(n):
        if usable[i]:
            boost = LOW_BOOST if freqs[i] < LOW_F else MAX_BOOST
            g = old_gain[i] + float(np.clip(smooth[i], MAX_CUT, boost))
            new_gain[i] = _half(min(g, max(old_gain[i], GAIN_LIMIT)))
    skipped = [round(float(f)) for f in freqs[in_range & ~usable]]
    if skipped:
        warnings.append(f"소음에 묻힌 밴드는 그대로 둡니다: {skipped} Hz")

    after = curve + np.array(new_gain) - np.array(old_gain)
    show = lambda a: [None if math.isnan(v) else round(float(v - offset), 1) for v in a]
    return {
        "freqs": [round(float(f), 1) for f in freqs],
        "curve": show(curve),
        "after": show(after),
        "target": [round(float(v), 1) for v in target],
        "used": [bool(u) for u in usable],
        "gains_before": old_gain,
        "gains_after": new_gain,
        "trims_before": old_trim,
        "trims_after": new_trim,
        "warnings": warnings,
    }


# --------------------------------------------------------------------------
# recordings made by hand: pink noise on one chosen output, the phone wherever the user
# holds it. Noise starts REC_NOISE_AT into the recording, so its start shows the room alone.

REC_NOISE_AT, REC_NOISE_S = 1.0, 4.0
SEATS = ("seat",) + tuple(CH)


def rec_dir(dsp):
    return os.path.join(os.path.dirname(dsp.path), "room-rec")


def _db(p):
    return round(10 * math.log10(float(p) + 1e-20), 1)


def rec_report(rec, rate):
    """Levels of the noise and of the room before it."""
    rec = np.asarray(rec, dtype=np.float64)
    if len(rec) < int((REC_NOISE_AT + REC_NOISE_S) * rate):
        raise ValueError("녹음이 너무 짧습니다")
    quiet = rec[int(0.1 * rate):int(0.9 * rate)]
    noise = rec[int((REC_NOISE_AT + 1) * rate):int((REC_NOISE_AT + REC_NOISE_S) * rate)]
    f, p = welch(noise, rate, nperseg=16384)
    edges = [(c / 2 ** 0.25, c * 2 ** 0.25) for c in GEQ_FREQS]
    return {
        "noise_db": _db(np.mean(noise ** 2)),
        "room_db": _db(np.mean(quiet ** 2)),
        "peak": round(float(np.abs(rec).max()), 3),
        "bands_db": [_db(np.sum(p[(f >= a) & (f < b)]) * (f[1] - f[0])) for a, b in edges],
    }


def save_rec(dsp, channel, at, rate, rec):
    """The filters in force are noted too: room_report takes them back out when fitting."""
    if channel not in CH or at not in SEATS:
        raise ValueError("bad channel or position")
    report = rec_report(rec, rate)
    os.makedirs(rec_dir(dsp), exist_ok=True)
    rec.tofile(os.path.join(rec_dir(dsp), f"{channel}@{at}.f32"))
    index = recs(dsp)
    index[f"{channel}@{at}"] = {"time": time.strftime("%H:%M:%S"), "channel": channel, "at": at,
                                "rate": rate, "frames": len(rec), "geq": dsp.cfg["geq"]["gains_db"],
                                "auto_peq": [p for p in dsp.cfg["channels"][channel]["peq"] if p.get("auto")], **report}
    with open(os.path.join(rec_dir(dsp), "index.json"), "w") as f:
        json.dump(index, f)
    return index


def recs(dsp):
    try:
        with open(os.path.join(rec_dir(dsp), "index.json")) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_last(dsp, kind, data, rec=None):
    """Keeps the latest measurement of each kind for looking at it later, on the Pi."""
    directory = os.path.dirname(dsp.path)
    path = os.path.join(directory, "room-last.json")
    try:
        with open(path) as f:
            last = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        last = {}
    last[kind] = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), **data}
    with open(path, "w") as f:
        json.dump(last, f, ensure_ascii=False)
    if rec is not None:
        rec.tofile(os.path.join(directory, "room-last.f32"))


def _backup_path(dsp):
    return os.path.join(os.path.dirname(dsp.path), "room-backup.json")


def apply(dsp, gains=None, trims=None, delays=None, inverts=None, peqs=None):
    """Stores a proposal; the settings it replaces are kept for undo()."""
    cfg = dsp.cfg
    old = {"geq": cfg["geq"], "trims": {c: cfg["channels"][c]["trim_db"] for c in CH},
           "delays": {c: cfg["channels"][c]["delay_ms"] for c in CH},
           "inverts": {c: cfg["channels"][c]["invert"] for c in CH},
           "peqs": {c: cfg["channels"][c]["peq"] for c in CH}}
    new = {"channels": {c: {} for c in CH}}
    if gains is not None:
        new["geq"] = {"enabled": True, "gains_db": gains}
    for c in CH:
        if trims and c in trims:
            new["channels"][c]["trim_db"] = float(trims[c])
        if delays and c in delays:
            new["channels"][c]["delay_ms"] = float(delays[c])
        if inverts and c in inverts:
            new["channels"][c]["invert"] = bool(inverts[c])
        if peqs and c in peqs:
            new["channels"][c]["peq"] = peqs[c]
    out = dsp.update(new)
    with open(_backup_path(dsp), "w") as f:
        json.dump(old, f)
    return out


def undo(dsp):
    try:
        with open(_backup_path(dsp)) as f:
            old = json.load(f)
    except FileNotFoundError:
        raise ValueError("되돌릴 값이 없습니다")
    out = dsp.update({"geq": old["geq"], "channels": {c: {"trim_db": old["trims"][c], "delay_ms": old["delays"][c],
                                                          "invert": old["inverts"][c], "peq": old["peqs"][c]}
                                                      for c in CH}})
    os.remove(_backup_path(dsp))
    return out


# --------------------------------------------------------------------------
# polarity and arrival time: the magnitude measurement above cannot see them, so a sweep
# plays on each speaker at frame-exact intervals and the phone records the raw waveform.
# Only differences between slots mean anything. FL plays first and last, which gives the
# rate of the phone's clock against the MAYA's: 100 ppm over the sequence is 20 cm.

SEQ = ("FL", "FR", "FC", "RL", "RR", "LFE", "FL")
SWEEP_S, SLOT_S, LEAD_S = 0.5, 1.0, 0.5
MAIN_BAND, SUB_BAND = (60.0, 8000.0), (30.0, 250.0)
LEVEL = 0.25                    # -12 dBFS before the master volume
SEARCH_S = 0.025                # around the expected time, on top of the set delays: 8 m
SOUND_M_S = 343.0
MIN_SNR = 8.0                   # correlation peak against its median
POLARITY_CONF = 1.3             # largest peak / largest peak of the other sign
ALIGN_TOLERANCE_MS = 0.15


def sweep(fs, f0, f1, seconds=SWEEP_S):
    t = np.arange(int(seconds * fs)) / fs
    k = math.log(f1 / f0)
    s = np.sin(2 * np.pi * f0 * seconds / k * (np.exp(t * k / seconds) - 1))
    fade = int(0.005 * fs)
    s[:fade] *= np.linspace(0.0, 1.0, fade)
    s[-fade:] *= np.linspace(1.0, 0.0, fade)
    return s


def sequence(fs):
    """Slots for Dsp.start_sequence, and the length in frames."""
    main = (LEVEL * sweep(fs, *MAIN_BAND)).astype(np.float64)
    sub = (LEVEL * sweep(fs, *SUB_BAND)).astype(np.float64)
    slots = [(int((LEAD_S + k * SLOT_S) * fs), CH.index(c), sub if c == "LFE" else main) for k, c in enumerate(SEQ)]
    return slots, int((LEAD_S + len(SEQ) * SLOT_S + 0.5) * fs)


def _xcorr(a, b):
    """Correlation of b at every lag into a, for lags 0 .. len(a) - 1."""
    n = 2 ** math.ceil(math.log2(len(a) + len(b)))
    return np.fft.irfft(np.fft.rfft(a, n) * np.conj(np.fft.rfft(b, n)), n)[: len(a)]


def _direct(env, frac=0.5):
    """Index of the direct sound: the first peak near the strongest one (reflections come later)."""
    top = env.max()
    i = int(np.argmax(env >= frac * top))
    j = i
    while j + 1 < len(env) and env[j + 1] >= env[j]:
        j += 1
    return j


def _response(seg, ref, n):
    r, s = np.fft.rfft(ref, n), np.fft.rfft(seg, n)
    return s * np.conj(r) / (np.abs(r) ** 2 + 1e-3 * np.max(np.abs(r) ** 2))


def _polarity(ir, ref_ir, shift):
    c = np.correlate(ir, ref_ir, "full")
    mid = len(c) // 2
    c = c[mid - shift: mid + shift + 1]
    hi, lo = c.max(), -c.min()
    sign = 1 if hi >= lo else -1
    return sign, max(hi, lo) / max(min(hi, lo), 1e-12)


def align(rec, rate, cfg):
    """rec: mono recording of the whole sequence at `rate` Hz. Arrival times are relative to
    FL and include the channel delays in force."""
    rec = np.asarray(rec, dtype=np.float64)
    need = int((len(SEQ) - 1) * SLOT_S * rate + SWEEP_S * rate)
    if len(rec) < need:
        raise ValueError("녹음이 너무 짧습니다")
    main, sub = sweep(rate, *MAIN_BAND), sweep(rate, *SUB_BAND)
    env = np.abs(_xcorr(rec, main))
    if env.max() < MIN_SNR * max(np.median(env), 1e-12):
        raise ValueError("측정 신호를 찾지 못했습니다. 볼륨을 올리고 조용한 곳에서 다시 측정하세요")
    first = _direct(env, 0.3)
    span = (len(SEQ) - 1) * SLOT_S * rate
    slack = int(0.0015 * span)
    a, b = int(first + span - slack), int(first + span + slack)
    if b >= len(env):
        raise ValueError("녹음이 끝까지 되지 않았습니다. 다시 측정하세요")
    last = a + _direct(env[a:b + 1], 0.5)
    if env[last] < 0.3 * env[first]:
        raise ValueError("마지막 기준 신호를 찾지 못했습니다. 다시 측정하세요")
    clock = (last - first) / span
    delays = {c: float(cfg["channels"][c]["delay_ms"]) for c in CH}
    w = int(SEARCH_S * rate)
    rows, irs, peaks = {}, {}, {}
    half = int(0.004 * rate)
    for k, c in enumerate(SEQ[:-1]):
        ref = sub if c == "LFE" else main
        base = first + k * SLOT_S * rate * clock
        centre = base + (delays[c] - delays["FL"]) / 1000 * rate
        lo = int(round(centre)) - w
        hi = min(len(rec), lo + 2 * w + len(ref))
        x = _xcorr(rec[max(lo, 0):hi], ref)[: 2 * w + 1]
        e = np.abs(x)
        if e.max() < MIN_SNR * max(np.median(np.abs(_xcorr(rec, ref))), 1e-12):
            rows[c] = {"ok": False}
            continue
        i = _direct(e)
        rows[c] = {"ok": True, "ms": (max(lo, 0) + i - base) / rate * 1000}
        irs[c] = x[max(0, i - half): i + half + 1]
        peaks[c] = float(e[i])
    if not rows.get("FL", {}).get("ok"):
        raise ValueError("앞 왼쪽 스피커 신호를 찾지 못했습니다")

    warnings = []
    for c, r in rows.items():
        if not r["ok"]:
            warnings.append(f"{c}: 소리를 찾지 못했습니다. 배선과 뮤트를 확인하세요")
        elif c == "FL":
            r.update(polarity=1, sure=True)
        elif c != "LFE":
            sign, conf = _polarity(irs[c], irs["FL"], int(0.0015 * rate))
            r.update(polarity=sign, sure=bool(conf >= POLARITY_CONF))
            if not r["sure"]:
                warnings.append(f"{c}: 극성 판단이 불확실합니다. 다시 측정해 보세요")

    # the phone only shows differences, and FL may be the odd one out: follow the majority
    # (all speakers reversed together would sound the same as none)
    inverts = {c: bool(cfg["channels"][c].get("invert", False)) for c in CH}
    signs = [r["polarity"] for c, r in rows.items() if r["ok"] and r.get("sure")]
    usual = -1 if sum(signs) < 0 else 1
    for c, r in rows.items():
        if r["ok"] and r.get("sure"):
            r["polarity"] *= usual
            if r["polarity"] < 0:
                inverts[c] = not inverts[c]
                warnings.append(f"{c}: 다른 스피커와 극성이 반대입니다. 극성 반전을 적용하거나 스피커 선의 +와 −를 바꾸세요")

    mains = [c for c, r in rows.items() if r["ok"] and c != "LFE"]
    latest = max(rows[c]["ms"] for c in mains)
    proposal = {c: delays[c] for c in CH}
    for c in mains:
        proposal[c] = round(min(50.0, max(0.0, delays[c] + latest - rows[c]["ms"])), 1)
    spread = latest - min(rows[c]["ms"] for c in mains)

    phase = None
    xo = float(cfg["bass_management"]["crossover_hz"])
    if rows.get("LFE", {}).get("ok") and cfg["bass_management"]["enabled"]:
        n = int((SWEEP_S + 0.2) * rate)
        cut = lambda k: rec[int(first + k * SLOT_S * rate * clock):][:n]
        hf, hs = _response(cut(0), main, n), _response(cut(SEQ.index("LFE")), sub, n)
        band = np.abs(np.arange(len(hf)) * rate / n - xo) <= 0.15 * xo
        phase = float(np.degrees(np.angle(np.sum(hs[band] * np.conj(hf[band])))))
        if usual < 0:
            phase = math.degrees(math.remainder(math.radians(phase + 180), 2 * math.pi))
        if abs(phase) > 120:
            inverts["LFE"] = not inverts["LFE"]
            warnings.append(f"서브와 메인이 크로스오버({xo:.0f} Hz)에서 서로 상쇄합니다. 서브 극성 반전을 적용해 보세요")
    for c, r in rows.items():
        if r["ok"]:
            r["ms"] = round(r["ms"], 2)
            r["cm"] = round(r["ms"] / 1000 * SOUND_M_S * 100)
    return {
        "channels": rows,
        "clock_ppm": round((clock - 1) * 1e6, 1),
        "spread_ms": round(spread, 2),
        "aligned": bool(spread <= ALIGN_TOLERANCE_MS),
        "delays_before": delays,
        "delays_after": proposal,
        "inverts_before": {c: bool(cfg["channels"][c].get("invert", False)) for c in CH},
        "inverts_after": inverts,
        "sub_phase_deg": None if phase is None else round(phase),
        "crossover_hz": xo,
        "warnings": warnings,
    }


PAGE = r"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#111">
<title>룸 코렉션</title>
<style>
:root{--bg:#f4f4f6;--card:#fff;--fg:#111;--mut:#667;--acc:#0a7cff;--bad:#d33;--ok:#1a9e55;--line:#ddd}
@media (prefers-color-scheme:dark){:root{--bg:#0d0d10;--card:#1a1a1f;--fg:#eee;--mut:#99a;--line:#333}}
*{box-sizing:border-box}body{margin:0;font:16px/1.5 -apple-system,system-ui,sans-serif;background:var(--bg);color:var(--fg)}
main{max-width:560px;margin:0 auto;padding:16px}
.card{background:var(--card);border-radius:14px;padding:16px;margin-bottom:14px}
h2{font-size:13px;letter-spacing:.06em;text-transform:uppercase;color:var(--mut);margin:0 0 10px}
button{font:inherit;border:0;border-radius:10px;padding:12px;background:var(--line);color:var(--fg);width:100%;margin-top:8px;touch-action:manipulation}
button.pri{background:var(--acc);color:#fff}button:disabled{opacity:.45}
ol{margin:0;padding-left:20px}li{margin-bottom:4px}
.st{font-size:15px;min-height:1.5em;margin-top:8px}.bad{color:var(--bad)}.ok{color:var(--ok)}
.meter{height:10px;border-radius:5px;background:var(--line);overflow:hidden;margin-top:8px}.meter div{height:100%;width:0;background:var(--acc)}
canvas{width:100%;height:220px;display:block}
.lg{font-size:13px;color:var(--mut);display:flex;gap:12px;flex-wrap:wrap;margin-top:6px}.lg i{display:inline-block;width:14px;height:3px;margin-right:4px;vertical-align:middle}
table{width:100%;border-collapse:collapse;font-size:13px;margin-top:10px;font-variant-numeric:tabular-nums}td,th{padding:4px 2px;text-align:right;white-space:nowrap}th:first-child,td:first-child{text-align:left}th{color:var(--mut);font-weight:500}
.sel{display:flex;gap:10px;margin-top:10px}.sel label{flex:1;font-size:13px;color:var(--mut)}
select{display:block;width:100%;margin-top:4px;font:inherit;padding:10px;border-radius:10px;border:1px solid var(--line);background:transparent;color:var(--fg)}
td button{width:auto;margin:0;padding:6px 12px}
.acts{display:flex;gap:6px;justify-content:flex-end}.btn{padding:6px 12px;border-radius:10px;background:var(--line);color:var(--fg);text-decoration:none;font-size:14px}
ul{margin:8px 0 0;padding-left:18px;font-size:14px;color:var(--mut)}a{color:var(--acc)}
</style></head><body><main>
<div class="card"><h2>주파수 응답 보정 (폰 마이크)</h2>
 <ol><li>TV 소리를 일시정지하고 조용하게 합니다.</li>
 <li>평소 듣는 자리에서 폰을 귀 높이로 듭니다. 측정 중에는 폰을 천천히 원을 그리듯 30 cm쯤 움직입니다.</li>
 <li>노이즈가 스피커마다 약 7초씩 나옵니다. 작으면 마스터 볼륨을 조금 올리세요.</li></ol>
 <div class="st" id="sec"></div>
 <button class="pri" id="start">마이크 허용하고 측정 시작</button>
 <div class="meter"><div id="lv"></div></div>
 <div class="st" id="st"></div>
</div>
<div class="card"><h2>스피커 정렬 (극성, 도착 시간, 서브 위상)</h2>
 <div>스피커마다 짧은 스윕이 약 8초 동안 차례로 나옵니다. 폰은 듣는 자리에 <b>움직이지 말고</b> 고정하세요.</div>
 <button class="pri" id="alstart">정렬 측정</button>
 <div class="st" id="alst"></div>
 <div id="alres" hidden><table id="altb"></table>
  <div class="st" id="alsum"></div><ul id="alwarn"></ul>
  <button class="pri" id="alapply">제안 적용 (딜레이, 극성)</button>
  <button id="alundo">이전 값으로 되돌리기</button>
  <div class="st" id="alrs"></div></div>
</div>
<div class="card"><h2>채널별 직접 녹음</h2>
 <div>노이즈를 고른 채널에만 약 4초 틀고 폰으로 녹음합니다. 폰을 원하는 스피커 앞에 대고 녹음하세요.</div>
 <div class="sel"><label>재생 채널<select id="rc"></select></label><label>폰 위치<select id="ra"></select></label></div>
 <button class="pri" id="recbtn">녹음</button>
 <div class="st" id="recst"></div>
 <table id="rectb" hidden></table>
 <a href="/room/report" style="display:block;margin-top:10px">분석 보고서 보기</a>
</div>
<div class="card" id="res" hidden><h2>결과</h2>
 <canvas id="cv" width="1040" height="440"></canvas>
 <div class="lg"><span><i style="background:var(--bad)"></i>측정</span><span><i style="background:var(--ok)"></i>적용 후 예상</span><span><i style="background:var(--mut)"></i>목표</span></div>
 <table id="tr"></table><ul id="warn"></ul>
 <button class="pri" id="apply">적용</button>
 <button id="undo">이전 값으로 되돌리기</button>
 <div class="st" id="rs"></div>
</div>
<a href="#" id="back">컨트롤 화면으로</a>
</main><script>
const CH=["FL","FR","FC","LFE","RL","RR"],NAME={FL:"앞 왼쪽",FR:"앞 오른쪽",FC:"센터",LFE:"서브",RL:"뒤 왼쪽",RR:"뒤 오른쪽"};
const FREQS=[...Array(20).keys()].map(i=>25*2**(i/2)),$=id=>document.getElementById(id);
const SETTLE=2,CAPTURE=4;
let ctx=null,an=null,micsrc=null,fbuf,tbuf,result=null,aligned=null,worklet=false;
const st=(t,c="")=>{$("st").textContent=t;$("st").className="st "+c};
const wait=s=>new Promise(r=>setTimeout(r,s*1000));
async function api(p,b){const r=await fetch(p,b===undefined?{cache:"no-store"}:{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(b)});
 const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);return j}
$("back").href="http://"+location.hostname+":8080/";
if(!window.isSecureContext||!navigator.mediaDevices){$("sec").className="st bad";
 $("sec").textContent="이 주소에서는 브라우저가 마이크를 막습니다. https 주소로 접속하세요.";$("start").disabled=true}
async function openMic(){
 const s=await navigator.mediaDevices.getUserMedia({audio:{echoCancellation:false,noiseSuppression:false,autoGainControl:false}});
 ctx=new (window.AudioContext||window.webkitAudioContext)();await ctx.resume();
 an=ctx.createAnalyser();an.fftSize=32768;an.smoothingTimeConstant=0;
 micsrc=ctx.createMediaStreamSource(s);micsrc.connect(an);
 fbuf=new Float32Array(an.frequencyBinCount);tbuf=new Float32Array(2048);
 const t=s.getAudioTracks()[0].getSettings();
 if(t.echoCancellation||t.noiseSuppression||t.autoGainControl)$("sec").textContent="이 브라우저는 마이크 음성 처리를 끄지 못했습니다. 결과가 부정확할 수 있습니다."}
function bands(power,n){const hz=ctx.sampleRate/an.fftSize;
 return FREQS.map(f=>{let p=0;const a=Math.max(1,Math.round(f/2**.25/hz)),b=Math.min(power.length-1,Math.round(f*2**.25/hz));
  for(let i=a;i<=b;i++)p+=power[i];return 10*Math.log10(p/n+1e-20)})}
async function capture(sec){ /* averaged power spectrum, then 20 half-octave bands */
 const power=new Float64Array(an.frequencyBinCount),end=performance.now()+sec*1000;let n=0,peak=0;
 while(performance.now()<end){an.getFloatFrequencyData(fbuf);an.getFloatTimeDomainData(tbuf);
  for(let i=0;i<fbuf.length;i++)if(isFinite(fbuf[i]))power[i]+=10**(fbuf[i]/10);n++;
  let m=0;for(const v of tbuf)m=Math.max(m,Math.abs(v));peak=Math.max(peak,m);
  $("lv").style.width=Math.min(100,100*(1+20*Math.log10(m+1e-6)/60))+"%";await wait(.15)}
 return {levels:bands(power,n),peak}}
async function measure(){
 if(!ctx)await openMic();
 st("주변 소음 측정 중…");
 const floor=(await capture(2)).levels,meas={};let clip=false;
 for(const c of CH){st(`${NAME[c]} 측정 중…`);
  await api("/api/test",{channel:c,seconds:SETTLE+CAPTURE+.5});await wait(SETTLE);
  const r=await capture(CAPTURE);meas[c]=r.levels;clip=clip||r.peak>=.99}
 await api("/api/test",{channel:"FL",seconds:0});
 st(clip?"마이크가 찌그러졌습니다. 볼륨을 낮춰 다시 측정하세요.":"측정 완료",clip?"bad":"ok");
 if(clip)return;
 result=(await api("/api/room/preview",{meas,floor})).room;show(result)}
const REC=`class R extends AudioWorkletProcessor{process(i){const c=i[0][0];if(c)this.port.postMessage(c.slice(0));return true}}
registerProcessor("rec",R)`;
async function record(start){ /* every raw sample, in order, for as long as start() takes */
 if(!worklet){await ctx.audioWorklet.addModule(URL.createObjectURL(new Blob([REC],{type:"text/javascript"})));worklet=true}
 const node=new AudioWorkletNode(ctx,"rec"),mute=ctx.createGain(),parts=[];mute.gain.value=0;
 node.port.onmessage=e=>parts.push(e.data);micsrc.connect(node);node.connect(mute);mute.connect(ctx.destination);
 await start();micsrc.disconnect(node);node.disconnect();mute.disconnect();
 const out=new Float32Array(parts.reduce((a,p)=>a+p.length,0));let o=0;for(const p of parts){out.set(p,o);o+=p.length}return out}
async function alignRun(){
 if(!ctx)await openMic();
 const al=(t,c="")=>{$("alst").textContent=t;$("alst").className="st "+c};
 al("측정 중… 폰을 움직이지 마세요");
 const rec=await record(async()=>{const j=await api("/api/room/seq",{});await wait(j.seconds+.7)});
 al("분석 중…");
 const r=await fetch(`/api/room/align?rate=${ctx.sampleRate}`,{method:"POST",headers:{"Content-Type":"application/octet-stream"},body:rec.buffer});
 const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);aligned=j.align;al("측정 완료","ok");showAlign(aligned)}
function showAlign(a){$("alres").hidden=false;
 const pol=r=>r.polarity===undefined?"–":!r.sure?"불확실":r.polarity>0?"정상":"반대";
 $("altb").innerHTML="<tr><th>스피커</th><th>도착</th><th>거리</th><th>극성</th><th>딜레이</th></tr>"+CH.map(c=>{const r=a.channels[c],flip=a.inverts_after[c]!==a.inverts_before[c]?"→반전":a.inverts_after[c]?" (반전 중)":"";
  return r&&r.ok?`<tr><td>${NAME[c]}</td><td>${r.ms>0?"+":""}${r.ms.toFixed(2)} ms</td><td>${r.cm>0?"+":""}${r.cm} cm</td><td>${pol(r)}${flip}</td><td>${a.delays_after[c].toFixed(1)} ms</td></tr>`:
  `<tr><td>${NAME[c]}</td><td colspan="4" class="bad">소리 없음</td></tr>`}).join("");
 let t=a.aligned?"메인 스피커의 도착 시간이 맞습니다.":`메인 스피커 도착 차이 ${a.spread_ms.toFixed(2)} ms`;
 if(a.sub_phase_deg!==null){const p=Math.abs(a.sub_phase_deg);
  t+=` · 서브↔메인 ${a.crossover_hz.toFixed(0)} Hz 위상차 ${a.sub_phase_deg}° (${p<60?"잘 맞음":p<=120?"애매함":"상쇄"})`}
 $("alsum").textContent=t;$("alwarn").innerHTML="";for(const w of a.warnings){const li=document.createElement("li");li.textContent=w;$("alwarn").append(li)}}
function show(r){$("res").hidden=false;draw(r);
 $("tr").innerHTML="<tr><th>채널</th><th>지금</th><th>제안</th></tr>"+CH.map(c=>
  `<tr><td>${NAME[c]}</td><td>${r.trims_before[c].toFixed(1)}</td><td>${r.trims_after[c].toFixed(1)} dB</td></tr>`).join("");
 $("warn").innerHTML=r.warnings.map(w=>`<li></li>`).join("");[...$("warn").children].forEach((li,i)=>li.textContent=r.warnings[i])}
function draw(r){const c=$("cv"),g=c.getContext("2d"),W=c.width,H=c.height,s=getComputedStyle(document.documentElement);
 const col=n=>s.getPropertyValue(n).trim(),L=70,B=36,lo=-15,hi=15;
 const x=f=>L+(W-L-10)*Math.log(f/25)/Math.log(18100/25),y=d=>(H-B)*(hi-Math.max(lo,Math.min(hi,d)))/(hi-lo);
 g.clearRect(0,0,W,H);g.font="22px system-ui";g.lineWidth=1;g.fillStyle=col("--mut");g.strokeStyle=col("--line");
 for(const d of[-12,-6,0,6,12]){g.beginPath();g.moveTo(L,y(d));g.lineTo(W-10,y(d));g.stroke();g.fillText((d>0?"+":"")+d,6,y(d)+8)}
 for(const f of[50,100,200,500,1000,2000,5000,10000])g.fillText(f<1000?f:f/1000+"k",x(f)-18,H-8);
 const line=(v,cl,w)=>{g.strokeStyle=col(cl);g.lineWidth=w;g.beginPath();let on=false;
  v.forEach((d,i)=>{if(d===null||!r.used[i]){on=false;return}const X=x(r.freqs[i]),Y=y(d);on?g.lineTo(X,Y):g.moveTo(X,Y);on=true});g.stroke()};
 line(r.target,"--mut",3);line(r.curve,"--bad",4);line(r.after,"--ok",4)}
const POS={seat:"듣는 자리",...NAME},takes={};
$("rc").innerHTML=CH.map(c=>`<option value="${c}">${NAME[c]}</option>`).join("");
$("ra").innerHTML=Object.keys(POS).map(c=>`<option value="${c}">${POS[c]}</option>`).join("");
function listRecs(index){const rows=Object.entries(index);$("rectb").hidden=!rows.length;
 $("rectb").innerHTML="<tr><th>재생</th><th>폰 위치</th><th>노이즈</th><th>방 소음</th><th></th></tr>"+rows.map(([k,r])=>
  `<tr><td>${NAME[r.channel]}</td><td>${POS[r.at]}</td><td>${r.noise_db.toFixed(1)}</td><td>${r.room_db.toFixed(1)}</td><td></td></tr><tr><td colspan="5"><div class="acts">${takes[k]?`<button data-play="${k}">듣기</button>`:""}<a class="btn" href="/room/report#${k}">분석</a>${r.at==="seat"?`<button data-apply="${k}">적용</button>`:""}</div></td></tr>`).join("")}
$("rectb").addEventListener("click",async e=>{const ap=e.target.dataset.apply;if(ap){const m=(t,k)=>{$("recst").textContent=t;$("recst").className="st "+k};
  try{const j=await api("/api/room/rec/apply",{keys:[ap]});m(`${NAME[j.channels[0]]} 보정을 적용했습니다.`,"ok")}catch(x){m("오류: "+x.message,"bad")}return}
 const k=e.target.dataset.play;if(!k)return;const {rec,rate}=takes[k],b=ctx.createBuffer(1,rec.length,rate);
 b.copyToChannel(rec,0);const s=ctx.createBufferSource();s.buffer=b;s.connect(ctx.destination);s.start()});
$("recbtn").onclick=async()=>{const c=$("rc").value,at=$("ra").value,msg=(t,k="")=>{$("recst").textContent=t;$("recst").className="st "+k};
 $("recbtn").disabled=true;
 try{if(!ctx)await openMic();msg(`${NAME[c]} 재생, ${POS[at]}에서 녹음 중…`);
  const rec=await record(async()=>{await wait(1);await api("/api/test",{channel:c,seconds:4});await wait(4.5)});
  const r=await fetch(`/api/room/rec?channel=${c}&at=${at}&rate=${ctx.sampleRate}`,{method:"POST",headers:{"Content-Type":"application/octet-stream"},body:rec.buffer});
  const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);takes[`${c}@${at}`]={rec,rate:ctx.sampleRate};listRecs(j.recs);msg("저장했습니다.","ok")}
 catch(e){msg(e.name==="NotAllowedError"?"마이크 권한이 거부됐습니다.":"오류: "+e.message,"bad")}
 $("recbtn").disabled=false};
if(window.isSecureContext)api("/api/room/recs").then(j=>listRecs(j.recs)).catch(()=>{});
$("alstart").onclick=async()=>{$("alstart").disabled=true;$("alres").hidden=true;
 try{await alignRun()}catch(e){$("alst").textContent=e.name==="NotAllowedError"?"마이크 권한이 거부됐습니다.":"오류: "+e.message;$("alst").className="st bad"}
 $("alstart").disabled=false};
const alMsg=(t,c)=>{$("alrs").textContent=t;$("alrs").className="st "+c};
$("alapply").onclick=async()=>{try{await api("/api/room/apply",{delays:aligned.delays_after,inverts:aligned.inverts_after});alMsg("적용했습니다. 다시 측정해 확인하세요.","ok")}catch(e){alMsg("오류: "+e.message,"bad")}};
$("alundo").onclick=async()=>{try{await api("/api/room/undo",{});alMsg("이전 값으로 되돌렸습니다.","ok")}catch(e){alMsg(e.message,"bad")}};
$("start").onclick=async()=>{$("start").disabled=true;$("res").hidden=true;
 try{await measure()}catch(e){st(e.name==="NotAllowedError"?"마이크 권한이 거부됐습니다. 브라우저 설정에서 허용하세요.":"오류: "+e.message,"bad")}
 $("start").disabled=false;$("start").textContent="다시 측정"};
$("apply").onclick=async()=>{try{await api("/api/room/apply",{gains_db:result.gains_after,trims:result.trims_after});
 $("rs").textContent="적용했습니다. 다시 측정하면 결과를 확인할 수 있습니다.";$("rs").className="st ok"}catch(e){$("rs").textContent="오류: "+e.message;$("rs").className="st bad"}};
$("undo").onclick=async()=>{try{await api("/api/room/undo",{});$("rs").textContent="이전 값으로 되돌렸습니다.";$("rs").className="st ok"}catch(e){$("rs").textContent=e.message;$("rs").className="st bad"}};
</script></body></html>
"""

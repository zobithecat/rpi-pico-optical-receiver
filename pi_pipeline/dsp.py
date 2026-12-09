"""6-channel output DSP for the S/PDIF pipeline (48 kHz, float32, blocks of any size).

Chain, in order:
  -. Up-MixWow (optional, 5.1 mode): stereo programme -> FL FR FC RL RR, see UpMixWow;
     stands aside by itself while the source has real centre or surround content
  0. stereo output mode only: Lo = FL + c*FC + s*RL + l*LFE, Ro = FR + c*FC + s*RR + l*LFE
     (c, s, l default -3 dB), full range; bass management is skipped and FC/LFE/RL/RR
     outputs are silent. There is no automatic normalisation: the master volume
     headroom and the limiter take care of peaks.
  1. bass management (5.1 mode): "small" mains (default FL FR FC RL RR) get an LR4 (24 dB/oct)
     high-pass at the crossover; their low end is summed, LR4 low-passed at the same
     frequency and added to the sub output together with the LFE channel
     (+10 dB in-band, LR4 low-pass at lfe_lowpass_hz). The LR4 high/low pair sums to
     an all-pass, so mains + sub stay flat through the crossover. Because the
     low-pass is linear and shared, it is applied once to the sum of the mains.
  2. per output channel: level (trim dB), polarity and mute, delay (ms, integer samples), PEQ (RBJ biquads)
  3. master volume (dB) and mute
Level, mute and master volume are ramped (~50 ms full scale) and changing them
does not rebuild the filters; only crossover / LFE / delay / PEQ / limiter
changes rebuild them (which restarts the filter states, a brief glitch).
  4. per-channel peak limiter (instant attack, ~150 ms release) + final clip at 0 dBFS
A test signal (pink noise) can replace the programme on one output channel for
level calibration; it goes through trim/delay/PEQ/volume like the programme.

Output channel order is the MAYA's: FL FR FC LFE RL RR (LFE slot = subwoofer out).
"""

import copy
import json
import math
import os
import threading

import numpy as np
from scipy.signal import lfilter, sosfilt

# 3-pole/3-zero pink (-3 dB/oct) approximation for white noise, valid ~10 Hz..20 kHz at 48 kHz
PINK_B = [0.049922035, -0.095993537, 0.050612699, -0.004408786]
PINK_A = [1.0, -2.494956002, 2.017265875, -0.522189400]

CH = ["FL", "FR", "FC", "LFE", "RL", "RR"]
SUB = 3

DEFAULT_CONFIG = {
    "volume_db": -10.0,          # master digital gain; 0 dB = unity. Headroom for bass summing + LFE +10 dB
    "mute": False,
    "night_mode": False,         # AC-3 dynamic range compression (decoder drc_scale 1 instead of 0)
    # the interface's own output level (MAYA 'Speaker', 1 dB steps, -30..0): a set-and-forget
    # ceiling for the amp, applied by pipeline.py; everyday volume is volume_db
    "analog_db": 0.0,
    # "5.1": six outputs with bass management; "stereo": a 2-channel amp on FL/FR gets
    # a full-range downmix (no bass management), the other outputs stay silent
    "output_mode": "5.1",
    "downmix": {"center_db": -3.0, "surround_db": -3.0, "lfe_db": -3.0},
    "bass_management": {
        "enabled": True,
        "crossover_hz": 80.0,
        "small": ["FL", "FR", "FC", "RL", "RR"],
        "lfe_gain_db": 10.0,
        "lfe_lowpass_hz": 120.0,
    },
    "channels": {c: {"trim_db": 0.0, "mute": False, "invert": False, "delay_ms": 0.0, "peq": []} for c in CH},
    # master 20-band graphic EQ on all outputs (after the per-channel PEQ)
    "geq": {"enabled": True, "gains_db": [0.0] * 20},
    # stereo upmix; width, focus and bass are 0..100 %
    "upmix": {"enabled": False, "rear_delay_ms": 18.0, "rear_db": -3.0, "width": 50.0, "focus": 50.0, "bass": 40.0},
    "limiter": {"threshold_db": -1.0, "release_ms": 150.0},
}

PEQ_TYPES = ("peak", "lowshelf", "highshelf", "lowpass", "highpass")

# 20-band graphic EQ: half-octave centres 25 Hz .. 18.1 kHz, Q for a half-octave bandwidth
GEQ_FREQS = [25.0 * 2 ** (i / 2) for i in range(20)]
GEQ_Q = math.sqrt(2 ** 0.5) / (2 ** 0.5 - 1)        # 2.87


# --------------------------------------------------------------------------
# filter design (RBJ audio EQ cookbook), one second-order section per call

def biquad(kind, f, fs, q=0.7071, gain_db=0.0):
    w = 2 * math.pi * f / fs
    cw, sw = math.cos(w), math.sin(w)
    alpha = sw / (2 * q)
    A = 10 ** (gain_db / 40)
    if kind == "lowpass":
        b = [(1 - cw) / 2, 1 - cw, (1 - cw) / 2]
        a = [1 + alpha, -2 * cw, 1 - alpha]
    elif kind == "highpass":
        b = [(1 + cw) / 2, -(1 + cw), (1 + cw) / 2]
        a = [1 + alpha, -2 * cw, 1 - alpha]
    elif kind == "peak":
        b = [1 + alpha * A, -2 * cw, 1 - alpha * A]
        a = [1 + alpha / A, -2 * cw, 1 - alpha / A]
    elif kind == "lowshelf":
        sa = 2 * math.sqrt(A) * alpha
        b = [A * ((A + 1) - (A - 1) * cw + sa), 2 * A * ((A - 1) - (A + 1) * cw), A * ((A + 1) - (A - 1) * cw - sa)]
        a = [(A + 1) + (A - 1) * cw + sa, -2 * ((A - 1) + (A + 1) * cw), (A + 1) + (A - 1) * cw - sa]
    elif kind == "highshelf":
        sa = 2 * math.sqrt(A) * alpha
        b = [A * ((A + 1) + (A - 1) * cw + sa), -2 * A * ((A - 1) + (A + 1) * cw), A * ((A + 1) + (A - 1) * cw - sa)]
        a = [(A + 1) - (A - 1) * cw + sa, 2 * ((A - 1) - (A + 1) * cw), (A + 1) - (A - 1) * cw - sa]
    else:
        raise ValueError(f"unknown filter type {kind}")
    return [b[0] / a[0], b[1] / a[0], b[2] / a[0], 1.0, a[1] / a[0], a[2] / a[0]]


def lr4(kind, f, fs):
    """Linkwitz-Riley 4th order = two identical Butterworth (Q 0.7071) sections."""
    s = biquad(kind, f, fs, 0.7071)
    return np.array([s, s])


class Sos:
    """Second-order-section cascade with persistent state for block processing."""

    def __init__(self, sections):
        self.sos = np.asarray(sections, dtype=np.float64).reshape(-1, 6)
        self.zi = np.zeros((len(self.sos), 2))

    def __call__(self, x):
        if len(self.sos) == 0:
            return x
        y, self.zi = sosfilt(self.sos, x, zi=self.zi)
        return y


class UpMixWow:
    """Stereo -> 5 speakers with a WOW-like character. L/R become mid and side, then
      width  more side, with the highs lifted, on FL/FR
      focus  the mid band goes to FC as far as L and R correlate (hard-panned sounds
             stay in front), and leaves FL/FR by the same amount
      bass   harmonics of the 40-110 Hz band, so small speakers suggest bass that they
             cannot move; level independent thanks to a short-term envelope
      rear   band-limited side (plus a little mid) to RL/RR, opposite polarity and
             slightly different delays so it stays diffuse
    The result replaces x before bass management, so all the later stages apply.
    Parameters change live without touching the filters of the main chain."""

    MULTI_THR = 10 ** (-70 / 20)      # above this on FC/RL/RR the source is not plain stereo
    MULTI_HOLD_S = 5.0                # that long quiet before it counts as stereo again
    FADE_S = 0.2
    MAX_DELAY_MS = 53.0               # rear_delay_ms limit + RR_OFFSET_MS
    RR_OFFSET_MS = 2.3

    def __init__(self, fs):
        self.fs = fs
        self.quiet = int(self.MULTI_HOLD_S * fs)
        self.multi = False
        self.mix = 0.0
        self.max_d = int(self.MAX_DELAY_MS * fs / 1000)
        self._clear()

    def _clear(self):
        fs = self.fs
        self.side_hf = Sos([biquad("highpass", 1500, fs)])
        self.mid_band = Sos([biquad("highpass", 180, fs), biquad("lowpass", 7000, fs)])
        self.bass_in = Sos([biquad("highpass", 40, fs), biquad("lowpass", 110, fs)])
        self.bass_out = Sos([biquad("highpass", 90, fs), biquad("lowpass", 300, fs)])
        self.rear_s = Sos([biquad("highpass", 150, fs), biquad("lowpass", 8000, fs)])
        self.rear_m = Sos([biquad("highpass", 150, fs), biquad("lowpass", 8000, fs)])
        self.hist = np.zeros((2, self.max_d))
        self.delay = None
        self.p = None
        self.corr = np.zeros(3)         # short-term LL, RR, LR
        self.gc = 0.0
        self.env = 0.0

    def state(self, enabled):
        if not enabled:
            return "off"
        return "bypass" if self.multi else "on"

    def _smooth(self, new, n):
        if self.p is None:
            self.p = np.array(new)
        self.p += (np.array(new) - self.p) * min(1.0, n / (0.05 * self.fs))
        return self.p

    def _rear_delay(self, a, ms):
        """a: (2, n). Crossfades within the block when the delay is changed."""
        n = a.shape[1]
        d = [int(ms * self.fs / 1000), int((ms + self.RR_OFFSET_MS) * self.fs / 1000)]
        buf = np.concatenate([self.hist, a], axis=1)
        self.hist = buf[:, -self.max_d:]
        read = lambda ds: np.stack([buf[i, self.max_d - ds[i]:self.max_d - ds[i] + n] for i in (0, 1)])
        y = read(d)
        if self.delay is not None and self.delay != d:
            y += (read(self.delay) - y) * np.linspace(1.0, 0.0, n, endpoint=False)
        self.delay = d
        return y

    def process(self, x, p, active):
        """x: (6, n) float64. Returns x itself whenever the upmix is fully out of the path."""
        n = x.shape[1]
        loud = np.max(np.abs(x[[2, 4, 5]])) > self.MULTI_THR
        self.quiet = 0 if loud else min(self.quiet + n, int(self.MULTI_HOLD_S * self.fs))
        self.multi = self.quiet < int(self.MULTI_HOLD_S * self.fs)
        want = 1.0 if active and not self.multi else 0.0
        if want == 0.0 and self.mix == 0.0:
            if self.p is not None:
                self._clear()
            return x
        step = n / (self.FADE_S * self.fs)
        m1 = self.mix + max(-step, min(step, want - self.mix))
        fade = np.linspace(self.mix, m1, n, endpoint=False)
        self.mix = m1

        width, focus, bass, rear = self._smooth(
            [p["width"] / 100, p["focus"] / 100, p["bass"] / 100, 10 ** (p["rear_db"] / 20)], n)
        slow = min(1.0, n / (0.15 * self.fs))
        L, R = x[0], x[1]
        mid, side = 0.5 * (L + R), 0.5 * (L - R)

        self.corr += (np.array([np.mean(L * L), np.mean(R * R), np.mean(L * R)]) - self.corr) * slow
        rho = max(0.0, self.corr[2] / max(math.sqrt(self.corr[0] * self.corr[1]), 1e-12))
        gc = 0.707 * focus * min(1.0, rho)
        center = self.mid_band(mid) * np.linspace(self.gc, gc, n, endpoint=False)
        self.gc = gc

        low = self.bass_in(mid)
        env = self.env + (math.sqrt(np.mean(low * low)) - self.env) * slow
        envs = np.linspace(self.env, env, n, endpoint=False)
        self.env = env
        u = np.clip(low / (1.414 * envs + 1e-9), -1.0, 1.0)
        harm = self.bass_out(envs * (0.6 * (2 * u * u - 1) + 0.4 * (4 * u * u * u - 3 * u))) * bass

        wide = side * (1 + 0.6 * width) + self.side_hf(side) * width
        front = mid - 0.5 * center + harm
        ra, rm = self.rear_s(side), 0.25 * self.rear_m(mid)
        rl, rr = self._rear_delay(np.stack([ra + rm, rm - ra]), p["rear_delay_ms"]) * rear

        y = x.copy()
        for c, wet in ((0, front + wide), (1, front - wide), (2, center), (4, rl), (5, rr)):
            y[c] = x[c] + (wet - x[c]) * fade
        return y


# --------------------------------------------------------------------------

def validate(cfg):
    """Merge onto the defaults and check ranges; raises ValueError with a message."""
    out = copy.deepcopy(DEFAULT_CONFIG)
    for k in ("volume_db", "mute", "night_mode", "output_mode", "analog_db"):
        if k in cfg:
            out[k] = cfg[k]
    out["downmix"].update(cfg.get("downmix", {}))
    if out["output_mode"] not in ("5.1", "stereo"):
        raise ValueError('output_mode must be "5.1" or "stereo"')
    for k, v in out["downmix"].items():
        if not -40 <= float(v) <= 6:
            raise ValueError(f"downmix.{k} must be within -40..6 dB")
    out["geq"].update(cfg.get("geq", {}))
    g = out["geq"]["gains_db"]
    if len(g) != len(GEQ_FREQS) or not all(-12 <= float(v) <= 12 for v in g):
        raise ValueError(f"geq.gains_db must be {len(GEQ_FREQS)} values within -12..12 dB")
    out["geq"]["gains_db"] = [float(v) for v in g]
    out["geq"]["enabled"] = bool(out["geq"]["enabled"])
    out["upmix"].update(cfg.get("upmix", {}))
    um = out["upmix"]
    um["enabled"] = bool(um["enabled"])
    if not 0 <= float(um["rear_delay_ms"]) <= 50:
        raise ValueError("upmix.rear_delay_ms must be within 0..50")
    if not -30 <= float(um["rear_db"]) <= 6:
        raise ValueError("upmix.rear_db must be within -30..6")
    for k in ("width", "focus", "bass"):
        if not 0 <= float(um[k]) <= 100:
            raise ValueError(f"upmix.{k} must be within 0..100")
    out["bass_management"].update(cfg.get("bass_management", {}))
    out["limiter"].update(cfg.get("limiter", {}))
    for c, v in cfg.get("channels", {}).items():
        if c not in CH:
            raise ValueError(f"unknown channel {c}")
        out["channels"][c].update(v)
    if not -90 <= float(out["volume_db"]) <= 0:
        raise ValueError("volume_db must be within -90..0")
    if not -30 <= float(out["analog_db"]) <= 0:
        raise ValueError("analog_db must be within -30..0")
    out["analog_db"] = float(round(float(out["analog_db"])))
    bm = out["bass_management"]
    if not 30 <= float(bm["crossover_hz"]) <= 250:
        raise ValueError("crossover_hz must be within 30..250")
    for c in bm["small"]:
        if c not in CH or c == "LFE":
            raise ValueError(f"bass_management.small: bad channel {c}")
    for c, v in out["channels"].items():
        v["mute"] = bool(v.get("mute", False))
        v["invert"] = bool(v.get("invert", False))
        if not 0 <= float(v["delay_ms"]) <= 50:
            raise ValueError(f"{c}.delay_ms must be within 0..50")
        if not -30 <= float(v["trim_db"]) <= 12:
            raise ValueError(f"{c}.trim_db must be within -30..12")
        for p in v["peq"]:
            if p.get("type") not in PEQ_TYPES:
                raise ValueError(f"{c}: PEQ type must be one of {PEQ_TYPES}")
            if not 10 <= float(p["freq"]) <= 22000:
                raise ValueError(f"{c}: PEQ freq out of range")
            if not 0.1 <= float(p.get("q", 0.7071)) <= 20:
                raise ValueError(f"{c}: PEQ q out of range")
            if not -24 <= float(p.get("gain_db", 0)) <= 12:
                raise ValueError(f"{c}: PEQ gain_db out of range")
    return out


class Dsp:
    def __init__(self, config_path, fs=48000):
        self.fs = fs
        self.path = config_path
        self.lock = threading.Lock()
        self.up = UpMixWow(fs)
        self.seq = None                 # [slots, length, position] of a measurement sequence
        self.mtime = None
        self.cfg = None
        self.gain = 0.0                  # current (ramped) master gain, linear
        self.ch_gain = np.zeros(len(CH))  # current (ramped) per-channel level incl. mute, linear
        self.st = None
        self.lim_gain = np.ones(len(CH))
        self.limiting = 0                # blocks in which the limiter reduced gain
        self.test_ch = None              # pink noise on this output channel
        self.test_until = 0.0
        self._pink_zi = np.zeros(3)
        self._rng = np.random.default_rng()
        self.error = None
        self.load(force=True)

    # ---- configuration -------------------------------------------------
    def load(self, force=False):
        """(Re)load the config file if it changed. Returns True if reloaded."""
        try:
            m = os.stat(self.path).st_mtime
        except FileNotFoundError:
            if self.cfg is None:
                self._apply(validate({}))
                self.save()
            return False
        if not force and m == self.mtime:
            return False
        try:
            with open(self.path) as f:
                cfg = validate(json.load(f))
        except (ValueError, json.JSONDecodeError) as e:
            self.error = str(e)
            self.mtime = m
            return False
        self.mtime = m
        self.error = None
        self._apply(cfg)
        return True

    def save(self):
        tmp = self.path + ".tmp"
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(tmp, "w") as f:
            json.dump(self.cfg, f, indent=2)
        os.replace(tmp, self.path)
        self.mtime = os.stat(self.path).st_mtime

    def update(self, partial):
        """Merge a partial config (e.g. from the web API), validate, apply, persist."""
        with self.lock:
            merged = copy.deepcopy(self.cfg)
            for k, v in partial.items():
                if isinstance(v, dict) and isinstance(merged.get(k), dict):
                    if k == "channels":
                        for c, cv in v.items():
                            merged["channels"].setdefault(c, {}).update(cv)
                    else:
                        merged[k].update(v)
                else:
                    merged[k] = v
            cfg = validate(merged)
        self._apply(cfg)
        self.save()
        return cfg

    def _geq_sos(self, cfg):
        """Always all 20 sections (0 dB = identity), so coefficients can be swapped in place."""
        return np.array([biquad("peak", f, self.fs, GEQ_Q, g)
                         for f, g in zip(GEQ_FREQS, cfg["geq"]["gains_db"])], dtype=np.float64)

    @staticmethod
    def _structure(cfg):
        """The part of the config that needs new filters / delay lines."""
        return json.dumps([cfg["bass_management"], cfg["limiter"],
                           {c: [v["delay_ms"], v["peq"]] for c, v in cfg["channels"].items()}], sort_keys=True)

    def _apply(self, cfg):
        fs = self.fs
        bm = cfg["bass_management"]
        if self.st is not None and self._structure(cfg) == self._structure(self.cfg):
            # level / mute / volume / graphic EQ only: keep the running filters (the
            # graphic EQ swaps coefficients in place, keeping its state), ramps do the rest
            with self.lock:
                if cfg["geq"]["gains_db"] != self.cfg["geq"]["gains_db"]:
                    sos = self._geq_sos(cfg)
                    for f in self.st["geq"]:
                        f.sos = sos.copy()
                self.cfg = cfg
            return
        new = {"cfg": cfg}
        new["small_idx"] = [CH.index(c) for c in bm["small"]] if bm["enabled"] else []
        new["hp"] = {i: Sos(lr4("highpass", bm["crossover_hz"], fs)) for i in new["small_idx"]}
        new["bass_lp"] = Sos(lr4("lowpass", bm["crossover_hz"], fs))
        new["lfe_lp"] = Sos(lr4("lowpass", bm["lfe_lowpass_hz"], fs))
        new["lfe_gain"] = 10 ** (bm["lfe_gain_db"] / 20)
        new["delay"] = [int(round(cfg["channels"][c]["delay_ms"] * fs / 1000)) for c in CH]
        new["dline"] = [np.zeros(d) for d in new["delay"]]
        new["peq"] = [Sos([biquad(p["type"], float(p["freq"]), fs, float(p.get("q", 0.7071)),
                                  float(p.get("gain_db", 0))) for p in cfg["channels"][c]["peq"]]) for c in CH]
        geq = self._geq_sos(cfg)
        new["geq"] = [Sos(geq.copy()) for _ in CH]
        new["lim_thr"] = 10 ** (cfg["limiter"]["threshold_db"] / 20)
        new["lim_rel"] = cfg["limiter"]["release_ms"]
        with self.lock:
            self.cfg = cfg
            self.st = new

    # ---- test signal -----------------------------------------------------
    def start_test(self, channel, seconds=5.0, now=None):
        import time
        if channel not in CH:
            raise ValueError(f"unknown channel {channel}")
        self.test_ch = CH.index(channel)
        self.test_until = (now or time.monotonic()) + seconds

    def start_sequence(self, slots, length):
        """Plays [(start frame, channel index, samples), ...] instead of the programme,
        frame-exact, through trim/delay/PEQ/volume like the test noise."""
        self.seq = [slots, length, 0]

    def _sequence(self, n):
        slots, length, pos = self.seq
        x = np.zeros((len(CH), n))
        for start, c, s in slots:
            a, b = max(start, pos), min(start + len(s), pos + n)
            if a < b:
                x[c, a - pos:b - pos] = s[a - start:b - start]
        self.seq = None if pos + n >= length else [slots, length, pos + n]
        return x

    def _pink_noise(self, n):
        """Pink noise at about -20 dBFS RMS (before volume)."""
        y, self._pink_zi = lfilter(PINK_B, PINK_A, self._rng.standard_normal(n), zi=self._pink_zi)
        return y * 0.55

    # ---- processing ------------------------------------------------------
    def process(self, x, now=None):
        """x: (6, n) float32 programme at the output rate. Returns (6, n) float32."""
        import time
        with self.lock:
            st, cfg = self.st, self.cfg
        n = x.shape[1]
        x = x.astype(np.float64)

        if self.seq is not None:
            x = self._sequence(n)
            st_bm = False
        elif self.test_ch is not None:
            if (now or time.monotonic()) < self.test_until:
                x = np.zeros_like(x)
                x[self.test_ch] = self._pink_noise(n)
                st_bm = False                 # calibrate each channel as it is, no bass redirection
            else:
                self.test_ch = None
                st_bm = True
        else:
            st_bm = True

        if st_bm:                                         # (False = test noise: the upmix stays out of it)
            x = self.up.process(x, cfg["upmix"], cfg["upmix"]["enabled"] and cfg["output_mode"] == "5.1")

        if cfg["output_mode"] == "stereo" and st_bm:      # (st_bm False = test noise: leave it on its channel)
            dm = cfg["downmix"]
            c, s, l = (10 ** (dm[k] / 20) for k in ("center_db", "surround_db", "lfe_db"))
            y = np.zeros_like(x)
            y[0] = x[0] + c * x[2] + s * x[4] + l * x[3]
            y[1] = x[1] + c * x[2] + s * x[5] + l * x[3]
            st_bm = False
        else:
            y = x.copy()
        if st_bm and st["small_idx"]:
            mains_sum = np.zeros(n)
            for i in st["small_idx"]:
                mains_sum += x[i]
                y[i] = st["hp"][i](x[i])
            y[SUB] = st["bass_lp"](mains_sum) + st["lfe_lp"](x[SUB] * st["lfe_gain"])

        # per-channel level + mute, ramped like the master volume
        want = np.array([0.0 if cfg["channels"][c].get("mute") else
                         (-1 if cfg["channels"][c].get("invert") else 1) * 10 ** (cfg["channels"][c]["trim_db"] / 20)
                         for c in CH])
        step = n / (0.05 * self.fs)
        g1 = self.ch_gain + np.clip(want - self.ch_gain, -step, step)
        if np.any(g1 != self.ch_gain):
            y *= np.linspace(self.ch_gain, g1, n, endpoint=False).T
        else:
            y *= g1[:, None]
        self.ch_gain = g1
        for c in range(len(CH)):
            d = st["delay"][c]
            if d:
                buf = np.concatenate([st["dline"][c], y[c]])
                st["dline"][c] = buf[n:]
                y[c] = buf[:n]
            y[c] = st["peq"][c](y[c])
            if cfg["geq"]["enabled"] and any(cfg["geq"]["gains_db"]):
                y[c] = st["geq"][c](y[c])

        # master volume, ramped (~50 ms full-scale) to avoid zipper noise
        target = 0.0 if cfg["mute"] else 10 ** (cfg["volume_db"] / 20)
        step = n / (0.05 * self.fs)                  # full scale (0 -> 1) takes 50 ms
        g1 = self.gain + max(-step, min(step, target - self.gain))
        y *= np.linspace(self.gain, g1, n, endpoint=False) if g1 != self.gain else g1
        self.gain = g1

        # per-channel peak limiter: instant attack per block, exponential release
        thr = st["lim_thr"]
        rel = math.exp(-n / (st["lim_rel"] * self.fs / 1000))
        peaks = np.max(np.abs(y), axis=1)
        want = np.minimum(1.0, thr / np.maximum(peaks, 1e-12))
        released = 1 - (1 - self.lim_gain) * rel
        new = np.minimum(want, released)
        if np.any(new < 0.999):
            self.limiting += 1
        y *= np.linspace(self.lim_gain, new, n, endpoint=False).T if np.any(new < self.lim_gain) else new[:, None]
        self.lim_gain = new
        np.clip(y, -1.0, 1.0, out=y)
        return y.astype(np.float32)

    def status(self):
        with self.lock:
            cfg = copy.deepcopy(self.cfg)
        return {"config": cfg, "limiter_blocks": self.limiting,
                "test_channel": CH[self.test_ch] if self.test_ch is not None else None,
                "upmix_state": self.up.state(cfg["upmix"]["enabled"] and cfg["output_mode"] == "5.1"),
                "config_error": getattr(self, "error", None)}

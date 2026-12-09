#!/usr/bin/env python3
"""Real-time optical S/PDIF pipeline on the Raspberry Pi:

  Pico 2 stream (USB CDC, raw 16-bit stereo S/PDIF words)
  or the interface's own optical input (ALSA capture, same words; --input)
    -> IEC 61937 burst parser -> AC-3 / DTS decode (libavcodec via PyAV)
       or PCM 2.0 passthrough when there are no bursts
    -> 6-channel FIFO
    -> variable-ratio resampler driven by a PI controller on the FIFO level
       (absorbs source-vs-output clock drift; also converts 44.1 kHz to 48 kHz)
    -> DSP (dsp.py: bass management, trim/delay/PEQ, volume, limiter; web.py control page/API)
    -> ALSA 6-channel output (MAYA: FL FR FC LFE RL RR)

Threads: the reader thread reads the input (Pico or ALSA capture) and decodes; the main thread runs
the output loop, paced by blocking ALSA writes of one period.

usage: pipeline.py [--input auto|pico|spdif] [--device hw:CARD=U5,DEV=0] [--format S24_3LE] [--target-ms 40]
                   [--sim-drift-ppm 0] [--seconds 0] [--dsp-config FILE] [--http 0.0.0.0:8080]
"""
import argparse
import collections
import glob
import os
import re
import select
import sys
import termios
import threading
import time
import tty

import av  # imported up front: importing it lazily in the reader thread held the GIL ~0.45 s and caused an xrun
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from drift import DriftController  # noqa: E402
from iec61937 import Iec61937Parser  # noqa: E402

try:  # the DSP needs scipy; without it the pipeline still runs as a plain passthrough
    import web  # noqa: E402
    from dsp import CH as DSP_CH, Dsp  # noqa: E402
    DSP_IMPORT_ERROR = None
except ImportError as e:
    Dsp = None
    DSP_CH = ["FL", "FR", "FC", "LFE", "RL", "RR"]
    DSP_IMPORT_ERROR = e
from resampler import VarResampler  # noqa: E402

OUT_RATE = 48000
OUT_CH = 6
# libavcodec channel names -> output slot (ALSA USB order FL FR FC LFE RL RR)
SLOT = {"FL": 0, "FR": 1, "FC": 2, "LFE": 3, "SL": 4, "BL": 4, "SR": 5, "BR": 5}


FORMAT_NAME = {"ac3": "Dolby Digital", "dca": "DTS"}
GAP_S = 0.1              # bursts this far apart are not one stream (AC-3 period 32 ms, DTS at most 43 ms)
# The AC-3 encoder upstream (Apple TV -> TV) holds back the last frames when audio stops and
# sends them first when audio resumes: measured 2.5 frames of the old programme after every
# YouTube video change. A receiver that takes a moment to lock never plays them, so drop them.
AC3_HELD_FRAMES = 3
FADE_IN = np.linspace(0.0, 1.0, 240, endpoint=False, dtype=np.float32)
STALE_S = 0.05           # audio waiting to start with no input for this long belongs to a stream that ended


def channel_label(names):
    """Channel names from the decoder -> "5.1", "2.0", "3.0"..."""
    lfe = sum(1 for n in names if n.startswith("LFE"))
    return f"{len(names) - lfe}.{lfe}"


def log(msg):
    print(time.strftime("%H:%M:%S ") + msg, flush=True)


class Fifo:
    def __init__(self):
        self.q = collections.deque()
        self.frames = 0
        self.lock = threading.Lock()

    def put(self, x, t_ref):
        """t_ref: monotonic time at which the source data for x's first sample arrived."""
        with self.lock:
            self.q.append((x, t_ref))
            self.frames += x.shape[1]

    def take_all(self):
        with self.lock:
            items = list(self.q)
            self.q.clear()
            self.frames = 0
        return items

    def clear(self):
        self.take_all()


class Decoder:
    """Bytes from the Pico -> (6, n) float32 blocks at the source rate."""

    def __init__(self, stats):
        self.parser = Iec61937Parser()
        self.ctx = {}
        self.stats = stats
        self.layout = None
        self.night = lambda: False      # set by main(): AC-3 dynamic range compression on/off
        self.reset_codecs = False       # set when night mode changes; decoders are re-created
        self.t_burst = 0.0
        self.skip = 0                   # decoded frames still to drop, see AC3_HELD_FRAMES
        self.fade = False

    def reset(self):
        self.parser = Iec61937Parser()
        self.ctx = {}
        self.stats["format"] = ""

    def feed(self, data):
        if self.reset_codecs:
            self.reset_codecs = False
            self.ctx = {}
        out = []
        for ev in self.parser.feed(data):
            kind = ev[0]
            if kind == "burst":
                codec, payload = ev[1], ev[2]
                now = time.monotonic()
                if now - self.t_burst > GAP_S:         # the overlap still holds the old programme's end
                    self.ctx.pop(codec, None)
                    self.skip = AC3_HELD_FRAMES if codec == "ac3" else 0
                    self.fade = True
                self.t_burst = now
                ctx = self.ctx.get(codec)
                if ctx is None:
                    ctx = self.ctx[codec] = av.CodecContext.create(codec, "r")
                    if codec == "ac3":
                        # libavcodec applies full DRC by default (drc_scale 1); home theatre
                        # playback wants the full dynamic range unless night mode is on
                        ctx.options = {"drc_scale": "1" if self.night() else "0"}
                try:
                    frames = ctx.decode(av.Packet(payload))
                except av.error.FFmpegError:
                    self.stats["decode_err"] += 1
                    self.ctx.pop(codec, None)
                    continue
                for fr in frames:
                    a = fr.to_ndarray()                       # (channels, n) planar float
                    if a.dtype != np.float32:
                        a = a.astype(np.float32)
                    names = [c.name for c in fr.layout.channels]
                    y = np.zeros((OUT_CH, a.shape[1]), dtype=np.float32)
                    for ci, nm in enumerate(names):
                        if nm in SLOT:
                            y[SLOT[nm]] += a[ci]
                    self.stats["codec"] = f"{codec}:{fr.layout.name}@{fr.sample_rate}"
                    kbps = len(payload) * 8 * fr.sample_rate / max(1, fr.samples) / 1000
                    self.stats["format"] = (f"{FORMAT_NAME.get(codec, codec)} {channel_label(names)}"
                                            f" · {kbps:.0f} kbps")
                    if self.skip:
                        self.skip -= 1
                        continue
                    if self.fade:
                        self.fade = False
                        y[:, :len(FADE_IN)] *= FADE_IN
                    # reference for latency: the start of the burst (its frames arrived
                    # before the decoder could run), so the frame wait is counted
                    out.append((y, (8 + len(payload)) / 4.0))
            elif kind == "pcm":
                pcm = ev[1]
                y = np.zeros((OUT_CH, pcm.shape[0]), dtype=np.float32)
                y[0] = pcm[:, 0] / 32768.0
                y[1] = pcm[:, 1] / 32768.0
                self.stats["codec"] = "pcm:stereo"
                self.stats["format"] = "PCM 2.0"
                out.append((y, float(pcm.shape[0])))
            elif kind == "mode":
                self.stats["mode"] = ev[1]
                log(f"input mode -> {ev[1]}")
            elif kind == "pause":
                pass
        self.stats["bursts"] = self.parser.bursts
        return out


CAPTURE_RATES = (48000, 44100)
CAPTURE_PERIOD = 240


class InputReader(threading.Thread):
    """Keeps an S/PDIF input running and feeds decoded audio into the FIFO.

    source "pico":  the Pico 2 stream over USB CDC
    source "spdif": the interface's own optical input through ALSA capture (the MAYA U5
                    passes IEC 61937 bit-exact: 60 s of AC-3 640 kbps, every frame CRC-good)
    source "auto":  the Pico when its tty exists, otherwise the interface input
    Both deliver the same thing: s16le stereo words at the S/PDIF frame rate.
    """
    RATE_WINDOW_S = 2.0

    def __init__(self, fifo, stats, source="auto", tty_path=None, capture_device="hw:CARD=U5,DEV=0",
                 capture_source="Spdif Rx", sim_drift_ppm=0.0):
        super().__init__(daemon=True)
        self.fifo, self.stats = fifo, stats
        self.source = source
        self.tty_path = tty_path
        self.cap_dev, self.cap_source = capture_device, capture_source
        self.cap_rate = CAPTURE_RATES[0]
        self.cap_fail = 0
        self.dec = Decoder(stats)
        self.fs_std = None
        self.streaming = False
        self.stop = False
        self.sim = None
        if sim_drift_ppm:
            # pretend the source clock runs sim_drift_ppm fast: produce that many more frames
            self.sim = VarResampler(OUT_CH)
            self.sim_ratio = 1.0 / (1.0 + sim_drift_ppm * 1e-6)

    def _pico_path(self):
        path = self.tty_path or next(iter(sorted(glob.glob("/dev/ttyACM*"))), None)
        return path if path and os.path.exists(path) else None

    def _push(self, blocks, t_read):
        for y, lag in blocks:
            if self.sim is not None:
                self.sim.push(y)
                n = int((self.sim.pending() - 70) / self.sim_ratio)
                if n > 0 and self.sim.can_produce(n, self.sim_ratio):
                    self.fifo.put(self.sim.produce(n, self.sim_ratio).astype(np.float32), t_read)
            else:
                self.fifo.put(y, t_read - lag / self.fs_std)

    def run(self):
        while not self.stop:
            pico = self.source == "pico" or (self.source == "auto" and self._pico_path())
            self.stats["input"] = "pico" if pico else "spdif"
            if pico:
                self._pico_session()
            else:
                self._capture_session()

    # --- Pico 2 over USB CDC -------------------------------------------------

    @staticmethod
    def _read_until(fd, marker, timeout):
        buf = b""
        end = time.monotonic() + timeout
        while marker not in buf and time.monotonic() < end:
            r, _, _ = select.select([fd], [], [], 0.1)
            if r:
                try:
                    buf += os.read(fd, 65536)
                except (BlockingIOError, OSError):
                    pass
        return buf

    def _pico_session(self):
        fd = None
        try:
            path = self._pico_path()
            if not path:
                self.stats["link"] = "no pico"
                time.sleep(1)
                return
            fd = os.open(path, os.O_RDWR | os.O_NOCTTY)
            tty.setraw(fd)
            os.set_blocking(fd, False)
            os.write(fd, b"x")                       # stop any stream left running
            self._read_until(fd, b"\nSTREAM END", 0.5)
            os.write(fd, b"s")
            buf = self._read_until(fd, b"STREAM ", 15)
            buf += self._read_until(fd, b"\n", 2) if b"STREAM " in buf else b""
            m = re.search(rb"STREAM START fs=([\d.]+) std=(\d+)", buf)
            if not m:
                self.stats["link"] = "no signal"
                time.sleep(0.5)
                return
            self.fs_std = int(m.group(2))
            self.stats["fs_in"] = self.fs_std
            self.stats["link"] = "streaming"
            self.dec.reset()
            if self.sim is not None:
                self.sim.reset()
            data = buf.split(b"STREAM START", 1)[1].split(b"\n", 1)[1]
            self.streaming = True
            log(f"stream start: fs={m.group(1).decode()} std={self.fs_std}")
            last_data = time.monotonic()
            win_t, win_frames = time.monotonic(), 0
            self._push(self.dec.feed(data), time.monotonic())
            while not self.stop:
                r, _, _ = select.select([fd], [], [], 0.1)
                now = time.monotonic()
                if r:
                    chunk = os.read(fd, 65536)
                    if chunk:
                        last_data = now
                        win_frames += len(chunk) // 4
                        self._push(self.dec.feed(chunk), now)
                if now - last_data > 0.5:
                    log("stream: no data for 0.5 s (signal lost?) -> restart")
                    break
                if now - win_t >= self.RATE_WINDOW_S:
                    rate = win_frames / (now - win_t)
                    self.stats["in_rate"] = rate
                    if abs(rate / self.fs_std - 1) > 0.01:
                        log(f"stream: input rate {rate:.0f} != {self.fs_std} -> restart (rate change?)")
                        break
                    win_t, win_frames = now, 0
            self.streaming = False
            self.stats["link"] = "restarting"
            os.write(fd, b"x")
            self._read_until(fd, b"\nSTREAM END", 2)
        except (OSError, termios.error) as e:
            self.streaming = False
            self.stats["link"] = f"error {e.args[0] if e.args else e}"
            time.sleep(1)
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    # --- the interface's own S/PDIF input (ALSA capture) ---------------------

    def _select_capture_source(self):
        """Point the interface's capture mux at its S/PDIF receiver (MAYA U5: 'PCM Capture
        Source' = 'Spdif Rx'); the setting lives in the device, so it is applied on every open."""
        m = re.search(r"CARD=([^,]+)", self.cap_dev)
        if not self.cap_source or self.cap_source.lower() == "none" or not m:
            return
        import subprocess
        r = subprocess.run(["amixer", "-q", "-c", m.group(1), "cset", "name=PCM Capture Source", self.cap_source],
                           capture_output=True, text=True)
        if r.returncode:
            log(f"could not set {m.group(1)} capture source to {self.cap_source!r}: {r.stderr.strip()}")

    def _capture_session(self):
        import alsaaudio
        try:
            self._select_capture_source()
            pcm = alsaaudio.PCM(alsaaudio.PCM_CAPTURE, alsaaudio.PCM_NORMAL, device=self.cap_dev, channels=2,
                                rate=self.cap_rate, format=alsaaudio.PCM_FORMAT_S16_LE,
                                periodsize=CAPTURE_PERIOD, periods=4)
        except alsaaudio.ALSAAudioError as e:
            self.stats["link"] = "no input device"
            if self.cap_fail % 30 == 0:
                log(f"cannot open capture {self.cap_dev}: {e} (retrying every 1 s)")
            self.cap_fail += 1
            time.sleep(1)
            return
        self.cap_fail = 0
        rate = self.cap_rate
        try:
            self.fs_std = rate
            self.stats["fs_in"] = rate
            self.stats["link"] = "streaming"
            self.dec.reset()
            if self.sim is not None:
                self.sim.reset()
            self.streaming = True
            log(f"capture start: {self.cap_dev} ({self.cap_source}) {rate} Hz")
            win_t = t_pico = time.monotonic()
            win_frames = 0
            while not self.stop:
                try:
                    n, data = pcm.read()
                except alsaaudio.ALSAAudioError as e:
                    n, data = -1, str(e)
                now = time.monotonic()
                if n < 0:                                # overrun or device gone: reopen
                    self.stats["in_xruns"] += 1
                    log(f"capture: read failed ({data or n}) -> reopen")
                    break
                if n:
                    win_frames += n
                    self._push(self.dec.feed(data[:n * 4]), now)
                if now - win_t >= self.RATE_WINDOW_S:
                    measured = win_frames / (now - win_t)
                    self.stats["in_rate"] = measured
                    near = min(CAPTURE_RATES, key=lambda r: abs(r - measured))
                    if near != rate and abs(measured / near - 1) < 0.01:
                        # the interface follows the incoming clock: reopen at the source's rate
                        log(f"capture: input runs at {measured:.0f} Hz, not {rate} -> reopen at {near}")
                        self.cap_rate = near
                        break
                    win_t, win_frames = now, 0
                if self.source == "auto" and now - t_pico >= 1.0:
                    t_pico = now
                    if self._pico_path():
                        log("capture: Pico appeared -> switching input to the Pico")
                        break
        finally:
            self.streaming = False
            self.stats["link"] = "restarting"
            try:
                pcm.close()
            except alsaaudio.ALSAAudioError:
                pass


class AlsaOut:
    """Blocking ALSA writer that re-opens the device after an xrun (pyalsaaudio
    has no prepare(), and a PCM left in XRUN keeps failing)."""

    def __init__(self, device, fmt, period, periods, stats, analog_db=None, mixer="Speaker", open_timeout=0.0):
        import alsaaudio
        self.alsa = alsaaudio
        self.analog_db, self.mixer = analog_db, mixer
        self.open_timeout = open_timeout
        m = re.search(r"CARD=([^,]+)", device)
        self.card = m.group(1) if m else None
        self.args = dict(device=device, channels=OUT_CH, rate=OUT_RATE, periodsize=period, periods=periods,
                         format={"S16_LE": alsaaudio.PCM_FORMAT_S16_LE, "S24_3LE": alsaaudio.PCM_FORMAT_S24_3LE,
                                 "S32_LE": alsaaudio.PCM_FORMAT_S32_LE}[fmt])
        self.stats = stats
        self.pcm = None
        self._open()

    def _open(self):
        if self.pcm is not None:
            try:
                self.pcm.close()
            except self.alsa.ALSAAudioError:
                pass
            self.pcm = None
        # unattended use: the interface may be absent (not plugged yet, unplugged,
        # or still held by another program) -> keep retrying instead of exiting
        tries = 0
        while True:
            try:
                self.pcm = self.alsa.PCM(self.alsa.PCM_PLAYBACK, self.alsa.PCM_NORMAL, **self.args)
                if tries:
                    log(f"output device {self.args['device']} opened after {tries} retries")
                self._set_analog_level()
                return
            except self.alsa.ALSAAudioError as e:
                if self.open_timeout and tries >= self.open_timeout:
                    raise SystemExit(f"cannot open {self.args['device']}: {e} (gave up after {tries} s)")
                if tries % 30 == 0:
                    log(f"cannot open {self.args['device']}: {e} (retrying every 1 s)")
                tries += 1
                time.sleep(1.0)

    def queued(self):
        """Frames waiting in the ALSA buffer (written, not yet played)."""
        try:
            return self.args["periodsize"] * self.args["periods"] - self.pcm.htimestamp()[2]
        except (self.alsa.ALSAAudioError, AttributeError, IndexError, TypeError):
            return self.args["periodsize"] * (self.args["periods"] - 1)

    def _set_analog_level(self):
        """The interface's own analog volume survives in the device and was once
        found at -45 dB, so it is (re)applied every time the device is opened."""
        if self.analog_db is None or not self.card:
            return
        import subprocess
        r = subprocess.run(["amixer", "-q", "-c", self.card, "--", "sset", self.mixer, f"{self.analog_db:g}dB"],
                           capture_output=True, text=True)
        if r.returncode:
            log(f"could not set {self.card}/{self.mixer} to {self.analog_db:g} dB: {r.stderr.strip()}")
        else:
            log(f"analog output level {self.card}/{self.mixer} = {self.analog_db:g} dB")

    def write(self, data):
        try:
            if self.pcm.write(data) >= 0:
                return
        except self.alsa.ALSAAudioError:
            pass
        self.stats["xruns"] += 1
        self._open()
        try:
            self.pcm.write(data)
        except self.alsa.ALSAAudioError:
            pass


def to_bytes(y, fmt):
    y = np.ascontiguousarray(np.clip(y.T, -1.0, 1.0))      # (n, ch) interleaved
    if fmt == "S16_LE":
        return (y * 32767.0).round().astype("<i2").tobytes()
    if fmt == "S32_LE":
        return (y * 2147483647.0).round().astype("<i4").tobytes()
    i = (y * 8388607.0).round().astype("<i4")
    return i.view(np.uint8).reshape(-1, 4)[:, :3].tobytes()   # S24_3LE


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--device", default="hw:CARD=U5,DEV=0")
    ap.add_argument("--format", default="S24_3LE", choices=["S16_LE", "S24_3LE", "S32_LE"])
    ap.add_argument("--period", type=int, default=240)
    ap.add_argument("--periods", type=int, default=4)
    ap.add_argument("--target-ms", type=float, default=25.0)
    ap.add_argument("--max-extra-ms", type=float, default=150.0)
    ap.add_argument("--recenter-ms", type=float, default=30.0,
                    help="drop excess input when the filtered level is this far above target")
    ap.add_argument("--sim-drift-ppm", type=float, default=0.0)
    ap.add_argument("--dsp-config", default=os.path.expanduser("~/.config/spdif-pipeline/dsp.json"),
                    help="DSP settings (created with defaults if missing, reloaded when edited)")
    ap.add_argument("--http", default="0.0.0.0:8080", help="control page / API address, 'off' to disable")
    ap.add_argument("--mute-out", default="", help="comma list of output channels forced silent (tests)")
    ap.add_argument("--open-timeout", type=float, default=0.0,
                    help="give up if the output device cannot be opened for this many seconds (0 = retry forever)")
    ap.add_argument("--tap-post", help="write the post-DSP output (float32, 6ch interleaved) to this file")
    ap.add_argument("--analog-db", default="config",
                    help="interface analog output level (ALSA mixer 'Speaker'), applied on every open: 'config' follows "
                         "analog_db in the DSP config (set from the control page), a number fixes it, 'none' leaves it")
    ap.add_argument("--seconds", type=float, default=0, help="exit after this long (0 = run forever)")
    ap.add_argument("--status-every", type=float, default=2.0)
    ap.add_argument("--tap", help="also write the produced output (float32, 6ch interleaved) to this file")
    ap.add_argument("--input", default="auto", choices=["auto", "pico", "spdif"],
                    help="pico: Pico 2 over USB; spdif: the interface's own optical input (ALSA capture); "
                         "auto: the Pico when it is plugged in, otherwise the interface input")
    ap.add_argument("--capture-device", default="hw:CARD=U5,DEV=0", help="ALSA capture device for --input spdif")
    ap.add_argument("--capture-source", default="Spdif Rx",
                    help="value for the card's 'PCM Capture Source' mixer control ('none' to leave it)")
    ap.add_argument("--tty", help="Pico tty (default: first /dev/ttyACM*)")
    a = ap.parse_args()
    tap = open(a.tap, "wb") if a.tap else None
    tap_post = open(a.tap_post, "wb") if a.tap_post else None
    mute_idx = [DSP_CH.index(c) for c in a.mute_out.split(",") if c]
    sys.setswitchinterval(0.001)       # let the output loop get the GIL back quickly after each blocking write

    try:
        os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(40))
        rt = "SCHED_FIFO"
    except (PermissionError, AttributeError, OSError):
        rt = "normal priority"

    stats = collections.defaultdict(int)
    stats.update(mode="idle", codec="-", link="starting", fs_in=0, input="")
    dsp = Dsp(a.dsp_config, OUT_RATE) if Dsp else None
    if dsp is None:
        log(f"WARNING: DSP disabled ({DSP_IMPORT_ERROR}); install python3-scipy. Running as plain passthrough.")
    analog_cfg = a.analog_db.lower() == "config"
    if analog_cfg:
        analog_db = float(dsp.cfg["analog_db"]) if dsp else 0.0
    else:
        analog_db = None if a.analog_db.lower() == "none" else float(a.analog_db)
    pcm = AlsaOut(a.device, a.format, a.period, a.periods, stats, analog_db, open_timeout=a.open_timeout)
    fifo = Fifo()
    reader = InputReader(fifo, stats, a.input, a.tty, a.capture_device, a.capture_source, a.sim_drift_ppm)
    if dsp:
        reader.dec.night = lambda: bool(dsp.cfg["night_mode"])
    reader.start()

    def night_changed():
        reader.dec.reset_codecs = True

    if dsp and a.http.lower() != "off":
        host, port = a.http.rsplit(":", 1)
        web.start(dsp, stats, host, int(port), on_night=night_changed)
    log(f"output {a.device} {OUT_CH}ch {a.format} {OUT_RATE} Hz, period {a.period}x{a.periods}, "
        f"target {a.target_ms} ms, {rt}, DSP {a.dsp_config}, control http://{a.http}"
        + (f", SIMULATED source drift {a.sim_drift_ppm:+.0f} ppm" if a.sim_drift_ppm else ""))

    zeros = np.zeros((OUT_CH, a.period), np.float32)

    def emit(y):
        """DSP, optional post tap and test mutes, then the blocking ALSA write (paces the loop)."""
        if dsp:
            y = dsp.process(y)
        if tap_post:
            tap_post.write(y.T.tobytes())
        if mute_idx:
            y[mute_idx] = 0.0
        pcm.write(to_bytes(y, a.format))

    rs = VarResampler(OUT_CH)
    fs_in = None
    ctl = None
    playing = False
    night = dsp.cfg["night_mode"] if dsp else False
    t_cfg = time.monotonic()
    t_start = time.monotonic()
    t_status = t_start
    dt = a.period / OUT_RATE
    ppm_acc, ppm_n = 0.0, 0
    block_max = 0.0
    t_play, settled = 0.0, True
    # latency: (start index in the pushed input stream, frames, t_ref) per FIFO block
    lat_blocks = collections.deque()
    lat_hist = collections.deque(maxlen=400)       # last ~2 s of per-period measurements
    pushed_total = 0
    t_fed = time.monotonic()
    t_loop = time.monotonic()
    while True:
        now0 = time.monotonic()
        if now0 - t_loop > 0.015 and ctl is not None:
            log(f"output loop stalled {1000 * (now0 - t_loop):.0f} ms (playing={playing}, "
                f"level={rs.pending() / max(fs_in or 1, 1) * 1000:.0f} ms, xruns={stats['xruns']})")
        t_loop = now0
        if a.seconds and time.monotonic() - t_start > a.seconds:
            break
        if dsp and now0 - t_cfg >= 1.0:            # pick up hand edits of the DSP config file
            t_cfg = now0
            dsp.load()
            if dsp.cfg["night_mode"] != night:
                night = dsp.cfg["night_mode"]
                night_changed()
            if analog_cfg and dsp.cfg["analog_db"] != pcm.analog_db:
                # amixer takes a few ms to start: keep it off the output loop
                pcm.analog_db = dsp.cfg["analog_db"]
                threading.Thread(target=pcm._set_analog_level, daemon=True).start()
        if ctl is not None:
            stats["level_ms"] = round(ctl.level_ms, 1)
            stats["corr_ppm"] = round(ctl.ppm, 1)
        # source rate (re)configuration
        if reader.fs_std and reader.fs_std != fs_in:
            fs_in = reader.fs_std
            rs.reset()
            fifo.clear()
            ctl = DriftController(a.target_ms * fs_in / 1000.0, fs_in)
            playing = False
            block_max = 0.0
            lat_blocks.clear()
            lat_hist.clear()
            pushed_total = 0
            log(f"configured for source {fs_in} Hz (nominal ratio {fs_in / OUT_RATE:.6f})")
        for blk, t_ref in fifo.take_all():
            t_fed = now0
            rs.push(blk)
            block_max = max(block_max * 0.999, blk.shape[1])
            lat_blocks.append((pushed_total, blk.shape[1], t_ref))
            pushed_total += blk.shape[1]
        if ctl is None:
            emit(zeros)
            continue
        nominal = fs_in / OUT_RATE
        level = rs.pending()
        if not playing:
            # input arrives in blocks (AC-3 1536, DTS 512 frames), so the level is a
            # sawtooth whose mean sits half a block below its peak: start at
            # target + block/2 so the mean starts on target
            if level >= ctl.target + block_max / 2:
                playing = True
                ctl.reset(keep_integral=True)
                t_play = time.monotonic()
                settled = False
            else:
                # e.g. the last burst of a stream, shorter than the start threshold: left
                # here it would come out in front of the next sound, seconds later
                if level > 0 and now0 - t_fed > STALE_S:
                    rs.reset()
                    lat_blocks.clear()
                emit(zeros)
                continue
        if level > ctl.target + a.max_extra_ms * fs_in / 1000.0:
            rs.discard(level - ctl.target)
            stats["overflows"] += 1
            ctl.reset(keep_integral=True)
            level = rs.pending()
        ratio = nominal * (1.0 + ctl.corr)
        if not rs.can_produce(a.period, ratio):
            if reader.streaming:
                stats["underruns"] += 1
            playing = False
            lat_blocks.clear()
            emit(rs.drain(a.period, ratio))
            continue
        # input index of this period's first output sample -> its block and arrival time
        idx = pushed_total - rs.pending()
        while lat_blocks and lat_blocks[0][0] + lat_blocks[0][1] <= idx:
            lat_blocks.popleft()
        cur = lat_blocks[0] if lat_blocks and lat_blocks[0][0] <= idx else None
        y = rs.produce(a.period, ratio)
        if tap:
            tap.write(y.T.astype(np.float32).tobytes())
        ctl.update(rs.pending(), dt)
        # far off target (start-up, after an xrun or a stall): re-centre at once
        # instead of slewing at the +-1000 ppm limit; keep the drift estimate
        if ctl.lp is not None and ctl.lp - ctl.target > a.recenter_ms * fs_in / 1000.0:
            excess = ctl.lp - ctl.target
            rs.discard(excess)
            stats["recenters"] += 1
            ctl.shift(-excess)
        # one-shot settle 2 s into playback: by then the moving average shows where
        # the sawtooth mean really sits; drop any excess so the loop starts on target
        # (otherwise it slews for ~20 s at up to several hundred ppm)
        if not settled and time.monotonic() - t_play > 2.0:
            settled = True
            excess = ctl.win_sum / max(1, len(ctl.win)) - ctl.target
            if excess > 0.002 * fs_in:
                rs.discard(excess)
                stats["settle_ms"] = round(excess / fs_in * 1000, 1)
                ctl.shift(-excess)
            ctl.integ = 0.0
        ppm_acc += ctl.ppm
        ppm_n += 1
        emit(y)
        now = time.monotonic()
        if cur is not None:
            queued = pcm.queued()
            t_out = now + (queued - a.period) / OUT_RATE     # when this period's first sample leaves ALSA
            lat_hist.append(t_out - (cur[2] + (idx - cur[0]) / fs_in))
            if len(lat_hist) >= 50 and len(lat_hist) % 50 == 0:
                stats["latency_ms"] = round(1000 * float(np.median(lat_hist)), 1)
                stats["latency_out_ms"] = round(1000 * queued / OUT_RATE, 1)
        if now - t_status >= a.status_every:
            log(f"status input={stats['input']} link={stats['link']} mode={stats['mode']} codec={stats['codec']} fs_in={stats['fs_in']} "
                f"in_rate={stats.get('in_rate', 0):.1f} level={ctl.level_ms:.1f}ms corr={ppm_acc / max(1, ppm_n):+.1f}ppm "
                f"bursts={stats['bursts']} underruns={stats['underruns']} overflows={stats['overflows']} "
                f"recenters={stats['recenters']} settle={stats['settle_ms']}ms decode_err={stats['decode_err']} "
                f"xruns={stats['xruns']} in_xruns={stats['in_xruns']} latency={stats['latency_ms']}ms")
            t_status, ppm_acc, ppm_n = now, 0.0, 0
    reader.stop = True
    if tap:
        tap.close()
    if tap_post:
        tap_post.close()
    log(f"exit: underruns={stats['underruns']} overflows={stats['overflows']} recenters={stats['recenters']} "
        f"xruns={stats['xruns']} "
        f"decode_err={stats['decode_err']} bursts={stats['bursts']}")


if __name__ == "__main__":
    main()

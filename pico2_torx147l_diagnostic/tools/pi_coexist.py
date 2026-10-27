#!/usr/bin/env python3
"""USB coexistence test on the Raspberry Pi (stdlib only).

Plays 6 channels on the MAYA (ALSA hw device) while receiving the Pico 2 stream
on /dev/ttyACM*. FL/FR carry an IEC 61937 file (from `ffmpeg -f spdif`), so if
the MAYA mirrors FL/FR to its optical output and that is looped into the TORX,
the Pico captures the same bursts back. FC/LFE/RL/RR carry sines at -20 dBFS.

Checks:
  * aplay underruns (xruns) while the Pico stream is running
  * Pico STREAM END counters (errors, run/frame overruns)
  * received frame rate vs the Pi clock (ppm)
  * IEC 61937 bursts: spacing must be constant (no lost frames) and every
    received burst must be byte-identical to a burst in the played file
  * vcgencmd throttled before/after

usage: pi_coexist.py --spdif ac3_spdif.raw [--seconds 60] [--fmt S16_LE|S24_3LE]
                     [--alsa hw:CARD=U5,DEV=0] [--tty /dev/ttyACM0] [--out cap.raw]
"""
import argparse
import array
import glob
import math
import os
import re
import select
import subprocess
import sys
import termios
import threading
import time
import tty

RATE = 48000
SINES = {2: 659, 3: 60, 4: 880, 5: 1046}  # channel index -> Hz (FC, LFE, RL, RR)


def playback_blocks(spdif, seconds, fmt):
    """Yield 1-second interleaved 6ch blocks (keeps memory small on a 512 MB Pi)."""
    words = array.array("h")
    words.frombytes(spdif[: len(spdif) // 4 * 4])
    fl_all, fr_all = words[0::2], words[1::2]
    nfile = len(fl_all)
    # integer-Hz sines repeat exactly every second
    sines = [array.array("h", (int(3277 * math.sin(2 * math.pi * SINES[c] * i / RATE)) for i in range(RATE)))
             for c in (2, 3, 4, 5)]
    pos = 0
    for _ in range(int(math.ceil(seconds))):
        idx = [(pos + i) % nfile for i in (0, RATE)]
        if idx[0] < idx[1]:
            fl, fr = fl_all[idx[0]:idx[1]], fr_all[idx[0]:idx[1]]
        else:
            fl = fl_all[idx[0]:] + fl_all[:idx[1]]
            fr = fr_all[idx[0]:] + fr_all[:idx[1]]
        pos = (pos + RATE) % nfile
        chans = [fl, fr] + sines
        if fmt == "S16_LE":
            out = array.array("h", bytes(RATE * 12))
            for c, data in enumerate(chans):
                out[c::6] = data
            yield out.tobytes()
        else:
            # S24_3LE: 16-bit value in the top two bytes, low byte 0
            out = bytearray(RATE * 18)
            for c, data in enumerate(chans):
                b = data.tobytes()
                out[c * 3 + 1::18] = b[0::2]
                out[c * 3 + 2::18] = b[1::2]
            yield bytes(out)


def throttled():
    try:
        return subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True).stdout.strip()
    except OSError:
        return "n/a"


def bursts(buf):
    """IEC 61937 bursts in an s16le-stereo byte buffer: list of (frame_index, bytes)."""
    out = []
    i = 0
    sync = b"\x72\xf8\x1f\x4e"  # Pa=0xF872, Pb=0x4E1F little-endian
    while True:
        j = buf.find(sync, i)
        if j < 0 or j + 8 > len(buf):
            break
        if j % 4:
            i = j + 1
            continue
        pd = buf[j + 6] | (buf[j + 7] << 8)
        pc = buf[j + 4] | (buf[j + 5] << 8)
        nbytes = 8 + ((pd + 7) // 8 if (pc & 0x1f) in (1, 11, 12, 13) else pd)
        nbytes += nbytes & 1
        if j + nbytes > len(buf):
            break
        out.append((j // 4, buf[j:j + nbytes]))
        i = j + 4
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--spdif", required=True)
    ap.add_argument("--seconds", type=float, default=60)
    ap.add_argument("--fmt", default="S24_3LE", choices=["S16_LE", "S24_3LE"])
    ap.add_argument("--alsa", default="hw:CARD=U5,DEV=0")
    ap.add_argument("--tty")
    ap.add_argument("--out", default="/tmp/pi_cap.raw")
    ap.add_argument("--period-us", type=int, default=5000)
    ap.add_argument("--buffer-us", type=int, default=40000)
    a = ap.parse_args()

    ttys = sorted(glob.glob("/dev/ttyACM*"))
    tty_path = a.tty or (ttys[0] if ttys else None)
    if not tty_path:
        sys.exit("no /dev/ttyACM* (Pico not enumerated)")
    spdif = open(a.spdif, "rb").read()
    print(f"6ch {a.fmt} playback on {a.alsa}, Pico on {tty_path}; throttled before: {throttled()}")

    aplay = subprocess.Popen(["aplay", "-D", a.alsa, "-c", "6", "-r", str(RATE), "-f", a.fmt, "-t", "raw",
                              f"--period-time={a.period_us}", f"--buffer-time={a.buffer_us}", "-q"],
                             stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    aplay_err = []

    def feed():
        try:
            for block in playback_blocks(spdif, a.seconds + 6, a.fmt):
                aplay.stdin.write(block)
            aplay.stdin.close()
        except BrokenPipeError:
            pass

    def errs():
        for line in aplay.stderr:
            aplay_err.append(line.decode(errors="replace").rstrip())

    threading.Thread(target=feed, daemon=True).start()
    threading.Thread(target=errs, daemon=True).start()
    time.sleep(2.0)

    fd = os.open(tty_path, os.O_RDWR | os.O_NOCTTY)
    tty.setraw(fd)
    termios.tcflush(fd, termios.TCIOFLUSH)
    load0 = os.getloadavg()

    def read_until(marker, timeout):
        buf = b""
        end = time.time() + timeout
        while marker not in buf and time.time() < end:
            try:
                buf += os.read(fd, 65536)
            except BlockingIOError:
                time.sleep(0.01)
        return buf

    os.set_blocking(fd, False)
    os.write(fd, b"s")
    head = read_until(b"STREAM START", 8)
    if b"STREAM START" not in head:
        aplay.kill()
        sys.exit(f"no STREAM START (is optical looped back and the MAYA mirroring FL/FR?): {head[-300:]!r}")
    rest = head.split(b"STREAM START", 1)[1]
    while b"\n" not in rest:
        rest += read_until(b"\n", 2)
    hdr, data = rest.split(b"\n", 1)
    print("STREAM START" + hdr.decode(errors="replace"))
    data = bytearray(data)
    t_start = time.monotonic()
    end = t_start + a.seconds
    per_sec = []
    sec_mark, sec_bytes = t_start + 1.0, 0
    while True:
        now = time.monotonic()
        if now >= end:
            break
        if now >= sec_mark:
            per_sec.append(sec_bytes // 4)
            sec_mark += 1.0
            sec_bytes = 0
        r, _, _ = select.select([fd], [], [], 0.05)
        if r:
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                continue
            data += chunk
            sec_bytes += len(chunk)
    t_stop = time.monotonic()
    os.write(fd, b"x")
    data += read_until(b"STREAM END", 5)
    if b"\nSTREAM END" in data and b"\n" not in data.rsplit(b"\nSTREAM END", 1)[1]:
        data += read_until(b"\n", 2)
    os.close(fd)
    load1 = os.getloadavg()
    aplay.wait(timeout=30)

    if b"\nSTREAM END" not in data:
        sys.exit("no STREAM END")
    payload, tail = data.rsplit(b"\nSTREAM END", 1)
    payload = bytes(payload[: len(payload) // 4 * 4])
    open(a.out, "wb").write(payload)
    print("STREAM END" + tail.split(b"\n")[0].decode(errors="replace"))

    m_sent = re.search(rb"frames_sent=(\d+) frames=(\d+)", tail)
    if m_sent:
        backlog = int(m_sent.group(2)) - int(m_sent.group(1))
        print(f"Pico backlog at stop: {backlog} frames ({backlog / RATE * 1000:.0f} ms not yet sent over USB)")
    if per_sec:
        print(f"frames received per second: min={min(per_sec)} max={max(per_sec)} "
              f"seconds<47000={sum(1 for x in per_sec if x < 47000)}/{len(per_sec)}")
    nframes = len(payload) // 4
    secs = t_stop - t_start
    print(f"received {nframes} frames in {secs:.2f}s on the Pi clock = {nframes/secs:.1f} frames/s "
          f"({(nframes/secs/RATE-1)*1e6:+.0f} ppm incl. start/stop slop) -> {a.out}")

    ref = {b for _, b in bursts(spdif)}
    got = bursts(payload)
    spacing = [got[k + 1][0] - got[k][0] for k in range(len(got) - 1)]
    sp_set = {}
    for s in spacing:
        sp_set[s] = sp_set.get(s, 0) + 1
    match = sum(1 for _, b in got if b in ref)
    print(f"IEC 61937 bursts: {len(got)} received, {match} byte-identical to the file, spacing histogram {sp_set}")

    xruns = [l for l in aplay_err if "underrun" in l.lower() or "xrun" in l.lower()]
    print(f"aplay: rc={aplay.returncode}, underrun messages={len(xruns)}" + (f" e.g. {xruns[0]}" if xruns else ""))
    if aplay_err and not xruns:
        print("aplay stderr:", aplay_err[:3])
    print(f"load avg {load0[0]:.2f} -> {load1[0]:.2f}; throttled after: {throttled()}")

    m = re.search(rb"parity_err=(\d+) bit_err=(\d+) pre_err=(\d+) sync_loss=(\d+) seq_err=(\d+) "
                  rb"frame_overruns=(\d+) run_overruns=(\d+)", tail)
    pico_ok = bool(m) and all(int(x) == 0 for x in m.groups())
    ok = pico_ok and not xruns and got and match == len(got) and len(sp_set) == 1
    print("COEXIST", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

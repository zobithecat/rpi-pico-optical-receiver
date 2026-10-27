#!/usr/bin/env python3
"""Measure the Pico -> host USB CDC ceiling with the firmware 't'/'T' test (stdlib only).

The Pico sends an incrementing uint32 counter as fast as its CDC FIFO drains.
This reads it through the tty (as a real receiver would), checks the counter
for loss/corruption and reports the rate. Optionally plays 6 channels on the
MAYA at the same time to load the shared hub.

usage: pi_tput.py [--long] [--play none|s16|s24] [--alsa hw:CARD=U5,DEV=0] [--tty /dev/ttyACM0]
"""
import argparse
import array
import glob
import math
import os
import select
import subprocess
import sys
import threading
import time
import tty

RATE = 48000


def sine_block(fmt):
    freqs = [440, 554, 659, 60, 880, 1046]
    if fmt == "s16":
        out = array.array("h", bytes(RATE * 12))
        for c, f in enumerate(freqs):
            out[c::6] = array.array("h", (int(3277 * math.sin(2 * math.pi * f * i / RATE)) for i in range(RATE)))
        return out.tobytes()
    out = bytearray(RATE * 18)
    for c, f in enumerate(freqs):
        s = array.array("h", (int(3277 * math.sin(2 * math.pi * f * i / RATE)) for i in range(RATE))).tobytes()
        out[c * 3 + 1::18] = s[0::2]
        out[c * 3 + 2::18] = s[1::2]
    return bytes(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--long", action="store_true", help="60 s test ('T') instead of 10 s ('t')")
    ap.add_argument("--play", default="none", choices=["none", "s16", "s24"])
    ap.add_argument("--alsa", default="hw:CARD=U5,DEV=0")
    ap.add_argument("--tty")
    a = ap.parse_args()

    ttys = sorted(glob.glob("/dev/ttyACM*"))
    path = a.tty or (ttys[0] if ttys else None)
    if not path:
        sys.exit("no /dev/ttyACM*")

    aplay = None
    if a.play != "none":
        blk = sine_block(a.play)
        fmt = "S16_LE" if a.play == "s16" else "S24_3LE"
        aplay = subprocess.Popen(["aplay", "-q", "-D", a.alsa, "-c", "6", "-r", str(RATE), "-f", fmt, "-t", "raw",
                                  "--period-time=5000", "--buffer-time=40000"],
                                 stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        stop = threading.Event()

        def feed():
            try:
                while not stop.is_set():
                    aplay.stdin.write(blk)
            except BrokenPipeError:
                pass

        threading.Thread(target=feed, daemon=True).start()
        time.sleep(1.5)

    fd = os.open(path, os.O_RDWR | os.O_NOCTTY)
    tty.setraw(fd)
    os.set_blocking(fd, False)
    # drain diagnostic text
    t = time.time()
    while time.time() - t < 0.3:
        try:
            os.read(fd, 65536)
        except BlockingIOError:
            time.sleep(0.01)

    os.write(fd, b"T" if a.long else b"t")
    buf = bytearray()
    deadline = time.time() + 5
    while b"TPUT START" not in buf or b"\n" not in buf.split(b"TPUT START", 1)[1]:
        if time.time() > deadline:
            sys.exit(f"no TPUT START: {bytes(buf[-200:])!r}")
        r, _, _ = select.select([fd], [], [], 0.1)
        if r:
            buf += os.read(fd, 65536)
    data = bytearray(buf.split(b"TPUT START", 1)[1].split(b"\n", 1)[1])
    t0 = time.monotonic()
    per_sec, mark, sec_bytes = [], t0 + 1, 0
    while True:
        tail = data[-300:]
        if b"\nTPUT END" in tail and tail.endswith(b"\n"):
            break  # END line complete
        r, _, _ = select.select([fd], [], [], 0.5)
        now = time.monotonic()
        while now >= mark:
            per_sec.append(sec_bytes)
            sec_bytes = 0
            mark += 1
        if r:
            chunk = os.read(fd, 65536)
            data += chunk
            sec_bytes += len(chunk)
        if now - t0 > 75:
            break
    os.close(fd)
    if aplay:
        stop.set()
        aplay.kill()
        errs = aplay.stderr.read().decode(errors="replace")
    else:
        errs = ""

    payload, tail = bytes(data).rsplit(b"\nTPUT END", 1)
    payload = payload[: len(payload) // 4 * 4]
    w = array.array("I")
    w.frombytes(payload)
    gaps = sum(1 for i in range(1, len(w)) if w[i] != (w[i - 1] + 1) & 0xffffffff)
    print(f"play={a.play}: Pico says TPUT END{tail.decode(errors='replace').strip()}")
    full = per_sec[1:-1] or per_sec
    print(f"  host received {len(payload)} bytes, counter words={len(w)}, discontinuities={gaps}, "
          f"first={w[0] if w else None}")
    if full:
        print(f"  host per-second KB/s: min={min(full)/1000:.1f} median={sorted(full)[len(full)//2]/1000:.1f} "
              f"max={max(full)/1000:.1f}  (need 192.0 for 48 kHz s16 stereo)")
    if errs.strip():
        print("  aplay stderr:", errs.strip().splitlines()[:3])
    try:
        th = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True).stdout.strip()
        clk = subprocess.run(["vcgencmd", "measure_clock", "arm"], capture_output=True, text=True).stdout.strip()
        print(f"  {th} {clk}")
    except OSError:
        pass


if __name__ == "__main__":
    main()

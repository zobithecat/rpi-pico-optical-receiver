#!/usr/bin/env python3
"""Long-running monitor: one timestamped line per capture, survives USB replug.

usage: monitor.py [--seconds 600] [--log records/monitor_log.txt]
"""
import argparse
import glob
import re
import sys
import time

import serial

HEAD = re.compile(r"^#(\d+) (.+?) \| (.*)$")
CAPT = re.compile(r"edges=(\d+) \(([\d.]+)/s\)")
BMC = re.compile(r"fs=([\d.]+) Hz")
RUN = re.compile(r"run ns: min=([\d.]+) p1=([\d.]+) p50=([\d.]+) p99=([\d.]+) max=([\d.]+)")


def emit(log, text):
    line = f"{time.strftime('%H:%M:%S')} {text}"
    print(line, flush=True)
    log.write(line + "\n")
    log.flush()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=600)
    ap.add_argument("--log", default="records/monitor_log.txt")
    a = ap.parse_args()
    log = open(a.log, "a")
    emit(log, f"--- monitor start ({a.seconds:.0f}s)")
    end = time.time() + a.seconds
    cur = None
    s = None
    while time.time() < end:
        if s is None:
            ports = sorted(glob.glob("/dev/cu.usbmodem*"))
            if not ports:
                time.sleep(0.3)
                continue
            try:
                s = serial.Serial(ports[0], 115200, timeout=0.5)
                emit(log, f"[port open {ports[0]}]")
            except serial.SerialException:
                time.sleep(0.5)
                continue
        try:
            raw = s.readline()
        except (serial.SerialException, OSError):
            emit(log, "[port lost - USB disconnected?]")
            s = None
            continue
        line = raw.decode(errors="replace").rstrip()
        m = HEAD.match(line)
        if m:
            if cur:
                emit(log, cur)
            cur = f"#{m.group(1)} {m.group(2)} | {m.group(3)}"
        elif cur and (c := CAPT.search(line)):
            cur += f" | edges/s={float(c.group(2)):.0f}"
        elif cur and (r := RUN.search(line)):
            cur += f" | run ns p1/p50/p99={r.group(2)}/{r.group(3)}/{r.group(4)}"
        elif cur and (b := BMC.search(line)):
            cur += f" | fs={b.group(1)}"
        elif cur and "frames:" in line:
            errs = re.findall(r"(parity_err|bit_err|pre_err|sync_loss|seq_err)=(\d+)", line)
            bad = [f"{k}={v}" for k, v in errs if v != "0"]
            cov = re.search(r"coverage=([\d.]+)%", line)
            cur += f" | cov={cov.group(1) if cov else '?'}%" + (" " + " ".join(bad) if bad else "")
        elif line.startswith("!!"):
            emit(log, line)
        elif cur and "audio:" in line:
            cur += " |" + line.split("audio:")[1].split(" nonzeroA")[0]
    if cur:
        emit(log, cur)
    emit(log, "--- monitor end")


if __name__ == "__main__":
    sys.exit(main())

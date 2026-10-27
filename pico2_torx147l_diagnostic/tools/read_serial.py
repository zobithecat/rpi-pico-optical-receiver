#!/usr/bin/env python3
"""Read the diagnostic's USB serial output for N seconds, optionally tee to a log.

usage: read_serial.py [--port /dev/cu.usbmodemXXXX] [--seconds 10] [--log FILE] [--send h]
"""
import argparse
import glob
import sys
import time

import serial


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port")
    ap.add_argument("--seconds", type=float, default=10)
    ap.add_argument("--log")
    ap.add_argument("--send", help="characters to send after opening (e.g. h)")
    a = ap.parse_args()

    port = a.port
    if not port:
        ports = sorted(glob.glob("/dev/cu.usbmodem*"))
        if not ports:
            sys.exit("no /dev/cu.usbmodem* port found")
        port = ports[0]

    s = serial.Serial(port, 115200, timeout=0.2)
    if a.send:
        s.write(a.send.encode())
    log = open(a.log, "a") if a.log else None
    if log:
        log.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} port={port} seconds={a.seconds}\n")
    end = time.time() + a.seconds
    while time.time() < end:
        data = s.read(4096)
        if data:
            text = data.decode(errors="replace").replace("\r", "")
            sys.stdout.write(text)
            sys.stdout.flush()
            if log:
                log.write(text)
    if log:
        log.close()


if __name__ == "__main__":
    main()

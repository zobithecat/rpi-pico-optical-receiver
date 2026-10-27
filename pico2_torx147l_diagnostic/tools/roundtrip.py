#!/usr/bin/env python3
"""Optical S/PDIF round trip: Mac -> audio interface optical out -> TORX147L ->
Pico 2 stream mode -> USB -> this script.

Plays an s16le stereo 48 kHz file (PCM or an IEC 61937 wrap made with
`ffmpeg -i x.ac3 -c copy -f spdif x.raw`) on the named CoreAudio device, records
the Pico stream, then checks
  1. word level: the captured 16-bit words equal a contiguous span of the file;
  2. codec level (with --orig): packets demuxed from the capture by
     `ffmpeg -f spdif` match the original elementary stream's packets (framemd5).

usage: roundtrip.py --play x_spdif.raw [--orig x.ac3] [--device MAYA] [--seconds 8] [--out cap.raw]
"""
import argparse
import glob
import re
import subprocess
import sys
import time

import serial


def find_device_index(name):
    p = subprocess.run(["ffmpeg", "-hide_banner", "-f", "lavfi", "-i", "anullsrc", "-t", "0.01",
                        "-f", "audiotoolbox", "-list_devices", "true", "-"],
                       capture_output=True, text=True)
    for line in p.stderr.splitlines():
        m = re.search(r"\[(\d+)\]\s+.*?,\s*(.*)$", line)
        if m and name.lower() in m.group(2).lower():
            return int(m.group(1))
    sys.exit(f"audio device '{name}' not found:\n{p.stderr}")


def read_until(s, marker, timeout):
    buf = b""
    end = time.time() + timeout
    while marker not in buf and time.time() < end:
        buf += s.read(4096)
    return buf


def framemd5(args):
    p = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error"] + args +
                       ["-c", "copy", "-f", "framemd5", "-"], capture_output=True, text=True)
    md5s = [l.split(",")[-1].strip() for l in p.stdout.splitlines() if l and not l.startswith("#")]
    return md5s, p.stderr.strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--play", required=True)
    ap.add_argument("--orig")
    ap.add_argument("--device", default="MAYA")
    ap.add_argument("--seconds", type=float, default=8)
    ap.add_argument("--out", default="capture.raw")
    ap.add_argument("--port")
    a = ap.parse_args()

    port = a.port or sorted(glob.glob("/dev/cu.usbmodem*"))[0]
    idx = find_device_index(a.device)
    s = serial.Serial(port, 115200, timeout=0.2)
    s.reset_input_buffer()

    player = subprocess.Popen(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "s16le", "-ar", "48000",
                               "-ac", "2", "-i", a.play, "-f", "audiotoolbox", "-audio_device_index",
                               str(idx), "-"])
    try:
        time.sleep(1.0)
        s.reset_input_buffer()
        s.write(b"s")
        head = read_until(s, b"STREAM START", 8)
        if b"STREAM START" not in head:
            sys.exit(f"no STREAM START: {head[-400:]!r}")
        head += read_until(s, b"\n", 2) if not head.split(b"STREAM START", 1)[1].count(b"\n") else b""
        hdr_line, data = head.split(b"STREAM START", 1)[1].split(b"\n", 1)
        print("STREAM START" + hdr_line.decode(errors="replace"))
        end = time.time() + a.seconds
        while time.time() < end:
            data += s.read(65536)
        s.write(b"x")
        data += read_until(s, b"STREAM END", 5)
        data += read_until(s, b"\n", 2) if b"STREAM END" in data and not data.split(b"STREAM END")[-1].count(b"\n") else b""
    finally:
        player.terminate()
        player.wait()

    if b"\nSTREAM END" not in data:
        sys.exit("no STREAM END")
    payload, tail = data.rsplit(b"\nSTREAM END", 1)
    print("STREAM END" + tail.split(b"\n")[0].decode(errors="replace"))
    payload = payload[: len(payload) // 4 * 4]
    open(a.out, "wb").write(payload)
    nwords = len(payload) // 2
    print(f"captured {len(payload)} bytes = {len(payload)//4} frames ({len(payload)/4/48000:.2f} s) -> {a.out}")

    # 1. word-level comparison against the played file
    ref = open(a.play, "rb").read()
    ok_words = False
    if nwords > 64:
        # skip leading frames that may predate playback start; anchor on a non-trivial 32-byte probe
        probe_at = 0
        while probe_at + 32 <= len(payload) and payload[probe_at:probe_at + 32].count(0) > 24:
            probe_at += 4
        probe = payload[probe_at:probe_at + 32]
        pos = ref.find(probe)
        if pos < 0 or len(probe) < 32:
            print("word compare: probe not found in played file (data not bit-exact or all zeros)")
        else:
            start = pos - probe_at
            span = payload[max(0, -start):]
            refspan = ref[max(start, 0): max(start, 0) + len(span)]
            n = min(len(span), len(refspan)) // 2
            diff = sum(1 for i in range(0, n * 2, 2) if span[i:i + 2] != refspan[i:i + 2])
            print(f"word compare: aligned at file byte {start}, compared {n} words, mismatched {diff}"
                  f" ({len(span) - n*2} trailing bytes beyond file end)")
            ok_words = diff == 0

    # 2. codec-level comparison
    ok_codec = None
    if a.orig:
        cap_md5, cap_err = framemd5(["-f", "spdif", "-i", a.out])
        orig_md5, _ = framemd5(["-i", a.orig])
        if not cap_md5:
            print(f"codec compare: no packets demuxed from capture ({cap_err})")
            ok_codec = False
        else:
            try:
                i0 = orig_md5.index(cap_md5[0])
            except ValueError:
                i0 = -1
            match = sum(1 for k, m in enumerate(cap_md5) if 0 <= i0 and i0 + k < len(orig_md5) and orig_md5[i0 + k] == m)
            print(f"codec compare: {len(cap_md5)} packets demuxed, first = original packet #{i0}, "
                  f"{match}/{len(cap_md5)} identical to the original sequence"
                  + (f" | demux stderr: {cap_err[:200]}" if cap_err else ""))
            ok_codec = i0 >= 0 and match == len(cap_md5)

    verdict = ok_words and (ok_codec is not False)
    print("ROUNDTRIP", "PASS" if verdict else "FAIL")
    return 0 if verdict else 1


if __name__ == "__main__":
    sys.exit(main())

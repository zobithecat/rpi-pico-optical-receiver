#!/usr/bin/env python3
"""Pico CDC throughput via libusb-1.0 directly (ctypes, no pyusb), bypassing cdc_acm.

Detaches cdc_acm from the Pico CDC interfaces, raises DTR (the firmware only
writes while the host has the port "open"), keeps N large asynchronous bulk IN
transfers in flight on EP 0x82, runs the firmware throughput test ('t'/'T'),
checks the counter and reports the rate. cdc_acm is re-attached on release.

usage: pi_tput_libusb.py [--long] [--xfers 8] [--size 16384] [--play none|s16|s24]
"""
import argparse
import array
import ctypes as C
import sys
import threading
import time

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from pi_tput import sine_block  # noqa: E402

VID, PID = 0x2E8A, 0x0009
EP_IN, EP_OUT = 0x82, 0x02
BULK = 2
COMPLETED, TIMED_OUT, CANCELLED = 0, 2, 3


class Transfer(C.Structure):
    pass


CB = C.CFUNCTYPE(None, C.POINTER(Transfer))
Transfer._fields_ = [
    ("dev_handle", C.c_void_p), ("flags", C.c_uint8), ("endpoint", C.c_ubyte), ("type", C.c_ubyte),
    ("timeout", C.c_uint), ("status", C.c_int), ("length", C.c_int), ("actual_length", C.c_int),
    ("callback", CB), ("user_data", C.c_void_p), ("buffer", C.POINTER(C.c_ubyte)),
    ("num_iso_packets", C.c_int),
]


class Timeval(C.Structure):
    _fields_ = [("tv_sec", C.c_long), ("tv_usec", C.c_long)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--long", action="store_true")
    ap.add_argument("--xfers", type=int, default=8)
    ap.add_argument("--size", type=int, default=16384)
    ap.add_argument("--play", default="none", choices=["none", "s16", "s24"])
    ap.add_argument("--alsa", default="hw:CARD=U5,DEV=0")
    a = ap.parse_args()

    aplay = None
    if a.play != "none":
        import subprocess
        blk = sine_block(a.play)
        fmt = "S16_LE" if a.play == "s16" else "S24_3LE"
        aplay = subprocess.Popen(["aplay", "-q", "-D", a.alsa, "-c", "6", "-r", "48000", "-f", fmt, "-t", "raw",
                                  "--period-time=5000", "--buffer-time=40000"],
                                 stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        stop_play = threading.Event()

        def feed():
            try:
                while not stop_play.is_set():
                    aplay.stdin.write(blk)
            except BrokenPipeError:
                pass

        threading.Thread(target=feed, daemon=True).start()
        time.sleep(1.5)

    lib = C.CDLL("libusb-1.0.so.0")
    lib.libusb_open_device_with_vid_pid.restype = C.c_void_p
    lib.libusb_open_device_with_vid_pid.argtypes = [C.c_void_p, C.c_uint16, C.c_uint16]
    lib.libusb_alloc_transfer.restype = C.POINTER(Transfer)
    lib.libusb_submit_transfer.argtypes = [C.POINTER(Transfer)]
    lib.libusb_cancel_transfer.argtypes = [C.POINTER(Transfer)]
    lib.libusb_free_transfer.argtypes = [C.POINTER(Transfer)]
    lib.libusb_handle_events_timeout.argtypes = [C.c_void_p, C.POINTER(Timeval)]
    lib.libusb_control_transfer.argtypes = [C.c_void_p, C.c_uint8, C.c_uint8, C.c_uint16, C.c_uint16,
                                            C.c_void_p, C.c_uint16, C.c_uint]
    lib.libusb_bulk_transfer.argtypes = [C.c_void_p, C.c_ubyte, C.c_char_p, C.c_int, C.POINTER(C.c_int), C.c_uint]
    for f in ("libusb_set_auto_detach_kernel_driver", "libusb_claim_interface", "libusb_release_interface"):
        getattr(lib, f).argtypes = [C.c_void_p, C.c_int]
    lib.libusb_close.argtypes = [C.c_void_p]

    ctx = C.c_void_p()
    if lib.libusb_init(C.byref(ctx)):
        sys.exit("libusb_init failed")
    h = lib.libusb_open_device_with_vid_pid(ctx, VID, PID)
    if not h:
        sys.exit("cannot open 2e8a:0009 (permissions?)")
    lib.libusb_set_auto_detach_kernel_driver(h, 1)
    for itf in (0, 1):
        rc = lib.libusb_claim_interface(h, itf)
        if rc:
            sys.exit(f"claim interface {itf} failed: {rc}")
    # SET_CONTROL_LINE_STATE: DTR | RTS on interface 0
    rc = lib.libusb_control_transfer(h, 0x21, 0x22, 0x0003, 0, None, 0, 1000)
    if rc < 0:
        sys.exit(f"SET_CONTROL_LINE_STATE failed: {rc}")

    chunks = []
    state = {"stop": False, "pending": 0, "bytes": 0}
    per_sec = []
    lock = threading.Lock()

    @CB
    def on_done(tp):
        t = tp.contents
        n = t.actual_length
        if n:
            chunks.append(C.string_at(t.buffer, n))
            state["bytes"] += n
        if t.status in (COMPLETED, TIMED_OUT) and not state["stop"]:
            if lib.libusb_submit_transfer(tp) == 0:
                return
        state["pending"] -= 1

    bufs, xfers = [], []
    for _ in range(a.xfers):
        b = (C.c_ubyte * a.size)()
        tp = lib.libusb_alloc_transfer(0)
        t = tp.contents
        # no timeout: cancelling an in-flight URB mid-stream can drop data on dwc_otg
        t.dev_handle, t.endpoint, t.type, t.timeout = h, EP_IN, BULK, 0
        t.length, t.buffer, t.callback, t.num_iso_packets = a.size, C.cast(b, C.POINTER(C.c_ubyte)), on_done, 0
        bufs.append(b)
        xfers.append(tp)
        if lib.libusb_submit_transfer(tp):
            sys.exit("submit failed")
        state["pending"] += 1

    tv = Timeval(0, 50000)

    def pump(seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            lib.libusb_handle_events_timeout(ctx, C.byref(tv))

    pump(0.5)  # drain diagnostic text
    chunks.clear()
    sent = C.c_int()
    lib.libusb_bulk_transfer(h, EP_OUT, b"T" if a.long else b"t", 1, C.byref(sent), 1000)
    t0 = time.monotonic()
    mark, last_bytes = t0 + 1, 0
    tail = b""
    while time.monotonic() - t0 < 80:
        lib.libusb_handle_events_timeout(ctx, C.byref(tv))
        now = time.monotonic()
        if now >= mark:
            per_sec.append(state["bytes"] - last_bytes)
            last_bytes = state["bytes"]
            mark += 1
        tail = (b"".join(chunks[-4:]))[-300:] if chunks else b""
        if b"\nTPUT END" in tail and tail.endswith(b"\n"):
            break

    state["stop"] = True
    for tp in xfers:
        lib.libusb_cancel_transfer(tp)
    end = time.monotonic() + 2
    while state["pending"] > 0 and time.monotonic() < end:
        lib.libusb_handle_events_timeout(ctx, C.byref(tv))
    lib.libusb_control_transfer(h, 0x21, 0x22, 0x0000, 0, None, 0, 1000)
    for itf in (1, 0):
        lib.libusb_release_interface(h, itf)
    lib.libusb_close(h)
    if aplay:
        stop_play.set()
        aplay.kill()

    data = b"".join(chunks)
    if b"TPUT START" not in data or b"\nTPUT END" not in data:
        sys.exit(f"incomplete test output: {data[:120]!r} ... {data[-200:]!r}")
    data = data.split(b"TPUT START", 1)[1].split(b"\n", 1)[1]
    payload, end_line = data.rsplit(b"\nTPUT END", 1)
    payload = payload[: len(payload) // 4 * 4]
    w = array.array("I")
    w.frombytes(payload)
    gaps = sum(1 for i in range(1, len(w)) if w[i] != (w[i - 1] + 1) & 0xffffffff)
    full = per_sec[1:-1] or per_sec
    print(f"libusb xfers={a.xfers}x{a.size} play={a.play}: TPUT END{end_line.decode(errors='replace').strip()}")
    print(f"  host words={len(w)} discontinuities={gaps}; per-second KB/s min={min(full)/1000:.1f} "
          f"median={sorted(full)[len(full)//2]/1000:.1f} max={max(full)/1000:.1f} (need 192.0)")


if __name__ == "__main__":
    main()

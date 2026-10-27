"""Incremental IEC 61937 burst extraction from a 16-bit stereo S/PDIF word stream.

Input is what the Pico stream mode sends: little-endian uint32 per frame =
16-bit word of subframe A | word of subframe B << 16 (i.e. raw s16le stereo).
A burst starts with Pa=0xF872 in A and Pb=0x4E1F in B of the same frame,
followed by Pc (data type) and Pd (length) in the next frame, then the
payload as 16-bit words that carry the codec bytes big-endian (so each word's
two bytes are swapped relative to s16le).

The parser also decides between bitstream and plain PCM: PCM is assumed once
no valid burst has been seen for two repetition periods of the last burst type
(AC-3: 2 x 1536 frames = 64 ms at 48 kHz, DTS type I: 2 x 512), or for
`pcm_after_frames` before any burst has been seen. TVs switch their optical
output to PCM for menu / volume sounds, so this delay is an audible gap.
"""

import numpy as np

PA, PB = 0xF872, 0x4E1F
SYNC = b"\x72\xf8\x1f\x4e"

# Pc data type (bits 0..4) -> (codec name for libavcodec, frames per burst period)
DATA_TYPES = {
    1: ("ac3", 1536),
    11: ("dca", 512),   # DTS type I
    12: ("dca", 1024),  # DTS type II
    13: ("dca", 2048),  # DTS type III
}
NULL_TYPES = {0, 3}     # null data, pause


class Iec61937Parser:
    def __init__(self, pcm_after_frames=4096):
        self.buf = bytearray()
        self.mode = "idle"            # idle | bitstream | pcm
        self.since_burst = 0          # frames consumed since the last burst start
        self.pcm_after = pcm_after_frames   # becomes 2 x the burst period once bursts are seen
        self.bursts = 0
        self.bad_headers = 0

    def feed(self, data):
        """Feed bytes (any length). Returns a list of events:
        ("burst", codec, payload_bytes)  codec bytes in their native order
        ("pause", nframes)               null/pause burst
        ("pcm", int16 array shape (n, 2))
        ("mode", new_mode)
        """
        self.buf += data
        out = []
        while True:
            nframes = len(self.buf) // 4
            if nframes == 0:
                break
            j = self._find_sync()
            if j is None:
                # no sync in the buffered frames (Pa and Pb share one frame, so a
                # complete frame never hides half a sync word; partial bytes stay)
                usable = nframes
                self.since_burst += usable
                if self.mode == "pcm" or (self.since_burst >= self.pcm_after and self.mode != "pcm"):
                    if self.mode != "pcm":
                        self.mode = "pcm"
                        out.append(("mode", "pcm"))
                    pcm = np.frombuffer(bytes(self.buf[: usable * 4]), dtype="<i2").reshape(-1, 2)
                    out.append(("pcm", pcm))
                # in bitstream/idle mode the gap (padding, silence) is discarded
                del self.buf[: usable * 4]
                break

            # flush what precedes the sync
            if j:
                pre = j // 4
                if self.mode == "pcm":
                    out.append(("pcm", np.frombuffer(bytes(self.buf[:j]), dtype="<i2").reshape(-1, 2)))
                del self.buf[:j]
                self.since_burst += pre
            if len(self.buf) < 8:
                break
            pc = self.buf[4] | (self.buf[5] << 8)
            pd = self.buf[6] | (self.buf[7] << 8)
            dtype = pc & 0x1F
            if dtype in NULL_TYPES:
                del self.buf[:8]
                self.since_burst = 0
                out.append(("pause", 2))
                continue
            if dtype not in DATA_TYPES:
                # not a burst we handle: treat as data and keep searching after it
                self.bad_headers += 1
                if self.mode == "pcm":
                    out.append(("pcm", np.frombuffer(bytes(self.buf[:4]), dtype="<i2").reshape(-1, 2)))
                del self.buf[:4]
                self.since_burst += 1
                continue
            codec, period = DATA_TYPES[dtype]
            self.pcm_after = 2 * period
            nbytes = (pd + 7) // 8          # Pd is a bit count for AC-3 and DTS
            nbytes += nbytes & 1
            if len(self.buf) < 8 + nbytes:
                break                       # wait for the rest of the burst
            payload = bytes(self.buf[8:8 + nbytes])
            # 16-bit words -> codec byte order
            sw = bytearray(len(payload))
            sw[0::2] = payload[1::2]
            sw[1::2] = payload[0::2]
            if self.mode != "bitstream":
                self.mode = "bitstream"
                out.append(("mode", "bitstream"))
            out.append(("burst", codec, bytes(sw[: (pd + 7) // 8])))
            self.bursts += 1
            consumed = 8 + nbytes
            consumed += (-consumed) % 4
            del self.buf[:consumed]
            self.since_burst = consumed // 4
        return out

    def _find_sync(self):
        j = self.buf.find(SYNC)
        while j >= 0 and j % 4:
            j = self.buf.find(SYNC, j + 1)
        return j if j >= 0 else None

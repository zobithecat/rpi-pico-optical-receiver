"""Variable-ratio polyphase windowed-sinc resampler (numpy, multichannel).

`ratio` = input samples consumed per output sample, and may change on every
call: ~1.0 +- a few hundred ppm for clock-drift correction at 48 kHz, or
44100/48000 to convert a 44.1 kHz source. Coefficients are interpolated
linearly between `phases` precomputed fractional offsets, so the fractional
position is effectively continuous.

Default design: 64 taps, Kaiser beta 9 (~90 dB), cutoff at half the input
rate. That keeps the passband flat to ~20 kHz and rejects images of a 20 kHz
tone for both 48 kHz (near-unity) and 44.1 kHz -> 48 kHz use.
"""

import numpy as np


class VarResampler:
    def __init__(self, channels, taps=64, phases=512, cutoff=0.5, beta=9.0):
        self.ch = channels
        self.taps = taps
        self.half = taps // 2
        self.phases = phases
        k = np.arange(taps) - (self.half - 1)
        frac = np.arange(phases + 1) / phases
        x = k[None, :] - frac[:, None]                      # tap offset from the output instant
        w = np.i0(beta * np.sqrt(np.clip(1 - (x / self.half) ** 2, 0, None))) / np.i0(beta)
        h = 2 * cutoff * np.sinc(2 * cutoff * x) * w
        h /= h.sum(axis=1, keepdims=True)                   # unity DC gain for every phase
        self.table = h.astype(np.float32)
        self.kidx = (np.arange(taps) - (self.half - 1)).astype(np.int64)
        self.reset()

    def reset(self):
        # history so the first output sits half a filter into the buffer
        self.buf = np.zeros((self.ch, self.half), dtype=np.float32)
        self.pos = float(self.half - 1)

    def push(self, x):
        """Append input of shape (channels, n) float32."""
        self.buf = np.concatenate([self.buf, x.astype(np.float32, copy=False)], axis=1)

    def pending(self):
        """Input frames buffered ahead of the current position (for level control)."""
        return self.buf.shape[1] - self.half - self.pos

    def can_produce(self, n_out, ratio):
        last = self.pos + (n_out - 1) * ratio
        return int(np.floor(last)) + self.half < self.buf.shape[1]

    def produce(self, n_out, ratio):
        t = self.pos + np.arange(n_out) * ratio
        i = np.floor(t).astype(np.int64)
        f = (t - i) * self.phases
        p0 = np.floor(f).astype(np.int64)
        a = (f - p0).astype(np.float32)[:, None]
        coeff = self.table[p0] * (1 - a) + self.table[p0 + 1] * a        # (n_out, taps)
        idx = i[:, None] + self.kidx[None, :]                              # (n_out, taps)
        y = np.einsum("cnk,nk->cn", self.buf[:, idx], coeff, optimize=True)
        self.pos += n_out * ratio
        drop = int(np.floor(self.pos)) - (self.half - 1)
        if drop > 0:
            self.buf = self.buf[:, drop:]
            self.pos -= drop
        return y

    def drain(self, n_out, ratio):
        """The input stopped: play what is left now, faded out, rather than keep it for
        whatever arrives next. Returns (channels, n_out); the state is then as after reset()."""
        y = np.zeros((self.ch, n_out), dtype=np.float32)
        n = min(n_out, int(self.pending() / ratio))
        if n > 0:
            self.push(np.zeros((self.ch, self.half), dtype=np.float32))
            y[:, :n] = self.produce(n, ratio) * np.linspace(1.0, 0.0, n, endpoint=False, dtype=np.float32)
        self.reset()
        return y

    def discard(self, n):
        """Drop n input frames from the front (overflow recovery)."""
        n = int(min(n, max(0, self.pending() - 1)))
        if n > 0:
            self.buf = self.buf[:, n:]

"""Clock-drift control: keep the input FIFO at a target level by nudging the
resampling ratio.

The source clock (TV / player crystal, seen through S/PDIF) and the output
clock (MAYA, an adaptive USB endpoint following the Pi) differ by up to a few
hundred ppm. The FIFO level integrates that difference, so a PI controller
on the (low-pass filtered) level converges the correction to the drift.

Loop dynamics with error e in seconds of audio: e' = drift - kp*e - ki*int(e),
so wn = sqrt(ki) and zeta = kp / (2*sqrt(ki)). Defaults: wn = 0.05 rad/s,
zeta = 1 (settles in about two minutes without overshoot; large start-up
offsets are removed by the pipeline's re-centring, not by the loop). The low
bandwidth keeps the residual ratio wander to a few ppm, which would otherwise
show up as slow phase modulation.

The level is a sawtooth: AC-3 arrives as 1536-frame (32 ms) blocks, DTS type
I as 512-frame blocks. Fed straight into the loop that sawtooth modulates the
ratio by ~+-30 ppm, which shows up as phase-modulation sidebands around -60 dB.
A 320 ms moving average (exactly 10 AC-3 / 30 DTS periods, so both sawtooths
cancel) precedes a 3 s low-pass that keeps USB/thread timing noise on the level
from reaching the ratio through the proportional term.
"""

import collections


class DriftController:
    def __init__(self, target_frames, fs, kp=0.1, ki=0.0025, tau=3.0, max_ppm=1000.0, avg_s=0.32):
        self.target = float(target_frames)
        self.fs = float(fs)
        self.kp, self.ki, self.tau = kp, ki, tau
        self.max = max_ppm * 1e-6
        self.avg_s = avg_s
        self.reset()

    def reset(self, keep_integral=False):
        self.lp = None
        self.win = collections.deque()
        self.win_sum = 0.0
        if not keep_integral:
            self.integ = 0.0
        self.corr = self.ki * self.integ

    def update(self, level_frames, dt):
        """Returns the ratio correction (e.g. +2e-4 = consume input 200 ppm faster)."""
        n = max(1, int(round(self.avg_s / dt)))
        self.win.append(float(level_frames))
        self.win_sum += level_frames
        if len(self.win) > n:
            self.win_sum -= self.win.popleft()
        if len(self.win) < n:
            return self.corr          # wait for a full window: a partial one sits on the sawtooth
        avg = self.win_sum / len(self.win)
        if self.lp is None:
            self.lp = avg
        self.lp += (avg - self.lp) * min(1.0, dt / self.tau)
        e = (self.lp - self.target) / self.fs
        # anti-windup: only integrate while the output is not pinned at the limit
        # (or when integrating would pull it back off the limit)
        c = self.kp * e + self.ki * (self.integ + e * dt)
        if -self.max < c < self.max or (c >= self.max and e < 0) or (c <= -self.max and e > 0):
            self.integ += e * dt
        c = self.kp * e + self.ki * self.integ
        self.corr = max(-self.max, min(self.max, c))
        return self.corr

    def shift(self, delta_frames):
        """The level was changed on purpose (input dropped): move the filter state
        with it instead of restarting the filters from a single sawtooth sample."""
        self.win = collections.deque(v + delta_frames for v in self.win)
        self.win_sum += delta_frames * len(self.win)
        if self.lp is not None:
            self.lp += delta_frames

    @property
    def level_ms(self):
        return 0.0 if self.lp is None else self.lp / self.fs * 1000.0

    @property
    def ppm(self):
        return self.corr * 1e6

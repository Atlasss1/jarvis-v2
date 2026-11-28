"""Acoustic echo cancellation in plain numpy.

Given what the microphone hears (`mic`) and what the Mac is playing (`ref`, captured from the
system output), remove the part of `mic` that is the Mac's own audio: music, videos, Jarvis's voice.

How it works, per 16 ms frame at 16 kHz:
1. Bulk delay: GCC-PHAT finds how far the speaker->mic echo lags the reference and delays `ref` to match.
2. Linear echo canceller: a partitioned-block frequency-domain adaptive filter (PBFDAF / MDF,
   ~256 ms of room echo). Two copies run side by side, as in Speex: a "background" filter always
   adapts, and the "foreground" one that produces the output only takes the background's weights
   when they're clearly better. That keeps your voice (double-talk) from wrecking the filter.
3. Residual echo suppressor: the linear filter leaves some echo (speaker distortion, room changes),
   so a per-frequency gain turns bins down where the leftover still looks like the echo estimate.

Latency is 32 ms. Cost is about 1-2% of one core.
"""
from __future__ import annotations

import math
from typing import Optional

import numpy as np


class EchoCanceller:
    def __init__(self, rate: int = 16000, frame: int = 256, tail_ms: int = 256, suppress: bool = True,
                 max_delay_ms: int = 600, mu: float = 0.8, warmup_ms: int = 2000):
        self.rate, self.N = rate, frame
        self.P = max(1, math.ceil(tail_ms * rate / 1000 / frame))
        self.K = frame + 1
        self.mu, self.suppress = mu, suppress
        N, P, K = self.N, self.P, self.K

        # linear filter state
        self.Xp = np.zeros((P, K), np.complex128)        # reference spectra, newest first
        self.Wf = np.zeros((P, K), np.complex128)        # foreground (output) filter
        self.Wb = np.zeros((P, K), np.complex128)        # background (always adapting) filter
        self.prev_ref = np.zeros(N)
        self.Px = np.full(K, 1e-4)                       # smoothed reference power per bin
        self.Sf = self.Sb = self.Sy = 1e-9              # smoothed error/mic energies
        self.copy_votes = 0

        # bulk delay: ring buffer of recent reference samples
        self.max_delay = int(max_delay_ms * rate / 1000)
        self.delay = 0
        self.ref_ring = np.zeros(self.max_delay + (self.P + 2) * N)   # enough to rebuild Xp after a delay change
        self.hist_len = 2 * rate                         # 2 s of history for delay estimation
        self.hist_mic = np.zeros(self.hist_len)
        self.hist_ref = np.zeros(self.hist_len)
        self.frames = 0
        self.active_frames = 0                           # frames with audible reference
        self.last_delay_guess: Optional[int] = None
        # warm-up gate: until the filter has learned the room, the Mac's audio would come straight through
        # (and Whisper would transcribe it), so duck the output while the reference plays and cancellation is weak
        self.warmup_ms = warmup_ms
        self.warmup_frames = int(warmup_ms * rate / 1000 / frame)
        self.wgain = 1.0

        # residual echo suppressor (STFT with sqrt-Hann, 50% overlap: perfect reconstruction)
        self.win = np.sqrt(np.hanning(2 * N + 1)[:-1])
        self.e_prev = np.zeros(N)
        self.y_prev = np.zeros(N)
        self.ola = np.zeros(N)
        self.gain = np.ones(K)
        self.Pey, self.Pyy, self.leak = 0.0, 1e-9, 1.0

        # stream buffering
        self._mic_buf = np.zeros(0)
        self._ref_buf = np.zeros(0)
        self._out_buf = np.zeros(N)                     # pre-filled; with the one-frame delay below: 32 ms latency
        self._lin_prev = np.zeros(N)

        # stats for diagnostics
        self.stats = {"mic": 0.0, "out": 0.0, "ref": 0.0, "erle_db": 0.0, "delay_ms": 0.0, "leak": 1.0}

    # ------------------------------------------------------------------ public
    def process(self, mic: np.ndarray, ref: np.ndarray) -> np.ndarray:
        """Feed equal-length mono float blocks; returns a cleaned block of the same length (32 ms behind)."""
        n = len(mic)
        self._mic_buf = np.concatenate([self._mic_buf, np.asarray(mic, np.float64)])
        self._ref_buf = np.concatenate([self._ref_buf, np.asarray(ref, np.float64)])
        outs = [self._out_buf]
        while len(self._mic_buf) >= self.N:
            m, self._mic_buf = self._mic_buf[:self.N], self._mic_buf[self.N:]
            r, self._ref_buf = self._ref_buf[:self.N], self._ref_buf[self.N:]
            outs.append(self._frame(m, r))
        allout = np.concatenate(outs)
        self._out_buf = allout[n:]
        return allout[:n].astype(np.float32)

    def reset(self) -> None:
        self.__init__(self.rate, self.N, self.P * self.N * 1000 // self.rate, self.suppress,
                      self.max_delay * 1000 // self.rate, self.mu, self.warmup_ms)

    # ------------------------------------------------------------------ internals
    def _frame(self, m: np.ndarray, r: np.ndarray) -> np.ndarray:
        N = self.N
        self.frames += 1

        # history for delay estimation (raw, undelayed reference)
        self.hist_mic = np.concatenate([self.hist_mic[N:], m])
        self.hist_ref = np.concatenate([self.hist_ref[N:], r])

        # bulk delay
        self.ref_ring = np.concatenate([self.ref_ring[N:], r])
        end = len(self.ref_ring) - self.delay
        rd = self.ref_ring[end - N:end]

        ref_energy = float(np.dot(rd, rd)) / N
        mic_energy = float(np.dot(m, m)) / N
        ref_active = ref_energy > 1e-7                   # about -70 dBFS

        # ---- linear echo cancellation (overlap-save PBFDAF)
        X = np.fft.rfft(np.concatenate([self.prev_ref, rd]))
        self.prev_ref = rd
        self.Xp = np.roll(self.Xp, 1, axis=0)
        self.Xp[0] = X

        yf = np.fft.irfft((self.Wf * self.Xp).sum(0))[N:]
        yb = np.fft.irfft((self.Wb * self.Xp).sum(0))[N:]
        ef, eb = m - yf, m - yb

        if ref_active:
            self.Px = 0.85 * self.Px + 0.15 * (np.abs(X) ** 2)
            Eb = np.fft.rfft(np.concatenate([np.zeros(N), eb]))
            step = self.mu / (self.Px * self.P + 1e-6 * 2 * N)
            G = np.conj(self.Xp) * (Eb * step)[None, :]
            g = np.fft.irfft(G, axis=1)
            g[:, N:] = 0.0                               # gradient constraint (keeps it a linear convolution)
            self.Wb += np.fft.rfft(g, axis=1)

        # ---- two-path control: promote a better background, rescue a diverged one
        lam = 0.9
        self.Sf = lam * self.Sf + (1 - lam) * float(np.dot(ef, ef))
        self.Sb = lam * self.Sb + (1 - lam) * float(np.dot(eb, eb))
        self.Sy = lam * self.Sy + (1 - lam) * float(np.dot(m, m))
        if ref_active:
            if self.Sb < 0.8 * self.Sf and self.Sb < self.Sy:
                self.copy_votes += 1
                if self.copy_votes >= 3:
                    self.Wf[:] = self.Wb
                    self.copy_votes = 0
            else:
                self.copy_votes = 0
            if self.Sb > 4 * self.Sf and self.Sb > self.Sy:
                self.Wb[:] = self.Wf                     # background diverged (you were talking): start over from foreground
            elif not np.all(np.isfinite(self.Wb)):
                self.Wb[:] = 0

        # ---- bulk delay: check a few times early on (after 1-2 s of sound), then only if the echo stays
        # poorly cancelled (under 6 dB) for a while
        if ref_active:
            self.active_frames += 1
            a = self.active_frames
            if a in (63, 94, 125) or (a > 375 and a % 63 == 0 and self.Sy < 4 * self.Sf):
                self._update_delay()

        # ---- residual echo suppression
        if self.suppress:
            out = self._suppress(ef, yf, ref_active)     # overlap-add: this is the previous frame
        else:
            out, self._lin_prev = self._lin_prev, ef     # same one-frame delay so latency doesn't change

        # ---- warm-up gate (about -20 dB), smoothed so it doesn't click
        warming = ref_active and self.active_frames < self.warmup_frames and self.Sy < 4 * self.Sf
        self.wgain = 0.6 * self.wgain + 0.4 * (0.1 if warming else 1.0)
        if self.wgain < 0.999:
            out = out * self.wgain

        # ---- stats (smoothed)
        a = 0.95
        s = self.stats
        s["mic"] = a * s["mic"] + (1 - a) * mic_energy
        s["out"] = a * s["out"] + (1 - a) * float(np.dot(out, out)) / N
        s["ref"] = a * s["ref"] + (1 - a) * ref_energy
        s["erle_db"] = 10 * math.log10(max(self.Sy, 1e-12) / max(self.Sf, 1e-12))
        s["delay_ms"] = self.delay * 1000 / self.rate
        s["leak"] = self.leak
        return out

    def _suppress(self, e: np.ndarray, y: np.ndarray, ref_active: bool) -> np.ndarray:
        N = self.N
        E = np.fft.rfft(np.concatenate([self.e_prev, e]) * self.win)
        Y = np.fft.rfft(np.concatenate([self.y_prev, y]) * self.win)
        self.e_prev, self.y_prev = e, y
        Pe, Py = np.abs(E) ** 2, np.abs(Y) ** 2

        # How much echo the linear filter leaves behind ("leak"), from the correlation between the
        # residual's and the echo estimate's spectra (Valin's method). Your voice doesn't correlate with
        # the echo estimate, so talking doesn't inflate it.
        if ref_active and Py.sum() > 1e-9:
            de, dy = Pe - Pe.mean(), Py - Py.mean()
            self.Pey = 0.97 * self.Pey + 0.03 * float(np.dot(de, dy))
            self.Pyy = 0.97 * self.Pyy + 0.03 * float(np.dot(dy, dy))
            self.leak = float(np.clip(self.Pey / max(self.Pyy, 1e-12), 0.005, 1.0))

        residual = self.leak * Py
        g = 1.0 - 2.0 * residual / (Pe + 1e-10)      # oversubtract a bit; ASR prefers clean over natural
        g = np.clip(g, 0.08, 1.0)                     # floor: about -22 dB
        # fast to duck, slower to open, so leftover echo doesn't sparkle ("musical noise")
        self.gain = np.where(g < self.gain, g, 0.6 * self.gain + 0.4 * g)
        out = np.fft.irfft(E * self.gain) * self.win
        res = self.ola + out[:N]
        self.ola = out[N:]
        return res

    def _update_delay(self) -> None:
        """GCC-PHAT between the last 2 s of mic and reference; adopt a new bulk delay if it's consistent."""
        mic, ref = self.hist_mic, self.hist_ref
        if np.dot(ref, ref) < 1e-6 * len(ref):
            return
        n = 2 * self.hist_len
        M, R = np.fft.rfft(mic, n), np.fft.rfft(ref, n)
        cross = M * np.conj(R)
        cc = np.fft.irfft(cross / (np.abs(cross) + 1e-12), n)
        lags = cc[: self.max_delay]                     # mic lags ref by 0..max_delay samples
        best = int(np.argmax(lags))
        peak, spread = lags[best], np.std(lags) + 1e-12
        if peak / spread < 8:                           # no clear echo path (or nothing audible)
            self.last_delay_guess = None
            return
        target = max(0, best - self.N // 2)             # leave some taps before the direct path
        if self.last_delay_guess is not None and abs(target - self.last_delay_guess) <= self.N // 4:
            if abs(target - self.delay) > self.N // 2:
                self._set_delay(target)
        self.last_delay_guess = target

    def _set_delay(self, new: int) -> None:
        """Change the bulk delay without losing what the filter has learned: shift its taps by the same
        amount and rebuild the reference spectra from the ring buffer."""
        N, P = self.N, self.P
        delta = new - self.delay
        for W in (self.Wf, self.Wb):
            taps = np.fft.irfft(W, axis=1)[:, :N].reshape(-1)
            shifted = np.zeros_like(taps)
            if 0 <= delta < len(taps):
                shifted[:len(taps) - delta] = taps[delta:]
            elif -len(taps) < delta < 0:
                shifted[-delta:] = taps[:delta]
            taps = shifted
            W[:] = np.fft.rfft(np.concatenate([taps.reshape(P, N), np.zeros((P, N))], axis=1), axis=1)
        self.delay = new
        end = len(self.ref_ring) - new
        for p in range(P):
            e = end - p * N
            self.Xp[p] = np.fft.rfft(self.ref_ring[e - 2 * N:e])
        self.prev_ref = self.ref_ring[end - N:end].copy()

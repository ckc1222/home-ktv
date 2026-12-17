#!/usr/bin/env python3
"""Digital Self-Loopback Acoustic Feedback (Howling) Simulator.

Safely simulates a living-room speaker-to-mic acoustic feedback loop (zero risk to
physical speakers!) and A/B tests:
  - Baseline (Anti-Howl OFF): Raw loopback + room resonance
  - Anti-Howl ON: 100Hz HPF + 4Hz Hilbert SSB Frequency Shifter + 7.5kHz LPF + -3dB Limiter

Reports:
  - Stability & RMS/Peak energy across loop gains (in dB relative to howling threshold)
  - Measured Gain-Before-Feedback (GBF) margin gained by +4Hz frequency shifting
  - Saves safe normalized WAV files (/tmp/sim_howl_off.wav, /tmp/sim_howl_on.wav)
"""

from __future__ import annotations

import argparse
import math
import random
import struct
import wave
from pathlib import Path
from typing import List, Tuple


class Biquad:
    """Direct Form II Transposed biquad filter."""

    def __init__(self, b0: float, b1: float, b2: float, a1: float, a2: float) -> None:
        self.b0, self.b1, self.b2 = b0, b1, b2
        self.a1, self.a2 = a1, a2
        self.z1 = 0.0
        self.z2 = 0.0

    @classmethod
    def highpass(cls, fs: float, fc: float, q: float = 0.707) -> "Biquad":
        w0 = 2.0 * math.pi * fc / fs
        alpha = math.sin(w0) / (2.0 * q)
        c = math.cos(w0)
        b0 = (1.0 + c) / 2.0
        b1 = -(1.0 + c)
        b2 = (1.0 + c) / 2.0
        a0 = 1.0 + alpha
        a1 = -2.0 * c
        a2 = 1.0 - alpha
        return cls(b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0)

    @classmethod
    def lowpass(cls, fs: float, fc: float, q: float = 0.707) -> "Biquad":
        w0 = 2.0 * math.pi * fc / fs
        alpha = math.sin(w0) / (2.0 * q)
        c = math.cos(w0)
        b0 = (1.0 - c) / 2.0
        b1 = 1.0 - c
        b2 = (1.0 - c) / 2.0
        a0 = 1.0 + alpha
        a1 = -2.0 * c
        a2 = 1.0 - alpha
        return cls(b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0)

    @classmethod
    def bandpass_peak(cls, fs: float, fc: float, q: float) -> "Biquad":
        """Room acoustic resonance mode (unity peak gain at fc)."""
        w0 = 2.0 * math.pi * fc / fs
        alpha = math.sin(w0) / (2.0 * q)
        c = math.cos(w0)
        b0 = alpha
        b1 = 0.0
        b2 = -alpha
        a0 = 1.0 + alpha
        a1 = -2.0 * c
        a2 = 1.0 - alpha
        return cls(b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0)

    def process(self, x: float) -> float:
        y = self.b0 * x + self.z1
        self.z1 = self.b1 * x - self.a1 * y + self.z2
        self.z2 = self.b2 * x - self.a2 * y
        return y


class Allpass2:
    """2nd-order all-pass section H(z) = (a + z^-2) / (1 + a*z^-2)."""

    def __init__(self, coeff: float) -> None:
        self.a = coeff
        self.x1 = 0.0
        self.x2 = 0.0
        self.y1 = 0.0
        self.y2 = 0.0

    def process(self, x: float) -> float:
        y = self.a * (x - self.y2) + self.x2
        self.x2, self.x1 = self.x1, x
        self.y2, self.y1 = self.y1, y
        return y


class HilbertSSBShifter:
    """Zero-latency Single-Sideband (+delta_f Hz) Frequency Shifter (Olli Niemitalo IIR pair)."""

    # Classic 4+4 all-pass Hilbert coefficients (90-deg phase difference from ~20Hz to ~20kHz)
    A_COEFFS = (0.6923878, 0.9360654322959, 0.9882295226860, 0.9987488452737)
    B_COEFFS = (0.4021921162426, 0.8561710882420, 0.9722909545651, 0.9952884791278)

    def __init__(self, fs: float, shift_hz: float = 4.0) -> None:
        self.fs = fs
        self.w = 2.0 * math.pi * shift_hz / fs
        self.phase = 0.0
        self.path_a = [Allpass2(c) for c in self.A_COEFFS]
        self.path_b = [Allpass2(c) for c in self.B_COEFFS]
        self.b_delay = 0.0

    def process(self, x: float) -> float:
        xa = x
        for ap in self.path_a:
            xa = ap.process(xa)

        xb = x
        for ap in self.path_b:
            xb = ap.process(xb)
        # 1-sample delay aligns the two all-pass branches to 90 degrees
        xb_aligned = self.b_delay
        self.b_delay = xb

        # Upward SSB shift: xa*cos(wt) - xb*sin(wt)
        y = xa * math.cos(self.phase) - xb_aligned * math.sin(self.phase)
        self.phase += self.w
        if self.phase >= 2.0 * math.pi:
            self.phase -= 2.0 * math.pi
        return y


def run_loopback_sim(
    loop_gain_db: float,
    anti_howl: bool,
    shift_hz: float = 4.0,
    room_delay_ms: float = 22.0,
    resonance_hz: float = 2200.0,
    resonance_q: float = 28.0,
    limiter_db: float = -3.0,
    duration_s: float = 2.5,
    fs: int = 48000,
) -> Tuple[List[float], float, float, bool]:
    """Run a closed-loop speaker->room->mic simulation and return (samples, tail_rms_db, peak_db, howled)."""
    n_samples = int(fs * duration_s)
    delay_samples = max(1, int(fs * room_delay_ms / 1000.0))
    delay_buf = [0.0] * delay_samples
    delay_idx = 0

    loop_gain = 10.0 ** (loop_gain_db / 20.0)
    limit_lin = 10.0 ** (limiter_db / 20.0)

    # Room acoustic path: narrow resonant peak (where howling starts) + broad room bleed
    room_res = Biquad.bandpass_peak(fs, resonance_hz, resonance_q)
    room_res2 = Biquad.bandpass_peak(fs, 8200.0, 22.0)  # high-freq tweeter feedback mode

    # Mic DSP chain
    hpf = Biquad.highpass(fs, 100.0)
    lpf = Biquad.lowpass(fs, 7500.0)
    shifter = HilbertSSBShifter(fs, shift_hz=shift_hz)

    rng = random.Random(42)
    out: List[float] = []
    peak = 0.0

    # Short 150ms singing/voice-like excitation burst, then silence to observe feedback decay/explosion
    exc_len = int(fs * 0.15)
    for i in range(n_samples):
        if i < exc_len:
            env = math.sin(math.pi * i / exc_len)
            voice = (
                0.15 * math.sin(2.0 * math.pi * 330.0 * i / fs)
                + 0.08 * math.sin(2.0 * math.pi * 660.0 * i / fs)
                + 0.03 * rng.uniform(-1.0, 1.0)
            ) * env
        else:
            # Tiny ambient room noise floor (-70 dBFS)
            voice = 0.0003 * rng.uniform(-1.0, 1.0)

        # Acoustic feedback returning from speaker through room delay + resonant modes
        delayed = delay_buf[delay_idx]
        room_return = loop_gain * (
            0.85 * room_res.process(delayed)
            + 0.75 * room_res2.process(delayed)
            + 0.18 * delayed
        )

        mic_in = voice + room_return

        # PipeWire mic DSP chain
        y = hpf.process(mic_in)
        if anti_howl:
            y = shifter.process(y)
            y = lpf.process(y)

        # Speaker protection brickwall limiter (only when anti_howl or limiter enabled)
        if anti_howl:
            if y > limit_lin:
                y = limit_lin
            elif y < -limit_lin:
                y = -limit_lin
        else:
            # Hard clip at digital full-scale (0 dBFS) to model runaway DAC clipping
            if y > 1.0:
                y = 1.0
            elif y < -1.0:
                y = -1.0

        delay_buf[delay_idx] = y
        delay_idx = (delay_idx + 1) % delay_samples

        out.append(y)
        ay = abs(y)
        if ay > peak:
            peak = ay

    # Measure RMS in the last 1.0 second (after voice burst ended) to judge howling vs decay
    tail = out[int(fs * 1.5) :]
    tail_rms = math.sqrt(sum(s * s for s in tail) / max(1, len(tail)))
    tail_rms_db = 20.0 * math.log10(max(tail_rms, 1e-9))
    peak_db = 20.0 * math.log10(max(peak, 1e-9))
    howled = tail_rms_db > -25.0  # sustained loud oscillation after voice stopped
    return out, tail_rms_db, peak_db, howled


def save_wav(path: Path, samples: List[float], fs: int = 48000, scale: float = 0.35) -> None:
    """Save normalized safe-volume WAV so user can audition without hurting ears."""
    peak = max((abs(s) for s in samples), default=1.0)
    norm = (scale / peak) if peak > 1e-6 else 1.0
    raw = bytearray()
    for s in samples:
        v = max(-32767, min(32767, int(s * norm * 32767)))
        raw.extend(struct.pack("<h", v))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(fs)
        wf.writeframes(bytes(raw))


def main() -> None:
    parser = argparse.ArgumentParser(description="Self-loopback acoustic howling A/B simulator")
    parser.add_argument("--shift-hz", type=float, default=4.0, help="SSB frequency shift in Hz (default: 4.0)")
    parser.add_argument("--room-delay-ms", type=float, default=22.0, help="Simulated round-trip delay in ms")
    parser.add_argument("--resonance-hz", type=float, default=2200.0, help="Primary room resonance frequency (Hz)")
    parser.add_argument("--save-wav", action="store_true", help="Save A/B demo WAVs to /tmp")
    args = parser.parse_args()

    print("=" * 74)
    print("🔊 Home KTV Self-Loopback 聲學防嘯叫模擬器（純數位閉環，零傷喇叭風險）")
    print(
        f"   參數：房間總延遲={args.room_delay_ms:.1f}ms | 共振峰={args.resonance_hz:.0f}Hz & 8200Hz | 微移頻=+{args.shift_hz:.1f}Hz"
    )
    print("=" * 74)
    print(f"{'Loop Gain':>10} | {'防嘯叫 OFF (尾端RMS / 狀態)':^28} | {'防嘯叫 ON (+4Hz / 尾端RMS / 狀態)':^30}")
    print("-" * 74)

    gbf_off = None
    gbf_on = None
    demo_off = None
    demo_on = None

    for gain_db in [-4.0, -2.0, 0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 8.0]:
        s_off, rms_off, _, howl_off = run_loopback_sim(
            loop_gain_db=gain_db,
            anti_howl=False,
            shift_hz=args.shift_hz,
            room_delay_ms=args.room_delay_ms,
            resonance_hz=args.resonance_hz,
        )
        s_on, rms_on, _, howl_on = run_loopback_sim(
            loop_gain_db=gain_db,
            anti_howl=True,
            shift_hz=args.shift_hz,
            room_delay_ms=args.room_delay_ms,
            resonance_hz=args.resonance_hz,
        )

        if not howl_off:
            gbf_off = gain_db
        if not howl_on:
            gbf_on = gain_db
        if gain_db == 2.0:
            demo_off, demo_on = s_off, s_on

        st_off = "🔴 嘯叫爆音!" if howl_off else "🟢 穩定收斂"
        st_on = "🔴 嘯叫/顫音" if howl_on else "🟢 穩定收斂"
        print(
            f"{gain_db:+7.1f} dB | {rms_off:+6.1f} dBFS  {st_off:<14} | {rms_on:+6.1f} dBFS  {st_on:<14}"
        )

    print("=" * 74)
    if gbf_off is not None and gbf_on is not None:
        margin = gbf_on - gbf_off
        print(
            f"📊 模擬結果：關閉防嘯叫最高穩定增益 {gbf_off:+.1f} dB → 開啟後提升至 {gbf_on:+.1f} dB（淨增防嘯叫餘裕 {margin:+.1f} dB）"
        )

    if args.save_wav and demo_off and demo_on:
        p_off = Path("/tmp/sim_howl_off.wav")
        p_on = Path("/tmp/sim_howl_on.wav")
        save_wav(p_off, demo_off)
        save_wav(p_on, demo_on)
        print(f"🎧 已輸出 +2.0 dB 對照音檔（安全音量）：{p_off} 與 {p_on}")


if __name__ == "__main__":
    main()

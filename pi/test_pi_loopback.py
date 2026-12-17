#!/usr/bin/env python3
"""Raspberry Pi 4 External Loopback Interactive Test Suite for Home KTV.

Zero external Python dependencies (uses stdlib + PipeWire `pw-play`/`pw-record` or ALSA
`aplay`/`arecord`). Guides the user step-by-step through:
  1. Hardware Round-Trip Latency Measurement (ms) via 3.5mm cable or headphone-to-mic
  2. Master Output Limiter Ceiling Verification (dB clamping check)
  3. Live +4 Hz Frequency Shifter (bodeShifter) Anti-Howl A/B Test
"""

from __future__ import annotations

import argparse
import math
import os
import shutil
import struct
import subprocess
import sys
import time
import wave
from pathlib import Path
from typing import List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from mic_mixer import (  # noqa: E402
    MASTER_LIMITER_SINK,
    SWH_BODE_SHIFTER_CANDIDATES,
    SWH_LIMITER_CANDIDATES,
    LinuxMicMixer,
    _find_ladspa_plugin,
)

SAMPLE_RATE = 48000
PROBE_WAV = Path("/tmp/pi_ktv_probe.wav")
RECORD_WAV = Path("/tmp/pi_ktv_record.wav")
LIMITER_WAV = Path("/tmp/pi_ktv_limiter_probe.wav")


def detect_audio_tools() -> Tuple[Optional[str], Optional[str]]:
    """Return (play_backend, record_backend): 'pipewire' or 'alsa'."""
    if shutil.which("pw-play") and shutil.which("pw-record"):
        return "pipewire", "pipewire"
    if shutil.which("aplay") and shutil.which("arecord"):
        return "alsa", "alsa"
    return None, None


def write_mono_wav(path: Path, samples: List[float], fs: int = SAMPLE_RATE) -> None:
    raw = bytearray()
    for s in samples:
        v = max(-32767, min(32767, int(s * 32767)))
        raw.extend(struct.pack("<h", v))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(fs)
        wf.writeframes(bytes(raw))


def read_mono_wav(path: Path) -> Tuple[List[float], int]:
    with wave.open(str(path), "rb") as wf:
        fs = wf.getframerate()
        nch = wf.getnchannels()
        sw = wf.getsampwidth()
        nframes = wf.getnframes()
        raw = wf.readframes(nframes)

    if sw != 2:
        raise RuntimeError(f"僅支援 16-bit PCM WAV（目前為 {sw * 8}-bit）")

    total_vals = nframes * nch
    vals = struct.unpack(f"<{total_vals}h", raw)
    if nch == 1:
        samples = [v / 32768.0 for v in vals]
    else:
        samples = [vals[i] / 32768.0 for i in range(0, total_vals, nch)]
    return samples, fs


def generate_chirp_probe(
    fs: int = SAMPLE_RATE,
    pre_silence_s: float = 0.40,
    chirp_s: float = 0.025,
    total_s: float = 1.40,
    amp: float = 0.65,
) -> Tuple[List[float], List[float], int]:
    """Create a 25ms log-like sine chirp (400Hz -> 6000Hz) placed at pre_silence_s."""
    n_total = int(fs * total_s)
    start_idx = int(fs * pre_silence_s)
    n_chirp = int(fs * chirp_s)

    f0, f1 = 400.0, 6000.0
    chirp: List[float] = []
    for i in range(n_chirp):
        t = i / fs
        # Hann window prevents DC click
        win = 0.5 * (1.0 - math.cos(2.0 * math.pi * i / (n_chirp - 1)))
        inst_freq = f0 + (f1 - f0) * (i / n_chirp) * 0.5
        chirp.append(amp * win * math.sin(2.0 * math.pi * inst_freq * t))

    full = [0.0] * n_total
    full[start_idx : start_idx + n_chirp] = chirp
    return full, chirp, start_idx


def record_and_play(
    play_wav: Path,
    rec_wav: Path,
    duration_s: float,
    target_sink: Optional[str] = None,
    capture_source: Optional[str] = None,
) -> bool:
    play_be, rec_be = detect_audio_tools()
    if not play_be or not rec_be:
        print("❌ 找不到 pw-play/pw-record 或 aplay/arecord，請在 Raspberry Pi OS 上執行。")
        return False

    if rec_wav.exists():
        rec_wav.unlink()

    if rec_be == "pipewire":
        rec_cmd = [
            "pw-record",
            "--rate",
            str(SAMPLE_RATE),
            "--channels",
            "1",
            "--format",
            "s16",
        ]
        if capture_source:
            rec_cmd.extend(["--target", capture_source])
        rec_cmd.append(str(rec_wav))
    else:
        rec_cmd = [
            "arecord",
            "-q",
            "-f",
            "S16_LE",
            "-r",
            str(SAMPLE_RATE),
            "-c",
            "1",
            "-d",
            str(int(math.ceil(duration_s + 0.4))),
            str(rec_wav),
        ]

    if play_be == "pipewire":
        play_cmd = ["pw-play"]
        if target_sink:
            play_cmd.extend(["--target", target_sink])
        play_cmd.append(str(play_wav))
    else:
        play_cmd = ["aplay", "-q", str(play_wav)]

    rec_proc = subprocess.Popen(rec_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # Small startup lead so recorder stream is active before playback starts
    time.sleep(0.18)
    play_start = time.monotonic()
    try:
        subprocess.run(play_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    except Exception as exc:
        print(f"❌ 播放測試音失敗: {exc}")
        rec_proc.terminate()
        return False

    elapsed = time.monotonic() - play_start
    remaining = max(0.25, duration_s - elapsed + 0.25)
    time.sleep(remaining)
    rec_proc.terminate()
    try:
        rec_proc.wait(timeout=2)
    except Exception:
        rec_proc.kill()

    return rec_wav.exists() and rec_wav.stat().st_size > 1000


def estimate_latency_ms(
    recorded: List[float],
    chirp: List[float],
    expected_start_idx: int,
    fs: int = SAMPLE_RATE,
    lead_offset_s: float = 0.18,
) -> Tuple[float, float, float]:
    """Cross-correlate chirp against recorded signal to find exact round-trip lag (ms)."""
    peak_amp = max((abs(s) for s in recorded), default=0.0)
    peak_db = 20.0 * math.log10(max(peak_amp, 1e-9))

    # Search window: from expected_start_idx up to +350ms after playback start
    # Note: recorder started `lead_offset_s` earlier than playback
    base_idx = expected_start_idx + int(fs * lead_offset_s)
    search_lo = max(0, base_idx - int(fs * 0.10))
    search_hi = min(len(recorded) - len(chirp), base_idx + int(fs * 0.35))
    if search_hi <= search_lo:
        return -1.0, peak_db, 0.0

    # Coarse search (step 4 samples) then fine search (+/- 8 samples)
    chirp_energy = math.sqrt(sum(c * c for c in chirp)) + 1e-12
    best_idx = search_lo
    best_corr = -1.0

    for idx in range(search_lo, search_hi, 4):
        dot = 0.0
        for j in range(0, len(chirp), 2):
            dot += recorded[idx + j] * chirp[j]
        if abs(dot) > best_corr:
            best_corr = abs(dot)
            best_idx = idx

    fine_lo = max(search_lo, best_idx - 10)
    fine_hi = min(search_hi, best_idx + 10)
    best_norm_corr = 0.0
    for idx in range(fine_lo, fine_hi):
        dot = sum(recorded[idx + j] * chirp[j] for j in range(len(chirp)))
        seg_e = math.sqrt(sum(recorded[idx + j] ** 2 for j in range(len(chirp)))) + 1e-12
        score = abs(dot) / (chirp_energy * seg_e)
        if score > best_norm_corr:
            best_norm_corr = score
            best_idx = idx

    lag_samples = best_idx - base_idx
    latency_ms = (lag_samples / fs) * 1000.0
    return latency_ms, peak_db, best_norm_corr


def _fft_radix2(x: List[complex]) -> List[complex]:
    """Pure-Python iterative Cooley-Tukey radix-2 FFT (power-of-two length)."""
    n = len(x)
    j = 0
    a = list(x)
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            a[i], a[j] = a[j], a[i]

    length = 2
    while length <= n:
        ang = -2.0 * math.pi / length
        wlen = complex(math.cos(ang), math.sin(ang))
        half = length >> 1
        for i in range(0, n, length):
            w = 1.0 + 0.0j
            for k in range(half):
                u = a[i + k]
                v = a[i + k + half] * w
                a[i + k] = u + v
                a[i + k + half] = u - v
                w *= wlen
        length <<= 1
    return a


def detect_room_resonances(
    samples: List[float],
    fs: int = SAMPLE_RATE,
    f_min: float = 300.0,
    f_max: float = 7000.0,
    max_peaks: int = 3,
    min_sep_hz: float = 180.0,
) -> List[Tuple[float, float]]:
    """Detect top narrow-band room resonance / ringing peaks (returns [(freq_hz, prominence_db)])."""
    n_fft = 4096
    hop = 2048
    if len(samples) < n_fft:
        return []

    win = [0.5 * (1.0 - math.cos(2.0 * math.pi * i / (n_fft - 1))) for i in range(n_fft)]
    half = n_fft // 2
    avg_mag = [0.0] * half
    frames = 0

    for start in range(0, len(samples) - n_fft + 1, hop):
        buf = [complex(samples[start + i] * win[i], 0.0) for i in range(n_fft)]
        spec = _fft_radix2(buf)
        for k in range(half):
            avg_mag[k] += abs(spec[k])
        frames += 1

    if frames == 0:
        return []

    mag_db = [20.0 * math.log10(max(m / frames, 1e-9)) for m in avg_mag]
    bin_hz = fs / n_fft
    k_lo = max(12, int(f_min / bin_hz))
    k_hi = min(half - 12, int(f_max / bin_hz))

    # Compute local prominence above surrounding neighborhood (+/- 10 bins, excluding +/- 2)
    candidates: List[Tuple[float, float]] = []
    for k in range(k_lo, k_hi):
        if mag_db[k] >= mag_db[k - 1] and mag_db[k] >= mag_db[k + 1]:
            neigh = mag_db[k - 10 : k - 2] + mag_db[k + 3 : k + 11]
            local_floor = sorted(neigh)[len(neigh) // 2]
            prom = mag_db[k] - local_floor
            if prom >= 5.5:  # distinct narrow peak (>5.5 dB above local floor)
                # Parabolic interpolation for sub-bin Hz accuracy
                denom = mag_db[k - 1] - 2.0 * mag_db[k] + mag_db[k + 1]
                delta = 0.5 * (mag_db[k - 1] - mag_db[k + 1]) / denom if abs(denom) > 1e-9 else 0.0
                freq = (k + max(-0.5, min(0.5, delta))) * bin_hz
                candidates.append((round(freq, 1), round(prom, 1)))

    candidates.sort(key=lambda item: item[1], reverse=True)
    selected: List[Tuple[float, float]] = []
    for freq, prom in candidates:
        if all(abs(freq - sf) >= min_sep_hz for sf, _ in selected):
            selected.append((freq, prom))
            if len(selected) >= max_peaks:
                break
    return selected


def generate_room_sweep_wav(path: Path, fs: int = SAMPLE_RATE, duration_s: float = 2.0) -> Path:
    """Generate a gentle -18 dBFS log frequency sweep (250Hz -> 7000Hz) for room scanning."""
    n = int(fs * duration_s)
    f0, f1 = 250.0, 7000.0
    k = math.log(f1 / f0) / duration_s
    amp = 0.14  # gentle safe level for home theater speakers
    samples: List[float] = []
    for i in range(n):
        t = i / fs
        env = min(1.0, t / 0.08, (duration_s - t) / 0.08)
        phase = 2.0 * math.pi * f0 * (math.exp(k * t) - 1.0) / k
        samples.append(amp * max(0.0, env) * math.sin(phase))
    write_mono_wav(path, samples, fs)
    return path


def wait_enter(prompt: str = "準備好後請按 [Enter] 繼續...") -> None:
    try:
        input(f"\n👉 {prompt}")
    except EOFError:
        pass


def print_header(title: str) -> None:
    print("\n" + "=" * 72)
    print(f"  {title}")
    print("=" * 72)


def print_hardware_checklist() -> None:
    print(
        """
📋 【硬體接線與安全前置檢查（非常重要！）】
  請選擇以下任一種「安全環路接法」（全程不需開 Onkyo 擴大機，零傷喇叭風險）：

  [方式 A：3.5mm 實體線環路 — 最精準，可測真實毫秒延遲與 Limiter]
    1. 準備一條 3.5mm 公對公音源線（TRS）。
    2. 一端插 Pi 4 的「USB 音效卡耳機輸出孔 (Line Out)」。
    3. 另一端插回同一張 USB 音效卡的「麥克風輸入孔 (Mic In)」。
    4. ⚠️ 先把系統輸出音量調低到 15% ~ 20%、麥克風輸入增益調到最低！
       （避免 Line Out 電平過高導致 Mic In 削波失真）

  [方式 B：微型桌面聲學環路 — 無需 3.5mm 線，可模擬真實空氣嘯叫]
    1. 拿一顆普通有線耳機或小喇叭插在 Pi 4 輸出孔。
    2. 把耳機／小喇叭靠近 USB 麥克風約 10 ~ 25 公分。
    3. 音量從 30% 開始慢慢往上調。
"""
    )


def run_test_latency(target_sink: Optional[str], capture_source: Optional[str]) -> None:
    print_header("測試 1：真實硬體環路延遲量測（Round-Trip Latency）")
    print(
        """
📖 測試步驟說明：
  1. 本程式會產生一段 25ms 的掃頻測試音（400Hz → 6000Hz）。
  2. 同時啟動錄音並播放測試音，透過「互相關演算法 (Cross-Correlation)」精準抓出
     測試音從輸出回到輸入的時間差（誤差 < 0.5 ms）。
  3. 建議先測「直接輸出」，再比較開啟「KTV 伴奏消回音 (AEC)」後的延遲變化。
"""
    )
    wait_enter("確認環路已接妥、輸出音量約 15~25%，按 [Enter] 開始量測...")

    full, chirp, start_idx = generate_chirp_probe()
    write_mono_wav(PROBE_WAV, full)

    print("🎙️ 正在發送脈衝測試音並錄製環路回音（約 2 秒）...")
    ok = record_and_play(
        PROBE_WAV,
        RECORD_WAV,
        duration_s=1.4,
        target_sink=target_sink,
        capture_source=capture_source,
    )
    if not ok:
        return

    rec, fs = read_mono_wav(RECORD_WAV)
    latency_ms, peak_db, corr = estimate_latency_ms(rec, chirp, start_idx, fs)

    print("\n📊 【量測結果】")
    print(f"  • 錄音峰值電平 (Peak)   : {peak_db:+.1f} dBFS")
    print(f"  • 訊號相關係數 (信心度) : {corr:.3f}（> 0.35 代表精準鎖定）")

    if peak_db < -45.0 or corr < 0.25:
        print("  ⚠️ 偵測到的訊號太小或未鎖定！請檢查：")
        print("     1. 3.5mm 線是否確實插在耳機輸出與麥克風輸入？")
        print("     2. 請將輸出音量稍微調大到 25%~35% 後重測。")
        return

    if peak_db > -1.0:
        print("  ⚠️ 輸入電平過大已接近削波（0 dBFS），建議把輸出音量再調低一點重測。")

    print(f"  • 實測端到端環路延遲    : {latency_ms:.1f} ms")
    if latency_ms <= 25.0:
        print("  ✅ 評等：極佳！（< 25ms，唱歌幾乎完全無延遲感）")
    elif latency_ms <= 45.0:
        print("  🟢 評等：良好！（25~45ms，家庭 KTV 順暢可唱）")
    else:
        print("  🟡 評等：偏高（> 45ms），建議檢查 PipeWire quantum 或關閉 AEC 再測。")


def run_test_limiter(capture_source: Optional[str], limit_db: int = -6) -> None:
    print_header(f"測試 2：總輸出 Limiter 保護上限驗證（目標上限 {limit_db} dB）")
    print(
        f"""
📖 測試步驟說明：
  1. 本測試會先「繞過 Limiter」播放一段 1kHz 測試音（-12 dBFS → 0 dBFS 滿格尖峰）並記錄峰值。
  2. 接著自動啟動 PipeWire 總輸出限幅 Sink ({MASTER_LIMITER_SINK}，上限設為 {limit_db} dB)，
     再播放「完全相同」的滿格測試音並記錄峰值。
  3. 比較兩次峰值差：若開啟 Limiter 後峰值明顯下降約 {abs(limit_db)} dB 且波形不削波，
     代表 Onkyo 劇院喇叭的防爆音保護已確實生效！
"""
    )
    has_swh = _find_ladspa_plugin(SWH_LIMITER_CANDIDATES) is not None
    print(f"  • SWH fastLookaheadLimiter 狀態：{'✅ 已安裝' if has_swh else '⚠️ 未安裝（將使用備援衰減保護）'}")
    wait_enter("保持環路接線不變，按 [Enter] 開始 Limiter A/B 驗證...")

    # Build 1.2s stepped 1kHz tone: 0.4s @ -12dBFS, 0.5s @ -0.2dBFS (loud peak)
    samples: List[float] = []
    for i in range(int(SAMPLE_RATE * 1.2)):
        t = i / SAMPLE_RATE
        amp = 0.25 if t < 0.45 else 0.98
        samples.append(amp * math.sin(2.0 * math.pi * 1000.0 * t))
    write_mono_wav(LIMITER_WAV, samples)

    print("  [1/2] 播放基準測試音（Limiter OFF）...")
    if not record_and_play(LIMITER_WAV, RECORD_WAV, duration_s=1.2, capture_source=capture_source):
        return
    rec_off, _ = read_mono_wav(RECORD_WAV)
    peak_off_db = 20.0 * math.log10(max((abs(s) for s in rec_off), default=1e-9))

    mixer = LinuxMicMixer(mode="pipewire")
    try:
        mixer.update(
            enabled=False,
            master_limiter_enabled=True,
            master_limiter_db=limit_db,
        )
        time.sleep(0.5)
        print(f"  [2/2] 透過 {MASTER_LIMITER_SINK} 播放相同測試音（Limiter ON: {limit_db} dB）...")
        if not record_and_play(
            LIMITER_WAV,
            RECORD_WAV,
            duration_s=1.2,
            target_sink=MASTER_LIMITER_SINK,
            capture_source=capture_source,
        ):
            return
        rec_on, _ = read_mono_wav(RECORD_WAV)
        peak_on_db = 20.0 * math.log10(max((abs(s) for s in rec_on), default=1e-9))
    finally:
        mixer.stop()

    delta = peak_on_db - peak_off_db
    print("\n📊 【Limiter 驗證結果】")
    print(f"  • Limiter OFF 錄得峰值 : {peak_off_db:+.1f} dBFS")
    print(f"  • Limiter ON  錄得峰值 : {peak_on_db:+.1f} dBFS（變化 {delta:+.1f} dB）")
    if delta <= -2.0:
        print("  ✅ 驗證通過！總輸出 Limiter 已成功壓制滿格尖峰，可保護 Onkyo 喇叭。")
    else:
        print("  ⚠️ 壓制幅度不明顯，請確認 pw-play 已路由至 PipeWire 且 swh-plugins 已安裝。")


def run_test_antihowl_live(capture_source: Optional[str], playback_sink: Optional[str]) -> None:
    print_header("測試 3：真實 +4 Hz 微移頻防嘯叫 A/B 實測引導")
    has_bode = _find_ladspa_plugin(SWH_BODE_SHIFTER_CANDIDATES) is not None
    print(f"  • SWH bodeShifter (+4Hz 微移頻) 狀態：{'✅ 已安裝' if has_bode else '❌ 未安裝（請先執行 ./pi/install_pi.sh）'}")
    print(
        """
📖 測試步驟說明（全程使用 3.5mm 線或桌面小耳機，安全零風險）：
  步驟 A（防嘯叫 OFF）：
    1. 程式會啟動「未開啟防嘯叫」的 PipeWire 麥克風直通。
    2. 請慢慢調高系統輸出音量（或讓小耳機慢慢靠近麥克風），直到剛好出現
       「輕微嗡嗡共鳴／快要起嘯」的臨界點，記住此時的音量與距離。
  步驟 B（防嘯叫 ON：+4Hz 微移頻＋7.5kHz 低通＋-3dB 限幅）：
    1. 按下 [Enter]，程式會立刻切換成「開啟防嘯叫」。
    2. 保持相同音量與距離：原本的起嘯聲應該立刻消失並保持穩定！
    3. 你可以繼續把音量再往上調，親耳體會多出來的防嘯叫餘裕。
"""
    )
    mixer = LinuxMicMixer(
        mode="pipewire",
        capture_device=capture_source,
        playback_device=playback_sink,
    )
    try:
        wait_enter("按 [Enter] 啟動【步驟 A：防嘯叫 OFF】麥克風環路...")
        mixer.update(
            enabled=True,
            volume=100,
            reverb=0,
            anti_howl=False,
            master_limiter_enabled=True,
            master_limiter_db=-6,
        )
        print("🔴 目前狀態：防嘯叫 OFF（已開 -6dB 安全限幅）。請慢慢調高音量找到臨界點...")
        wait_enter("找到臨界點後，按 [Enter] 立即切換成【步驟 B：防嘯叫 ON (+4Hz 微移頻)】...")

        mixer.update(
            enabled=True,
            volume=100,
            reverb=0,
            anti_howl=True,
            master_limiter_enabled=True,
            master_limiter_db=-6,
        )
        print("🟢 目前狀態：防嘯叫 ON（+4Hz 微移頻＋7.5kHz 低通＋-6dB 限幅）！")
        print("   👉 觀察原本的共鳴／起嘯是否已消失，並可嘗試再調高音量測試餘裕。")
        wait_enter("測試完成後按 [Enter] 關閉所有測試環路並結束...")
    finally:
        mixer.stop()
        print("🛑 已安全關閉所有 PipeWire 測試管線。")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Raspberry Pi 4 Home KTV External Loopback 互動測試工具"
    )
    parser.add_argument(
        "--mode",
        choices=["menu", "latency", "limiter", "antihowl", "all"],
        default="menu",
        help="選擇測試模式（預設為互動選單）",
    )
    parser.add_argument("--sink", default=None, help="指定 PipeWire 輸出裝置名稱（可選）")
    parser.add_argument("--source", default=None, help="指定 PipeWire 錄音裝置名稱（可選）")
    parser.add_argument("--limiter-db", type=int, default=-6, help="Limiter 測試上限 dB（預設 -6）")
    args = parser.parse_args()

    print_header("🍓 Home KTV — Raspberry Pi 4 External Loopback 實機測試程式")
    print_hardware_checklist()

    if args.mode == "latency":
        run_test_latency(args.sink, args.source)
    elif args.mode == "limiter":
        run_test_limiter(args.source, args.limiter_db)
    elif args.mode == "antihowl":
        run_test_antihowl_live(args.source, args.sink)
    elif args.mode == "all":
        run_test_latency(args.sink, args.source)
        run_test_limiter(args.source, args.limiter_db)
        run_test_antihowl_live(args.source, args.sink)
    else:
        while True:
            print("\n請選擇要執行的測試項目：")
            print("  [1] 測試真實硬體環路延遲（ms）")
            print("  [2] 驗證總輸出 Limiter 保護上限（dB）")
            print("  [3] 實測 +4Hz 微移頻防嘯叫 A/B 對照")
            print("  [4] 依序執行全部 3 項測試")
            print("  [0] 離開")
            try:
                choice = input("\n請輸入選項 (0-4): ").strip()
            except EOFError:
                break
            if choice == "1":
                run_test_latency(args.sink, args.source)
            elif choice == "2":
                run_test_limiter(args.source, args.limiter_db)
            elif choice == "3":
                run_test_antihowl_live(args.source, args.sink)
            elif choice == "4":
                run_test_latency(args.sink, args.source)
                run_test_limiter(args.source, args.limiter_db)
                run_test_antihowl_live(args.source, args.sink)
            elif choice == "0":
                print("👋 測試結束！")
                break
            else:
                print("請輸入 0 ~ 4 之間的數字。")


if __name__ == "__main__":
    main()

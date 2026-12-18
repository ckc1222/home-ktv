"""Selectable Linux audio & microphone pipeline for Raspberry Pi 4 Home KTV.

Provides three coordinated PipeWire DSP blocks controllable live from the phone UI or CLI:

1. Master Output Limiter Sink (`home_ktv_master_limiter`):
   - Virtual PipeWire Audio/Sink with SWH `fastLookaheadLimiter` (configurable ceiling
     -12 dB .. 0 dB, default -3 dB) that protects home theater speakers (e.g. Onkyo AVR
     tweeters) across BOTH mpv backing track AND microphone vocals.

2. KTV Music-Only Acoustic Echo Canceller (`ktv_aec_music_ref` -> `ktv_aec_mic_clean`):
   - Uses PipeWire `libpipewire-module-echo-cancel` (WebRTC AEC) tuned specifically for
     singing (AGC / Noise Suppression / Voice Detection DISABLED so long singing notes
     are not ducked or muffled).
   - Routes ONLY mpv's backing track as the AEC reference (`ktv_aec_music_ref`).
     The singer's mic output NEVER enters the AEC reference, preventing self-cancellation.

3. Selectable Microphone Monitoring (`--mic-mode pipewire|external|sox`):
   - `pipewire` (Route A, default): PipeWire native `filter-chain` (~15-30ms) with
     100Hz HPF, optional KTV Hall Reverb convolver, optional 7.5kHz anti-howl LPF,
     and per-mic limiter.
   - `external` (Route B): External hardware KTV mixer/preamp; disables Pi software
     mic loopback completely while still allowing the Master Output Limiter for mpv.
   - `sox`: Legacy SoX fallback.
"""

from __future__ import annotations

import logging
import math
import os
import random
import shutil
import struct
import subprocess
import time
import wave
from pathlib import Path
from typing import Optional

logger = logging.getLogger("pi_ktv.mic")

REVERB_IR_PATH = Path("/tmp/home-ktv-reverb-ir.wav")
PIPEWIRE_MIC_CONF_PATH = Path("/tmp/home-ktv-mic-chain.conf")
PIPEWIRE_LIMITER_CONF_PATH = Path("/tmp/home-ktv-master-limiter.conf")
PIPEWIRE_AEC_CONF_PATH = Path("/tmp/home-ktv-aec.conf")

MASTER_LIMITER_SINK = "home_ktv_master_limiter"
AEC_MUSIC_REF_SINK = "ktv_aec_music_ref"
AEC_MIC_CLEAN_SOURCE = "ktv_aec_mic_clean"

SWH_LIMITER_CANDIDATES = [
    "/usr/lib/ladspa/fast_lookahead_limiter_1913.so",
    "/usr/lib/aarch64-linux-gnu/ladspa/fast_lookahead_limiter_1913.so",
    "/usr/lib/x86_64-linux-gnu/ladspa/fast_lookahead_limiter_1913.so",
]

SWH_BODE_SHIFTER_CANDIDATES = [
    "/usr/lib/ladspa/bode_shifter_1431.so",
    "/usr/lib/aarch64-linux-gnu/ladspa/bode_shifter_1431.so",
    "/usr/lib/x86_64-linux-gnu/ladspa/bode_shifter_1431.so",
]

SWH_GATE_CANDIDATES = [
    "/usr/lib/ladspa/gate_1410.so",
    "/usr/lib/aarch64-linux-gnu/ladspa/gate_1410.so",
    "/usr/lib/x86_64-linux-gnu/ladspa/gate_1410.so",
]


def _find_ladspa_plugin(candidates: list[str]) -> Optional[str]:
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


def _generate_ktv_ir_wav(
    path: Path,
    sample_rate: int = 48000,
    duration: float = 1.6,
    decay: float = 2.6,
) -> Path:
    """Generate a smooth stereo KTV Hall Reverb impulse response WAV (stdlib only)."""
    if path.exists() and path.stat().st_size > 1000:
        return path

    n_frames = int(sample_rate * duration)
    rng = random.Random(1222)
    frames = bytearray()

    for i in range(n_frames):
        t = i / n_frames
        env = ((1.0 - t) ** decay) * 0.28
        if i < int(sample_rate * 0.018):
            left = 0.0
            right = 0.0
        else:
            left = rng.uniform(-1.0, 1.0) * env
            right = rng.uniform(-1.0, 1.0) * env
        li = max(-32767, min(32767, int(left * 32767)))
        ri = max(-32767, min(32767, int(right * 32767)))
        frames.extend(struct.pack("<hh", li, ri))

    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return path


def _terminate_proc(proc: Optional[subprocess.Popen]) -> None:
    if proc is None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=2)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


class LinuxMicMixer:
    """Coordinates Pi 4 Master Output Limiter, KTV Music-Only AEC, and Mic Monitor."""

    VALID_MODES = ("pipewire", "external", "sox")

    def __init__(
        self,
        mode: str = "pipewire",
        capture_device: Optional[str] = None,
        playback_device: Optional[str] = None,
        latency_ms: int = 16,
    ) -> None:
        self.preferred_mode = mode if mode in self.VALID_MODES else "pipewire"
        self.capture_device = capture_device
        self.playback_device = playback_device
        self.latency_ms = latency_ms

        # Current synced state
        self._enabled = False
        self._volume = 100
        self._reverb = 0
        self._anti_howl = False
        self._freq_shift_hz = 4.0
        self._master_limiter_enabled = False
        self._master_limiter_db = -3
        self._ktv_aec_enabled = False
        self._noise_gate_enabled = False
        self._noise_gate_threshold_db = -42
        self._notch_enabled = False
        self._notch_freqs: list[float] = []

        # Subprocesses / handles
        self._limiter_proc: Optional[subprocess.Popen] = None
        self._aec_proc: Optional[subprocess.Popen] = None
        self._mic_proc: Optional[subprocess.Popen] = None
        self._pactl_module_id: Optional[str] = None
        self._active_backend: str = "none"

        # Capabilities
        self._has_pipewire = shutil.which("pipewire") is not None
        self._has_pw_loopback = shutil.which("pw-loopback") is not None
        self._has_pactl = shutil.which("pactl") is not None
        self._has_sox = shutil.which("sox") is not None
        self._swh_limiter_so = _find_ladspa_plugin(SWH_LIMITER_CANDIDATES)
        self._swh_bode_so = _find_ladspa_plugin(SWH_BODE_SHIFTER_CANDIDATES)
        self._swh_gate_so = _find_ladspa_plugin(SWH_GATE_CANDIDATES)

        if self.preferred_mode == "external":
            logger.info("麥克風模式：external（外接硬體混音器模式，Pi 4 不啟用軟體麥克風迴路）")
        else:
            logger.info(
                "麥克風模式：%s（PipeWire=%s, Limiter=%s, FreqShift=%s, Gate=%s, SoX=%s）",
                self.preferred_mode,
                self._has_pipewire,
                bool(self._swh_limiter_so),
                bool(self._swh_bode_so),
                bool(self._swh_gate_so),
                self._has_sox,
            )

    @property
    def mpv_target_sink(self) -> Optional[str]:
        """Return the PipeWire/Pulse sink name mpv should output to right now."""
        if self._aec_proc is not None:
            return AEC_MUSIC_REF_SINK
        if self._limiter_proc is not None:
            return MASTER_LIMITER_SINK
        return self.playback_device

    def update(
        self,
        enabled: bool,
        volume: int = 100,
        reverb: int = 0,
        anti_howl: bool = False,
        master_limiter_enabled: bool = True,
        master_limiter_db: int = -3,
        ktv_aec_enabled: bool = False,
        mode: Optional[str] = None,
        freq_shift_hz: float = 4.0,
        noise_gate_enabled: bool = False,
        noise_gate_threshold_db: int = -42,
        notch_enabled: bool = False,
        notch_freqs: Optional[list[float]] = None,
    ) -> bool:
        """Apply new audio/mic state. Returns True if mpv's target sink changed."""
        mode_changed = False
        if mode in self.VALID_MODES and mode != self.preferred_mode:
            logger.info("切換麥克風模式: %s -> %s", self.preferred_mode, mode)
            self._stop_mic()
            self._stop_ktv_aec()
            self.preferred_mode = mode
            self._enabled = False
            mode_changed = True

        volume = max(0, min(200, int(volume)))
        reverb = max(0, min(100, int(reverb)))
        anti_howl = bool(anti_howl)
        freq_shift_hz = round(max(0.0, min(8.0, float(freq_shift_hz))), 1)
        master_limiter_enabled = bool(master_limiter_enabled)
        master_limiter_db = max(-12, min(0, int(master_limiter_db)))
        ktv_aec_enabled = bool(ktv_aec_enabled) and self.preferred_mode == "pipewire"
        noise_gate_enabled = bool(noise_gate_enabled)
        noise_gate_threshold_db = max(-60, min(-20, int(noise_gate_threshold_db)))
        notch_enabled = bool(notch_enabled)
        clean_notches = [
            round(float(f), 1)
            for f in (notch_freqs or [])[:3]
            if 200.0 <= float(f) <= 7500.0
        ]

        prev_mpv_sink = self.mpv_target_sink

        # 1. Master Output Limiter Sink (applies in ALL modes, including external!)
        limiter_changed = (
            master_limiter_enabled != self._master_limiter_enabled
            or (master_limiter_enabled and master_limiter_db != self._master_limiter_db)
        )
        self._master_limiter_enabled = master_limiter_enabled
        self._master_limiter_db = master_limiter_db

        if limiter_changed:
            self._stop_master_limiter()
            if self._master_limiter_enabled and self._has_pipewire:
                self._start_master_limiter()

        # 2. KTV Music-Only AEC (only active when mic is enabled in pipewire mode)
        want_aec = ktv_aec_enabled and enabled and self._has_pipewire
        aec_changed = (
            want_aec != (self._aec_proc is not None)
            or (want_aec and limiter_changed)
        )
        self._ktv_aec_enabled = ktv_aec_enabled

        if aec_changed:
            self._stop_ktv_aec()
            if want_aec:
                self._start_ktv_aec()

        # 3. Microphone monitoring pipeline
        if self.preferred_mode != "external":
            if not enabled:
                if self._enabled:
                    self._stop_mic()
                self._enabled = False
                self._volume = volume
                self._reverb = reverb
                self._anti_howl = anti_howl
                self._freq_shift_hz = freq_shift_hz
                self._noise_gate_enabled = noise_gate_enabled
                self._noise_gate_threshold_db = noise_gate_threshold_db
                self._notch_enabled = notch_enabled
                self._notch_freqs = clean_notches
            else:
                shift_changed = anti_howl and abs(self._freq_shift_hz - freq_shift_hz) >= 0.4
                gate_changed = (
                    noise_gate_enabled != self._noise_gate_enabled
                    or (
                        noise_gate_enabled
                        and abs(noise_gate_threshold_db - self._noise_gate_threshold_db) >= 2
                    )
                )
                notch_changed = (
                    notch_enabled != self._notch_enabled
                    or (notch_enabled and clean_notches != self._notch_freqs)
                )
                need_mic_restart = (
                    not self._enabled
                    or mode_changed
                    or self._anti_howl != anti_howl
                    or shift_changed
                    or gate_changed
                    or notch_changed
                    or (self._reverb > 0) != (reverb > 0)
                    or (reverb > 0 and abs(self._reverb - reverb) >= 12)
                    or (self._active_backend == "sox" and abs(self._volume - volume) >= 10)
                    or limiter_changed
                    or aec_changed
                )
                self._enabled = True
                self._volume = volume
                self._reverb = reverb
                self._anti_howl = anti_howl
                self._freq_shift_hz = freq_shift_hz
                self._noise_gate_enabled = noise_gate_enabled
                self._noise_gate_threshold_db = noise_gate_threshold_db
                self._notch_enabled = notch_enabled
                self._notch_freqs = clean_notches

                if need_mic_restart:
                    self._stop_mic()
                    if limiter_changed or aec_changed:
                        time.sleep(0.15)
                    self._start_mic()
                else:
                    self._apply_volume()

        new_mpv_sink = self.mpv_target_sink
        if new_mpv_sink != prev_mpv_sink:
            self.route_mpv_stream(new_mpv_sink)
            return True
        return False

    def route_mpv_stream(self, target_sink: Optional[str] = None) -> None:
        """Move any active mpv sink-input to the desired PipeWire/Pulse sink."""
        if not self._has_pactl:
            return
        sink = target_sink if target_sink is not None else self.mpv_target_sink
        if not sink:
            try:
                sink = subprocess.check_output(
                    ["pactl", "get-default-sink"], text=True, stderr=subprocess.DEVNULL
                ).strip()
            except Exception:
                return
        if not sink:
            return

        try:
            out = subprocess.check_output(
                ["pactl", "list", "sink-inputs"], text=True, stderr=subprocess.DEVNULL
            )
            current_id = None
            for line in out.splitlines():
                stripped = line.strip()
                if stripped.startswith("Sink Input #"):
                    current_id = stripped.split("#", 1)[1].strip()
                elif current_id and (
                    'application.name = "mpv"' in stripped
                    or 'application.process.binary = "mpv"' in stripped
                ):
                    subprocess.run(
                        ["pactl", "move-sink-input", current_id, sink],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    logger.info("已將 mpv 伴奏音訊路由至: %s", sink)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 1. Master Output Limiter Sink (PipeWire filter-chain Audio/Sink)
    # ------------------------------------------------------------------
    def _build_master_limiter_conf(self) -> Path:
        quantum = max(128, int(48000 * (self.latency_ms / 1000.0)))
        limit_db = float(self._master_limiter_db)

        play_target = (
            f'                target.object = "{self.playback_device}"\n'
            if self.playback_device
            else ""
        )

        # Stage 1: 30 Hz High-Pass (blocks subsonic mic-drop/thump energy before limiter)
        # Stage 2: Lookahead Limiter (or fallback gain ceiling)
        # Stage 3: 16 kHz Low-Pass (rolls off ultrasonic square-wave harmonics to protect tweeters)
        hpf_nodes = """                    {
                        type   = builtin
                        name   = hpf_l
                        label  = bq_highpass
                        control = { "Freq" = 30.0 "Q" = 0.707 }
                    }
                    {
                        type   = builtin
                        name   = hpf_r
                        label  = bq_highpass
                        control = { "Freq" = 30.0 "Q" = 0.707 }
                    }"""
        lpf_nodes = """                    {
                        type   = builtin
                        name   = lpf_l
                        label  = bq_lowpass
                        control = { "Freq" = 16000.0 "Q" = 0.707 }
                    }
                    {
                        type   = builtin
                        name   = lpf_r
                        label  = bq_lowpass
                        control = { "Freq" = 16000.0 "Q" = 0.707 }
                    }"""

        if self._swh_limiter_so:
            mid_nodes = f"""                    {{
                        type   = ladspa
                        name   = master_lim
                        plugin = "{self._swh_limiter_so}"
                        label  = fastLookaheadLimiter
                        control = {{
                            "Input gain (dB)" = 0.0
                            "Limit (dB)" = {limit_db:.1f}
                            "Release time (s)" = 0.12
                        }}
                    }}"""
            links_block = """                    { output = "hpf_l:Out" input = "master_lim:Input 1" }
                    { output = "hpf_r:Out" input = "master_lim:Input 2" }
                    { output = "master_lim:Output 1" input = "lpf_l:In" }
                    { output = "master_lim:Output 2" input = "lpf_r:In" }"""
        else:
            # Fallback gain attenuation ceiling if swh-plugins is not installed
            linear_gain = round(10.0 ** (limit_db / 20.0), 4)
            mid_nodes = f"""                    {{
                        type   = builtin
                        name   = gain_l
                        label  = gain
                        control = {{ "Gain" = {linear_gain} }}
                    }}
                    {{
                        type   = builtin
                        name   = gain_r
                        label  = gain
                        control = {{ "Gain" = {linear_gain} }}
                    }}"""
            links_block = """                    { output = "hpf_l:Out" input = "gain_l:In" }
                    { output = "hpf_r:Out" input = "gain_r:In" }
                    { output = "gain_l:Out" input = "lpf_l:In" }
                    { output = "gain_r:Out" input = "lpf_r:In" }"""

        nodes_block = f"{hpf_nodes}\n{mid_nodes}\n{lpf_nodes}"
        inputs_ports = '[ "hpf_l:In" "hpf_r:In" ]'
        outputs_ports = '[ "lpf_l:Out" "lpf_r:Out" ]'

        conf = f"""context.properties = {{
    log.level = 1
    default.clock.rate = 48000
    default.clock.quantum = {quantum}
}}

context.spa-libs = {{
    audio.convert.* = audioconvert/libspa-audioconvert
    support.*       = support/libspa-support
}}

context.modules = [
    {{ name = libpipewire-module-rt
        flags = [ ifexists nofail ]
    }}
    {{ name = libpipewire-module-protocol-native }}
    {{ name = libpipewire-module-client-node }}
    {{ name = libpipewire-module-adapter }}
    {{ name = libpipewire-module-filter-chain
        args = {{
            node.description = "Home KTV Master Limiter ({self._master_limiter_db} dB + Speaker Guard)"
            media.name       = "Home KTV Master Limiter"
            filter.graph = {{
                nodes = [
{nodes_block}
                ]
                links = [
{links_block}
                ]
                inputs  = {inputs_ports}
                outputs = {outputs_ports}
            }}
            capture.props = {{
                node.name      = "{MASTER_LIMITER_SINK}"
                media.class    = "Audio/Sink"
                audio.channels = 2
                audio.position = [ FL FR ]
                audio.rate     = 48000
                node.latency   = "{quantum}/48000"
            }}
            playback.props = {{
                node.name      = "{MASTER_LIMITER_SINK}_out"
                node.passive   = true
                audio.channels = 2
                audio.position = [ FL FR ]
                audio.rate     = 48000
                node.latency   = "{quantum}/48000"
{play_target}            }}
        }}
    }}
]
"""
        PIPEWIRE_LIMITER_CONF_PATH.write_text(conf, encoding="utf-8")
        return PIPEWIRE_LIMITER_CONF_PATH

    def _start_master_limiter(self) -> bool:
        try:
            conf = self._build_master_limiter_conf()
            self._limiter_proc = subprocess.Popen(
                ["pipewire", "-c", str(conf)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            logger.info(
                "已啟動 PipeWire 總輸出限幅保護 Sink (%s, 上限=%d dB, SWH=%s)",
                MASTER_LIMITER_SINK,
                self._master_limiter_db,
                bool(self._swh_limiter_so),
            )
            return True
        except Exception as exc:
            logger.warning("啟動 PipeWire 總輸出限幅 Sink 失敗: %s", exc)
            self._limiter_proc = None
            return False

    def _stop_master_limiter(self) -> None:
        _terminate_proc(self._limiter_proc)
        self._limiter_proc = None

    # ------------------------------------------------------------------
    # 2. KTV Music-Only AEC (PipeWire libpipewire-module-echo-cancel)
    # ------------------------------------------------------------------
    def _build_ktv_aec_conf(self) -> Path:
        quantum = max(128, int(48000 * (self.latency_ms / 1000.0)))

        cap_target = (
            f'                target.object = "{self.capture_device}"\n'
            if self.capture_device
            else ""
        )
        downstream_sink = (
            MASTER_LIMITER_SINK if self._limiter_proc is not None else self.playback_device
        )
        play_target = (
            f'                target.object = "{downstream_sink}"\n'
            if downstream_sink
            else ""
        )

        # KTV tuning: keep linear echo cancellation against mpv backing track,
        # but DISABLE AGC, Noise Suppression, and Voice Detection so singing stays natural!
        conf = f"""context.properties = {{
    log.level = 1
    default.clock.rate = 48000
    default.clock.quantum = {quantum}
}}

context.spa-libs = {{
    audio.convert.* = audioconvert/libspa-audioconvert
    support.*       = support/libspa-support
}}

context.modules = [
    {{ name = libpipewire-module-rt
        flags = [ ifexists nofail ]
    }}
    {{ name = libpipewire-module-protocol-native }}
    {{ name = libpipewire-module-client-node }}
    {{ name = libpipewire-module-adapter }}
    {{ name = libpipewire-module-echo-cancel
        args = {{
            library.name = aec/libspa-aec-webrtc
            node.latency = "{quantum}/48000"
            aec.args = {{
                webrtc.gain_control = false
                webrtc.extended_filter = true
                webrtc.high_pass_filter = true
                webrtc.noise_suppression = false
                webrtc.voice_detection = false
            }}
            capture.props = {{
                node.name      = "ktv_aec_raw_mic"
                audio.channels = 1
                audio.rate     = 48000
{cap_target}            }}
            source.props = {{
                node.name        = "{AEC_MIC_CLEAN_SOURCE}"
                node.description = "Home KTV Clean Mic (Music-Ref AEC)"
                media.class      = "Audio/Source"
                audio.channels   = 1
                audio.rate       = 48000
            }}
            sink.props = {{
                node.name        = "{AEC_MUSIC_REF_SINK}"
                node.description = "Home KTV Music Reference Sink (AEC)"
                media.class      = "Audio/Sink"
                audio.channels   = 2
                audio.position   = [ FL FR ]
                audio.rate       = 48000
            }}
            playback.props = {{
                node.name      = "ktv_aec_music_out"
                audio.channels = 2
                audio.position = [ FL FR ]
                audio.rate     = 48000
{play_target}            }}
        }}
    }}
]
"""
        PIPEWIRE_AEC_CONF_PATH.write_text(conf, encoding="utf-8")
        return PIPEWIRE_AEC_CONF_PATH

    def _start_ktv_aec(self) -> bool:
        try:
            conf = self._build_ktv_aec_conf()
            self._aec_proc = subprocess.Popen(
                ["pipewire", "-c", str(conf)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            logger.info(
                "已啟動 KTV 伴奏參考消回音 (Ref=%s -> CleanMic=%s，不影響人聲直通)",
                AEC_MUSIC_REF_SINK,
                AEC_MIC_CLEAN_SOURCE,
            )
            return True
        except Exception as exc:
            logger.warning("啟動 PipeWire KTV AEC 失敗: %s", exc)
            self._aec_proc = None
            return False

    def _stop_ktv_aec(self) -> None:
        _terminate_proc(self._aec_proc)
        self._aec_proc = None

    # ------------------------------------------------------------------
    # 3. Microphone monitoring pipeline
    # ------------------------------------------------------------------
    def _start_mic(self) -> None:
        if self.preferred_mode == "sox":
            if self._has_sox and self._start_sox_reverb():
                return

        if self.preferred_mode == "pipewire":
            if self._has_pipewire and self._start_pipewire_filter_chain():
                return
            if self._has_pw_loopback and self._start_pw_loopback():
                return
            if self._has_pactl and self._start_pactl_loopback():
                return
            if self._has_sox and self._start_sox_reverb():
                return

        logger.warning(
            "找不到可用的麥克風監聽工具 (pipewire / pw-loopback / pactl / sox)，略過麥克風直通。"
        )

    def _build_pipewire_filter_conf(self) -> Path:
        quantum = max(128, int(48000 * (self.latency_ms / 1000.0)))
        wet_gain = round((self._reverb / 100.0) * 0.85, 3)
        use_reverb = self._reverb > 0
        # If Master Limiter Sink is active, mic goes into it; otherwise keep per-mic limiter
        use_local_limiter = (self._swh_limiter_so is not None) and (self._limiter_proc is None)

        nodes = [
            """                    {
                        type   = builtin
                        name   = hpf
                        label  = bq_highpass
                        control = { "Freq" = 100.0 "Q" = 0.707 }
                    }"""
        ]
        links = []
        last_out_port = "hpf:Out"

        # 1. Soft Noise Gate (0 ms latency): attenuates idle mic by -16 dB to cut feedback loops
        if self._noise_gate_enabled and self._swh_gate_so:
            nodes.append(
                f"""                    {{
                        type   = ladspa
                        name   = noise_gate
                        plugin = "{self._swh_gate_so}"
                        label  = gate
                        control = {{
                            "Threshold (dB)" = {float(self._noise_gate_threshold_db):.1f}
                            "Attack (ms)" = 2.0
                            "Hold (ms)" = 180.0
                            "Decay (ms)" = 120.0
                            "Range (dB)" = -16.0
                        }}
                    }}"""
            )
            links.append(
                f'                    {{ output = "{last_out_port}" input = "noise_gate:Input" }}'
            )
            last_out_port = "noise_gate:Output"

        # 2. Learned Room Resonance Notch Filters (PipeWire native bq_notch, 0 ms latency)
        if self._notch_enabled and self._notch_freqs:
            for idx, freq in enumerate(self._notch_freqs[:3], start=1):
                node_name = f"room_notch_{idx}"
                nodes.append(
                    f"""                    {{
                        type   = builtin
                        name   = {node_name}
                        label  = bq_notch
                        control = {{ "Freq" = {freq:.1f} "Q" = 25.0 }}
                    }}"""
                )
                links.append(
                    f'                    {{ output = "{last_out_port}" input = "{node_name}:In" }}'
                )
                last_out_port = f"{node_name}:Out"

        if self._anti_howl:
            # Zero-latency SSB Frequency Shifter (breaks acoustic feedback phase lock)
            if self._swh_bode_so and self._freq_shift_hz > 0.0:
                nodes.append(
                    f"""                    {{
                        type   = ladspa
                        name   = freq_shift
                        plugin = "{self._swh_bode_so}"
                        label  = bodeShifter
                        control = {{ "Frequency shift" = {self._freq_shift_hz:.1f} }}
                    }}"""
                )
                links.append(
                    f'                    {{ output = "{last_out_port}" input = "freq_shift:Input" }}'
                )
                last_out_port = "freq_shift:Up out"

            nodes.append(
                """                    {
                        type   = builtin
                        name   = lpf
                        label  = bq_lowpass
                        control = { "Freq" = 7500.0 "Q" = 0.707 }
                    }"""
            )
            links.append(
                f'                    {{ output = "{last_out_port}" input = "lpf:In" }}'
            )
            last_out_port = "lpf:Out"

        if use_reverb:
            ir_path = _generate_ktv_ir_wav(REVERB_IR_PATH)
            nodes.append(
                f"""                    {{
                        type   = builtin
                        name   = rev_conv
                        label  = convolver
                        config = {{
                            blocksize = 256
                            tailsize  = 2048
                            gain      = {wet_gain}
                            filename  = "{ir_path}"
                            channel   = 0
                        }}
                    }}"""
            )
            nodes.append(
                """                    {
                        type   = builtin
                        name   = dry_wet_mix
                        label  = mixer
                        control = { "Gain 1" = 1.0 "Gain 2" = 1.0 }
                    }"""
            )
            links.append(
                f'                    {{ output = "{last_out_port}" input = "rev_conv:In" }}'
            )
            links.append(
                f'                    {{ output = "{last_out_port}" input = "dry_wet_mix:In 1" }}'
            )
            links.append(
                '                    { output = "rev_conv:Out" input = "dry_wet_mix:In 2" }'
            )
            last_out_port = "dry_wet_mix:Out"

        if use_local_limiter:
            nodes.append(
                f"""                    {{
                        type   = ladspa
                        name   = limiter
                        plugin = "{self._swh_limiter_so}"
                        label  = fastLookaheadLimiter
                        control = {{
                            "Input gain (dB)" = 0.0
                            "Limit (dB)" = {float(self._master_limiter_db):.1f}
                            "Release time (s)" = 0.15
                        }}
                    }}"""
            )
            links.append(
                f'                    {{ output = "{last_out_port}" input = "limiter:Input 1" }}'
            )
            links.append(
                f'                    {{ output = "{last_out_port}" input = "limiter:Input 2" }}'
            )
            output_ports = '[ "limiter:Output 1" "limiter:Output 2" ]'
            playback_channels = 2
        else:
            output_ports = f'[ "{last_out_port}" ]'
            playback_channels = 1

        # Capture from AEC clean mic if KTV AEC is running, else raw mic
        effective_capture = (
            AEC_MIC_CLEAN_SOURCE if self._aec_proc is not None else self.capture_device
        )
        # Output to Master Limiter Sink if running, else physical sink (NEVER into AEC ref!)
        effective_playback = (
            MASTER_LIMITER_SINK if self._limiter_proc is not None else self.playback_device
        )

        cap_target = (
            f'                target.object = "{effective_capture}"\n'
            if effective_capture
            else ""
        )
        play_target = (
            f'                target.object = "{effective_playback}"\n'
            if effective_playback
            else ""
        )

        nodes_block = "\n".join(nodes)
        links_block = "\n".join(links)

        conf = f"""context.properties = {{
    log.level = 1
    default.clock.rate = 48000
    default.clock.quantum = {quantum}
}}

context.spa-libs = {{
    audio.convert.* = audioconvert/libspa-audioconvert
    support.*       = support/libspa-support
}}

context.modules = [
    {{ name = libpipewire-module-rt
        flags = [ ifexists nofail ]
    }}
    {{ name = libpipewire-module-protocol-native }}
    {{ name = libpipewire-module-client-node }}
    {{ name = libpipewire-module-adapter }}
    {{ name = libpipewire-module-filter-chain
        args = {{
            node.description = "Home KTV Low-Latency Mic"
            media.name       = "home-ktv-mic"
            filter.graph = {{
                nodes = [
{nodes_block}
                ]
                links = [
{links_block}
                ]
                inputs  = [ "hpf:In" ]
                outputs = {output_ports}
            }}
            capture.props = {{
                node.name      = "ktv_mic_in"
                media.class    = "Stream/Input/Audio"
                audio.channels = 1
                audio.rate     = 48000
                node.latency   = "{quantum}/48000"
{cap_target}            }}
            playback.props = {{
                node.name      = "ktv_mic_out"
                media.class    = "Stream/Output/Audio"
                media.name     = "home-ktv-mic"
                audio.channels = {playback_channels}
                audio.rate     = 48000
                node.latency   = "{quantum}/48000"
{play_target}            }}
        }}
    }}
]
"""
        PIPEWIRE_MIC_CONF_PATH.write_text(conf, encoding="utf-8")
        return PIPEWIRE_MIC_CONF_PATH

    def _start_pipewire_filter_chain(self) -> bool:
        try:
            conf_path = self._build_pipewire_filter_conf()
            self._mic_proc = subprocess.Popen(
                ["pipewire", "-c", str(conf_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._active_backend = "pipewire-filter-chain"
            self._apply_volume()
            logger.info(
                "已啟動 PipeWire 低延遲麥克風管線 (latency~%dms, reverb=%d%%, aec=%s, anti_howl=%s)",
                self.latency_ms,
                self._reverb,
                self._aec_proc is not None,
                self._anti_howl,
            )
            return True
        except Exception as exc:
            logger.warning("啟動 PipeWire filter-chain 失敗，改用備援模式: %s", exc)
            return False

    def _start_pw_loopback(self) -> bool:
        cmd = [
            "pw-loopback",
            "--name=home-ktv-mic",
            f"--latency={self.latency_ms}",
            "--capture-props=media.class=Stream/Input/Audio node.name=ktv_mic_in",
            "--playback-props=media.class=Stream/Output/Audio node.name=ktv_mic_out",
        ]
        if self.capture_device:
            cmd.extend(["-C", self.capture_device])
        if self.playback_device:
            cmd.extend(["-P", self.playback_device])

        try:
            self._mic_proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._active_backend = "pw-loopback"
            self._apply_volume()
            logger.info("已啟動 PipeWire pw-loopback 直通 (latency=%dms)", self.latency_ms)
            return True
        except Exception as exc:
            logger.warning("啟動 pw-loopback 失敗: %s", exc)
            return False

    def _start_pactl_loopback(self) -> bool:
        cmd = [
            "pactl",
            "load-module",
            "module-loopback",
            f"latency_msec={self.latency_ms}",
            "sink_input_properties=media.name=home-ktv-mic",
        ]
        if self.capture_device:
            cmd.append(f"source={self.capture_device}")
        if self.playback_device:
            cmd.append(f"sink={self.playback_device}")

        try:
            res = subprocess.run(cmd, capture_output=True, text=True, check=True)
            self._pactl_module_id = res.stdout.strip()
            self._active_backend = "pactl"
            self._apply_volume()
            logger.info(
                "已啟動 PulseAudio/PipeWire loopback (module=%s, latency=%dms)",
                self._pactl_module_id,
                self.latency_ms,
            )
            return True
        except Exception as exc:
            logger.warning("啟動 pactl module-loopback 失敗: %s", exc)
            return False

    def _start_sox_reverb(self) -> bool:
        reverberance = int(15 + (self._reverb / 100.0) * 70) if self._reverb > 0 else 0
        gain_db = self._volume_to_db(self._volume)
        cmd = [
            "sox",
            "-q",
            "--buffer",
            "1024",
            "-d",
            "-d",
            "highpass",
            "100",
            "gain",
            f"{gain_db:.1f}",
        ]
        if self._anti_howl:
            cmd.extend(["lowpass", "7500"])
        if reverberance > 0:
            cmd.extend(["reverb", str(reverberance), "50", "80", "100", "20", "0"])

        try:
            self._mic_proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._active_backend = "sox"
            logger.info(
                "已啟動 SoX 麥克風 (reverb=%d%%, anti_howl=%s)",
                self._reverb,
                self._anti_howl,
            )
            return True
        except Exception as exc:
            logger.warning("啟動 SoX 失敗: %s", exc)
            return False

    def _apply_volume(self) -> None:
        if not self._has_pactl or self._active_backend == "sox":
            return
        try:
            out = subprocess.check_output(
                ["pactl", "list", "sink-inputs"], text=True, stderr=subprocess.DEVNULL
            )
            current_id = None
            for line in out.splitlines():
                stripped = line.strip()
                if stripped.startswith("Sink Input #"):
                    current_id = stripped.split("#", 1)[1].strip()
                elif current_id and (
                    "home-ktv-mic" in stripped or "ktv_mic_out" in stripped
                ):
                    subprocess.run(
                        [
                            "pactl",
                            "set-sink-input-volume",
                            current_id,
                            f"{self._volume}%",
                        ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    break
        except Exception:
            pass

    @staticmethod
    def _volume_to_db(volume: int) -> float:
        if volume <= 0:
            return -60.0
        return max(-40.0, min(12.0, 20.0 * math.log10(volume / 100.0)))

    def _stop_mic(self) -> None:
        _terminate_proc(self._mic_proc)
        self._mic_proc = None

        if self._pactl_module_id is not None and self._has_pactl:
            try:
                subprocess.run(
                    ["pactl", "unload-module", self._pactl_module_id],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                pass
            self._pactl_module_id = None

        self._active_backend = "none"

    def stop(self) -> None:
        """Tear down mic monitor, KTV AEC, and Master Output Limiter cleanly."""
        self._stop_mic()
        self._stop_ktv_aec()
        self._stop_master_limiter()

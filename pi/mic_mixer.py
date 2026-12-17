"""Selectable Linux microphone mixer for Raspberry Pi 4 Home KTV.

Supports three selectable modes (`--mic-mode`):
1. `pipewire` (Route A, default):
   - Ultra-low-latency PipeWire native `filter-chain` (~15-30ms) with:
     * Built-in 100Hz high-pass filter (removes plosives / protects subwoofer)
     * Optional built-in KTV Hall Reverb convolver (generated stereo IR WAV)
     * Optional anti-howl low-pass filter (7.5kHz)
     * Optional LADSPA Lookahead Limiter (`swh-plugins`, -3dB ceiling) to protect
       home theater tweeters (e.g. Onkyo AVR speakers) from sudden peaks/feedback
   - Automatically falls back to `pw-loopback` -> `pactl module-loopback` -> `sox`
     if PipeWire filter-chain is unavailable.
2. `external` (Route B — External Hardware KTV Mixer / Preamp):
   - Disables Pi 4 software mic loopback completely so phone mic toggles never
     create accidental double-echo or feedback.
3. `sox`:
   - Legacy SoX monitoring + reverb fallback.
"""

from __future__ import annotations

import logging
import math
import os
import random
import shutil
import struct
import subprocess
import wave
from pathlib import Path
from typing import Optional

logger = logging.getLogger("pi_ktv.mic")

REVERB_IR_PATH = Path("/tmp/home-ktv-reverb-ir.wav")
PIPEWIRE_CONF_PATH = Path("/tmp/home-ktv-mic-chain.conf")

SWH_LIMITER_CANDIDATES = [
    "/usr/lib/ladspa/fast_lookahead_limiter_1913.so",
    "/usr/lib/aarch64-linux-gnu/ladspa/fast_lookahead_limiter_1913.so",
    "/usr/lib/x86_64-linux-gnu/ladspa/fast_lookahead_limiter_1913.so",
]


def _find_swh_limiter() -> Optional[str]:
    for path in SWH_LIMITER_CANDIDATES:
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
    rng = random.Random(1222)  # deterministic pleasant hall tail
    frames = bytearray()

    for i in range(n_frames):
        t = i / n_frames
        env = ((1.0 - t) ** decay) * 0.28
        # Small pre-delay (~18ms) keeps dry vocals crisp
        if i < int(sample_rate * 0.018):
            left = 0.0
            right = 0.0
        else:
            left = (rng.uniform(-1.0, 1.0)) * env
            right = (rng.uniform(-1.0, 1.0)) * env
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


class LinuxMicMixer:
    """Manages selectable microphone monitoring, reverb, and speaker protection on Pi 4."""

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

        self._enabled = False
        self._volume = 100
        self._reverb = 0
        self._anti_howl = False

        self._proc: Optional[subprocess.Popen] = None
        self._pactl_module_id: Optional[str] = None
        self._active_backend: str = "none"

        self._has_pipewire = shutil.which("pipewire") is not None
        self._has_pw_loopback = shutil.which("pw-loopback") is not None
        self._has_pactl = shutil.which("pactl") is not None
        self._has_sox = shutil.which("sox") is not None
        self._swh_limiter_so = _find_swh_limiter()

        if self.preferred_mode == "external":
            logger.info("麥克風模式：external（外接硬體混音器模式，Pi 4 不啟用軟體麥克風迴路）")
        else:
            logger.info(
                "麥克風模式：%s（PipeWire=%s, Limiter=%s, SoX=%s）",
                self.preferred_mode,
                self._has_pipewire,
                bool(self._swh_limiter_so),
                self._has_sox,
            )

    def update(
        self,
        enabled: bool,
        volume: int = 100,
        reverb: int = 0,
        anti_howl: bool = False,
    ) -> None:
        """Apply new mic state from KTVRoomState."""
        if self.preferred_mode == "external":
            # Hardware mixer handles mic; never start software loopback
            return

        volume = max(0, min(200, int(volume)))
        reverb = max(0, min(100, int(reverb)))
        anti_howl = bool(anti_howl)

        if not enabled:
            if self._enabled:
                self.stop()
            self._enabled = False
            self._volume = volume
            self._reverb = reverb
            self._anti_howl = anti_howl
            return

        need_restart = (
            not self._enabled
            or self._anti_howl != anti_howl
            or (self._reverb > 0) != (reverb > 0)
            or (reverb > 0 and abs(self._reverb - reverb) >= 12)
            or (self._active_backend == "sox" and abs(self._volume - volume) >= 10)
        )

        self._enabled = True
        self._volume = volume
        self._reverb = reverb
        self._anti_howl = anti_howl

        if need_restart:
            self.stop()
            self._start()
        else:
            self._apply_volume()

    def _start(self) -> None:
        if self.preferred_mode == "sox":
            if self._has_sox and self._start_sox_reverb():
                return

        if self.preferred_mode == "pipewire":
            # Prefer PipeWire native filter-chain (low latency + built-in reverb + limiter)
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
        """Generate a PipeWire filter-chain config with HPF, optional Reverb & Limiter."""
        quantum = max(128, int(48000 * (self.latency_ms / 1000.0)))
        wet_gain = round((self._reverb / 100.0) * 0.85, 3)
        use_reverb = self._reverb > 0
        use_limiter = self._swh_limiter_so is not None

        nodes = [
            """                    {
                        type   = builtin
                        name   = hpf
                        label  = bq_highpass
                        control = { "Freq" = 100.0 "Q" = 0.707 }
                    }"""
        ]
        links = []
        last_node = "hpf"

        if self._anti_howl:
            nodes.append(
                """                    {
                        type   = builtin
                        name   = lpf
                        label  = bq_lowpass
                        control = { "Freq" = 7500.0 "Q" = 0.707 }
                    }"""
            )
            links.append(f'                    {{ output = "{last_node}:Out" input = "lpf:In" }}')
            last_node = "lpf"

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
            links.append(f'                    {{ output = "{last_node}:Out" input = "rev_conv:In" }}')
            links.append(f'                    {{ output = "{last_node}:Out" input = "dry_wet_mix:In 1" }}')
            links.append('                    { output = "rev_conv:Out" input = "dry_wet_mix:In 2" }')
            last_node = "dry_wet_mix"

        if use_limiter:
            # SWH fastLookaheadLimiter: protects Onkyo AVR tweeters (-3 dB ceiling)
            nodes.append(
                f"""                    {{
                        type   = ladspa
                        name   = limiter
                        plugin = "{self._swh_limiter_so}"
                        label  = fastLookaheadLimiter
                        control = {{
                            "Input gain (dB)" = 0.0
                            "Limit (dB)" = -3.0
                            "Release time (s)" = 0.15
                        }}
                    }}"""
            )
            links.append(f'                    {{ output = "{last_node}:Out" input = "limiter:Input 1" }}')
            links.append(f'                    {{ output = "{last_node}:Out" input = "limiter:Input 2" }}')
            output_ports = '[ "limiter:Output 1" "limiter:Output 2" ]'
            playback_channels = 2
        else:
            output_ports = f'[ "{last_node}:Out" ]'
            playback_channels = 1

        cap_target = (
            f'                target.object = "{self.capture_device}"\n'
            if self.capture_device
            else ""
        )
        play_target = (
            f'                target.object = "{self.playback_device}"\n'
            if self.playback_device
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
        PIPEWIRE_CONF_PATH.write_text(conf, encoding="utf-8")
        return PIPEWIRE_CONF_PATH

    def _start_pipewire_filter_chain(self) -> bool:
        try:
            conf_path = self._build_pipewire_filter_conf()
            self._proc = subprocess.Popen(
                ["pipewire", "-c", str(conf_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._active_backend = "pipewire-filter-chain"
            self._apply_volume()
            logger.info(
                "已啟動 PipeWire 低延遲麥克風管線 (latency~%dms, reverb=%d%%, limiter=%s, anti_howl=%s)",
                self.latency_ms,
                self._reverb,
                bool(self._swh_limiter_so),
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
            self._proc = subprocess.Popen(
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
            self._proc = subprocess.Popen(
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

    def stop(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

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

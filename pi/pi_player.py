#!/usr/bin/env python3
"""Native mpv TV Player for Home KTV on Raspberry Pi 4 (No Chromium / No Browser).

Connects to the Home KTV FastAPI server over WebSocket (/ws) and drives a fullscreen
mpv instance via JSON IPC socket:
- Hardware-accelerated playback on Raspberry Pi 4 (DRM/KMS headless OR X11/Wayland)
- Instant YouTube streaming via yt-dlp before local MP4 cache completes
- Seamless 4-level AI guide vocal mixing (100% / 50% / 20% / 0%) using lavfi-complex
- Real-time pitch shifting (-6 ~ +6 semitones) using rubberband audio filter
- Native ASS OSD overlays for Top Status Bar, Toasts, Scrolling Danmaku & Reactions
- Auto-generated 1080p Idle Welcome Screen with QR Code for phone/iPad song ordering
- Low-latency Linux microphone monitoring + KTV reverb via PipeWire/PulseAudio/SoX
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import random
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    import websockets
except ImportError:
    print(
        "❌ 缺少 websockets 套件，請先執行 ./pi/install_pi.sh 或 pip install websockets",
        file=sys.stderr,
    )
    sys.exit(1)

from mic_mixer import LinuxMicMixer

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("pi_ktv.player")

BASE_DIR = Path(__file__).resolve().parent.parent
CACHE_DIR = BASE_DIR / "cache"
BIN_DIR = BASE_DIR / "bin"
IPC_SOCKET_PATH = "/tmp/home-ktv-mpv.sock"
IDLE_IMAGE_PATH = Path("/tmp/home-ktv-idle.png")
INPUT_CONF_PATH = Path("/tmp/home-ktv-mpv-input.conf")


def detect_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def fetch_server_info(http_base: str) -> Dict[str, Any]:
    try:
        with urllib.request.urlopen(f"{http_base}/api/info", timeout=3) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        ip = detect_local_ip()
        return {
            "server_ip": ip,
            "port": "8000",
            "controller_url": f"http://{ip}:8000/",
        }


def find_cjk_font() -> Optional[str]:
    candidates = [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/System/Library/Fonts/PingFang.ttc",
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


def generate_idle_screen(controller_url: str, output_path: Path) -> Optional[Path]:
    """Generate a 1920x1080 KTV idle welcome image with a scannable QR code."""
    try:
        import qrcode
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        logger.warning("未安裝 Pillow/qrcode，將以純黑背景＋文字 OSD 顯示待機畫面。")
        return None

    w, h = 1920, 1080
    img = Image.new("RGB", (w, h), (10, 14, 28))
    draw = ImageDraw.Draw(img)

    # Subtle vertical gradient
    for y in range(h):
        ratio = y / h
        r = int(10 + 18 * ratio)
        g = int(14 + 10 * ratio)
        b = int(28 + 30 * ratio)
        draw.line([(0, y), (w, y)], fill=(r, g, b))

    font_path = find_cjk_font()

    def load_font(size: int):
        if font_path:
            try:
                return ImageFont.truetype(font_path, size)
            except Exception:
                pass
        return ImageFont.load_default()

    title_font = load_font(78)
    sub_font = load_font(38)
    url_font = load_font(44)
    hint_font = load_font(28)

    # Title & subtitle
    draw.text(
        (w // 2, 160),
        "Home KTV 家庭歡唱包廂 (Raspberry Pi)",
        fill=(255, 255, 255),
        font=title_font,
        anchor="mm",
    )
    draw.text(
        (w // 2, 255),
        "請用手機或 iPad 掃描下方 QR Code 立即點歌",
        fill=(0, 229, 255),
        font=sub_font,
        anchor="mm",
    )

    # QR Code card
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=12,
        border=3,
    )
    qr.add_data(controller_url)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="#0a0e1c", back_color="#ffffff").convert("RGB")
    qr_size = 380
    qr_img = qr_img.resize((qr_size, qr_size), Image.NEAREST)

    card_pad = 24
    card_x0 = (w - qr_size) // 2 - card_pad
    card_y0 = 330
    card_x1 = card_x0 + qr_size + card_pad * 2
    card_y1 = card_y0 + qr_size + card_pad * 2
    draw.rounded_rectangle(
        [card_x0, card_y0, card_x1, card_y1],
        radius=28,
        fill=(255, 255, 255),
        outline=(255, 46, 147),
        width=6,
    )
    img.paste(qr_img, (card_x0 + card_pad, card_y0 + card_pad))

    # URL text
    draw.text(
        (w // 2, card_y1 + 65),
        controller_url,
        fill=(0, 229, 255),
        font=url_font,
        anchor="mm",
    )
    draw.text(
        (w // 2, h - 105),
        "支援：YouTube 秒播  |  AI 4 段導唱消人聲  |  即時升降 Key  |  低延遲麥克風  |  互動彈幕",
        fill=(156, 163, 175),
        font=hint_font,
        anchor="mm",
    )
    draw.text(
        (w // 2, h - 55),
        "快捷鍵：[Space] 播放/暫停  [N] 切歌  [V] 切換導唱  [↑/↓] 升降Key  [R] 重唱  [Q] 離開",
        fill=(107, 114, 128),
        font=hint_font,
        anchor="mm",
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(output_path)
    logger.info("已產生待機 QR Code 畫面: %s (%s)", output_path, controller_url)
    return output_path


def ass_escape(text: str) -> str:
    return (
        text.replace("\\", r"\\")
        .replace("{", r"\{")
        .replace("}", r"\}")
        .replace("\n", r"\N")
    )


class MpvIPC:
    """Async JSON IPC client for a managed mpv subprocess."""

    def __init__(
        self,
        socket_path: str = IPC_SOCKET_PATH,
        vo: Optional[str] = None,
        audio_device: Optional[str] = None,
    ) -> None:
        self.socket_path = socket_path
        self.vo = vo
        self.audio_device = audio_device

        self.proc: Optional[subprocess.Popen] = None
        self.reader: Optional[asyncio.StreamReader] = None
        self.writer: Optional[asyncio.StreamWriter] = None

        self._req_id = 1
        self._pending: Dict[int, asyncio.Future] = {}
        self._event_handlers: List[Any] = []
        self._read_task: Optional[asyncio.Task] = None

    def on_event(self, callback) -> None:
        self._event_handlers.append(callback)

    def _write_input_conf(self) -> None:
        """Bind keyboard shortcuts to custom script-message events read over IPC."""
        INPUT_CONF_PATH.write_text(
            "\n".join(
                [
                    "SPACE script-message ktv-toggle-play",
                    "n script-message ktv-next-song",
                    "RIGHT script-message ktv-next-song",
                    "v script-message ktv-toggle-vocal",
                    "UP script-message ktv-pitch-up",
                    "DOWN script-message ktv-pitch-down",
                    "0 script-message ktv-pitch-reset",
                    "r script-message ktv-replay",
                    "q script-message ktv-quit",
                    "ESC script-message ktv-quit",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

    async def start(self) -> None:
        if os.path.exists(self.socket_path):
            try:
                os.unlink(self.socket_path)
            except OSError:
                pass

        self._write_input_conf()

        cmd = [
            "mpv",
            "--idle=yes",
            "--force-window=yes",
            "--fs",
            "--osc=no",
            "--osd-bar=no",
            "--no-osd-bar",
            "--keep-open=no",
            "--image-display-duration=inf",
            "--profile=fast",
            "--hwdec=v4l2m2m-copy,drm-copy,auto-copy",
            "--hwdec-codecs=h264,hevc",
            "--vd-lavc-dr=no",
            "--ytdl=yes",
            "--ytdl-format=bestvideo[vcodec^=avc1][height<=1080][fps<=60]+bestaudio[ext=m4a]/bestvideo[vcodec^=avc1][height<=720]+bestaudio[ext=m4a]/18/best[vcodec^=avc1]/best[height<=720]",
            "--demuxer-readahead-secs=5",
            f"--input-ipc-server={self.socket_path}",
            f"--input-conf={INPUT_CONF_PATH}",
            "--no-input-default-bindings",
            "--input-vo-keyboard=yes",
            "--background-color=#0a0e1c",
        ]

        # Use repo's local bin/yt-dlp if present
        ytdlp_bin = BIN_DIR / "yt-dlp"
        if ytdlp_bin.exists():
            cmd.append(f"--script-opts=ytdl_hook-ytdl_path={ytdlp_bin}")

        # Video output selection: DRM headless if no X11/Wayland display
        if self.vo:
            cmd.append(f"--vo={self.vo}")
        elif not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
            cmd.extend(["--vo=gpu", "--gpu-context=drm"])

        if self.audio_device:
            cmd.append(f"--audio-device={self.audio_device}")

        logger.info("啟動 mpv: %s", " ".join(cmd))
        self.proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        # Wait for IPC socket to appear
        for _ in range(50):
            if os.path.exists(self.socket_path):
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("mpv IPC socket 啟動逾時，請確認系統已安裝 mpv。")

        self.reader, self.writer = await asyncio.open_unix_connection(self.socket_path)
        self._read_task = asyncio.create_task(self._read_loop())
        logger.info("已連線至 mpv IPC socket")

    async def _read_loop(self) -> None:
        assert self.reader is not None
        try:
            while True:
                line = await self.reader.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line.decode("utf-8", errors="ignore"))
                except json.JSONDecodeError:
                    continue

                if "request_id" in msg:
                    fut = self._pending.pop(msg["request_id"], None)
                    if fut and not fut.done():
                        fut.set_result(msg)
                elif "event" in msg:
                    for cb in self._event_handlers:
                        asyncio.create_task(cb(msg))
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.debug("mpv IPC 讀取結束: %s", exc)

    async def command(self, *args: Any, wait: bool = True) -> Optional[Dict[str, Any]]:
        return await self._send_command(list(args), wait=wait)

    async def named_command(
        self, name: str, wait: bool = False, **kwargs: Any
    ) -> Optional[Dict[str, Any]]:
        cmd_obj: Dict[str, Any] = {"name": name, **kwargs}
        return await self._send_command(cmd_obj, wait=wait)

    async def _send_command(
        self, cmd_payload: Any, wait: bool = True
    ) -> Optional[Dict[str, Any]]:
        if not self.writer:
            return None
        req_id = self._req_id
        self._req_id += 1
        payload = {"command": cmd_payload, "request_id": req_id}

        fut: Optional[asyncio.Future] = None
        if wait:
            fut = asyncio.get_running_loop().create_future()
            self._pending[req_id] = fut

        self.writer.write((json.dumps(payload) + "\n").encode("utf-8"))
        await self.writer.drain()

        if wait and fut is not None:
            try:
                return await asyncio.wait_for(fut, timeout=3.0)
            except asyncio.TimeoutError:
                self._pending.pop(req_id, None)
                return None
        return None

    async def set_property(self, name: str, value: Any) -> None:
        await self.command("set_property", name, value, wait=False)

    async def get_property(self, name: str, default: Any = None) -> Any:
        res = await self.command("get_property", name, wait=True)
        if res and res.get("error") == "success":
            return res.get("data", default)
        return default

    async def stop(self) -> None:
        if self._read_task:
            self._read_task.cancel()
        if self.writer:
            try:
                await self.command("quit", wait=False)
                self.writer.close()
            except Exception:
                pass
        if self.proc:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=3)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        if os.path.exists(self.socket_path):
            try:
                os.unlink(self.socket_path)
            except OSError:
                pass


class HomeKTVPiPlayer:
    """Main controller bridging Home KTV WebSocket server <-> mpv + MicMixer."""

    def __init__(
        self,
        server_host: str = "127.0.0.1",
        server_port: int = 8000,
        vo: Optional[str] = None,
        audio_device: Optional[str] = None,
        mic_mode: str = "pipewire",
        mic_capture: Optional[str] = None,
        mic_playback: Optional[str] = None,
    ) -> None:
        self.http_base = f"http://{server_host}:{server_port}"
        self.ws_url = f"ws://{server_host}:{server_port}/ws"
        self.is_local_server = server_host in ("127.0.0.1", "localhost")

        self.mpv = MpvIPC(vo=vo, audio_device=audio_device)
        self.mic = LinuxMicMixer(
            mode=mic_mode,
            capture_device=mic_capture,
            playback_device=mic_playback,
        )

        self.ws: Any = None
        self.stop_event = asyncio.Event()

        # Playback state tracking
        self.room_state: Dict[str, Any] = {}
        self.current_video_id: Optional[str] = None
        self.current_mode: str = "idle"  # "idle" | "youtube" | "cached" | "ai_dual"
        self.current_pitch: int = 0
        self.current_vocal_level: int = 100
        self._suppress_eof_until: float = 0.0
        self._file_loaded_event = asyncio.Event()

        # OSD / FX state
        self.controller_url: str = f"http://{detect_local_ip()}:{server_port}/"
        self.idle_image: Optional[Path] = None
        self._toast_task: Optional[asyncio.Task] = None
        self._fx_items: List[Dict[str, Any]] = []
        self._fx_task: Optional[asyncio.Task] = None

    async def start(self) -> None:
        info = fetch_server_info(self.http_base)
        self.controller_url = info.get("controller_url", self.controller_url)
        self.idle_image = generate_idle_screen(self.controller_url, IDLE_IMAGE_PATH)

        self.mpv.on_event(self._handle_mpv_event)
        await self.mpv.start()
        await self._show_idle_screen()

        self._fx_task = asyncio.create_task(self._fx_cleanup_loop())

        # Reconnecting WebSocket loop
        while not self.stop_event.is_set():
            try:
                logger.info("連線至 KTV 伺服器: %s", self.ws_url)
                async with websockets.connect(self.ws_url, ping_interval=20) as ws:
                    self.ws = ws
                    logger.info("已連上 KTV WebSocket 伺服器")
                    await self._show_toast("🎤 Pi 4 原生 KTV 播放端已連線")
                    async for raw in ws:
                        if self.stop_event.is_set():
                            break
                        try:
                            msg = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        await self._handle_ws_message(msg)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("WebSocket 中斷 (%s)，2 秒後重連...", exc)
                self.ws = None
                await asyncio.sleep(2)

    async def shutdown(self) -> None:
        self.stop_event.set()
        if self._fx_task:
            self._fx_task.cancel()
        if self._toast_task:
            self._toast_task.cancel()
        self.mic.stop()
        await self.mpv.stop()

    async def _send_ws(self, payload: Dict[str, Any]) -> None:
        if self.ws is not None:
            try:
                await self.ws.send(json.dumps(payload, ensure_ascii=False))
            except Exception as exc:
                logger.debug("傳送 WS 訊息失敗: %s", exc)

    # ------------------------------------------------------------------
    # mpv event handling (EOF auto-next & keyboard shortcuts)
    # ------------------------------------------------------------------
    async def _handle_mpv_event(self, event: Dict[str, Any]) -> None:
        ev = event.get("event")

        if ev == "file-loaded":
            self._file_loaded_event.set()
            # Ensure newly opened mpv audio stream routes into Limiter / AEC Reference Sink
            if self.mic.mpv_target_sink:
                self.mic.route_mpv_stream(self.mic.mpv_target_sink)
            return

        if ev == "end-file":
            reason = event.get("reason")
            if (
                reason == "eof"
                and self.current_mode != "idle"
                and self.current_video_id
                and time.monotonic() > self._suppress_eof_until
            ):
                logger.info("歌曲播放完畢 (EOF)，自動切下一首")
                await self._send_ws({"action": "next_song"})

        elif ev == "client-message":
            args = event.get("args", [])
            if not args:
                return
            cmd = args[0]
            if cmd == "ktv-toggle-play":
                await self._send_ws({"action": "toggle_play"})
            elif cmd == "ktv-next-song":
                await self._send_ws({"action": "next_song"})
            elif cmd == "ktv-toggle-vocal":
                await self._send_ws({"action": "toggle_vocal"})
            elif cmd == "ktv-pitch-up":
                await self._send_ws({"action": "set_pitch", "delta": 1})
            elif cmd == "ktv-pitch-down":
                await self._send_ws({"action": "set_pitch", "delta": -1})
            elif cmd == "ktv-pitch-reset":
                await self._send_ws({"action": "set_pitch", "delta": 0})
            elif cmd == "ktv-replay":
                await self._send_ws({"action": "replay"})
            elif cmd == "ktv-quit":
                logger.info("收到離開快捷鍵，準備關閉播放器")
                self.stop_event.set()

    # ------------------------------------------------------------------
    # WebSocket message handling
    # ------------------------------------------------------------------
    async def _handle_ws_message(self, msg: Dict[str, Any]) -> None:
        mtype = msg.get("type")
        if mtype == "state_update":
            await self._apply_room_state(msg)
        elif mtype == "command":
            await self._handle_command(msg)
        elif mtype == "toast":
            text = msg.get("text", "")
            if text:
                await self._show_toast(text)
        elif mtype == "barrage":
            text = msg.get("text", "")
            sender = msg.get("sender", "包廂好友")
            if text:
                await self._add_barrage(f"{sender}：{text}")
        elif mtype == "reaction":
            emoji = msg.get("emoji", "👏")
            label = msg.get("label", "好聽！")
            sender = msg.get("sender", "包廂好友")
            await self._add_reaction(f"{emoji} {sender}：{label}")

    async def _handle_command(self, msg: Dict[str, Any]) -> None:
        cmd = msg.get("command")
        if cmd == "toggle_play":
            is_playing = bool(msg.get("is_playing", True))
            await self.mpv.set_property("pause", not is_playing)
        elif cmd == "replay":
            if self.current_mode != "idle":
                await self.mpv.command("seek", 0, "absolute", wait=False)
                await self.mpv.set_property("pause", False)
        elif cmd == "next_song":
            # State update will immediately load the next song or idle screen
            pass
        elif cmd == "run_pi_test":
            test_type = str(msg.get("test_type", "latency"))
            limiter_db = int(msg.get("limiter_db", -6))
            asyncio.create_task(self._run_remote_pi_test(test_type, limiter_db))

    async def _run_remote_pi_test(self, test_type: str, limiter_db: int) -> None:
        """Run loopback latency, limiter, or room resonance scan triggered from phone UI."""
        labels = {
            "latency": "環路延遲",
            "limiter": "Limiter 限幅",
            "scan_room": "客廳共振點掃描",
        }
        await self._show_toast(f"🧪 正在執行 Pi 4 {labels.get(test_type, test_type)}...")
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(
            None, self._execute_pi_test_sync, test_type, limiter_db
        )
        await self._send_ws({"action": "pi_test_result", **result})
        await self._show_toast(result.get("summary", "🧪 檢測完成"))

    def _execute_pi_test_sync(self, test_type: str, limiter_db: int) -> Dict[str, Any]:
        import math
        from test_pi_loopback import (
            LIMITER_WAV,
            PROBE_WAV,
            RECORD_WAV,
            SAMPLE_RATE,
            estimate_latency_ms,
            generate_chirp_probe,
            read_mono_wav,
            record_and_play,
            write_mono_wav,
        )
        from mic_mixer import MASTER_LIMITER_SINK

        try:
            if test_type == "latency":
                full, chirp, start_idx = generate_chirp_probe()
                write_mono_wav(PROBE_WAV, full)
                ok = record_and_play(
                    PROBE_WAV,
                    RECORD_WAV,
                    duration_s=1.4,
                    target_sink=self.mic.mpv_target_sink,
                    capture_source=self.mic.capture_device,
                )
                if not ok:
                    return {
                        "test_type": "latency",
                        "ok": False,
                        "summary": "❌ 無法執行錄播（請確認在 Pi 4 PipeWire/ALSA 環境執行）",
                        "detail": "",
                    }
                rec, fs = read_mono_wav(RECORD_WAV)
                lat_ms, peak_db, corr = estimate_latency_ms(rec, chirp, start_idx, fs)
                if peak_db < -45.0 or corr < 0.25:
                    return {
                        "test_type": "latency",
                        "ok": False,
                        "summary": f"⚠️ 未偵測到環路訊號（峰值 {peak_db:+.1f} dBFS）",
                        "detail": "請確認 3.5mm 環路線已接妥，並將輸出音量調至 20%~30% 後重試。",
                    }
                grade = "✅ 極佳" if lat_ms <= 25 else ("🟢 良好" if lat_ms <= 45 else "🟡 偏高")
                return {
                    "test_type": "latency",
                    "ok": True,
                    "summary": f"⏱️ 實測環路延遲：{lat_ms:.1f} ms（{grade}）",
                    "detail": f"錄音峰值 {peak_db:+.1f} dBFS｜信心度 {corr:.2f}",
                }

            elif test_type == "limiter":
                samples = [
                    (0.25 if (i / SAMPLE_RATE) < 0.45 else 0.98)
                    * math.sin(2.0 * math.pi * 1000.0 * (i / SAMPLE_RATE))
                    for i in range(int(SAMPLE_RATE * 1.2))
                ]
                write_mono_wav(LIMITER_WAV, samples)
                ok1 = record_and_play(
                    LIMITER_WAV,
                    RECORD_WAV,
                    duration_s=1.2,
                    target_sink=self.mic.playback_device,
                    capture_source=self.mic.capture_device,
                )
                if not ok1:
                    return {
                        "test_type": "limiter",
                        "ok": False,
                        "summary": "❌ Limiter 測試失敗（找不到錄播工具）",
                        "detail": "",
                    }
                rec_off, _ = read_mono_wav(RECORD_WAV)
                peak_off = 20.0 * math.log10(max((abs(s) for s in rec_off), default=1e-9))

                # Ensure limiter sink is active at requested dB
                self.mic.update(
                    enabled=bool(self.room_state.get("mic_enabled", False)),
                    volume=int(self.room_state.get("mic_volume", 100)),
                    reverb=int(self.room_state.get("reverb_level", 0)),
                    anti_howl=bool(self.room_state.get("anti_howl", False)),
                    master_limiter_enabled=True,
                    master_limiter_db=limiter_db,
                    ktv_aec_enabled=bool(self.room_state.get("ktv_aec_enabled", False)),
                    mode=self.room_state.get("mic_mode"),
                    freq_shift_hz=float(self.room_state.get("freq_shift_hz", 4.0)),
                )
                time.sleep(0.4)
                ok2 = record_and_play(
                    LIMITER_WAV,
                    RECORD_WAV,
                    duration_s=1.2,
                    target_sink=MASTER_LIMITER_SINK,
                    capture_source=self.mic.capture_device,
                )
                if not ok2:
                    return {
                        "test_type": "limiter",
                        "ok": False,
                        "summary": "❌ 透過 Limiter Sink 測試失敗",
                        "detail": "",
                    }
                rec_on, _ = read_mono_wav(RECORD_WAV)
                peak_on = 20.0 * math.log10(max((abs(s) for s in rec_on), default=1e-9))
                delta = peak_on - peak_off
                ok_flag = delta <= -1.5
                return {
                    "test_type": "limiter",
                    "ok": ok_flag,
                    "summary": f"🛡️ Limiter ({limiter_db} dB) 壓制量：{delta:+.1f} dB（{'✅ 生效' if ok_flag else '⚠️ 不明顯'}）",
                    "detail": f"OFF 峰值 {peak_off:+.1f} dBFS → ON 峰值 {peak_on:+.1f} dBFS",
                }

            elif test_type == "scan_room":
                from test_pi_loopback import detect_room_resonances, generate_room_sweep_wav

                sweep_wav = Path("/tmp/pi_ktv_room_sweep.wav")
                generate_room_sweep_wav(sweep_wav, duration_s=2.0)
                ok_scan = record_and_play(
                    sweep_wav,
                    RECORD_WAV,
                    duration_s=2.0,
                    target_sink=self.mic.mpv_target_sink,
                    capture_source=self.mic.capture_device,
                )
                if not ok_scan:
                    return {
                        "test_type": "scan_room",
                        "ok": False,
                        "summary": "❌ 無法執行客廳掃描（請確認 Pi 4 音訊裝置正常）",
                        "detail": "",
                    }
                rec_room, fs_room = read_mono_wav(RECORD_WAV)
                peaks = detect_room_resonances(rec_room, fs=fs_room, max_peaks=3)
                if not peaks:
                    return {
                        "test_type": "scan_room",
                        "ok": True,
                        "notch_freqs": [],
                        "summary": "🎯 客廳聲學平順，未偵測到明顯尖銳共振峰！",
                        "detail": "（若實唱時有特定頻率容易起嘯，可把麥克風放在常唱位置再掃一次）",
                    }
                freqs = [f for f, _ in peaks]
                desc = "、".join(f"{int(round(f))} Hz (+{p:.1f}dB)" for f, p in peaks)
                return {
                    "test_type": "scan_room",
                    "ok": True,
                    "notch_freqs": freqs,
                    "summary": f"🎯 已抓到 {len(freqs)} 個共振點並自動啟用陷波濾波！",
                    "detail": f"已鎖定：{desc}（已自動存檔，重開機保留）",
                }
        except Exception as exc:
            return {
                "test_type": test_type,
                "ok": False,
                "summary": f"❌ 測試過程發生錯誤：{exc}",
                "detail": "",
            }
        return {"test_type": test_type, "ok": False, "summary": "未知測試類型", "detail": ""}

    async def _apply_room_state(self, state: Dict[str, Any]) -> None:
        self.room_state = state

        # 1. Volume
        volume = max(0, min(100, int(state.get("volume", 85))))
        await self.mpv.set_property("volume", volume)

        # 2. Master Output Limiter, KTV Music-Only AEC & Microphone (PipeWire / Pulse / SoX)
        self.mic.update(
            enabled=bool(state.get("mic_enabled", False)),
            volume=int(state.get("mic_volume", 100)),
            reverb=int(state.get("reverb_level", 0)),
            anti_howl=bool(state.get("anti_howl", False)),
            master_limiter_enabled=bool(state.get("master_limiter_enabled", True)),
            master_limiter_db=int(state.get("master_limiter_db", -3)),
            ktv_aec_enabled=bool(state.get("ktv_aec_enabled", False)),
            mode=state.get("mic_mode"),
            freq_shift_hz=float(state.get("freq_shift_hz", 4.0)),
            noise_gate_enabled=bool(state.get("noise_gate_enabled", False)),
            noise_gate_threshold_db=int(state.get("noise_gate_threshold_db", -42)),
            notch_enabled=bool(state.get("notch_enabled", False)),
            notch_freqs=state.get("notch_freqs", []),
        )

        # 3. Song & Vocal / Pitch handling
        cur = state.get("current_song")
        vocal_level = int(state.get("vocal_level", 100))
        pitch = int(state.get("pitch_semitones", 0))
        is_playing = bool(state.get("is_playing", True))

        if not cur:
            if self.current_mode != "idle":
                self.current_video_id = None
                await self._show_idle_screen()
            await self._render_top_osd()
            return

        vid = cur.get("video_id", "")
        cached = bool(cur.get("cached", False))
        ai_cached = bool(cur.get("ai_cached", False))

        # Decide target playback mode
        if vocal_level < 100 and ai_cached:
            target_mode = "ai_dual"
        elif cached:
            target_mode = "cached"
        else:
            target_mode = "youtube"

        song_changed = vid != self.current_video_id
        # Avoid interrupting smooth YouTube playback just because MP4 cache finished,
        # UNLESS we need AI dual-track, song changed, or mpv went idle (e.g. YouTube stream failed).
        mpv_is_idle = False
        if not song_changed and target_mode == "cached" and self.current_mode == "youtube":
            mpv_is_idle = bool(await self.mpv.get_property("idle-active", False))

        need_reload = song_changed or mpv_is_idle or (
            target_mode == "ai_dual" and self.current_mode != "ai_dual"
        ) or (
            self.current_mode == "ai_dual" and target_mode != "ai_dual" and vocal_level == 100 and not ai_cached
        )

        if need_reload:
            resume_pos = 0.0
            if not song_changed and self.current_mode != "idle":
                pos = await self.mpv.get_property("time-pos", 0.0)
                if isinstance(pos, (int, float)) and pos > 0.5:
                    resume_pos = float(pos)

            self.current_video_id = vid
            self.current_mode = target_mode
            self.current_vocal_level = vocal_level
            self.current_pitch = pitch

            await self._load_media(
                vid=vid,
                mode=target_mode,
                vocal_level=vocal_level,
                pitch=pitch,
                start_pos=resume_pos,
            )
            await self.mpv.set_property("pause", not is_playing)
        else:
            # Same media already loaded: update audio filtergraph / vocal mix / pitch live
            if vocal_level != self.current_vocal_level or pitch != self.current_pitch:
                self.current_vocal_level = vocal_level
                self.current_pitch = pitch
                await self._apply_audio_filters(
                    mode=self.current_mode,
                    vocal_level=vocal_level,
                    pitch=pitch,
                )
            await self.mpv.set_property("pause", not is_playing)

        await self._render_top_osd()

    # ------------------------------------------------------------------
    # Media loading & DSP filtergraph
    # ------------------------------------------------------------------
    def _media_path(self, filename: str, api_route: str) -> str:
        local_file = CACHE_DIR / filename
        if self.is_local_server and local_file.exists():
            return str(local_file)
        return f"{self.http_base}{api_route}"

    async def _show_idle_screen(self) -> None:
        self._suppress_eof_until = time.monotonic() + 2.0
        self.current_mode = "idle"
        await self.mpv.set_property("lavfi-complex", "")
        await self.mpv.set_property("af", "")
        if self.idle_image and self.idle_image.exists():
            await self.mpv.command("loadfile", str(self.idle_image), "replace", wait=False)
        else:
            await self.mpv.command("stop", wait=False)

    async def _load_media(
        self,
        vid: str,
        mode: str,
        vocal_level: int,
        pitch: int,
        start_pos: float = 0.0,
    ) -> None:
        self._suppress_eof_until = time.monotonic() + 2.5

        # Reset filters before loading new media
        await self.mpv.set_property("lavfi-complex", "")
        await self.mpv.set_property("af", "")
        self._file_loaded_event.clear()

        if mode == "ai_dual":
            inst_src = self._media_path(f"{vid}_inst.mp4", f"/api/stream_inst/{vid}")
            vocal_src = self._media_path(f"{vid}_vocal.m4a", f"/api/stream_vocal/{vid}")
            logger.info(
                "載入 AI 雙軌播放: vid=%s vocal=%d%% pitch=%+d start=%.1fs",
                vid,
                vocal_level,
                pitch,
                start_pos,
            )
            await self.mpv.command("loadfile", inst_src, "replace", wait=False)
            try:
                await asyncio.wait_for(self._file_loaded_event.wait(), timeout=6.0)
            except asyncio.TimeoutError:
                pass
            await self.mpv.command("audio-add", vocal_src, "auto", wait=True)
            await self._apply_audio_filters(mode="ai_dual", vocal_level=vocal_level, pitch=pitch)
            if start_pos > 0.5:
                await self.mpv.command("seek", start_pos, "absolute", wait=False)
        else:
            if mode == "cached":
                src = self._media_path(f"{vid}.mp4", f"/api/stream/{vid}")
            else:
                src = f"https://www.youtube.com/watch?v={vid}"
            logger.info(
                "載入影片播放 (%s): vid=%s pitch=%+d start=%.1fs",
                mode,
                vid,
                pitch,
                start_pos,
            )
            await self.mpv.command("loadfile", src, "replace", wait=False)
            if start_pos > 0.5 or pitch != 0:
                try:
                    await asyncio.wait_for(self._file_loaded_event.wait(), timeout=8.0)
                except asyncio.TimeoutError:
                    pass
                if start_pos > 0.5:
                    await self.mpv.command("seek", start_pos, "absolute", wait=False)
                if pitch != 0:
                    await self._apply_audio_filters(mode=mode, vocal_level=vocal_level, pitch=pitch)

    async def _apply_audio_filters(self, mode: str, vocal_level: int, pitch: int) -> None:
        pitch_ratio = 2.0 ** (pitch / 12.0)
        pitch_filter = (
            f",rubberband=pitch={pitch_ratio:.6f}:transients=crisp:pitchq=quality"
            if pitch != 0
            else ""
        )

        if mode == "ai_dual":
            vocal_gain = max(0.0, min(1.0, vocal_level / 100.0))
            if vocal_gain <= 0.001:
                # 0% pure instrumental
                graph = f"[aid1]volume=1.0{pitch_filter}[ao]"
            else:
                # 100% instrumental + scaled guide vocal, normalize=0 keeps backing track full volume
                graph = (
                    f"[aid1]volume=1.0[inst];"
                    f"[aid2]volume={vocal_gain:.2f}[voc];"
                    f"[inst][voc]amix=inputs=2:duration=first:normalize=0{pitch_filter}[ao]"
                )
            await self.mpv.set_property("af", "")
            await self.mpv.set_property("lavfi-complex", graph)
        else:
            await self.mpv.set_property("lavfi-complex", "")
            if pitch != 0:
                await self.mpv.set_property(
                    "af",
                    f"lavfi=[rubberband=pitch={pitch_ratio:.6f}:transients=crisp:pitchq=quality]",
                )
            else:
                await self.mpv.set_property("af", "")

    # ------------------------------------------------------------------
    # Native ASS OSD Overlays (Top Bar, Toast, Danmaku & Reactions)
    # ------------------------------------------------------------------
    async def _set_overlay(self, overlay_id: int, ass_data: str) -> None:
        if ass_data:
            await self.mpv.named_command(
                "osd-overlay",
                id=overlay_id,
                format="ass-events",
                data=ass_data,
                res_x=1920,
                res_y=1080,
            )
        else:
            await self.mpv.named_command(
                "osd-overlay",
                id=overlay_id,
                format="none",
                data="",
            )

    async def _render_top_osd(self) -> None:
        cur = self.room_state.get("current_song")
        if not cur:
            await self._set_overlay(1, "")
            return

        queue = self.room_state.get("queue", [])
        title = ass_escape(cur.get("title", "")[:34])
        next_title = ass_escape(queue[0].get("title", "")[:22]) if queue else "無待播歌曲"

        vocal_level = int(self.room_state.get("vocal_level", 100))
        ai_processing = bool(cur.get("ai_processing", False))
        if ai_processing:
            vocal_tag = "AI 消人聲計算中..."
        elif vocal_level == 100:
            vocal_tag = "原唱 100%"
        elif vocal_level == 0:
            vocal_tag = "AI 純伴奏 0%"
        else:
            vocal_tag = f"導唱 {vocal_level}%"

        pitch = int(self.room_state.get("pitch_semitones", 0))
        pitch_tag = "原調" if pitch == 0 else f"Key {'+' if pitch > 0 else ''}{pitch}"

        left_text = (
            f"{{\\an7\\pos(32,22)\\fs28\\b1\\bord2\\shad1\\3c&H000000&\\c&HFFFFFF&}}"
            f"正在播放：{title}   {{\\c&HFFE500&}}|   下一首：{next_title}"
        )
        right_text = (
            f"{{\\an9\\pos(1888,22)\\fs26\\b1\\bord2\\shad1\\3c&H000000&\\c&H932EFF&}}"
            f"[{vocal_tag}]  {{\\c&HFFE500&}}[{pitch_tag}]  {{\\c&HB0958B&}}點歌：{ass_escape(self.controller_url)}"
        )
        await self._set_overlay(1, f"{left_text}\n{right_text}")

    async def _show_toast(self, text: str, duration: float = 3.2) -> None:
        if self._toast_task:
            self._toast_task.cancel()

        escaped = ass_escape(text)
        ass = (
            f"{{\\an8\\pos(960,86)\\fs36\\b1\\bord3\\shad2\\3c&H0A0E1C&\\c&HFFE500&}}"
            f"{escaped}"
        )
        await self._set_overlay(2, ass)

        async def _clear():
            try:
                await asyncio.sleep(duration)
                await self._set_overlay(2, "")
            except asyncio.CancelledError:
                pass

        self._toast_task = asyncio.create_task(_clear())

    async def _add_barrage(self, text: str) -> None:
        now = time.monotonic()
        y = random.randint(150, 760)
        self._fx_items.append(
            {
                "kind": "barrage",
                "text": ass_escape(text),
                "y": y,
                "expires": now + 7.5,
            }
        )
        await self._render_fx_overlay()

    async def _add_reaction(self, text: str) -> None:
        now = time.monotonic()
        self._fx_items.append(
            {
                "kind": "reaction",
                "text": ass_escape(text),
                "y": 900,
                "expires": now + 2.8,
            }
        )
        await self._render_fx_overlay()

    async def _render_fx_overlay(self) -> None:
        now = time.monotonic()
        self._fx_items = [it for it in self._fx_items if it["expires"] > now]
        if not self._fx_items:
            await self._set_overlay(3, "")
            return

        lines: List[str] = []
        for it in self._fx_items[-10:]:
            if it["kind"] == "barrage":
                lines.append(
                    f"{{\\an4\\move(1960,{it['y']},-900,{it['y']},0,7000)"
                    f"\\fs52\\b1\\bord3\\shad2\\3c&H932EFF&\\c&HFFFFFF&}}{it['text']}"
                )
            else:
                lines.append(
                    f"{{\\an2\\pos(960,{it['y']})\\fs56\\b1\\bord4\\shad2"
                    f"\\3c&H932EFF&\\c&HFFFFFF&}}{it['text']}"
                )
        await self._set_overlay(3, "\n".join(lines))

    async def _fx_cleanup_loop(self) -> None:
        try:
            while not self.stop_event.is_set():
                await asyncio.sleep(1.0)
                if self._fx_items:
                    await self._render_fx_overlay()
        except asyncio.CancelledError:
            pass


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Home KTV Native mpv Player for Raspberry Pi 4 (No Chromium)"
    )
    parser.add_argument("--host", default="127.0.0.1", help="KTV Server host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="KTV Server port (default: 8000)")
    parser.add_argument(
        "--vo",
        default=None,
        help="Override mpv --vo (e.g., gpu, drm, x11). Auto-detects DRM when headless.",
    )
    parser.add_argument(
        "--audio-device",
        default=None,
        help="Override mpv --audio-device (run `mpv --audio-device=help` to list).",
    )
    parser.add_argument(
        "--mic-mode",
        choices=["pipewire", "external", "sox"],
        default="pipewire",
        help="Microphone mode: pipewire (Route A: USB mic on Pi with low-latency reverb & limiter), external (Route B: hardware KTV mixer), sox (legacy fallback).",
    )
    parser.add_argument(
        "--mic-capture",
        default=None,
        help="PipeWire/PulseAudio microphone source name for low-latency loopback.",
    )
    parser.add_argument(
        "--mic-playback",
        default=None,
        help="PipeWire/PulseAudio speaker sink name for mic output.",
    )
    return parser.parse_args()


async def main_async() -> None:
    args = parse_args()
    player = HomeKTVPiPlayer(
        server_host=args.host,
        server_port=args.port,
        vo=args.vo,
        audio_device=args.audio_device,
        mic_mode=args.mic_mode,
        mic_capture=args.mic_capture,
        mic_playback=args.mic_playback,
    )

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, lambda: asyncio.create_task(player.shutdown()))
        except NotImplementedError:
            pass

    try:
        await player.start()
    finally:
        await player.shutdown()


if __name__ == "__main__":
    asyncio.run(main_async())

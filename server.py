import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

BASE_DIR = Path(__file__).resolve().parent
BIN_DIR = BASE_DIR / "bin"
CACHE_DIR = BASE_DIR / "cache"
BIN_DIR.mkdir(exist_ok=True)
CACHE_DIR.mkdir(exist_ok=True)

# 自動將 imageio_ffmpeg 的靜態 ffmpeg 執行檔複製到 bin/ 目錄（跨平台支援 macOS 與 Windows）
try:
    import imageio_ffmpeg

    ffmpeg_target = BIN_DIR / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    if not ffmpeg_target.exists():
        shutil.copy2(imageio_ffmpeg.get_ffmpeg_exe(), ffmpeg_target)
        if os.name != "nt":
            os.chmod(ffmpeg_target, 0o755)
except Exception:
    pass

# 設定 SSL 憑證路徑，確保 macOS / Windows 下載 AI 模型權重不報錯
try:
    import certifi

    os.environ.setdefault("SSL_CERT_FILE", certifi.where())
except Exception:
    pass

# 將獨立版 yt-dlp、deno 與 ffmpeg 加入環境變數 PATH (相容 macOS ':' 與 Windows ';')
os.environ["PATH"] = f"{BIN_DIR}{os.pathsep}{os.environ.get('PATH', '')}"

# Windows 防休眠模式 (等同 macOS caffeinate)
if os.name == "nt":
    try:
        import ctypes

        ctypes.windll.kernel32.SetThreadExecutionState(0x80000003)
    except Exception:
        pass

app = FastAPI(title="Home KTV Party Server")

# 全域快取的 Demucs AI 模型（避免每次消人聲重新載入模型）
_demucs_model = None
_demucs_device = None


def get_demucs_model():
    global _demucs_model, _demucs_device
    if _demucs_model is not None:
        return _demucs_model, _demucs_device
    import torch
    from demucs.pretrained import get_model

    if torch.backends.mps.is_available():
        _demucs_device = "mps"
    elif torch.cuda.is_available():
        _demucs_device = "cuda"
    else:
        _demucs_device = "cpu"
        # 在無 GPU 的 Raspberry Pi / CPU 上限制最多使用 2 執行緒，保留 2 核心給 mpv 與低延遲麥克風混音
        cpu_threads = min(2, os.cpu_count() or 2)
        torch.set_num_threads(cpu_threads)
        try:
            torch.set_num_interop_threads(1)
        except Exception:
            pass

    model = get_model("htdemucs")
    model.to(_demucs_device)
    model.eval()
    _demucs_model = model
    print(f"[AI Demucs] Loaded htdemucs on device: {_demucs_device}")
    return _demucs_model, _demucs_device


def get_local_ip() -> str:
    """取得電腦在區域網路 (Wi-Fi / 有線網路) 的 IP 位址"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def is_video_cached(video_id: str) -> bool:
    mp4_path = CACHE_DIR / f"{video_id}.mp4"
    return mp4_path.exists() and mp4_path.stat().st_size > 100_000


def is_ai_inst_cached(video_id: str) -> bool:
    inst_path = CACHE_DIR / f"{video_id}_inst.mp4"
    vocal_path = CACHE_DIR / f"{video_id}_vocal.m4a"
    return (
        inst_path.exists()
        and inst_path.stat().st_size > 100_000
        and vocal_path.exists()
        and vocal_path.stat().st_size > 20_000
    )


class KTVRoomState:
    def __init__(self):
        self.queue: List[Dict] = []
        self.current_song: Optional[Dict] = None
        self.is_playing: bool = True
        self.vocal_cut: bool = False  # 相容舊欄位 (True 代表 vocal_level < 100)
        self.vocal_level: int = 100   # 人聲導唱比例：100=原唱, 50=半導唱, 20=微導唱, 0=純伴奏
        self.ai_processing_vid: Optional[str] = None
        self.pitch_semitones: int = 0  # -6 ~ +6 半音
        self.volume: int = 85          # 伴奏音量 (0 ~ 100)
        self.mic_enabled: bool = False
        self.mic_volume: int = 100     # 麥克風人聲音量 (0 ~ 200)
        self.reverb_level: int = 0     # KTV 迴音強度 (0 ~ 100)
        self.anti_howl: bool = False   # 防喇叭嘯叫模式
        self.mic_mode: str = "pipewire"           # pipewire (Pi軟體) | external (外接混音器)
        self.freq_shift_hz: float = 4.0           # 防嘯叫微移頻量 (0.0 ~ 8.0 Hz)
        self.master_limiter_enabled: bool = True  # 系統總輸出限幅保護（保護劇院喇叭）
        self.master_limiter_db: int = -3          # 總輸出限幅上限 (-12 ~ 0 dB)
        self.ktv_aec_enabled: bool = False        # KTV 伴奏參考消回音（僅抵消伴奏漏音）
        self.noise_gate_enabled: bool = False     # 柔和噪聲門（沒唱自動關小麥克風防嘯叫）
        self.noise_gate_threshold_db: int = -42   # 噪聲門門檻 (-60 ~ -20 dB)
        self.notch_enabled: bool = False          # 客廳共振陷波濾波器 (bq_notch)
        self.notch_freqs: List[float] = self._load_saved_notches()

    @staticmethod
    def _load_saved_notches() -> List[float]:
        p = CACHE_DIR / "room_notches.json"
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    return [round(float(f), 1) for f in data[:3] if 200.0 <= float(f) <= 7500.0]
            except Exception:
                pass
        return []

    def _save_notches(self) -> None:
        try:
            (CACHE_DIR / "room_notches.json").write_text(
                json.dumps(self.notch_freqs), encoding="utf-8"
            )
        except Exception:
            pass

    def to_dict(self):
        cur = None
        if self.current_song:
            vid = self.current_song.get("video_id", "")
            cur = {
                **self.current_song,
                "cached": is_video_cached(vid),
                "ai_cached": is_ai_inst_cached(vid),
                "ai_processing": self.ai_processing_vid == vid,
            }
        q_list = [
            {
                **s,
                "cached": is_video_cached(s.get("video_id", "")),
                "ai_cached": is_ai_inst_cached(s.get("video_id", "")),
            }
            for s in self.queue
        ]
        return {
            "type": "state_update",
            "current_song": cur,
            "queue": q_list,
            "is_playing": self.is_playing,
            "vocal_cut": self.vocal_level < 100,
            "vocal_level": self.vocal_level,
            "ai_processing_vid": self.ai_processing_vid,
            "pitch_semitones": self.pitch_semitones,
            "volume": self.volume,
            "mic_enabled": self.mic_enabled,
            "mic_volume": self.mic_volume,
            "reverb_level": self.reverb_level,
            "anti_howl": self.anti_howl,
            "mic_mode": self.mic_mode,
            "freq_shift_hz": self.freq_shift_hz,
            "master_limiter_enabled": self.master_limiter_enabled,
            "master_limiter_db": self.master_limiter_db,
            "ktv_aec_enabled": self.ktv_aec_enabled,
            "noise_gate_enabled": self.noise_gate_enabled,
            "noise_gate_threshold_db": self.noise_gate_threshold_db,
            "notch_enabled": self.notch_enabled,
            "notch_freqs": self.notch_freqs,
            "server_ip": get_local_ip(),
        }


room = KTVRoomState()
connected_clients: List[WebSocket] = []
downloading_tasks: Dict[str, asyncio.Task] = {}
ai_tasks: Dict[str, asyncio.Task] = {}


async def broadcast(payload: dict):
    dead = []
    message = json.dumps(payload, ensure_ascii=False)
    for ws in connected_clients:
        try:
            await ws.send_text(message)
        except Exception:
            dead.append(ws)
    for ws in dead:
        if ws in connected_clients:
            connected_clients.remove(ws)


async def broadcast_state():
    await broadcast(room.to_dict())


def download_video_sync(video_id: str) -> bool:
    """使用最新獨立版 yt-dlp + deno 在背景下載高品質 MP4"""
    if not re.match(r"^[A-Za-z0-9_-]{6,20}$", video_id):
        return False
    target = CACHE_DIR / f"{video_id}.mp4"
    if is_video_cached(video_id):
        return True

    temp_target = CACHE_DIR / f"{video_id}.temp.mp4"
    yt_dlp_name = "yt-dlp.exe" if os.name == "nt" else "yt-dlp"
    yt_dlp_bin = (
        str(BIN_DIR / yt_dlp_name) if (BIN_DIR / yt_dlp_name).exists() else "yt-dlp"
    )
    cmd = [
        yt_dlp_bin,
        "--no-playlist",
        "--sleep-interval",
        "0",
        "--extractor-args",
        "youtube:player_client=android_vr,default",
        "-f",
        "bestvideo[vcodec^=avc1][height<=1080][fps<=60]+bestaudio[ext=m4a]/bestvideo[vcodec^=avc1][height<=720]+bestaudio[ext=m4a]/18/best[ext=mp4]",
        "--merge-output-format",
        "mp4",
        "-o",
        str(temp_target),
        f"https://www.youtube.com/watch?v={video_id}",
    ]
    try:
        subprocess.run(cmd, check=True, timeout=120)
        if temp_target.exists() and temp_target.stat().st_size > 100_000:
            if target.exists():
                target.unlink()
            temp_target.rename(target)
            return True
    except Exception as e:
        print(f"[yt-dlp cache] Failed for {video_id}: {e}")
    return False


def run_ai_vocal_removal_sync(video_id: str) -> bool:
    """使用 Meta Demucs (htdemucs) 深度學習模型分離 100% 純伴奏（鼓+貝斯+樂器，完全不掉音量）"""
    if is_ai_inst_cached(video_id):
        return True
    if not is_video_cached(video_id):
        if not download_video_sync(video_id):
            return False

    src_mp4 = CACHE_DIR / f"{video_id}.mp4"
    out_inst_mp4 = CACHE_DIR / f"{video_id}_inst.mp4"
    out_vocal_m4a = CACHE_DIR / f"{video_id}_vocal.m4a"
    temp_in_wav = CACHE_DIR / f"{video_id}_in.wav"
    temp_inst_wav = CACHE_DIR / f"{video_id}_inst.wav"
    temp_vocal_wav = CACHE_DIR / f"{video_id}_vocal.wav"
    temp_inst_mp4 = CACHE_DIR / f"{video_id}_inst.temp.mp4"
    temp_vocal_m4a = CACHE_DIR / f"{video_id}_vocal.temp.m4a"

    ffmpeg_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    ffmpeg_bin = (
        str(BIN_DIR / ffmpeg_name) if (BIN_DIR / ffmpeg_name).exists() else "ffmpeg"
    )

    try:
        import soundfile as sf
        import torch
        from demucs.apply import apply_model

        model, device = get_demucs_model()

        # 1. 轉出 44.1kHz 立體聲 WAV
        subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-i",
                str(src_mp4),
                "-vn",
                "-ac",
                "2",
                "-ar",
                "44100",
                str(temp_in_wav),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        # 2. 執行 Demucs 深度學習音源分離
        audio, sr = sf.read(str(temp_in_wav), dtype="float32")
        wav = torch.from_numpy(audio.T)
        ref = wav.mean(0)
        mean_val = ref.mean()
        std_val = ref.std() + 1e-8
        wav_norm = (wav - mean_val) / std_val

        with torch.no_grad():
            apply_kwargs = dict(
                device=device,
                shifts=0,
                split=True,
                overlap=0.1,
            )
            if device == "cpu":
                apply_kwargs["segment"] = 6
            sources = apply_model(
                model,
                wav_norm[None],
                **apply_kwargs,
            )[0]
            sources = sources * std_val + mean_val

        # sources: 0=drums, 1=bass, 2=other, 3=vocals
        inst_audio = (sources[0] + sources[1] + sources[2]).cpu().numpy().T
        vocal_audio = sources[3].cpu().numpy().T
        sf.write(str(temp_inst_wav), inst_audio, sr)
        sf.write(str(temp_vocal_wav), vocal_audio, sr)
        del sources, inst_audio, vocal_audio, wav, wav_norm, audio
        import gc
        gc.collect()

        # 3. 將純伴奏音軌與原影片無損合成 (-c:v copy 只需 0.3 秒)
        subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-i",
                str(src_mp4),
                "-i",
                str(temp_inst_wav),
                "-c:v",
                "copy",
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-shortest",
                str(temp_inst_mp4),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        # 4. 將分離出的純人聲轉為獨立導唱音軌 (_vocal.m4a)，供前端 0% / 20% / 50% / 100% 即時混音導唱！
        subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-i",
                str(temp_vocal_wav),
                "-c:a",
                "aac",
                "-b:a",
                "160k",
                str(temp_vocal_m4a),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        if (
            temp_inst_mp4.exists()
            and temp_inst_mp4.stat().st_size > 100_000
            and temp_vocal_m4a.exists()
        ):
            if out_inst_mp4.exists():
                out_inst_mp4.unlink()
            if out_vocal_m4a.exists():
                out_vocal_m4a.unlink()
            temp_inst_mp4.rename(out_inst_mp4)
            temp_vocal_m4a.rename(out_vocal_m4a)
            return True
    except Exception as e:
        print(f"[AI Demucs] Failed for {video_id}: {e}")
    finally:
        for p in [temp_in_wav, temp_inst_wav, temp_vocal_wav, temp_inst_mp4, temp_vocal_m4a]:
            try:
                if p.exists():
                    p.unlink()
            except Exception:
                pass
    return False


_download_semaphore = asyncio.Semaphore(1)


async def ensure_cached_async(video_id: str, delay_sec: float = 0.0):
    if not video_id or is_video_cached(video_id):
        return
    if video_id in downloading_tasks and not downloading_tasks[video_id].done():
        return

    async def _worker():
        if delay_sec > 0:
            await asyncio.sleep(delay_sec)
        if is_video_cached(video_id):
            return
        async with _download_semaphore:
            if is_video_cached(video_id):
                return
            loop = asyncio.get_event_loop()
            ok = await loop.run_in_executor(None, download_video_sync, video_id)
        if ok:
            print(f"[yt-dlp cache] Ready: {video_id}.mp4")
            await broadcast_state()
            await broadcast(
                {
                    "type": "cache_ready",
                    "video_id": video_id,
                }
            )

    downloading_tasks[video_id] = asyncio.create_task(_worker())


_ai_semaphore = asyncio.Semaphore(1)


async def ensure_ai_inst_async(video_id: str):
    """在背景啟動 Demucs AI 去人聲任務，完成後即時通知電視端無縫切換為純伴奏"""
    if not video_id:
        return
    if is_ai_inst_cached(video_id):
        await broadcast_state()
        await broadcast({"type": "ai_inst_ready", "video_id": video_id})
        return
    if video_id in ai_tasks and not ai_tasks[video_id].done():
        return

    async def _ai_worker():
        async with _ai_semaphore:
            room.ai_processing_vid = video_id
            await broadcast_state()
            is_cpu = _demucs_device == "cpu" or (os.name == "posix" and os.uname().sysname == "Linux" and not os.path.exists("/dev/nvidia0"))
            toast_msg = (
                "🤖 Pi CPU 正在背景分離純伴奏（限 2 核心防卡頓，約需數分鐘，完成後永久快取並自動切換）..."
                if is_cpu
                else "🤖 AI 正在深度分離純伴奏（約需 25 秒，完成後自動切換）..."
            )
            await broadcast({"type": "toast", "text": toast_msg})
            loop = asyncio.get_event_loop()
            ok = await loop.run_in_executor(None, run_ai_vocal_removal_sync, video_id)
            if room.ai_processing_vid == video_id:
                room.ai_processing_vid = None
            if ok:
                print(f"[AI Demucs] Ready: {video_id}_inst.mp4")
                await broadcast_state()
                await broadcast({"type": "ai_inst_ready", "video_id": video_id})
                await broadcast(
                    {
                        "type": "toast",
                        "text": "✨ AI 純伴奏分離完成！已切換為 100% 滿音量純伴奏模式！",
                    }
                )
            else:
                room.vocal_cut = False
                await broadcast_state()
                await broadcast(
                    {
                        "type": "toast",
                        "text": "⚠️ AI 去人聲處理失敗，維持原唱播放",
                    }
                )

    ai_tasks[video_id] = asyncio.create_task(_ai_worker())


def search_youtube_sync(query: str, max_results: int = 16) -> List[Dict]:
    """快速搜尋 YouTube 影片"""
    encoded = urllib.parse.quote(query)
    url = f"https://www.youtube.com/results?search_query={encoded}&hl=zh-TW"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        html = resp.read().decode("utf-8", errors="ignore")

    match = re.search(r"var ytInitialData = (\{.*?\});</script>", html)
    if not match:
        return []

    data = json.loads(match.group(1))
    results = []
    try:
        sections = (
            data["contents"]["twoColumnSearchResultsRenderer"]["primaryContents"][
                "sectionListRenderer"
            ]["contents"]
        )
        for section in sections:
            items = section.get("itemSectionRenderer", {}).get("contents", [])
            for item in items:
                video = item.get("videoRenderer")
                if not video:
                    continue
                video_id = video.get("videoId")
                title_runs = video.get("title", {}).get("runs", [])
                title = "".join(r.get("text", "") for r in title_runs)
                channel_runs = video.get("ownerText", {}).get("runs", [])
                channel = "".join(r.get("text", "") for r in channel_runs)
                duration = video.get("lengthText", {}).get("simpleText", "MV")
                thumbs = video.get("thumbnail", {}).get("thumbnails", [])
                thumbnail = (
                    thumbs[-1]["url"]
                    if thumbs
                    else f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
                )
                if video_id and title:
                    results.append(
                        {
                            "video_id": video_id,
                            "title": title,
                            "channel": channel,
                            "duration": duration,
                            "thumbnail": thumbnail,
                        }
                    )
                    if len(results) >= max_results:
                        return results
    except Exception:
        pass
    return results


@app.get("/api/info")
async def api_info(request: Request):
    host_header = request.headers.get("host", f"{get_local_ip()}:8000")
    port = host_header.split(":")[-1] if ":" in host_header else "8000"
    local_ip = get_local_ip()
    return {
        "server_ip": local_ip,
        "port": port,
        "controller_url": f"http://{local_ip}:{port}/",
        "tv_url": f"http://{local_ip}:{port}/tv",
        "settings_url": f"http://{local_ip}:{port}/settings",
    }


def _wpctl_env() -> Dict[str, str]:
    env = os.environ.copy()
    if os.name == "posix" and hasattr(os, "getuid"):
        env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    return env


def list_pipewire_audio_devices() -> Dict:
    """透過 PipeWire wpctl 列出 Raspberry Pi / Linux 的音訊輸出 (Sinks) 與麥克風輸入 (Sources)"""
    if not shutil.which("wpctl"):
        return {"supported": False, "sinks": [], "sources": []}
    try:
        out = subprocess.check_output(
            ["wpctl", "status"],
            env=_wpctl_env(),
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
    except Exception:
        return {"supported": False, "sinks": [], "sources": []}

    sinks: List[Dict] = []
    sources: List[Dict] = []
    in_audio = False
    section = None

    for raw_line in out.splitlines():
        line = raw_line.rstrip()
        if line == "Audio":
            in_audio = True
            section = None
            continue
        if in_audio and line and not line.startswith(" ") and not line.startswith("├") and not line.startswith("└") and not line.startswith("│"):
            break
        if not in_audio:
            continue

        if "Sinks:" in line:
            section = "sinks"
            continue
        if "Sources:" in line:
            section = "sources"
            continue
        if "Filters:" in line or "Streams:" in line or "Devices:" in line:
            section = None
            continue

        if section in ("sinks", "sources"):
            m = re.search(r"(\*)?\s*(\d+)\.\s+(.+?)(?:\s+\[vol:\s*([0-9.]+)(.*?)\])?$", line)
            if not m:
                continue
            is_def = bool(m.group(1))
            node_id = int(m.group(2))
            name = m.group(3).strip()
            vol_pct = int(round(float(m.group(4)) * 100)) if m.group(4) else 100
            muted = "MUTED" in (m.group(5) or "").upper()
            item = {
                "id": node_id,
                "name": name,
                "volume": vol_pct,
                "muted": muted,
                "is_default": is_def,
            }
            if section == "sinks":
                sinks.append(item)
            else:
                sources.append(item)

    return {"supported": True, "sinks": sinks, "sources": sources}


@app.get("/api/audio/devices")
async def api_audio_devices():
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, list_pipewire_audio_devices)


@app.post("/api/audio/device")
async def api_audio_device_control(request: Request):
    if not shutil.which("wpctl"):
        raise HTTPException(status_code=400, detail="PipeWire wpctl not available")
    body = await request.json()
    node_id = int(body.get("id", 0))
    act = str(body.get("action", ""))
    if node_id <= 0:
        raise HTTPException(status_code=400, detail="Invalid audio node id")

    env = _wpctl_env()
    try:
        if act == "set_default":
            subprocess.run(["wpctl", "set-default", str(node_id)], env=env, check=True, timeout=3)
            subprocess.run(["wpctl", "set-mute", str(node_id), "0"], env=env, check=False, timeout=3)
        elif act == "set_volume":
            vol_pct = max(0, min(150, int(body.get("volume", 80))))
            subprocess.run(["wpctl", "set-volume", str(node_id), f"{vol_pct / 100.0:.2f}"], env=env, check=True, timeout=3)
        elif act == "toggle_mute":
            subprocess.run(["wpctl", "set-mute", str(node_id), "toggle"], env=env, check=True, timeout=3)
        else:
            raise HTTPException(status_code=400, detail="Unknown action")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, list_pipewire_audio_devices)


def get_system_status_sync() -> Dict:
    info: Dict = {
        "cpu_temp_c": None,
        "cpu_freq_mhz": None,
        "throttled_hex": None,
        "undervoltage_now": False,
        "undervoltage_ever": False,
        "mem_total_mb": None,
        "mem_avail_mb": None,
        "hdmi_ports": [],
        "cache_files": 0,
        "cache_size_mb": 0.0,
    }
    try:
        t_path = Path("/sys/class/thermal/thermal_zone0/temp")
        if t_path.exists():
            info["cpu_temp_c"] = round(int(t_path.read_text().strip()) / 1000.0, 1)
    except Exception:
        pass
    try:
        f_path = Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq")
        if f_path.exists():
            info["cpu_freq_mhz"] = int(int(f_path.read_text().strip()) / 1000)
    except Exception:
        pass
    try:
        if shutil.which("vcgencmd"):
            out = subprocess.check_output(["vcgencmd", "get_throttled"], text=True, timeout=2).strip()
            m = re.search(r"0x[0-9a-fA-F]+", out)
            if m:
                val = int(m.group(0), 16)
                info["throttled_hex"] = m.group(0)
                info["undervoltage_now"] = bool(val & 0x1)
                info["undervoltage_ever"] = bool(val & 0x10000)
    except Exception:
        pass
    try:
        meminfo = Path("/proc/meminfo")
        if meminfo.exists():
            txt = meminfo.read_text()
            mt = re.search(r"MemTotal:\s+(\d+)", txt)
            ma = re.search(r"MemAvailable:\s+(\d+)", txt)
            if mt:
                info["mem_total_mb"] = int(int(mt.group(1)) / 1024)
            if ma:
                info["mem_avail_mb"] = int(int(ma.group(1)) / 1024)
    except Exception:
        pass
    try:
        drm_dir = Path("/sys/class/drm")
        if drm_dir.exists():
            for d in sorted(drm_dir.glob("card*-HDMI-*")):
                st_file = d / "status"
                if st_file.exists():
                    info["hdmi_ports"].append(
                        {"name": d.name.split("-", 1)[-1], "status": st_file.read_text().strip()}
                    )
    except Exception:
        pass
    try:
        files = [f for f in CACHE_DIR.glob("*") if f.is_file()]
        info["cache_files"] = len(files)
        info["cache_size_mb"] = round(sum(f.stat().st_size for f in files) / (1024 * 1024), 1)
    except Exception:
        pass
    return info


@app.get("/api/system/status")
async def api_system_status():
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, get_system_status_sync)


@app.websocket("/ws/waveform")
async def waveform_websocket(ws: WebSocket, source: str = "output"):
    """即時串流 PipeWire 最終輸出或麥克風原始輸入的音訊波形（僅在開啟監看時啟動 parec，關閉即釋放 0% CPU）"""
    await ws.accept()
    if not shutil.which("parec"):
        await ws.send_json(
            {
                "type": "error",
                "message": "此主機未安裝 parec (pulseaudio-utils)，即時波形監看僅支援 Raspberry Pi / Linux。",
            }
        )
        await ws.close()
        return

    import array
    import math

    target_dev = "@DEFAULT_SOURCE@" if source == "mic" else "@DEFAULT_MONITOR@"
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            "parec",
            "--format=s16le",
            "--channels=1",
            "--rate=16000",
            "--latency-msec=40",
            "-d",
            target_dev,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=_wpctl_env(),
        )
        # 800 samples @ 16kHz = 50 ms per frame (~20 fps), 2 bytes per int16 sample
        chunk_bytes = 800 * 2
        points = 160
        stride = 800 // points  # 5 samples per visual point

        while True:
            if not proc.stdout:
                break
            raw = await proc.stdout.readexactly(chunk_bytes)
            arr = array.array("h")
            arr.frombytes(raw)

            peak = 0.0
            sum_sq = 0.0
            for v in arr:
                fv = v / 32768.0
                av = abs(fv)
                if av > peak:
                    peak = av
                sum_sq += fv * fv

            rms = math.sqrt(sum_sq / len(arr)) if arr else 0.0
            peak_db = round(20.0 * math.log10(max(peak, 1e-6)), 1)
            rms_db = round(20.0 * math.log10(max(rms, 1e-6)), 1)

            # Peak-preserving downsample so sharp transients / square edges remain visible
            wave = []
            for i in range(0, len(arr), stride):
                seg = arr[i : i + stride]
                mx = max(seg)
                mn = min(seg)
                chosen = mx if abs(mx) >= abs(mn) else mn
                wave.append(round(chosen / 32768.0, 3))

            await ws.send_json(
                {
                    "type": "waveform",
                    "source": source,
                    "samples": wave,
                    "peak_db": peak_db,
                    "rms_db": rms_db,
                    "limit_db": room.master_limiter_db,
                    "limiter_enabled": room.master_limiter_enabled,
                }
            )
    except (WebSocketDisconnect, asyncio.IncompleteReadError):
        pass
    except Exception as e:
        try:
            await ws.send_json({"type": "error", "message": f"波形擷取中斷：{e}"})
        except Exception:
            pass
    finally:
        if proc is not None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


@app.get("/api/search")
async def api_search(q: str, ktv_mode: bool = True):
    if not q.strip():
        return {"results": []}
    search_query = (
        f"{q.strip()} KTV 伴奏"
        if ktv_mode and "ktv" not in q.lower() and "伴奏" not in q
        else q.strip()
    )
    loop = asyncio.get_event_loop()
    results = await loop.run_in_executor(None, search_youtube_sync, search_query)
    return {"query": search_query, "results": results}


@app.get("/api/stream/{video_id}")
async def serve_cached_or_download_stream(video_id: str):
    """提供本地快取的無廣告原版 MP4 檔案"""
    if not is_video_cached(video_id):
        loop = asyncio.get_event_loop()
        ok = await loop.run_in_executor(None, download_video_sync, video_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Stream cache not ready")

    mp4_path = CACHE_DIR / f"{video_id}.mp4"
    return FileResponse(
        path=str(mp4_path),
        media_type="video/mp4",
        headers={"Access-Control-Allow-Origin": "*"},
    )


@app.get("/api/stream_inst/{video_id}")
async def serve_ai_instrumental_stream(video_id: str):
    """提供經由 Meta Demucs AI 分離後的 100% 純伴奏 MP4 檔案"""
    if not is_ai_inst_cached(video_id):
        raise HTTPException(status_code=404, detail="AI instrumental not ready yet")

    inst_path = CACHE_DIR / f"{video_id}_inst.mp4"
    return FileResponse(
        path=str(inst_path),
        media_type="video/mp4",
        headers={"Access-Control-Allow-Origin": "*"},
    )


@app.get("/api/stream_vocal/{video_id}")
async def serve_ai_vocal_stream(video_id: str):
    """提供經由 Meta Demucs AI 分離後的純人聲導唱 M4A 音軌"""
    vocal_path = CACHE_DIR / f"{video_id}_vocal.m4a"
    if not vocal_path.exists():
        raise HTTPException(status_code=404, detail="AI vocal track not ready yet")

    return FileResponse(
        path=str(vocal_path),
        media_type="audio/mp4",
        headers={"Access-Control-Allow-Origin": "*"},
    )


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    connected_clients.append(ws)
    await ws.send_text(json.dumps(room.to_dict(), ensure_ascii=False))

    try:
        while True:
            raw = await ws.receive_text()
            msg = json.loads(raw)
            action = msg.get("action")

            if action == "add_song":
                song = msg.get("song", {})
                priority = msg.get("priority", False)
                vid = song.get("video_id", "")
                started_now = False
                if room.current_song is None:
                    room.current_song = song
                    room.is_playing = True
                    room.vocal_cut = False
                    room.vocal_level = 100
                    room.pitch_semitones = 0
                    started_now = True
                else:
                    if priority:
                        room.queue.insert(0, song)
                    else:
                        room.queue.append(song)

                await ensure_cached_async(vid, delay_sec=12.0 if started_now else 0.0)
                await broadcast_state()
                await broadcast(
                    {
                        "type": "toast",
                        "text": f"{'⚡ 插播成功' if priority else '🎵 已點歌曲'}：{song.get('title', '')[:28]}",
                    }
                )

            elif action == "next_song":
                if room.queue:
                    room.current_song = room.queue.pop(0)
                    room.is_playing = True
                    room.vocal_cut = False
                    room.vocal_level = 100
                    room.pitch_semitones = 0
                    await ensure_cached_async(room.current_song.get("video_id", ""), delay_sec=12.0)
                    if room.queue:
                        await ensure_cached_async(room.queue[0].get("video_id", ""), delay_sec=15.0)
                else:
                    room.current_song = None
                await broadcast_state()
                await broadcast({"type": "command", "command": "next_song"})

            elif action == "toggle_play":
                room.is_playing = not room.is_playing
                await broadcast_state()
                await broadcast(
                    {
                        "type": "command",
                        "command": "toggle_play",
                        "is_playing": room.is_playing,
                    }
                )

            elif action == "replay":
                await broadcast({"type": "command", "command": "replay"})
                await broadcast({"type": "toast", "text": "🔄 重新開始播放本曲"})

            elif action == "toggle_vocal" or action == "set_vocal_level":
                if action == "set_vocal_level" and "level" in msg:
                    room.vocal_level = max(0, min(100, int(msg["level"])))
                else:
                    # 循環切換：100% 原唱 -> 50% 半導唱 -> 20% 微導唱 -> 0% 純伴奏 -> 100% 原唱
                    cycle = {100: 50, 50: 20, 20: 0, 0: 100}
                    room.vocal_level = cycle.get(room.vocal_level, 0)

                room.vocal_cut = room.vocal_level < 100
                cur_vid = (
                    room.current_song.get("video_id", "") if room.current_song else ""
                )
                await broadcast_state()
                if room.vocal_level < 100 and cur_vid:
                    if is_ai_inst_cached(cur_vid):
                        label_map = {
                            50: "🎤 已切換為：50% 人聲半導唱 + 100% 伴奏",
                            20: "🎤 已切換為：20% 人聲微導唱 + 100% 伴奏",
                            0: "🤖 已切換為：0% 人聲（100% AI 純伴奏）",
                        }
                        await broadcast(
                            {
                                "type": "toast",
                                "text": label_map.get(
                                    room.vocal_level,
                                    f"🎤 已切換為：{room.vocal_level}% 人聲導唱",
                                ),
                            }
                        )
                    else:
                        await ensure_ai_inst_async(cur_vid)
                else:
                    await broadcast(
                        {
                            "type": "toast",
                            "text": "🎵 已切換為：100% 原唱模式",
                        }
                    )

            elif action == "set_pitch":
                delta = int(msg.get("delta", 0))
                if delta == 0:
                    room.pitch_semitones = 0
                else:
                    room.pitch_semitones = max(-6, min(6, room.pitch_semitones + delta))
                await broadcast_state()
                pitch_label = (
                    "原調 (0)"
                    if room.pitch_semitones == 0
                    else f"{'+' if room.pitch_semitones > 0 else ''}{room.pitch_semitones} 半音"
                )
                await broadcast({"type": "toast", "text": f"🎼 升降調：{pitch_label}"})

            elif action == "update_mic":
                if "mic_enabled" in msg:
                    room.mic_enabled = bool(msg["mic_enabled"])
                if "mic_volume" in msg:
                    room.mic_volume = max(0, min(200, int(msg["mic_volume"])))
                if "reverb_level" in msg:
                    room.reverb_level = max(0, min(100, int(msg["reverb_level"])))
                if "volume" in msg:
                    room.volume = max(0, min(100, int(msg["volume"])))
                if "anti_howl" in msg:
                    room.anti_howl = bool(msg["anti_howl"])
                if "mic_mode" in msg and msg["mic_mode"] in ("pipewire", "external", "sox"):
                    room.mic_mode = str(msg["mic_mode"])
                if "freq_shift_hz" in msg:
                    room.freq_shift_hz = round(
                        max(0.0, min(8.0, float(msg["freq_shift_hz"]))), 1
                    )
                if "master_limiter_enabled" in msg:
                    room.master_limiter_enabled = bool(msg["master_limiter_enabled"])
                if "master_limiter_db" in msg:
                    room.master_limiter_db = max(-12, min(0, int(msg["master_limiter_db"])))
                if "ktv_aec_enabled" in msg:
                    room.ktv_aec_enabled = bool(msg["ktv_aec_enabled"])
                if "noise_gate_enabled" in msg:
                    room.noise_gate_enabled = bool(msg["noise_gate_enabled"])
                if "noise_gate_threshold_db" in msg:
                    room.noise_gate_threshold_db = max(
                        -60, min(-20, int(msg["noise_gate_threshold_db"]))
                    )
                if "notch_enabled" in msg:
                    room.notch_enabled = bool(msg["notch_enabled"])
                if "notch_freqs" in msg and isinstance(msg["notch_freqs"], list):
                    room.notch_freqs = [
                        round(float(f), 1)
                        for f in msg["notch_freqs"][:3]
                        if 200.0 <= float(f) <= 7500.0
                    ]
                    room._save_notches()
                await broadcast_state()
                if "toast" in msg:
                    await broadcast({"type": "toast", "text": msg["toast"]})

            elif action == "remove_song":
                idx = int(msg.get("index", -1))
                if 0 <= idx < len(room.queue):
                    removed = room.queue.pop(idx)
                    await broadcast_state()
                    await broadcast(
                        {
                            "type": "toast",
                            "text": f"🗑️ 已移除：{removed.get('title', '')[:20]}",
                        }
                    )

            elif action == "promote_song":
                idx = int(msg.get("index", -1))
                if 0 < idx < len(room.queue):
                    song = room.queue.pop(idx)
                    room.queue.insert(0, song)
                    await ensure_cached_async(song.get("video_id", ""))
                    await broadcast_state()
                    await broadcast(
                        {
                            "type": "toast",
                            "text": f"⚡ 已插播至下一首：{song.get('title', '')[:20]}",
                        }
                    )

            elif action == "reaction":
                await broadcast(
                    {
                        "type": "reaction",
                        "emoji": msg.get("emoji", "👏"),
                        "label": msg.get("label", "好聽！"),
                        "sound": msg.get("sound", "applause"),
                        "sender": msg.get("sender", "包廂好友"),
                    }
                )

            elif action == "barrage":
                text = msg.get("text", "").strip()
                if text:
                    await broadcast(
                        {
                            "type": "barrage",
                            "text": text[:50],
                            "sender": msg.get("sender", "包廂好友"),
                        }
                    )

            elif action == "run_pi_test":
                test_type = str(msg.get("test_type", "latency"))
                if test_type in ("latency", "limiter", "scan_room"):
                    await broadcast(
                        {
                            "type": "command",
                            "command": "run_pi_test",
                            "test_type": test_type,
                            "limiter_db": room.master_limiter_db,
                        }
                    )

            elif action == "pi_test_result":
                # If room scan returned detected notch frequencies, save & enable them automatically
                if (
                    msg.get("test_type") == "scan_room"
                    and msg.get("ok")
                    and isinstance(msg.get("notch_freqs"), list)
                ):
                    room.notch_freqs = [
                        round(float(f), 1)
                        for f in msg["notch_freqs"][:3]
                        if 200.0 <= float(f) <= 7500.0
                    ]
                    room.notch_enabled = len(room.notch_freqs) > 0
                    room._save_notches()
                    await broadcast_state()
                await broadcast(
                    {
                        "type": "pi_test_result",
                        "test_type": msg.get("test_type", ""),
                        "ok": bool(msg.get("ok", False)),
                        "summary": str(msg.get("summary", "")),
                        "detail": str(msg.get("detail", "")),
                    }
                )

    except WebSocketDisconnect:
        if ws in connected_clients:
            connected_clients.remove(ws)


@app.get("/", response_class=HTMLResponse)
async def serve_controller():
    return FileResponse(str(BASE_DIR / "static" / "controller.html"))


@app.get("/tv", response_class=HTMLResponse)
async def serve_tv():
    return FileResponse(str(BASE_DIR / "static" / "tv.html"))


@app.get("/settings", response_class=HTMLResponse)
async def serve_settings():
    return FileResponse(str(BASE_DIR / "static" / "settings.html"))


app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

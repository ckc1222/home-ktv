"""
Home KTV 後端伺服器 — Windows 專用版 (FastAPI + WebSocket + VoiceMeeter Bridge)
主要功能：
1. 提供 YouTube KTV 歌曲搜尋、yt-dlp 本地影片快取與串流播放（共用專案根目錄 bin/ 與 cache/）。
2. 整合 Meta Demucs (htdemucs) AI 模型，將歌曲分離為純伴奏與獨立人聲導唱音軌。
3. 針對 Windows PC 整合 VoiceMeeter Banana 低延遲音訊橋接與 Server 本機驅動安裝／移除管理。
4. 透過 WebSocket 即時同步電視播放端 (/tv) 與手機／平板點歌台 (/) 狀態。
"""

import asyncio
import atexit
import ctypes
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

BASE_DIR = Path(__file__).resolve().parent
ROOT_DIR = BASE_DIR.parent
BIN_DIR = ROOT_DIR / "bin"
CACHE_DIR = ROOT_DIR / "cache"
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


class VoicemeeterBridge:
    """Windows VoiceMeeter Banana 遠端控制橋接器（透過 VoicemeeterRemote64.dll 背後接管裝置切換、音量、靜音與音量表）"""

    DLL_PATH = r"C:\Program Files (x86)\VB\Voicemeeter\VoicemeeterRemote64.dll"
    EXE_PATH = r"C:\Program Files (x86)\VB\Voicemeeter\voicemeeterpro_x64.exe"
    UNINSTALL_EXE = r"C:\Program Files (x86)\VB\Voicemeeter\voicemeeterprosetup.exe"
    VM_ZIP_URL = "https://download.vb-audio.com/Download_CABLE/VoicemeeterSetup_v2122.zip"

    def __init__(self):
        self._dll = None
        self._logged_in = False
        self._lock = threading.RLock()

    def is_installed(self) -> bool:
        """檢查本機是否已安裝 Windows 版 VoiceMeeter Banana"""
        return os.name == "nt" and os.path.exists(self.DLL_PATH) and os.path.exists(self.EXE_PATH)

    def _find_hwnd(self) -> int:
        """透過非阻塞 Win32 FindWindowW 檢查 VoiceMeeter 主視窗是否存在（避免無行程時呼叫 DLL 卡死）"""
        if os.name != "nt":
            return 0
        try:
            user32 = ctypes.windll.user32
            user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
            user32.FindWindowW.restype = ctypes.c_void_p
            return int(user32.FindWindowW("VBCABLE0Voicemeeter0MainWindow0", None) or 0)
        except Exception:
            return 0

    def hide_window(self):
        """將 VoiceMeeter 視窗最小化至工作列（不使用 SW_HIDE，避免使用者點不開誤以為當機）"""
        hwnd = self._find_hwnd()
        if not hwnd:
            return
        try:
            user32 = ctypes.windll.user32
            user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
            user32.ShowWindow.restype = ctypes.c_int
            user32.ShowWindow(ctypes.c_void_p(hwnd), 6)  # SW_MINIMIZE
        except Exception:
            pass

    def launch_and_wait(self, timeout: float = 6.0, hide: bool = True) -> bool:
        """若 VoiceMeeter Banana 尚未開啟則啟動並等待 API 就緒，預設自動縮到背景"""
        if self.is_active():
            if hide:
                self.hide_window()
            return True
        if not self.is_installed():
            return False
        try:
            os.startfile(self.EXE_PATH)
        except Exception:
            return False
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(0.3)
            if self.is_active():
                if hide:
                    time.sleep(0.4)
                    self.hide_window()
                return True
        return False

    def _ensure_dll(self) -> bool:
        if os.name != "nt":
            return False
        if self._dll is not None:
            return True
        if not os.path.exists(self.DLL_PATH):
            return False
        try:
            dll = ctypes.WinDLL(self.DLL_PATH)
            dll.VBVMR_Login.restype = ctypes.c_long
            dll.VBVMR_Logout.restype = ctypes.c_long
            dll.VBVMR_GetVoicemeeterType.argtypes = [ctypes.POINTER(ctypes.c_long)]
            dll.VBVMR_GetVoicemeeterType.restype = ctypes.c_long
            dll.VBVMR_IsParametersDirty.restype = ctypes.c_long
            dll.VBVMR_SetParameterFloat.argtypes = [ctypes.c_char_p, ctypes.c_float]
            dll.VBVMR_SetParameterFloat.restype = ctypes.c_long
            dll.VBVMR_SetParameterStringW.argtypes = [ctypes.c_char_p, ctypes.c_wchar_p]
            dll.VBVMR_SetParameterStringW.restype = ctypes.c_long
            dll.VBVMR_GetParameterFloat.argtypes = [
                ctypes.c_char_p,
                ctypes.POINTER(ctypes.c_float),
            ]
            dll.VBVMR_GetParameterFloat.restype = ctypes.c_long
            dll.VBVMR_GetParameterStringW.argtypes = [ctypes.c_char_p, ctypes.c_wchar_p]
            dll.VBVMR_GetParameterStringW.restype = ctypes.c_long
            dll.VBVMR_GetLevel.argtypes = [
                ctypes.c_long,
                ctypes.c_long,
                ctypes.POINTER(ctypes.c_float),
            ]
            dll.VBVMR_GetLevel.restype = ctypes.c_long
            dll.VBVMR_Output_GetDeviceNumber.restype = ctypes.c_long
            dll.VBVMR_Output_GetDeviceDescW.argtypes = [
                ctypes.c_long,
                ctypes.POINTER(ctypes.c_long),
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
            ]
            dll.VBVMR_Output_GetDeviceDescW.restype = ctypes.c_long
            dll.VBVMR_Input_GetDeviceNumber.restype = ctypes.c_long
            dll.VBVMR_Input_GetDeviceDescW.argtypes = [
                ctypes.c_long,
                ctypes.POINTER(ctypes.c_long),
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
            ]
            dll.VBVMR_Input_GetDeviceDescW.restype = ctypes.c_long
            self._dll = dll
            return True
        except Exception:
            return False

    def is_active(self) -> bool:
        """檢查 VoiceMeeter 是否正在執行中（先以 FindWindowW 非阻塞確認，徹底防止 DLL 共享記憶體死鎖）"""
        if not self._find_hwnd():
            if self._logged_in:
                self.logout()
            return False
        with self._lock:
            if not self._ensure_dll():
                return False
            try:
                if not self._logged_in:
                    res = self._dll.VBVMR_Login()
                    if res == 0:
                        self._logged_in = True
                    else:
                        if res == 1:
                            self._dll.VBVMR_Logout()
                        return False
                vtype = ctypes.c_long(0)
                if self._dll.VBVMR_GetVoicemeeterType(ctypes.byref(vtype)) == 0 and vtype.value > 0:
                    return True
                self.logout()
                return False
            except Exception:
                self.logout()
                return False

    def _get_str(self, param: str) -> str:
        buf = ctypes.create_unicode_buffer(512)
        if self._dll.VBVMR_GetParameterStringW(param.encode("ascii"), buf) == 0:
            return buf.value
        return ""

    def _get_float(self, param: str, default: float = 0.0) -> float:
        v = ctypes.c_float(default)
        if self._dll.VBVMR_GetParameterFloat(param.encode("ascii"), ctypes.byref(v)) == 0:
            return v.value
        return default

    def get_devices(self) -> Dict:
        """列出 VoiceMeeter 可用的實體 WDM 麥克風與喇叭清單，以及目前選用與緩衝毫秒數"""
        if not self.is_active():
            return {
                "active": False,
                "inputs": [],
                "outputs": [],
                "current_input": "",
                "current_output": "",
                "buffer_ms": 0,
            }
        try:
            self._dll.VBVMR_IsParametersDirty()
            inputs = []
            seen_in = set()
            for i in range(self._dll.VBVMR_Input_GetDeviceNumber()):
                dtype = ctypes.c_long(0)
                name = ctypes.create_unicode_buffer(512)
                hwid = ctypes.create_unicode_buffer(512)
                if (
                    self._dll.VBVMR_Input_GetDeviceDescW(
                        i, ctypes.byref(dtype), name, hwid
                    )
                    == 0
                    and dtype.value == 3
                ):
                    n = name.value
                    if n and "voicemeeter" not in n.lower() and n not in seen_in:
                        seen_in.add(n)
                        inputs.append(n)

            outputs = []
            seen_out = set()
            for i in range(self._dll.VBVMR_Output_GetDeviceNumber()):
                dtype = ctypes.c_long(0)
                name = ctypes.create_unicode_buffer(512)
                hwid = ctypes.create_unicode_buffer(512)
                if (
                    self._dll.VBVMR_Output_GetDeviceDescW(
                        i, ctypes.byref(dtype), name, hwid
                    )
                    == 0
                    and dtype.value == 3
                ):
                    n = name.value
                    if n and "voicemeeter" not in n.lower() and n not in seen_out:
                        seen_out.add(n)
                        outputs.append(n)

            cur_in = self._get_str("Strip[0].device.name")
            cur_out = self._get_str("Bus[0].device.name")
            sr = self._get_float("Option.sr", 48000.0) or 48000.0
            buf_wdm = self._get_float("Option.buffer.wdm", 128.0) or 128.0
            buf_ms = max(1, round((buf_wdm / sr) * 1000))
            return {
                "active": True,
                "inputs": inputs,
                "outputs": outputs,
                "current_input": cur_in,
                "current_output": cur_out,
                "buffer_ms": buf_ms,
            }
        except Exception:
            return {
                "active": False,
                "inputs": [],
                "outputs": [],
                "current_input": "",
                "current_output": "",
                "buffer_ms": 0,
            }

    def set_input_device(self, device_name: str) -> bool:
        """切換 VoiceMeeter Strip[0] (KTV Mic) 的 WDM 收音麥克風"""
        if not self.is_active() or not device_name:
            return False
        try:
            self._dll.VBVMR_SetParameterStringW(b"Strip[0].device.wdm", device_name)
            self._dll.VBVMR_SetParameterStringW(b"Strip[0].Label", "KTV Mic")
            self._dll.VBVMR_SetParameterFloat(b"Strip[0].A1", ctypes.c_float(1.0))
            return True
        except Exception:
            return False

    def sync_optimal_buffer(self, target_device: Optional[str] = None):
        """平時預設維持 128 超低延遲緩衝；僅在輸出為 HDMI / Display Audio 時自動調大至 512 防破音"""
        if not self.is_active():
            return
        try:
            self._dll.VBVMR_IsParametersDirty()
            dev = (target_device if target_device is not None else self._get_str("Bus[0].device.name")) or ""
            low = dev.lower()
            want_buf = 512.0 if ("hdmi" in low or "display audio" in low) else 128.0
            cur_buf = self._get_float("Option.buffer.wdm", 0.0)
            if abs(cur_buf - want_buf) > 1.0:
                self._dll.VBVMR_SetParameterFloat(b"Option.buffer.wdm", ctypes.c_float(want_buf))
                time.sleep(0.15)
                self._dll.VBVMR_SetParameterFloat(b"Command.Restart", ctypes.c_float(1.0))
        except Exception:
            pass

    def set_output_device(self, device_name: str) -> bool:
        """切換 VoiceMeeter Bus A1 的 WDM 輸出喇叭／耳機，並自動切換對應緩衝區 (耳機 128 / HDMI 512)"""
        if not self.is_active() or not device_name:
            return False
        try:
            low = device_name.lower()
            wdm_buf = 512.0 if ("hdmi" in low or "display audio" in low) else 128.0
            self._dll.VBVMR_SetParameterFloat(b"Option.buffer.wdm", ctypes.c_float(wdm_buf))
            self._dll.VBVMR_SetParameterStringW(b"Bus[0].device.wdm", device_name)
            self._dll.VBVMR_SetParameterFloat(b"Bus[0].Mute", ctypes.c_float(0.0))
            self._dll.VBVMR_SetParameterFloat(b"Strip[3].A1", ctypes.c_float(1.0))
            self._dll.VBVMR_SetParameterFloat(b"Command.Restart", ctypes.c_float(1.0))
            return True
        except Exception:
            return False

    def get_mic_level(self) -> int:
        """讀取 VoiceMeeter Strip[0] 即時收音音量百分比 (0~100)，供網頁原版人聲 Meter 跳動"""
        if not self.is_active():
            return 0
        try:
            peak = 0.0
            for ch in (0, 1):
                lv = ctypes.c_float(0.0)
                if self._dll.VBVMR_GetLevel(0, ch, ctypes.byref(lv)) == 0:
                    if lv.value > peak:
                        peak = lv.value
            return min(100, int(round(peak * 180)))
        except Exception:
            return 0

    def get_mic_enabled(self) -> Optional[bool]:
        """讀取 VoiceMeeter Strip[0] (KTV Mic) 目前是否未靜音"""
        if not self.is_active():
            return None
        try:
            self._dll.VBVMR_IsParametersDirty()
            mute = ctypes.c_float(0.0)
            if self._dll.VBVMR_GetParameterFloat(b"Strip[0].Mute", ctypes.byref(mute)) == 0:
                return mute.value < 0.5
        except Exception:
            pass
        return None

    def apply_mic(
        self,
        mic_enabled: Optional[bool] = None,
        mic_volume: Optional[int] = None,
    ) -> bool:
        """將網頁／手機點歌台的人聲音量 (0~200%) 與開關同步套用至 VoiceMeeter Strip[0]"""
        if not self.is_active():
            return False
        try:
            if mic_volume is not None:
                vol = max(0, min(200, int(mic_volume)))
                if vol == 0:
                    self._dll.VBVMR_SetParameterFloat(b"Strip[0].Mute", ctypes.c_float(1.0))
                else:
                    if vol <= 100:
                        gain_db = max(-40.0, 20.0 * math.log10(vol / 100.0))
                    else:
                        gain_db = ((vol - 100) / 100.0) * 12.0
                    self._dll.VBVMR_SetParameterFloat(b"Strip[0].Gain", ctypes.c_float(gain_db))
                    if mic_enabled is not False:
                        self._dll.VBVMR_SetParameterFloat(b"Strip[0].Mute", ctypes.c_float(0.0))
            if mic_enabled is not None:
                want_mute = (not mic_enabled) or (mic_volume == 0)
                self._dll.VBVMR_SetParameterFloat(
                    b"Strip[0].Mute", ctypes.c_float(1.0 if want_mute else 0.0)
                )
            return True
        except Exception:
            return False

    def logout(self):
        if self._dll is not None and self._logged_in:
            try:
                self._dll.VBVMR_Logout()
            except Exception:
                pass
        self._logged_in = False

    def unload_dll(self):
        """登出並釋放 VoicemeeterRemote64.dll 檔案鎖定，確保移除程式能順利刪除檔案"""
        self.logout()
        if self._dll is not None and os.name == "nt":
            try:
                k32 = ctypes.windll.kernel32
                k32.FreeLibrary.argtypes = [ctypes.c_void_p]
                k32.FreeLibrary(ctypes.c_void_p(self._dll._handle))
            except Exception:
                pass
        self._dll = None

    def _run_elevated_setup(self, exe_path: Path, args: str) -> bool:
        """透過 ShellExecuteW('runas') 彈出 Windows UAC 執行安裝或移除，並等待視窗或行程完成"""
        try:
            shell32 = ctypes.windll.shell32
            shell32.ShellExecuteW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_int,
            ]
            shell32.ShellExecuteW.restype = ctypes.c_void_p
            ret = int(
                shell32.ShellExecuteW(
                    None, "runas", str(exe_path), args, str(exe_path.parent), 1
                )
                or 0
            )
            return ret > 32
        except Exception:
            return False

    def manage_package_sync(self, action: str) -> Dict:
        """在 Windows Server 本機下載／安裝或移除 VoiceMeeter Banana（會彈出系統管理員 UAC 確認）"""
        if os.name != "nt":
            return {"ok": False, "message": "僅支援 Windows 伺服器"}

        setup_dir = BIN_DIR / "vm_setup"
        setup_dir.mkdir(parents=True, exist_ok=True)
        cached_exe = setup_dir / "voicemeeterprosetup.exe"
        bat_path = BASE_DIR / "manage_voicemeeter.bat"

        if action == "install":
            if self.is_installed():
                return {"ok": True, "message": "ℹ️ 本機已經安裝過 VoiceMeeter Banana"}
            if not cached_exe.exists():
                zip_path = setup_dir / "VoicemeeterSetup.zip"
                try:
                    urllib.request.urlretrieve(self.VM_ZIP_URL, str(zip_path))
                    with zipfile.ZipFile(str(zip_path), "r") as zf:
                        zf.extractall(str(setup_dir))
                    for f in setup_dir.iterdir():
                        if f.name.lower() == "voicemeeterprosetup.exe" and f != cached_exe:
                            cached_exe = f
                            break
                except Exception as e:
                    return {"ok": False, "message": f"❌ 下載安裝包失敗：{e}"}
            if not cached_exe.exists():
                return {"ok": False, "message": "❌ 找不到 voicemeeterprosetup.exe 安裝檔"}
            if self._run_elevated_setup(cached_exe, "-i -h"):
                for _ in range(30):
                    time.sleep(0.5)
                    if self.is_installed():
                        break
                return {
                    "ok": True,
                    "reboot_recommended": True,
                    "message": "✅ 已啟動安裝程序！完成後請將伺服器【重新開機】讓虛擬音效驅動生效",
                }
            try:
                subprocess.Popen(["explorer.exe", f"/select,{bat_path}"])
            except Exception:
                pass
            return {
                "ok": False,
                "message": "⚠️ 背景程序無法直接彈出管理員視窗，已為您開啟資料夾，請直接雙擊 manage_voicemeeter.bat 安裝！",
            }

        elif action == "uninstall":
            if not self.is_installed() and not os.path.exists(self.UNINSTALL_EXE):
                return {"ok": False, "message": "ℹ️ 本機目前未安裝 VoiceMeeter Banana"}
            with self._lock:
                if self._find_hwnd() and self._ensure_dll() and self._logged_in:
                    try:
                        self._dll.VBVMR_SetParameterFloat(
                            b"Command.Shutdown", ctypes.c_float(1.0)
                        )
                    except Exception:
                        pass
                self.unload_dll()
            hwnd = self._find_hwnd()
            if hwnd:
                try:
                    ctypes.windll.user32.PostMessageW(ctypes.c_void_p(hwnd), 0x0010, 0, 0)
                except Exception:
                    pass
            for _ in range(15):
                if not self._find_hwnd():
                    break
                time.sleep(0.2)

            uninst = Path(self.UNINSTALL_EXE) if os.path.exists(self.UNINSTALL_EXE) else cached_exe
            if not uninst.exists():
                return {"ok": False, "message": "❌ 找不到 VoiceMeeter 移除程式"}
            if self._run_elevated_setup(uninst, "-u -h"):
                for _ in range(30):
                    time.sleep(0.5)
                    if not os.path.exists(self.EXE_PATH):
                        break
                return {
                    "ok": True,
                    "reboot_recommended": True,
                    "message": "✅ 已啟動移除程序！完成後建議將伺服器【重新開機】（記得把 Windows 喇叭切回原耳機）",
                }
            try:
                subprocess.Popen(["explorer.exe", f"/select,{bat_path}"])
            except Exception:
                pass
            return {
                "ok": False,
                "message": "⚠️ 背景程序無法直接彈出管理員視窗，已為您開啟資料夾，請直接雙擊 manage_voicemeeter.bat 移除！",
            }

        return {"ok": False, "message": "未知指令"}


vm_bridge = VoicemeeterBridge()
atexit.register(vm_bridge.logout)

# 全域快取的 Demucs AI 模型（避免每次消人聲重新載入模型）
_demucs_model = None
_demucs_device = None


def get_demucs_model():
    """延遲載入並快取 Meta Demucs (htdemucs) 模型，自動偵測 MPS / CUDA / CPU 運算裝置"""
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
    """檢查指定 YouTube 影片是否已下載快取為完整 MP4"""
    mp4_path = CACHE_DIR / f"{video_id}.mp4"
    return mp4_path.exists() and mp4_path.stat().st_size > 100_000


def is_ai_inst_cached(video_id: str) -> bool:
    """檢查指定影片是否已完成 AI 分離（純伴奏 MP4 與獨立人聲 M4A 皆存在）"""
    inst_path = CACHE_DIR / f"{video_id}_inst.mp4"
    vocal_path = CACHE_DIR / f"{video_id}_vocal.m4a"
    return (
        inst_path.exists()
        and inst_path.stat().st_size > 100_000
        and vocal_path.exists()
        and vocal_path.stat().st_size > 20_000
    )


class KTVRoomState:
    """保存目前 KTV 包廂的全域狀態（現正播放、待播清單、導唱比例、升降調、音量與麥克風設定）"""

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
        self.voicemeeter_enabled: bool = vm_bridge.is_active()  # 是否啟用 VoiceMeeter 低延遲連動

    def to_dict(self):
        """將包廂狀態與各歌曲的快取／AI 處理狀態序列化為 JSON 字典供前端同步"""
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
        vm_installed = vm_bridge.is_installed()
        vm_running = vm_bridge.is_active() if self.voicemeeter_enabled else False
        vm_active = bool(self.voicemeeter_enabled and vm_running)
        mic_enabled_out = self.mic_enabled
        if vm_active:
            vm_enabled = vm_bridge.get_mic_enabled()
            if vm_enabled is not None:
                self.mic_enabled = vm_enabled
                mic_enabled_out = vm_enabled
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
            "mic_enabled": mic_enabled_out,
            "mic_volume": self.mic_volume,
            "reverb_level": self.reverb_level,
            "anti_howl": self.anti_howl,
            "vm_os_windows": os.name == "nt",
            "voicemeeter_installed": vm_installed,
            "voicemeeter_enabled": self.voicemeeter_enabled,
            "voicemeeter_running": vm_running,
            "voicemeeter_active": vm_active,
            "server_ip": get_local_ip(),
        }


room = KTVRoomState()
if room.voicemeeter_enabled:
    vm_bridge.sync_optimal_buffer()
    vm_bridge.hide_window()
connected_clients: List[WebSocket] = []
downloading_tasks: Dict[str, asyncio.Task] = {}
ai_tasks: Dict[str, asyncio.Task] = {}


async def broadcast(payload: dict):
    """將訊息廣播給所有連線中的 WebSocket 用戶端，並自動清理已斷線或逾時的連線"""
    dead = []
    message = json.dumps(payload, ensure_ascii=False)
    for ws in list(connected_clients):
        try:
            await asyncio.wait_for(ws.send_text(message), timeout=1.5)
        except Exception:
            dead.append(ws)
    for ws in dead:
        if ws in connected_clients:
            connected_clients.remove(ws)


async def broadcast_state():
    """廣播最新的包廂狀態給所有已連線的電視端與點歌台"""
    await broadcast(room.to_dict())


_download_lock = threading.Lock()


def download_video_sync(video_id: str) -> bool:
    """使用最新獨立版 yt-dlp 在背景下載高品質 MP4（含 Windows 檔案鎖保護與多客戶端備援）"""
    if not re.match(r"^[A-Za-z0-9_-]{6,20}$", video_id):
        return False
    target = CACHE_DIR / f"{video_id}.mp4"
    if is_video_cached(video_id):
        return True

    with _download_lock:
        if is_video_cached(video_id):
            return True
        temp_target = CACHE_DIR / f"{video_id}.temp.mp4"
        yt_dlp_name = "yt-dlp.exe" if os.name == "nt" else "yt-dlp"
        yt_dlp_bin = (
            [str(BIN_DIR / yt_dlp_name)]
            if (BIN_DIR / yt_dlp_name).exists()
            else [sys.executable, "-m", "yt_dlp"]
        )
        url = f"https://www.youtube.com/watch?v={video_id}"
        attempts = [
            yt_dlp_bin
            + [
                "--no-playlist",
                "--sleep-interval",
                "0",
                "-f",
                "18/best[ext=mp4][acodec!=none][vcodec!=none]/best[ext=mp4]",
                "-o",
                str(temp_target),
                url,
            ],
            yt_dlp_bin
            + [
                "--no-playlist",
                "--sleep-interval",
                "0",
                "--extractor-args",
                "youtube:player_client=mweb,tv",
                "-f",
                "18/best[ext=mp4][acodec!=none][vcodec!=none]/best[ext=mp4]",
                "-o",
                str(temp_target),
                url,
            ],
        ]
        for cmd in attempts:
            try:
                if temp_target.exists():
                    temp_target.unlink()
                subprocess.run(cmd, check=True, timeout=90)
                if temp_target.exists() and temp_target.stat().st_size > 100_000:
                    if target.exists():
                        target.unlink()
                    temp_target.rename(target)
                    return True
            except Exception as e:
                print(f"[yt-dlp cache] Attempt failed for {video_id}: {e}")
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
            sources = apply_model(
                model,
                wav_norm[None],
                device=device,
                shifts=0,
                split=True,
                overlap=0.1,
            )[0]
            sources = sources * std_val + mean_val

        # sources: 0=drums, 1=bass, 2=other, 3=vocals
        inst_audio = (sources[0] + sources[1] + sources[2]).cpu().numpy().T
        vocal_audio = sources[3].cpu().numpy().T
        sf.write(str(temp_inst_wav), inst_audio, sr)
        sf.write(str(temp_vocal_wav), vocal_audio, sr)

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


async def ensure_cached_async(video_id: str):
    """在背景非同步下載影片快取，下載完成後通知電視端切換為本地高音質播放"""
    if not video_id or is_video_cached(video_id):
        return
    if video_id in downloading_tasks and not downloading_tasks[video_id].done():
        return

    async def _worker():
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
        room.ai_processing_vid = video_id
        await broadcast_state()
        await broadcast(
            {
                "type": "toast",
                "text": "🤖 Apple M4 AI 正在深度分離純伴奏（約需 25 秒，完成後自動切換）...",
            }
        )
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
    """回傳伺服器區網 IP 與點歌台／電視端網址，供電視畫面產生掃碼 QR Code"""
    host_header = request.headers.get("host", f"{get_local_ip()}:8000")
    port = host_header.split(":")[-1] if ":" in host_header else "8000"
    local_ip = get_local_ip()
    return {
        "server_ip": local_ip,
        "port": port,
        "controller_url": f"http://{local_ip}:{port}/",
        "tv_url": f"http://{local_ip}:{port}/tv",
    }


@app.get("/api/vm_devices")
async def api_vm_devices():
    """回傳 VoiceMeeter 目前實體 WDM 麥克風與輸出喇叭清單，供原版下拉選單直接操控"""
    return vm_bridge.get_devices()


@app.post("/api/vm_manage")
async def api_vm_manage(request: Request):
    """僅限 Server 本機 (127.0.0.1 / localhost) 觸發安裝或移除 VoiceMeeter Banana"""
    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=403, detail="僅允許在 Server 本機執行安裝或移除")
    body = await request.json()
    action = body.get("action", "")
    if action == "uninstall":
        room.voicemeeter_enabled = False
        room.mic_enabled = False
        await broadcast_state()
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(None, vm_bridge.manage_package_sync, action)
    await broadcast_state()
    if result.get("message"):
        await broadcast({"type": "toast", "text": result["message"]})
    return result


@app.get("/api/vm_level")
async def api_vm_level():
    """相容舊版快取分頁的空端點（避免背景高頻呼叫 DLL）"""
    return {"level": 0}


@app.get("/api/search")
async def api_search(q: str, ktv_mode: bool = True):
    """搜尋 YouTube 歌曲；啟用 ktv_mode 時會自動補上「KTV 伴奏」關鍵字"""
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
    """處理點歌台與電視端的即時雙向指令（點歌、切歌、重唱、AI 導唱切換、升降 Key、麥克風與互動特效）"""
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
                if room.current_song is None:
                    room.current_song = song
                    room.is_playing = True
                    room.vocal_cut = False
                    room.vocal_level = 100
                    room.pitch_semitones = 0
                else:
                    if priority:
                        room.queue.insert(0, song)
                    else:
                        room.queue.append(song)

                await ensure_cached_async(vid)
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
                    await ensure_cached_async(room.current_song.get("video_id", ""))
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
                has_enabled = "mic_enabled" in msg
                has_volume = "mic_volume" in msg
                if has_enabled:
                    room.mic_enabled = bool(msg["mic_enabled"])
                if has_volume:
                    room.mic_volume = max(0, min(200, int(msg["mic_volume"])))
                if "reverb_level" in msg:
                    room.reverb_level = max(0, min(100, int(msg["reverb_level"])))
                if "volume" in msg:
                    room.volume = max(0, min(100, int(msg["volume"])))
                if "anti_howl" in msg:
                    room.anti_howl = bool(msg["anti_howl"])
                # 若已啟用 VoiceMeeter 連動且程式執行中，直接同步套用人聲音量與靜音至 Strip[0] (KTV Mic)
                if room.voicemeeter_enabled and vm_bridge.is_active() and (has_enabled or has_volume):
                    vm_bridge.apply_mic(
                        mic_enabled=room.mic_enabled if has_enabled else None,
                        mic_volume=room.mic_volume if has_volume else None,
                    )
                await broadcast_state()
                if "toast" in msg:
                    await broadcast({"type": "toast", "text": msg["toast"]})

            elif action == "toggle_voicemeeter":
                ws_host = ws.client.host if ws.client else ""
                if ws_host not in ("127.0.0.1", "::1", "localhost"):
                    continue
                want_enable = bool(msg.get("enabled", not room.voicemeeter_enabled))
                if want_enable:
                    if not vm_bridge.is_installed():
                        await broadcast(
                            {"type": "toast", "text": "⚠️ 本機尚未安裝 VoiceMeeter Banana"}
                        )
                    else:
                        if not vm_bridge.is_active():
                            await broadcast(
                                {"type": "toast", "text": "⚡ 正在啟動 VoiceMeeter Banana..."}
                            )
                        loop = asyncio.get_event_loop()
                        ok = await loop.run_in_executor(None, vm_bridge.launch_and_wait)
                        if ok:
                            room.voicemeeter_enabled = True
                            room.mic_enabled = True
                            vm_bridge.sync_optimal_buffer()
                            vm_bridge.apply_mic(
                                mic_enabled=True, mic_volume=room.mic_volume
                            )
                            await broadcast_state()
                            await broadcast(
                                {
                                    "type": "toast",
                                    "text": "⚡ VoiceMeeter 低延遲模式已啟用！",
                                }
                            )
                        else:
                            room.voicemeeter_enabled = False
                            await broadcast_state()
                            await broadcast(
                                {
                                    "type": "toast",
                                    "text": "⚠️ 無法連線到 VoiceMeeter Banana，請確認程式已開啟",
                                }
                            )
                else:
                    room.voicemeeter_enabled = False
                    room.mic_enabled = False
                    if vm_bridge.is_active():
                        vm_bridge.apply_mic(mic_enabled=False)
                    await broadcast_state()
                    await broadcast(
                        {
                            "type": "toast",
                            "text": "已停用 VoiceMeeter 連動（已將 VoiceMeeter 麥克風靜音）",
                        }
                    )

            elif action == "set_vm_device":
                kind = msg.get("kind")
                device = msg.get("device", "")
                if room.voicemeeter_enabled and vm_bridge.is_active() and device:
                    ok = (
                        vm_bridge.set_input_device(device)
                        if kind == "input"
                        else vm_bridge.set_output_device(device)
                    )
                    if ok:
                        await broadcast_state()
                        label = "🎙️ 已切換收音麥克風" if kind == "input" else "🔊 已切換聲音輸出喇叭"
                        await broadcast({"type": "toast", "text": f"{label}：{device[:28]}"})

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

    except WebSocketDisconnect:
        if ws in connected_clients:
            connected_clients.remove(ws)


@app.get("/", response_class=HTMLResponse)
async def serve_controller():
    """提供手機／平板點歌台介面"""
    return FileResponse(str(BASE_DIR / "static" / "controller.html"))


@app.get("/tv", response_class=HTMLResponse)
async def serve_tv():
    """提供電視／電腦大螢幕播放端介面"""
    return FileResponse(str(BASE_DIR / "static" / "tv.html"))


app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

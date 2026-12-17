# 🎤 Home KTV Party System (家庭聚會 YouTube KTV 系統)

專為 **macOS (MacBook / Mac mini) & Windows PC + iPad / iPhone + Google TV Streamer** 打造的家庭聚會多人點唱 KTV 系統。

## ✨ 核心功能
- 🔍 **YouTube 即時 KTV 搜尋**：支援自動加上「KTV 伴奏」關鍵字與熱門歌手分類。
- 🤖 **Meta Demucs AI 深度學習去人聲 ＋ 4 段式導唱比例切換**：
  - 採用 Meta `htdemucs` 深度學習音源分離引擎（支援 Apple Silicon M 系列晶片 `MPS` 與 NVIDIA `CUDA` GPU 硬體加速）。
  - 將任何一般 YouTube 原版 MV 拆分為 **「100% 無損純伴奏音軌（鼓 + 貝斯 + 樂器）」** 與 **「獨立純人聲導唱音軌」**，伴奏音量 100% 飽滿不衰減。
  - 支援 **0.001 秒無縫切換 4 種導唱模式**：
    - `🎵 100% 原唱`
    - `🎤 50% 半導唱`（伴奏 100% + 保留 50% 歌手人聲帶唱）
    - `🎤 20% 微導唱`（伴奏 100% + 保留 20% 微弱人聲提示旋律）
    - `🤖 0% 純伴奏`（100% 消除歌手人聲）
- 🎼 **即時升降 Key（±6 半音）**：雙延遲顆粒合成移調器（Granular Pitch Shifter），變調不變速。
- 🎙️ **超低延遲 KTV 麥克風 + 立體聲大廳迴音（Hall Reverb）**：
  - 支援 **🎧 100% 純原音極速直通模式**（`latencyHint: 0`）與 **✨ KTV 迴音混響模式**。
  - 支援自選收音麥克風與輸出喇叭／耳機，並可從 iPhone / iPad 遠端即時調整「人聲音量」、「KTV 迴音強度」與「伴奏音量」。
- 🎉 **聚會互動彈幕與音效**：手機一鍵發送掌聲、歡呼、乾杯音效與跑馬燈彈幕至電視大螢幕。

---

## 📂 三平台目錄架構區分

本專案將 **macOS 原版**、**Windows 專用版** 與 **Raspberry Pi 4 無瀏覽器原生版** 分開維護，互不干擾並共用 `.venv/`、`bin/` 與 `cache/` 快取：

- **🍎 MacBook / macOS (& Linux) 原版**（由 `./start_ktv.sh` 啟動）：
  - `server.py`、`static/tv.html`、`static/controller.html`（針對 macOS CoreAudio 原生低延遲設計）。
- **🪟 Windows 10 / 11 專用版**（由 `start_ktv.bat` 啟動）：
  - `windows/server.py`、`windows/static/tv.html`、`windows/static/controller.html`（支援全螢幕快捷鍵、WASAPI 優化、VoiceMeeter Banana 背景低延遲橋接與本機驅動安裝／移除管理）。
  - `windows/manage_voicemeeter.bat`（Server 本機選單式安裝／移除 VoiceMeeter 低延遲引擎工具）。
- **🍓 Raspberry Pi 4 無瀏覽器原生版 (`mpv` + PipeWire)**（由 `./pi/start_pi_ktv.sh` 啟動）：
  - `pi/pi_player.py`（原生 `mpv` JSON IPC 電視播放端，**完全不需 Chromium**，無桌面環境亦可用 DRM/KMS 硬體解碼全螢幕輸出 HDMI）。
  - `pi/mic_mixer.py`（PipeWire 原生低延遲 `filter-chain` 混音、總輸出 Limiter、KTV 伴奏參考 AEC、柔和噪聲門、客廳共振陷波濾波與 `+4 Hz` SSB 微移頻防嘯叫）。
  - `pi/install_pi.sh`、`pi/start_pi_ktv.sh`、`pi/requirements-pi.txt`（精簡安裝與一鍵啟動，預設跳過 PyTorch/Demucs 節省資源）。
  - `pi/test_anti_howl_sim.py`、`pi/test_pi_loopback.py`（純數位聲學防嘯叫模擬與 Pi 4 實機環路測試套件，詳見 [TEST.md](TEST.md)）。

---

## 🚀 快速啟動教學

### 🍎 macOS (MacBook Air / Mac mini)

打開終端機（Terminal）執行：

```bash
git clone https://github.com/ckc1222/home-ktv.git
cd home-ktv
chmod +x install_demucs.sh start_ktv.sh
./install_demucs.sh   # 獨立安裝 Meta Demucs AI 引擎、FFmpeg 並預載模型權重
./start_ktv.sh        # 啟動 MacBook 原版 KTV 伺服器 (server.py + static/)
```

### 🪟 Windows 10 / 11 (專用版)

1. 確認電腦已安裝 [Python 3.10 ~ 3.14](https://www.python.org/downloads/)（安裝時請勾選 **"Add Python to PATH"**）。
2. 下載或 Clone 本專案：
   ```cmd
   git clone https://github.com/ckc1222/home-ktv.git
   cd home-ktv
   ```
3. 雙擊執行 **`install_demucs.bat`**（自動安裝 Meta Demucs AI 模型與靜態 `ffmpeg.exe`，若偵測到 NVIDIA 獨顯會自動啟用 CUDA 加速）。
4. 雙擊 **`start_ktv.bat`** 即可啟動 Windows 專用版伺服器（`windows/server.py` + `windows/static/`）！
5. **（選用）超低延遲麥克風引擎**：可在 Server 本機雙擊 **`windows\manage_voicemeeter.bat`** 或於本機 `http://127.0.0.1:8000/tv` 左下角 `調音 ⚙️` 內決定安裝／啟用／移除 **VoiceMeeter Banana**。

### 🍓 Raspberry Pi 4 / 5 無瀏覽器原生版（免 Chromium，適用家庭劇院 Onkyo AVR + 投影機）

針對 Raspberry Pi 4 的效能特性，本專案提供**完全不開 Chromium 瀏覽器**的原生 `mpv` + PipeWire 方案（支援 Raspberry Pi OS 64-bit / Lite）：

```bash
git clone https://github.com/ckc1222/home-ktv.git
cd home-ktv
chmod +x pi/install_pi.sh pi/start_pi_ktv.sh
./pi/install_pi.sh        # 精簡安裝（含 mpv、librubberband2、swh-plugins、中文字型；如需 AI 去人聲可加 --with-demucs）
./pi/start_pi_ktv.sh      # 一鍵啟動 Server + 原生 mpv 全螢幕 HDMI 播放端
```

#### 🎛️ 兩種麥克風架構自由切換（啟動參數或手機點歌台即時切換）
- **路線 A — Pi 4 軟體混音（預設，`--mic-mode pipewire`）**：USB 麥克風直接插 Pi 4，走 PipeWire 原生低延遲 `filter-chain`（預估總延遲約 **20–40 ms**），支援手機即時調整全套 KTV 防嘯叫 DSP：
  ```
  HPF (100Hz) → 柔和噪聲門 Gate (0ms) → 客廳共振陷波 bq_notch #1~#3 (0ms)
    → SSB 微移頻 (+4Hz, 0ms) → LPF (7.5kHz) → Hall Reverb → 總輸出 Limiter (-3dB) → Onkyo AVR
  ```
- **路線 B — 外接硬體混音器（`--mic-mode external`）**：麥克風與伴奏先進外部硬體 KTV 前級／混音器再進 Onkyo，Pi 4 完全停用軟體麥克風迴路（延遲 **< 2 ms**，仍可保留總輸出 Limiter 保護喇叭）。

#### 🏠 家庭劇院（Onkyo AV 擴大機＋投影機）低延遲與保護設定重點
1. **關閉 Onkyo HDMI `A/V Sync` / `Auto Lip-Sync`（設為 `0 ms`）**：避免擴大機為配合投影機輸入延遲而把麥克風人聲拖慢 50–80 ms。
2. **Onkyo 音效模式切 `Stereo` 或 `Direct`**：關閉後環繞／天空聲道虛擬環繞，避免沙發後方喇叭近距離對麥克風灌音造成嘯叫。
3. **兩層音量上限保護**：Onkyo 硬體端設定 `Setup → Volume → Maximum Volume`，搭配 Pi 4 軟體端 **總輸出 Limiter（`-12 ~ 0 dB`）** 防止拍麥、爆音燒傷劇院高音單體。
4. **投影機開啟遊戲模式（Game Mode）**：降低歌詞畫面輸入延遲。
5. **KTV 專用伴奏參考消回音（AEC）**：可於手機端開關；僅將 `mpv` 伴奏送入 PipeWire AEC Reference（關閉 AGC／降噪／語音偵測且麥克風人聲不進入 Reference），專消伴奏漏音而不吃歌聲。

#### 🧪 測試與驗證
完整的純數位防嘯叫模擬、3.5mm 外接環路延遲量測、Limiter 驗證與客廳共振峰掃描步驟，請參閱 **[TEST.md](TEST.md)**（也可直接於手機點歌台「`🎙️ 調音與氣氛`」分頁一鍵執行）。

---

## 📱 如何點歌與歡唱
1. **電視端 / 電腦大螢幕**：打開 Chrome 前往 `http://127.0.0.1:8000/tv`
2. **iPad / iPhone 點歌台**：直接用手機相機掃描電視畫面右下角的 **QR Code**，或前往 `http://<電腦區網IP>:8000/`（可透過 Safari「分享 -> 加入主畫面」安裝為全螢幕 App）。

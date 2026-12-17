# 🍓 Home KTV — Raspberry Pi 4 無瀏覽器原生版 (`mpv`)

專為 **Raspberry Pi 4 (64-bit Raspberry Pi OS / Lite)** 設計的輕量電視播放端，**完全不需要 Chromium 或任何瀏覽器**，甚至在無桌面環境（Console / DRM）也能直接全螢幕輸出到 HDMI 電視！

## ✨ 功能特色
- **零瀏覽器開銷**：直接以 `mpv` JSON IPC 播放＋Pi 4 硬體解碼（`--hwdec=auto-safe`），無桌面時自動啟用 `--vo=gpu --gpu-context=drm`。
- **完整對接現有手機點歌台**：iPhone / iPad 依然掃描 QR Code 連到 `http://<Pi_IP>:8000/` 點歌、切歌、插播、調音、發彈幕。
- **YouTube 秒播＋本地快取**：剛點歌時 `mpv` 直接透過 `bin/yt-dlp` 秒播，無廣告。
- **AI 4 段式導唱切換**：若啟用 Demucs，支援 `100% / 50% / 20% / 0%` 雙軌無損混音（`lavfi-complex` + `normalize=0`）。
- **即時升降 Key（±6 半音）**：透過 `rubberband` 音訊濾鏡即時移調。
- **原生 ASS 電視介面**：頂部跑馬燈、系統提示、即時滾動彈幕與互動表情，以及 1080p QR Code 待機歡迎畫面。
- **低延遲麥克風直通＋迴音**：透過 PipeWire (`pw-loopback`) / PulseAudio (`pactl`) 與 SoX Reverb 處理 USB 麥克風。

---

## 🚀 安裝與啟動

```bash
chmod +x pi/install_pi.sh pi/start_pi_ktv.sh

# 精簡安裝（不含 PyTorch/Demucs，適合直接點 YouTube KTV 伴奏版，安裝最快）
./pi/install_pi.sh

# （選用）若想在 Pi 4 本機跑 Demucs AI 去人聲，請加上 --with-demucs
# ./pi/install_pi.sh --with-demucs

# 一鍵啟動 Server + 原生 mpv 全螢幕電視端
./pi/start_pi_ktv.sh
```

---

## ⚙️ 常用進階參數

1. **切換麥克風模式（路線 A 軟體 vs 路線 B 外接硬體混音器）**：
   - **路線 A（預設，USB 麥克風插 Pi 4）**：啟用 PipeWire 原生低延遲 `filter-chain`（含 100Hz 高通濾波、KTV 迴音卷積與 `-3dB` Lookahead Limiter 保護家庭劇院喇叭）：
     ```bash
     ./pi/start_pi_ktv.sh --mic-mode pipewire
     ```
   - **路線 B（外接硬體 KTV 混音器／無線麥克風前級進 Onkyo 擴大機）**：完全關閉 Pi 4 軟體麥克風迴路，避免誤觸造成雙重迴音或嘯叫：
     ```bash
     ./pi/start_pi_ktv.sh --mic-mode external
     ```
   - **備援模式（舊版 SoX）**：
     ```bash
     ./pi/start_pi_ktv.sh --mic-mode sox
     ```

2. **手機點歌台即時劇院保護與低延遲控制（`🎙️ 調音與氣氛` 分頁）**：
   - **🛡️ 總輸出限幅保護（開關＋`-12 dB ~ 0 dB` 上限滑桿）**：建立 PipeWire 虛擬總輸出 Limiter（`home_ktv_master_limiter`），同時對 **伴奏＋麥克風人聲** 進行限幅，避免拍麥、爆音或嘯叫傷到 Onkyo 劇院高音單體。
   - **🎧 KTV 伴奏消回音（開關）**：啟用 PipeWire KTV 專用輕量 AEC（關閉 AGC／降噪／語音偵測避免吃掉歌聲），**僅將 `mpv` 伴奏送入 AEC Reference**，麥克風人聲不進入 Reference，可直接在手機上即時開關 A/B 比較延遲與音質。
   - **🔇 防喇叭嘯叫（+4Hz 微移頻＋高頻抑制）**：開啟後自動串接零延遲 SSB `+4 Hz` 微移頻（`swh-plugins` `bodeShifter`）與 7.5 kHz 低通濾波，有效破壞聲學正回饋嘯叫。

3. **家庭劇院（Onkyo AV 擴大機＋投影機）低延遲建議設定**：
   - 將 Onkyo 對應的 HDMI 輸入 **A/V Sync / Lip-Sync 設為 `0 ms`（關閉）**，音效模式切 **Direct / Stereo**，並建議在 Onkyo 選單設定 `Setup → Volume → Maximum Volume` 作為硬體第二層保護。
   - 投影機開啟 **遊戲模式（Game Mode）** 降低畫面輸入延遲。

3. **指定聲音輸出裝置（例如強制走 HDMI 0 或 USB 音效卡）**：
   先查詢裝置名稱：
   ```bash
   mpv --audio-device=help
   ```
   再帶入啟動：
   ```bash
   ./pi/start_pi_ktv.sh --audio-device=alsa/hdmi:CARD=vc4hdmi0,DEV=0
   ```

4. **Pi 4 只當電視播放端，Server 跑在另一台電腦（Mac / Windows PC 跑 Demucs 更快！）**：
   ```bash
   ./pi/start_pi_ktv.sh --player-only --host 192.168.1.100 --port 8000
   ```

5. **強制指定視訊輸出驅動**：
   ```bash
   ./pi/start_pi_ktv.sh --vo=drm
   ```

---

## ⌨️ 鍵盤快捷鍵（若有接無線鍵盤／遙控器）
- `Space`：播放 / 暫停
- `N` 或 `→`：切下一首歌
- `V`：循環切換導唱模式（100% → 50% → 20% → 0%）
- `↑` / `↓`：升 / 降 1 個半音（`0` 回復原調）
- `R`：重唱本曲
- `Q` 或 `Esc`：離開並關閉 KTV 伺服器

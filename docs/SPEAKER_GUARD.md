# 🛡️ Home KTV 三層總輸出喇叭保護管線圖解

本文件說明 Raspberry Pi 4 上由 `pi/mic_mixer.py` 建立的 PipeWire 總輸出保護管線（`home_ktv_master_limiter`，48 kHz 雙聲道），如何同時保護家庭劇院的中低音單體與高音單體。

> 💡 互動版波形模擬頁面：[static/speaker_guard.html](../static/speaker_guard.html)（啟動 KTV 伺服器後也可直接開啟 `http://<Pi_IP>:8000/static/speaker_guard.html`）

---

## 🔀 訊號流程圖（PipeWire `filter-chain`）

```mermaid
flowchart LR
    IN["🎵 mpv 伴奏 + 🎙️ 麥克風人聲<br/>(FL / FR 雙聲道 48 kHz)"]

    subgraph GUARD["home_ktv_master_limiter（零額外延遲三層保護）"]
        direction LR
        S1["第 1 層 HPF<br/>30 Hz 高通濾波<br/>bq_highpass Q=0.707"]
        S2["第 2 層 Limiter<br/>-3 dB 前瞻限幅<br/>fastLookaheadLimiter"]
        S3["第 3 層 LPF<br/>16 kHz 低通濾波<br/>bq_lowpass Q=0.707"]
        S1 --> S2 --> S3
    end

    OUT["📺 HDMI / USB / 3.5 mm<br/>🔊 Onkyo 擴大機 (+ Maximum Volume)"]

    IN --> S1
    S3 --> OUT
```

---

## 📋 各層級功能與保護對象

| 層級 | 節點實作（`pi/mic_mixer.py`） | 參數 | 攔截的危險訊號 | 保護對象 |
| :--- | :--- | :--- | :--- | :--- |
| **第 1 層 HPF** | `hpf_l` / `hpf_r` (`bq_highpass`) | `Freq = 30.0 Hz`, `Q = 0.707` | 拍麥、掉麥、爆音產生的超低頻直流衝擊（< 30 Hz） | **中低音單體**（防過度衝程撞底），並防止低頻誤觸發 Limiter |
| **第 2 層 Limiter** | `master_lim` (`fastLookaheadLimiter`) | `Limit = -3.0 dB`（可調 `-12 ~ 0 dB`）, `Release = 0.12 s` | 突然尖叫、大喊、嘯叫衝破 `0 dBFS` | **全頻段喇叭**（前瞻平滑壓縮峰值，避免 HDMI `0 dBFS` 硬削波變方波） |
| **第 3 層 LPF** | `lpf_l` / `lpf_r` (`bq_lowpass`) | `Freq = 16000.0 Hz`, `Q = 0.707` | 前端 USB 麥克風 ADC 過載方波或極端瞬態產生的超高頻諧波（> 16 kHz） | **高音單體（Tweeter）**（磨圓方波尖角，濾除最傷高音的能量） |
| **硬體保險** | Onkyo AV 擴大機 | `Maximum Volume` + `Direct / Stereo` + `A/V Sync 0 ms` | 主音量被誤轉過大、環繞喇叭回授 | **整套劇院系統**（雙層硬體鎖底線） |

---

## 🔍 實機驗證方式
1. 開啟系統設定台：`http://<Pi_IP>:8000/settings`
2. 開啟 **「📈 即時聲音波形監看（示波器）」**：
   - 切到 **`🎙️ 麥克風原始輸入`**：對麥克風大聲喊叫，確認 USB 麥克風硬體增益（建議 70%～100%）沒有提前把波形切平變方波。
   - 切到 **`🔊 最終輸出（保護後）`**：確認輸出峰值平順壓在黃色 `-3 dB` 虛線內，並可按 **`💾 存成 PNG`** 存檔紀錄。

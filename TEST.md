# 🧪 Home KTV (Raspberry Pi 4 家庭劇院版) 完整測試指南

本文件彙整所有可執行的測試方法，涵蓋 **零硬體風險的純數位模擬**、**3.5mm 外接硬體環路實測**、**客廳共振陷波頻率測試**、**微移頻與噪聲門防嘯叫測試**，以及 **Onkyo AV 擴大機＋投影機實戰驗證**。

---

## ⚠️ 家庭劇院（Onkyo 擴大機）測試前安全檢查清單
進行任何實體喇叭測試前，請務必完成：
1. **Onkyo 擴大機**：
   - `Setup → Volume → Maximum Volume` 鎖在平時看電影的安全音量。
   - 音效模式切到 **`Stereo` 或 `Direct`**（務必關閉後環繞／All Channel Stereo）。
   - Pi 4 對應的 HDMI 輸入將 **`A/V Sync` / `Lip-Sync` 設為 `0 ms`（關閉）**。
2. **手機點歌台（`🎙️ 調音與氣氛` 分頁）**：
   - 勾選 **「🛡️ 總輸出限幅保護」**，測試初期限幅上限先調保守（例如 **`-6 dB`**）。
   - 測試延遲與防嘯叫時，先將 **「✨ KTV 迴音」設為 `0%`**。

---

## 測試 1：純數位自環路防嘯叫模擬（Mac / PC / Pi 皆可跑，零傷喇叭風險）
不需要任何喇叭或麥克風，直接以數位閉環模擬客廳聲學延遲（`22 ms`）與共振峰（`2200 Hz`、`8200 Hz`），量化 **關閉防嘯叫 vs 開啟 `+4 Hz` 微移頻＋7.5 kHz 低通＋`-3 dB` 限幅** 的防嘯叫餘裕（Gain Before Feedback）。

### 執行指令
```bash
python3 pi/test_anti_howl_sim.py --save-wav
```
- 可自訂移頻量或房間延遲：
  ```bash
  python3 pi/test_anti_howl_sim.py --shift-hz 5.0 --room-delay-ms 30 --save-wav
  ```

### 預期結果與試聽
- 在 `+1.0 ~ +3.0 dB` 區間：OFF 會爆衝至 `-1.4 dBFS` 嘯叫；ON 會穩定衰減回 `-79 ~ -39 dBFS`。
- 試聽產生的安全正規化對照音檔（macOS 用 `afplay`，Linux 用 `aplay` / `pw-play`）：
  ```bash
  afplay /tmp/sim_howl_off.wav   # 關閉防嘯叫（明顯尖叫起振）
  afplay /tmp/sim_howl_on.wav    # 開啟 +4Hz 防嘯叫（語音結束後迅速安靜收斂）
  ```

---

## 測試 2：Pi 4 外接 3.5mm 環路實機測試（真實延遲 ms ＋ Limiter 上限 dB）
免開 Onkyo 擴大機！將一條 **3.5mm 公對公音源線（TRS）** 從 Pi 4 的 **USB 音效卡耳機輸出孔 (Line Out)** 直接插回同一張卡的 **麥克風輸入孔 (Mic In)**。
> ⚠️ **電平提醒**：插線前請先把系統輸出音量調低至 **15% ~ 25%**、麥克風輸入增益調到最低，避免輸入削波。

### 執行方式 A：在 Pi 4 終端機執行互動測試套件
```bash
python3 pi/test_pi_loopback.py
```
依選單選擇：
- **`[1]` 真實硬體環路延遲量測（ms）**：發送 25ms 掃頻脈衝並做互相關運算，直接顯示真實端到端延遲（`< 25ms` 極佳、`25~45ms` 良好）。
- **`[2]` 總輸出 Limiter 保護上限驗證（dB）**：自動對照繞過 Limiter 與經過 `home_ktv_master_limiter` 的滿格測試音峰值差，確認壓制量生效。
- **`[3]` 真實 `+4 Hz` 微移頻防嘯叫 A/B 實測引導**：全程掛 `-6 dB` 限幅，先找起嘯臨界點再按 Enter 切換開啟防嘯叫。

### 執行方式 B：直接從手機點歌台一鍵觸發
打開手機 `http://<Pi_IP>:8000/` → `🎙️ 調音與氣氛` → **「🧪 Pi 4 外接環路實機檢測」**：
- 點擊 **「⏱️ 測環路延遲」** 或 **「🛡️ 測 Limiter」**，結果會直接回傳顯示在手機畫面上。

---

## 測試 3：客廳共振陷波頻率（Room Resonance Notch Filter）測試

### 步驟 A：自動掃描客廳共振點
1. 讓 Pi 4 正常接上 **Onkyo 擴大機（Stereo / Direct，中低音量即可）**，把麥克風放在**平時唱歌的沙發位置**（勿正對高音單體）。
2. 在手機點歌台點擊 **「🎯 掃描客廳共振點」**，並保持客廳安靜約 **2.5 秒**。
3. Pi 4 會播放一段輕柔安全的 `-18 dBFS` 掃頻音（`250 Hz → 7000 Hz`），以 FFT 找出前 1~3 個最尖銳的客廳共振峰（例如 `1850 Hz`、`3120 Hz`），自動存檔至 `cache/room_notches.json` 並啟用 `bq_notch`（`Q = 25`）。

### 步驟 B：驗證陷波濾波器真的有生效（3 種驗證法）
1. **設定檔與存檔確認（零風險）**：
   ```bash
   cat cache/room_notches.json                  # 查看存下來的共振頻率陣列
   grep -n -A 5 "room_notch_" /tmp/home-ktv-mic-chain.conf
   ```
   確認 PipeWire `filter-chain` 裡確實出現 `bq_notch` 節點與對應頻率。
2. **單頻精準測試（用手機音頻產生器驗證挖除深度）**：
   - 假設掃到 `1850 Hz`。用手機下載／開啟任意 Tone Generator App 播放 `1850 Hz` 純音靠近麥克風（戴耳機聽 Pi 4 輸出）：
   - **關閉「🎯 客廳共振陷波濾波」**：清楚聽到尖銳的 `1850 Hz` 純音。
   - **開啟「🎯 客廳共振陷波濾波」**：`1850 Hz` 純音音量會**瞬間大幅衰減（幾乎消失）**，但把純音調到 `1500 Hz` 或 `2200 Hz` 時音量仍完全正常——證明只精準挖掉共振點、不傷人聲音色！
3. **實戰防嘯叫 A/B 測試**：
   - 先把「🎯 客廳共振陷波濾波」關閉，慢慢拉高人聲音量直到客廳開始出現特定頻率的「嗡嗡起嘯」。
   - 立刻開啟「🎯 客廳共振陷波濾波」，觀察該共振起嘯是否瞬間消除且可再往上調高音量。

---

## 測試 4：柔和噪聲門（Noise Gate）測試
1. 在手機點歌台開啟 **「🚪 柔和噪聲門（沒唱自動降噪防嘯叫）」**，門檻先設 `-42 dB`。
2. 檢查 PipeWire 管線是否載入 `gate_1410.so`：
   ```bash
   grep -n -A 8 "noise_gate" /tmp/home-ktv-mic-chain.conf
   ```
3. **實測判斷標準**：
   - **沒開口時**（拿著麥克風靜止或輕微走動）：環境底噪與微弱喇叭漏音應自動壓低約 `16 dB`，明顯更安靜且不易起嘯。
   - **開口唱歌時**：開頭第一個字不應被吃掉（若覺得輕聲唱時會被切斷，把門檻往左調低至 `-48 ~ -52 dB`；若環境較吵不會自動關門，往右調高至 `-36 ~ -32 dB`）。

---

## 測試 5：KTV 伴奏參考消回音（Music-Only AEC）A/B 測試
1. 播放一首伴奏音量偏大的 YouTube KTV 歌曲，將麥克風放在常唱位置並開啟麥克風。
2. **AEC OFF**：體會最低延遲（~20–35 ms），觀察不唱時麥克風收進多少伴奏漏音。
3. **AEC ON**（手機勾選「🎧 KTV 伴奏消回音」）：
   - 確認 `mpv` 伴奏已被路由到 `ktv_aec_music_ref`：
     ```bash
     pactl list sink-inputs | grep -E "Sink:|application.name"
     ```
   - 實唱長音與副歌高音，確認**歌聲沒有被吃掉或變悶**，同時比較延遲增加是否在可接受範圍內（約多 10–15 ms），決定平時是否常駐開啟。

---

## 測試 6：驗證 `swh-plugins` 安裝與語法自檢
在 Pi 4 上確認所有關鍵 LADSPA plugin 都已就緒：
```bash
ls /usr/lib/*/ladspa/{fast_lookahead_limiter_1913,bode_shifter_1431,gate_1410}.so \
   /usr/lib/ladspa/{fast_lookahead_limiter_1913,bode_shifter_1431,gate_1410}.so 2>/dev/null
```
確認 Python 腳本語法無誤：
```bash
python3 -m py_compile server.py pi/pi_player.py pi/mic_mixer.py pi/test_pi_loopback.py pi/test_anti_howl_sim.py
```

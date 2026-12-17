#!/usr/bin/env bash
set -e
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT_DIR"

WITH_DEMUCS=false
for arg in "$@"; do
  if [ "$arg" = "--with-demucs" ]; then
    WITH_DEMUCS=true
  fi
done

echo "===================================================="
echo "🍓 Home KTV Raspberry Pi 4 無瀏覽器原生版安裝腳本"
echo "===================================================="

# 1. 安裝系統套件（mpv、硬體解碼/音訊濾鏡、中文字型、PipeWire/SoX 麥克風工具）
if command -v apt-get >/dev/null 2>&1; then
  echo "📦 安裝系統套件 (mpv, ffmpeg, librubberband2, fonts-noto-cjk, sox)..."
  sudo apt-get update
  sudo apt-get install -y \
    mpv \
    ffmpeg \
    librubberband2 \
    fonts-noto-cjk \
    python3-venv \
    python3-pip \
    libsndfile1 \
    sox \
    pulseaudio-utils \
    unzip \
    curl
  # 若系統支援 PipeWire 與 LADSPA Limiter（保護家庭劇院喇叭），一併安裝
  sudo apt-get install -y pipewire-bin swh-plugins >/dev/null 2>&1 || true
fi

# 2. 建立 Python 虛擬環境
if [ ! -d ".venv" ]; then
  echo "🐍 建立 Python 虛擬環境 (.venv)..."
  python3 -m venv .venv
fi
source .venv/bin/activate
pip install --upgrade pip

echo "📦 安裝 Raspberry Pi 4 精簡版 Python 套件..."
pip install -r pi/requirements-pi.txt

if [ "$WITH_DEMUCS" = true ]; then
  echo "🤖 安裝 Meta Demucs AI 去人聲引擎（Pi 4 CPU 模式較慢，請耐心等候）..."
  pip install -r requirements.txt
else
  echo "ℹ️ 預設跳過 PyTorch/Demucs 以節省空間與安裝時間（如需 AI 去人聲可加 --with-demucs 重新執行）。"
fi

# 3. 下載 ARM64 版 yt-dlp 與 deno
mkdir -p bin cache
ARCH_NAME="$(uname -m)"

if [ ! -f "bin/yt-dlp" ]; then
  if [ "$ARCH_NAME" = "aarch64" ] || [ "$ARCH_NAME" = "arm64" ]; then
    echo "⬇️ 下載 yt-dlp (Linux ARM64)..."
    curl -L -s "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp_linux_aarch64" -o bin/yt-dlp
  else
    echo "⬇️ 下載 yt-dlp (Linux x64)..."
    curl -L -s "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp_linux" -o bin/yt-dlp
  fi
  chmod +x bin/yt-dlp
fi

if [ ! -f "bin/deno" ]; then
  if [ "$ARCH_NAME" = "aarch64" ] || [ "$ARCH_NAME" = "arm64" ]; then
    echo "⬇️ 下載 Deno (Linux ARM64)..."
    curl -L -s "https://github.com/denoland/deno/releases/latest/download/deno-aarch64-unknown-linux-gnu.zip" -o bin/deno.zip
  else
    echo "⬇️ 下載 Deno (Linux x64)..."
    curl -L -s "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-unknown-linux-gnu.zip" -o bin/deno.zip
  fi
  unzip -q -o bin/deno.zip -d bin/
  rm -f bin/deno.zip
  chmod +x bin/deno
fi

echo "===================================================="
echo "🎉 安裝完成！執行 ./pi/start_pi_ktv.sh 即可開唱（免 Chromium）"
echo "===================================================="

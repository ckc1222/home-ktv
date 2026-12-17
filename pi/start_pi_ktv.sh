#!/usr/bin/env bash
set -e
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT_DIR"

PLAYER_ONLY=false
PASS_ARGS=()
for arg in "$@"; do
  if [ "$arg" = "--player-only" ]; then
    PLAYER_ONLY=true
  else
    PASS_ARGS+=("$arg")
  fi
done

if [ ! -d ".venv" ]; then
  echo "📦 偵測到尚未安裝環境，先執行 ./pi/install_pi.sh ..."
  ./pi/install_pi.sh
fi

source .venv/bin/activate
export PATH="$ROOT_DIR/bin:$PATH"

SERVER_PID=""
cleanup() {
  if [ -n "$SERVER_PID" ] && kill -0 "$SERVER_PID" 2>/dev/null; then
    echo ""
    echo "🛑 正在關閉 KTV 伺服器 (PID=$SERVER_PID)..."
    kill "$SERVER_PID" 2>/dev/null || true
    wait "$SERVER_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

if [ "$PLAYER_ONLY" = false ]; then
  LOCAL_IP=$(python3 -c 'import socket; s=socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect(("8.8.8.8",80)); print(s.getsockname()[0]); s.close()' 2>/dev/null || echo "127.0.0.1")
  echo "===================================================="
  echo "🎤 啟動 Home KTV 伺服器 + Raspberry Pi 原生 mpv 播放端"
  echo "📱 手機 / iPad 點歌台網址: http://${LOCAL_IP}:8000/"
  echo "===================================================="

  uvicorn server:app --host 0.0.0.0 --port 8000 > /tmp/home-ktv-server.log 2>&1 &
  SERVER_PID=$!

  echo "⏳ 等待 KTV 伺服器就緒..."
  for _ in $(seq 1 30); do
    if curl -sf http://127.0.0.1:8000/api/info >/dev/null 2>&1; then
      break
    fi
    sleep 0.5
  done
fi

# 啟動無瀏覽器原生 mpv 電視播放端
python3 "$SCRIPT_DIR/pi_player.py" "${PASS_ARGS[@]}"

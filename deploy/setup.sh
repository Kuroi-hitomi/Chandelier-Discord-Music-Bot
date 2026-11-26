#!/usr/bin/env bash
# 在 Oracle Cloud 的 Ubuntu 服务器上运行（用普通用户，不要加 sudo）：
#   bash ~/music-bot/deploy/setup.sh
# 第一次运行会询问 Discord Token；之后再运行只会更新依赖并重启机器人。
set -euo pipefail

if [ "$(id -u)" -eq 0 ]; then
    echo "请用普通用户（例如 ubuntu）运行，不要用 root 或 sudo。" >&2
    exit 1
fi

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
RUN_USER="$(whoami)"
ENV_FILE=/etc/music-bot.env
SYSTEMD_DIR=/etc/systemd/system

case "$APP_DIR" in
    *" "*) echo "项目路径不能包含空格：$APP_DIR" >&2; exit 1 ;;
esac

echo "==> 安装 Python、FFmpeg 等系统依赖"
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip ffmpeg curl unzip

echo "==> 安装 Deno（yt-dlp 解析 YouTube 需要的 JS 运行时）"
case "$(uname -m)" in
    x86_64) DENO_ARCH=x86_64 ;;
    aarch64|arm64) DENO_ARCH=aarch64 ;;
    *) echo "不支持的 CPU 架构：$(uname -m)" >&2; exit 1 ;;
esac
TMP_DIR="$(mktemp -d)"
curl -fsSL -o "$TMP_DIR/deno.zip" \
    "https://github.com/denoland/deno/releases/latest/download/deno-${DENO_ARCH}-unknown-linux-gnu.zip"
unzip -o -q "$TMP_DIR/deno.zip" -d "$TMP_DIR"
sudo install -m 755 "$TMP_DIR/deno" /usr/local/bin/deno
rm -rf "$TMP_DIR"
deno --version | head -n 1

# 免费机器只有 1GB 内存时，加一点交换空间，防止解析歌曲时内存不够被系统杀掉
MEM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
if [ "$MEM_MB" -lt 2048 ] && [ -z "$(swapon --noheadings)" ]; then
    echo "==> 内存只有 ${MEM_MB}MB，创建 2GB 交换文件"
    sudo fallocate -l 2G /swapfile
    sudo chmod 600 /swapfile
    sudo mkswap /swapfile
    sudo swapon /swapfile
    grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

echo "==> 创建虚拟环境并安装依赖"
python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --upgrade pip
"$APP_DIR/venv/bin/pip" install --upgrade -r "$APP_DIR/requirements.txt"

if [ -f "$APP_DIR/cookies.txt" ]; then
    chmod 600 "$APP_DIR/cookies.txt"
fi

if sudo test -f "$ENV_FILE"; then
    echo "==> 已存在 $ENV_FILE，沿用之前保存的 Token"
else
    echo "==> 保存音乐机器人的 Discord Token（输入时不会显示字符）"
    read -rsp "DISCORD_TOKEN: " TOKEN
    echo
    if [ -z "$TOKEN" ]; then
        echo "Token 不能为空" >&2
        exit 1
    fi
    printf 'DISCORD_TOKEN=%s\n' "$TOKEN" | sudo tee "$ENV_FILE" >/dev/null
    sudo chmod 600 "$ENV_FILE"
    unset TOKEN
fi

echo "==> 安装 systemd 服务"
for unit in music-bot.service music-bot-update.service music-bot-update.timer; do
    sed -e "s|__APP_DIR__|$APP_DIR|g" -e "s|__USER__|$RUN_USER|g" \
        "$APP_DIR/deploy/$unit" | sudo tee "$SYSTEMD_DIR/$unit" >/dev/null
done
chmod +x "$APP_DIR/deploy/update-ytdlp.sh"
sudo systemctl daemon-reload
sudo systemctl enable music-bot
sudo systemctl enable --now music-bot-update.timer
sudo systemctl restart music-bot

sleep 8
sudo systemctl --no-pager status music-bot || true
echo
echo "完成。查看实时日志：sudo journalctl -u music-bot -f"

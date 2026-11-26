#!/usr/bin/env bash
# 每天由 music-bot-update.timer 以 root 身份运行一次。
# YouTube 经常改版，yt-dlp 旧版本会突然解析不了歌曲，所以要定期更新。
# 只有 yt-dlp 真的出了新版本才重启机器人（重启时正在放的歌会中断）。
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
RUN_USER="$(stat -c %U "$APP_DIR")"
PIP="$APP_DIR/venv/bin/pip"

version() { "$PIP" show yt-dlp 2>/dev/null | awk '/^Version:/ {print $2}'; }

before="$(version)"
runuser -u "$RUN_USER" -- "$PIP" install --quiet --upgrade "yt-dlp[default]"
after="$(version)"

if [ "$before" != "$after" ]; then
    echo "yt-dlp 已从 $before 更新到 $after，重启音乐机器人"
    systemctl restart music-bot
else
    echo "yt-dlp 已是最新版本（$after）"
fi

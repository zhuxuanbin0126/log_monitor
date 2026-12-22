#!/usr/bin/env bash
# log_monitor feed 看门狗：由 xuanbin 的 crontab 每分钟调用；feed_server 不在就拉起。
# 服务器无 root 账号、Linger=no，用户级 systemd 会在登录会话结束后被回收，因此用 cron 常驻。
set -u
ROOT="/data/dept/testwork/log_monitor"
PORT="8082"
BIND="0.0.0.0"
PY="/usr/bin/python3"
SERVER="$ROOT/bin/feed_server.py"
PIDFILE="$ROOT/logs/feed_server.pid"
LOG="$ROOT/logs/feed.log"
PATTERN="$PY $SERVER --root $ROOT --port $PORT --bind $BIND"

mkdir -p "$ROOT/logs"

is_feed_pid() {
  local pid="$1"
  [[ -n "$pid" && "$pid" =~ ^[0-9]+$ ]] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -qF "$SERVER"
}

if [[ -f "$PIDFILE" ]]; then
  pid="$(cat "$PIDFILE" 2>/dev/null || true)"
  if is_feed_pid "$pid"; then
    exit 0
  fi
fi

# PID 文件丢失但进程仍在：按完整启动参数找回，只匹配本项目固定路径。
existing="$(pgrep -f "$PATTERN" 2>/dev/null | head -1 || true)"
if [[ -n "$existing" ]]; then
  printf '%s' "$existing" > "$PIDFILE"
  exit 0
fi

cd "$ROOT" || exit 1
nohup "$PY" "$SERVER" --root "$ROOT" --port "$PORT" --bind "$BIND" >> "$LOG" 2>&1 < /dev/null &
new_pid=$!
printf '%s' "$new_pid" > "$PIDFILE"
sleep 1
if is_feed_pid "$new_pid"; then
  echo "$(date -u +%FT%TZ) [watchdog] started feed_server pid=$new_pid"
  exit 0
fi
echo "$(date -u +%FT%TZ) [watchdog] start FAILED pid=$new_pid (see $LOG)" >&2
exit 1

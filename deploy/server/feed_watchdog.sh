#!/usr/bin/env bash
# log_monitor nginx 看门狗：xuanbin crontab 每分钟调用；nginx 不在就拉起。
# 服务器无 root 账号、Linger=no，因此用用户级 nginx + cron 保活（无需 sudo）。
set -u
ROOT="/data/dept/testwork/log_monitor"
PORT="8082"
NGINX="/usr/sbin/nginx"
CONF="$ROOT/bin/nginx-log-monitor.conf"
PIDFILE="$ROOT/logs/nginx.pid"
LOG="$ROOT/logs/nginx.error.log"

mkdir -p "$ROOT/logs" "$ROOT/temp"

is_nginx_pid() {
  local pid="$1"
  [[ -n "$pid" && "$pid" =~ ^[0-9]+$ ]] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -qF "$CONF"
}

if [[ -f "$PIDFILE" ]]; then
  pid="$(cat "$PIDFILE" 2>/dev/null || true)"
  if is_nginx_pid "$pid"; then
    exit 0
  fi
fi

if ! "$NGINX" -t -c "$CONF" >> "$LOG" 2>&1; then
  echo "$(date -u +%FT%TZ) [watchdog] nginx -t 失败：$CONF" >> "$LOG"
  exit 1
fi
"$NGINX" -c "$CONF" >> "$LOG" 2>&1
sleep 1
pid="$(cat "$PIDFILE" 2>/dev/null || true)"
if is_nginx_pid "$pid"; then
  echo "$(date -u +%FT%TZ) [watchdog] started nginx pid=$pid port=$PORT"
  exit 0
fi
echo "$(date -u +%FT%TZ) [watchdog] nginx 启动失败（见 $LOG）" >&2
exit 1

#!/usr/bin/env bash
# 初始化 /data/dept/testwork/log_monitor（xuanbin 身份执行，不需要 sudo）。
# 先决条件：deploy/server/* 已拷到 $ROOT/bin/ 并带可执行位。
set -euo pipefail
ROOT="/data/dept/testwork/log_monitor"
CRON_MARK="$ROOT/bin/feed_watchdog.sh"
CRON_LINE="* * * * * $CRON_MARK >/dev/null 2>&1"

for d in bin feed releases patches installers source state logs temp; do
  mkdir -p "$ROOT/$d"
done

# 源码存档：bare 仓库，本地 git push 三端之一落在这里；HTTP 服务不暴露 source/。
if [[ ! -d "$ROOT/source/log_monitor.git" ]]; then
  git init --bare --initial-branch=main "$ROOT/source/log_monitor.git" >/dev/null
fi

# 无 sudo 常驻：cron 每分钟看门狗（开机自启 + 崩溃自愈）。幂等：同一条只写一次。
if ! crontab -l 2>/dev/null | grep -qF "$CRON_MARK"; then
  { crontab -l 2>/dev/null || true; echo "$CRON_LINE"; } | crontab -
fi

bash "$ROOT/bin/feed_watchdog.sh"
echo "[bootstrap] root=$ROOT ready"
crontab -l | grep -F "$CRON_MARK"

#!/usr/bin/env bash
# 把 feed 指回一个已发布过的版本：只重指清单与指针，绝不删除任何 releases/<ver>。
# 为什么存在：发布出问题时要一分钟内让客户端回到可用版本；删版本会毁掉再次回滚的能力。
# 边界：只写 feed/ state/ logs/ temp/；不动 releases/ 内容；不重新签名（沿用目标版本自带的 sig）。
# 退出码：0 成功；2 参数或前置条件不满足；4 落盘自检失败。

set -euo pipefail

ROOT="/data/dept/testwork/log_monitor"
TARGET=""
LOG_FILE=""

usage() {
  cat <<'EOF'
用法: rollback.sh [version] [--root <path>]

  version       目标版本；省略则用 state/previous 记录的版本
  --root <path> 发布根，默认 /data/dept/testwork/log_monitor
EOF
}

log() {
  local line
  line="$(date -u +%FT%TZ) [rollback] $*"
  printf '%s\n' "$line"
  if [[ -n "$LOG_FILE" ]]; then
    printf '%s\n' "$line" >> "$LOG_FILE"
  fi
  return 0
}

die() {
  local code="$1"
  shift
  log "FAILED (exit $code): $*"
  exit "$code"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --root) [[ $# -ge 2 ]] || { usage; exit 2; }; ROOT="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    -*) usage; die 2 "未知选项 $1" ;;
    *) [[ -z "$TARGET" ]] || { usage; die 2 "多余参数 $1"; }; TARGET="$1"; shift ;;
  esac
done

mkdir -p "$ROOT/state" "$ROOT/feed" "$ROOT/logs" "$ROOT/temp"
LOG_FILE="$ROOT/logs/publish.log"

if [[ -z "$TARGET" ]]; then
  TARGET="$(cat "$ROOT/state/previous" 2>/dev/null || true)"
  [[ -n "$TARGET" ]] || die 2 "state/previous 未记录任何版本，请显式给出目标版本"
fi

[[ -d "$ROOT/releases/$TARGET" ]] || die 2 "版本不存在：releases/$TARGET（回滚不创建版本）"
[[ -f "$ROOT/releases/$TARGET/manifest.json" ]] || die 2 "缺少 releases/$TARGET/manifest.json"

CURRENT="$(cat "$ROOT/state/current" 2>/dev/null || true)"
if [[ "$TARGET" == "$CURRENT" ]]; then
  log "noop 当前已是 $TARGET"
  printf 'already at %s\n' "$TARGET"
  exit 0
fi

# 目标清单仍然要过一遍结构校验：坏清单被指回等于把故障推给所有客户端。
python3 - "$ROOT/releases/$TARGET/manifest.json" "$TARGET" <<'PY'
import json
import re
import sys

path, version = sys.argv[1], sys.argv[2]
with open(path, encoding="utf-8") as handle:
    manifest = json.load(handle)
files = manifest.get("files")
ok = (
    manifest.get("schema") == 1
    and manifest.get("version") == version
    and isinstance(files, list)
    and manifest.get("file_count") == len(files)
)
if not ok:
    print(f"[rollback] FAIL 清单结构不符：{path}", file=sys.stderr)
    raise SystemExit(2)
raise SystemExit(0)
PY

# 先恢复目标版本自带的签名；没有就撤掉旧签名，避免签名与清单错配（客户端验签必失败）。
cp "$ROOT/releases/$TARGET/manifest.json" "$ROOT/temp/manifest.rollback.$$.json"
if [[ -f "$ROOT/releases/$TARGET/manifest.json.sig" ]]; then
  cp "$ROOT/releases/$TARGET/manifest.json.sig" "$ROOT/temp/manifest.rollback.$$.json.sig"
fi
# 清单与指针相邻翻转，state/current 最后写：中途失败时旧版本仍是当前版本。
mv "$ROOT/temp/manifest.rollback.$$.json" "$ROOT/feed/manifest.json"
if [[ -f "$ROOT/temp/manifest.rollback.$$.json.sig" ]]; then
  mv "$ROOT/temp/manifest.rollback.$$.json.sig" "$ROOT/feed/manifest.json.sig"
else
  rm -f "$ROOT/feed/manifest.json.sig"
fi
if [[ -n "$CURRENT" ]]; then
  printf '%s' "$CURRENT" > "$ROOT/state/previous.tmp.$$"
  mv "$ROOT/state/previous.tmp.$$" "$ROOT/state/previous"
fi
printf '%s' "$TARGET" > "$ROOT/state/current.tmp.$$"
mv "$ROOT/state/current.tmp.$$" "$ROOT/state/current"
log "rolled back $CURRENT -> $TARGET (releases 未删除)"

NOW_CURRENT="$(cat "$ROOT/state/current")"
[[ "$NOW_CURRENT" == "$TARGET" ]] || die 4 "指针自检失败：state/current=$NOW_CURRENT 期望 $TARGET"

# 下载页固定「最新」入口随回滚同步（旧版本安装包仍在 installers/ 时重指软链）。
INSTALLERS="$ROOT/installers"
if [[ -d "$INSTALLERS" ]]; then
  mkdir -p "$INSTALLERS/latest"
  TARGET_SETUP="log_monitor-$TARGET-setup.exe"
  TARGET_ZIP="log_monitor_${TARGET}_win64.zip"
  if [[ -f "$INSTALLERS/$TARGET_SETUP" ]]; then
    ln -sfn "../$TARGET_SETUP" "$INSTALLERS/latest/setup.exe"
    log "latest setup -> $TARGET_SETUP"
  else
    rm -f "$INSTALLERS/latest/setup.exe"
    log "latest setup 无 $TARGET_SETUP，已移除"
  fi
  if [[ -f "$INSTALLERS/$TARGET_ZIP" ]]; then
    ln -sfn "../$TARGET_ZIP" "$INSTALLERS/latest/log_monitor_win64.zip"
    log "latest zip -> $TARGET_ZIP"
  else
    rm -f "$INSTALLERS/latest/log_monitor_win64.zip"
    log "latest zip 无 $TARGET_ZIP，已移除"
  fi
fi
printf 'rolled back to %s (was %s)\n' "$TARGET" "$CURRENT"

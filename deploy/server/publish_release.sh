#!/usr/bin/env bash
# 发布一个新版本：源树 → releases/<ver>，并把 feed/ 清单与 state 指针原子翻新。
# 为什么存在：客户端把 feed/manifest.json 当作「最新版本」的唯一信号，任何中途失败都不能让它
# 看到半成品；所以产物全部先落 temp/、单步 mv，指针（manifest + state/current）最后才翻。
# 边界：只写 ROOT 下的 releases/ feed/ patches/ state/ logs/ temp/ 与 installers/ 只读；
# 不删历史版本；不读取也不打印私钥内容（只把路径交给 manifest_gen.py 与 openssl）。
# 退出码：0 成功；2 参数或前置条件不满足；3 源树违规；4 发布过程失败（指针未翻转）。

set -euo pipefail

ROOT="/data/dept/testwork/log_monitor"
VERSION=""
SOURCE=""
BASE=""
FORCE=0
SIGN_KEY=""
MAKE_PATCH=0
STAGE=""
LOG_FILE=""

usage() {
  cat <<'EOF'
用法: publish_release.sh <version> <source_dir> --base <base_version|none> [选项]

  --base <ver>     必填：基线版本，用于计算 added/changed/removed；首次发布写 none
  --patch          额外产出 patches/<base>__<ver>.zip（只含 added+changed，保目录结构）
  --sign <key>     用 openssl 私钥生成 feed/manifest.json.sig（Ed25519 走 pkeyutl -rawin）
  --force          允许覆盖已存在的 releases/<version>
  --root <path>    发布根，默认 /data/dept/testwork/log_monitor
EOF
}

log() {
  local line
  line="$(date -u +%FT%TZ) [publish] $*"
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

on_exit() {
  local code=$?
  if [[ "$code" -ne 0 ]]; then
    log "abort: 指针未翻转，旧版本仍是当前版本；失败现场留在 temp/ 与 logs/publish.log"
  fi
  if [[ -n "$STAGE" && -d "$STAGE" ]]; then
    rm -rf "$STAGE"
  fi
  return 0
}
trap on_exit EXIT

while [[ $# -gt 0 ]]; do
  case "$1" in
    --base) [[ $# -ge 2 ]] || die 2 "--base 缺少参数"; BASE="$2"; shift 2 ;;
    --sign) [[ $# -ge 2 ]] || die 2 "--sign 缺少参数"; SIGN_KEY="$2"; shift 2 ;;
    --root) [[ $# -ge 2 ]] || die 2 "--root 缺少参数"; ROOT="$2"; shift 2 ;;
    --patch) MAKE_PATCH=1; shift ;;
    --force) FORCE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    -*) usage; die 2 "未知选项 $1" ;;
    *)
      if [[ -z "$VERSION" ]]; then
        VERSION="$1"
      elif [[ -z "$SOURCE" ]]; then
        SOURCE="$1"
      else
        usage
        die 2 "多余参数 $1"
      fi
      shift
      ;;
  esac
done

VERSION_RE='^[0-9]+\.[0-9]+\.[0-9]+(\.[0-9]+)?$'

[[ -n "$VERSION" ]] || { usage; die 2 "缺少 version"; }
[[ -n "$SOURCE" ]] || { usage; die 2 "缺少 source_dir"; }
[[ -n "$BASE" ]] || die 2 "--base 必填（首次发布写 --base none）"
[[ "$VERSION" =~ $VERSION_RE ]] || die 2 "版本号格式非法：$VERSION（需 3 或 4 段点分数字）"
if [[ "$BASE" != "none" ]]; then
  [[ "$BASE" =~ $VERSION_RE ]] || die 2 "基线版本号格式非法：$BASE"
fi
[[ -d "$SOURCE" ]] || die 2 "源目录不存在：$SOURCE"

mkdir -p "$ROOT/releases" "$ROOT/feed" "$ROOT/state" "$ROOT/logs" "$ROOT/temp" "$ROOT/patches" "$ROOT/installers"
LOG_FILE="$ROOT/logs/publish.log"
log "start version=$VERSION base=$BASE source=$SOURCE root=$ROOT patch=$MAKE_PATCH"

GENERATOR="$ROOT/bin/manifest_gen.py"
[[ -f "$GENERATOR" ]] || die 2 "缺少 $GENERATOR（把 server/ 内容拷到 ROOT/bin/）"

if [[ -d "$ROOT/releases/$VERSION" && "$FORCE" -eq 0 ]]; then
  die 2 "版本 $VERSION 已存在（用 --force 覆盖，或改用新版本号）"
fi
if [[ "$BASE" != "none" && ! -f "$ROOT/releases/$BASE/manifest.json" ]]; then
  die 2 "基线 $BASE 未发布：缺少 releases/$BASE/manifest.json（先发布基线，或写 --base none）"
fi

STAGE="$ROOT/temp/stage.$VERSION.$$"
rm -rf "$STAGE"
mkdir -p "$STAGE"
cp -a "$SOURCE/." "$STAGE/"
log "staged $(find "$STAGE" -type f | wc -l) files"

# 三层资产域：冻结层与用户数据绝不能被发布树覆盖，宁可拒绝发布也不做逐文件白名单。
FORBIDDEN_TOP="data logs captures exports temp_work backups venv .git __pycache__ .update_state runtime runtime_source feed releases state patches installers bin source output screenshot switch_log"
for name in $FORBIDDEN_TOP; do
  if [[ -e "$STAGE/$name" ]]; then
    die 3 "拒绝发布：源树含 $name（用户数据 / 冻结层 / 服务端目录）"
  fi
done
USERDATA_HIT="$(find "$STAGE" -type d -name userdata -print -quit)"
if [[ -n "$USERDATA_HIT" ]]; then
  die 3 "拒绝发布：源树含 userdata 目录 -> $USERDATA_HIT"
fi
PYCACHE_HIT="$(find "$STAGE" -type d -name __pycache__ -print -quit)"
if [[ -n "$PYCACHE_HIT" ]]; then
  die 3 "拒绝发布：源树含 __pycache__ -> $PYCACHE_HIT"
fi
LINK_HIT="$(find "$STAGE" -type l -print -quit)"
if [[ -n "$LINK_HIT" ]]; then
  die 3 "拒绝发布：源树含符号链接（清单无法描述落地点） -> $LINK_HIT"
fi

MANIFEST_TMP="$ROOT/temp/manifest.$VERSION.$$.json"
CHANGES_TMP="$ROOT/temp/changes.$VERSION.$$.json"
GEN_ARGS=( "$STAGE" "$VERSION" "$MANIFEST_TMP" --root "$ROOT" --changes "$CHANGES_TMP" )
if [[ "$BASE" != "none" ]]; then
  GEN_ARGS+=( --base "$BASE" --base-manifest "$ROOT/releases/$BASE/manifest.json" )
  if [[ "$MAKE_PATCH" -eq 1 ]]; then
    GEN_ARGS+=( --patch --patch-dir "$ROOT/patches" )
  fi
else
  GEN_ARGS+=( --base none )
fi
if [[ -n "$SIGN_KEY" ]]; then
  GEN_ARGS+=( --sign "$SIGN_KEY" )
fi
if ! python3 "$GENERATOR" "${GEN_ARGS[@]}"; then
  die 4 "manifest_gen.py 失败：清单未生成，指针未翻转"
fi

if [[ -d "$ROOT/releases/$VERSION" ]]; then
  log "--force：覆盖已存在的 releases/$VERSION"
  rm -rf "$ROOT/releases/$VERSION"
fi
mv "$STAGE" "$ROOT/releases/$VERSION"
STAGE=""
log "release tree landed: releases/$VERSION"

cp "$MANIFEST_TMP" "$ROOT/releases/$VERSION/manifest.json"
if [[ -f "$MANIFEST_TMP.sig" ]]; then
  cp "$MANIFEST_TMP.sig" "$ROOT/releases/$VERSION/manifest.json.sig"
fi

# 增量清单文件名带版本号，落 feed 只新增不覆盖，回滚时不会被连带改坏。
mv "$CHANGES_TMP" "$ROOT/feed/changes_$VERSION.json"
log "changes landed: feed/changes_$VERSION.json"

python3 - "$ROOT/feed/releases.json" "$VERSION" <<'PY'
import datetime
import json
import os
import sys

path, version = sys.argv[1], sys.argv[2]
try:
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
except (FileNotFoundError, ValueError):
    data = {"schema": 1, "releases": []}
versions = [str(item) for item in data.get("releases", [])]
if version not in versions:
    versions.append(version)
# 版本按整数元组排序：字符串排序会把 2.1.0.10 排到 2.1.0.9 前面。
versions.sort(key=lambda text: tuple(int(part) for part in text.split(".")))
payload = {
    "schema": 1,
    "releases": versions,
    "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
}
temp = f"{path}.{os.getpid()}.tmp"
with open(temp, "w", encoding="utf-8", newline="\n") as handle:
    json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
    handle.write("\n")
os.replace(temp, path)
print(f"[publish] releases.json: {len(versions)} versions")
PY

# 指针翻转：previous 先写（旧值仍可回滚），manifest 与 current 相邻落盘。
OLD_CURRENT="$(cat "$ROOT/state/current" 2>/dev/null || true)"
PREVIOUS_VERSION="$OLD_CURRENT"
if [[ -z "$PREVIOUS_VERSION" && "$BASE" != "none" ]]; then
  PREVIOUS_VERSION="$BASE"
fi
if [[ -n "$PREVIOUS_VERSION" ]]; then
  printf '%s' "$PREVIOUS_VERSION" > "$ROOT/state/previous.tmp.$$"
  mv "$ROOT/state/previous.tmp.$$" "$ROOT/state/previous"
fi
mv "$MANIFEST_TMP" "$ROOT/feed/manifest.json"
if [[ -f "$MANIFEST_TMP.sig" ]]; then
  mv "$MANIFEST_TMP.sig" "$ROOT/feed/manifest.json.sig"
else
  # 本次未签名时撤掉旧签名，否则签名会与清单错配（客户端验签必失败）。
  rm -f "$ROOT/feed/manifest.json.sig"
fi
printf '%s' "$VERSION" > "$ROOT/state/current.tmp.$$"
mv "$ROOT/state/current.tmp.$$" "$ROOT/state/current"
log "pointers flipped: current=$VERSION previous=$PREVIOUS_VERSION"

# 判产物不判退出码：落盘后回读指针与清单版本，一致才算成功。
if ! python3 - "$ROOT" "$VERSION" <<'PY'
import json
import sys
from pathlib import Path

root, version = Path(sys.argv[1]), sys.argv[2]
current = (root / "state" / "current").read_text(encoding="utf-8").strip()
with (root / "feed" / "manifest.json").open(encoding="utf-8") as handle:
    manifest = json.load(handle)
ok = current == version and manifest.get("version") == version and manifest.get("schema") == 1
if ok:
    files = manifest.get("files") or []
    ok = manifest.get("file_count") == len(files) and all(
        (root / "releases" / version / str(item["path"])).is_file() for item in files
    )
raise SystemExit(0 if ok else 1)
PY
then
  die 4 "落盘自检失败：state/current 与 feed/manifest.json 不一致或文件缺失"
fi

log "done published=$VERSION base=$BASE patch=$MAKE_PATCH"
printf 'published %s (base %s)\n' "$VERSION" "$BASE"

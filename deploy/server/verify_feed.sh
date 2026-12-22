#!/usr/bin/env bash
# 校验 feed 与 releases 树是否一致：清单逐文件 size/sha256、changes 引用都在清单内、可选验签。
# 为什么存在：发布脚本只保证「写的时候没出错」，被误删/被误改/半包只有回读校验才能发现；
# 退出码是唯一判据，运维凭它决定是否停止发布。
# 边界：只读 ROOT，不修不写任何文件；不改 state/current。
# 退出码：0 一致；2 前置条件缺失；3 内容不一致；5 验签失败或缺少签名。

set -euo pipefail

ROOT="/data/dept/testwork/log_monitor"
VERIFY_KEY=""

usage() {
  cat <<'EOF'
用法: verify_feed.sh [--root <path>] [--verify-key <public_key>]

  --root <path>        发布根，默认 /data/dept/testwork/log_monitor
  --verify-key <path>  用 openssl 公钥校验 feed/manifest.json.sig（Ed25519 或 RSA/EC）
退出码: 0 一致 / 2 前置缺失 / 3 不一致 / 5 验签失败
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --root) [[ $# -ge 2 ]] || { usage; exit 2; }; ROOT="$2"; shift 2 ;;
    --verify-key) [[ $# -ge 2 ]] || { usage; exit 2; }; VERIFY_KEY="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) usage; exit 2 ;;
  esac
done

VERSION="$(cat "$ROOT/state/current" 2>/dev/null || true)"
[[ -n "$VERSION" ]] || { echo "[verify] state/current 缺失或为空" >&2; exit 2; }
[[ -f "$ROOT/feed/manifest.json" ]] || { echo "[verify] feed/manifest.json 缺失" >&2; exit 2; }

if [[ -n "$VERIFY_KEY" ]]; then
  command -v openssl >/dev/null 2>&1 || { echo "[verify] 验签需要 openssl，本机 PATH 里没有" >&2; exit 5; }
  [[ -f "$VERIFY_KEY" ]] || { echo "[verify] 公钥不存在：$VERIFY_KEY" >&2; exit 5; }
  [[ -f "$ROOT/feed/manifest.json.sig" ]] || { echo "[verify] feed/manifest.json.sig 缺失" >&2; exit 5; }
  if openssl pkeyutl -verify -pubin -rawin -inkey "$VERIFY_KEY" \
       -in "$ROOT/feed/manifest.json" -signature "$ROOT/feed/manifest.json.sig" >/dev/null 2>&1; then
    echo "[verify] 验签通过（Ed25519 raw）"
  elif openssl dgst -sha256 -verify "$VERIFY_KEY" \
       -signature "$ROOT/feed/manifest.json.sig" "$ROOT/feed/manifest.json" >/dev/null 2>&1; then
    echo "[verify] 验签通过（dgst -sha256）"
  else
    echo "[verify] FAIL 验签不通过：清单已被替换或公钥不匹配" >&2
    exit 5
  fi
fi

python3 - "$ROOT" "$VERSION" <<'PY'
import hashlib
import json
import re
import sys
import zipfile
from pathlib import Path

VERSION_RE = re.compile(r"^\d+(?:\.\d+){2,3}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
# 发布脚本写在 releases/<ver>/ 根、本身不属于清单的两个文件。
RELEASE_ROOT_SKIP = {"manifest.json", "manifest.json.sig"}
CHUNK_BYTES = 1024 * 1024

root = Path(sys.argv[1])
version = sys.argv[2]
problems: list[str] = []


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_json(path: Path, label: str):
    try:
        with path.open(encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        print(f"[verify] FAIL {label} 不存在：{path}", file=sys.stderr)
        raise SystemExit(3)
    except ValueError as exc:
        print(f"[verify] FAIL {label} 不是合法 JSON：{exc}", file=sys.stderr)
        raise SystemExit(3)


def safe_rel(path_text: object) -> bool:
    if not isinstance(path_text, str) or not path_text:
        return False
    if path_text.startswith("/"):
        return False
    return ".." not in Path(path_text).parts


if not VERSION_RE.match(version):
    print(f"[verify] FAIL state/current 版本号非法：{version!r}", file=sys.stderr)
    raise SystemExit(3)

manifest = load_json(root / "feed" / "manifest.json", "manifest")
if manifest.get("schema") != 1:
    problems.append(f"manifest.schema 不是 1：{manifest.get('schema')!r}")
if manifest.get("version") != version:
    problems.append(f"manifest.version={manifest.get('version')!r} 与 state/current={version!r} 不一致")
raw_files = manifest.get("files")
if not isinstance(raw_files, list):
    print("[verify] FAIL manifest.files 不是列表", file=sys.stderr)
    raise SystemExit(3)

entry_map: dict[str, dict] = {}
for item in raw_files:
    if not isinstance(item, dict):
        problems.append("manifest.files 含非对象条目")
        continue
    path_text = item.get("path")
    if not safe_rel(path_text):
        problems.append(f"清单路径非法：{path_text!r}")
        continue
    rel = str(path_text).replace("\\", "/")
    if rel in entry_map:
        problems.append(f"清单路径重复：{rel}")
        continue
    digest = item.get("sha256")
    size = item.get("size")
    if not isinstance(digest, str) or not SHA_RE.match(digest):
        problems.append(f"sha256 非法：{rel}")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        problems.append(f"size 非法：{rel}")
    entry_map[rel] = item

if manifest.get("file_count") != len(raw_files):
    problems.append(f"file_count={manifest.get('file_count')!r} 与实际条目数 {len(raw_files)} 不一致")

release = root / "releases" / version
if not release.is_dir():
    problems.append(f"发布树缺失：releases/{version}")
else:
    for rel, item in entry_map.items():
        target = release / rel
        if not target.is_file():
            problems.append(f"文件缺失：{rel}")
            continue
        if target.stat().st_size != item.get("size"):
            problems.append(f"size 不符：{rel}")
            continue
        if sha256_file(target) != item.get("sha256"):
            problems.append(f"sha256 不符：{rel}")
    for extra in release.rglob("*"):
        if not extra.is_file():
            continue
        rel_extra = extra.relative_to(release).as_posix()
        if rel_extra in RELEASE_ROOT_SKIP:
            continue
        if rel_extra not in entry_map:
            problems.append(f"清单未描述的文件：{rel_extra}")

download_paths: set[str] = set()
changes_path = root / "feed" / f"changes_{version}.json"
patch_rel = ""
declared_patch = manifest.get("patch")
if isinstance(declared_patch, dict):
    patch_rel = str(declared_patch.get("path", ""))

if changes_path.is_file():
    changes = load_json(changes_path, "changes")
    if changes.get("schema") != 1:
        problems.append("changes.schema 不是 1")
    if changes.get("version") != version:
        problems.append(f"changes.version={changes.get('version')!r} 与 state/current 不一致")
    added = [str(item) for item in changes.get("added", [])]
    changed = [str(item) for item in changes.get("changed", [])]
    removed = [str(item) for item in changes.get("removed", [])]
    for rel in added + changed:
        if rel not in entry_map:
            problems.append(f"changes 引用清单外路径：{rel}")
    for rel in removed:
        if rel in entry_map:
            problems.append(f"changes 声明的删除文件仍在清单内：{rel}")
    if changes.get("download_count") != len(added) + len(changed):
        problems.append(
            f"download_count={changes.get('download_count')!r} 与 added+changed={len(added) + len(changed)} 不一致"
        )
    download_paths = set(added) | set(changed)
    changes_patch = changes.get("patch")
    if not patch_rel and isinstance(changes_patch, dict):
        patch_rel = str(changes_patch.get("path", ""))
    print(f"[verify] changes：+{len(added)} ~{len(changed)} -{len(removed)}（客户端只需下载 {len(download_paths)} 个文件）")
else:
    print("[verify] 无 changes 文件，跳过增量清单校验（首次发布属正常）")

if patch_rel:
    patch_path = root / patch_rel
    if not safe_rel(patch_rel):
        problems.append(f"patch.path 非法：{patch_rel!r}")
    elif not patch_path.is_file():
        problems.append(f"增量包缺失：{patch_rel}")
    else:
        if isinstance(declared_patch, dict):
            if declared_patch.get("size") != patch_path.stat().st_size:
                problems.append("patch.size 与磁盘文件不符")
            if declared_patch.get("sha256") != sha256_file(patch_path):
                problems.append("patch.sha256 与磁盘文件不符")
        with zipfile.ZipFile(patch_path) as archive:
            bad = archive.testzip()
            if bad:
                problems.append(f"增量包条目损坏：{bad}")
            for name in archive.namelist():
                if name not in entry_map:
                    problems.append(f"增量包含清单外路径：{name}")
                    continue
                if download_paths and name not in download_paths:
                    problems.append(f"增量包含非变更文件：{name}")
                digest = hashlib.sha256()
                with archive.open(name) as handle:
                    for chunk in iter(lambda: handle.read(CHUNK_BYTES), b""):
                        digest.update(chunk)
                if digest.hexdigest() != entry_map[name].get("sha256"):
                    problems.append(f"增量包内文件与清单哈希不符：{name}")
        print(f"[verify] 增量包校验：{patch_rel}")

if problems:
    print(f"[verify] FAIL {len(problems)} 项不一致：", file=sys.stderr)
    for line in problems[:40]:
        print(f"  - {line}", file=sys.stderr)
    if len(problems) > 40:
        print(f"  ... 其余 {len(problems) - 40} 项省略", file=sys.stderr)
    raise SystemExit(3)

print(f"[verify] OK 版本 {version}：{len(entry_map)} 个文件 size/sha256 全部一致")
PY

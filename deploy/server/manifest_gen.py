#!/usr/bin/env python3
"""生成 log_monitor 发布清单，并派生增量清单与增量包。

职责：feed/manifest.json、feed/changes_<version>.json、patches/<base>__<version>.zip 与 .sig
的唯一生成入口。
为什么存在：服务端独立运行、不得 import 应用代码，清单结构只能在这里集中定义：
schema/app/version/generated_at/file_count/files[{path,size,sha256}]（及可选 patch）。
边界与已知坑：纯标准库（hashlib/json/zipfile/shutil/subprocess）；签名调用 openssl CLI，
因为标准库无法做 Ed25519 私钥签名。本脚本只接收私钥路径，永不读取也永不输出私钥内容。
generated_at 默认当前 UTC，需要可重复复现时用 --generated-at 固定（或设 SOURCE_DATE_EPOCH）。
ZIP 条目顺序、时间戳、权限位全部写死，同一输入两次产出字节一致。

用法：python3 manifest_gen.py <release_dir> <version> <output_json> [选项]

    --root <path>             发布根，默认取 output_json 的上两级目录
    --base <version>          基线版本；给出即产出增量清单（写 none 表示无基线）
    --base-manifest <path>    基线清单，默认 <root>/releases/<base>/manifest.json
    --changes <path>          增量清单输出，默认 <root>/feed/changes_<version>.json
    --patch                   额外产出 patches/<base>__<version>.zip（只含 added+changed；--base none 时忽略）
    --patch-dir <dir>         增量包目录，默认 <root>/patches
    --patch-rel <relpath>     清单里的 patch.path，默认 patches/<base>__<version>.zip
    --sign <private_key>      生成 <output_json>.sig（Ed25519 走 pkeyutl -rawin）
    --generated-at <iso8601>  固定 generated_at，用于可重复构建
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
APP_NAME = "log_monitor"
#: 与 contract.py 的 _VERSION_RE 一致：3 段或 4 段点分，段内必须是非负整数。
VERSION_PATTERN = re.compile(r"^\d+(?:\.\d+){2,3}$")
#: 与 contract.py 的 json.dumps(..., ensure_ascii=False, indent=2, sort_keys=True) + "\n" 一致。
JSON_OPTIONS: dict[str, Any] = {"ensure_ascii": False, "indent": 2, "sort_keys": True}
#: ZIP 最小合法时间戳：固定后打包结果才可重复。
FIXED_ZIP_TIME = (1980, 1, 1, 0, 0, 0)
CHUNK_BYTES = 1024 * 1024
OPENSSL_TIMEOUT_S = 120
#: 发布脚本写在 releases/<ver>/ 根、本身不属于清单的两个文件；对已发布树重算清单时必须跳过，
#: 否则它们会被算进 changes，客户端会去下载一个不存在的 payload。
RELEASE_ROOT_SKIP = frozenset({"manifest.json", "manifest.json.sig"})


def ensure_utf8_stdio() -> None:
    """非 UTF-8 控制台（如 Windows CI 的 cp1252）下也保证中文输出不抛异常。"""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None:
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
                continue
            except (AttributeError, OSError, ValueError):
                pass
        buffer = getattr(stream, "buffer", None)
        if buffer is not None:
            setattr(sys, name, io.TextIOWrapper(
                buffer, encoding="utf-8", errors="replace", line_buffering=True))


class ReleaseScriptError(Exception):
    """参数/输入/签名失败；由 main 转成退出码 3，不打印堆栈。"""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def scan_tree(release_dir: Path) -> list[dict[str, Any]]:
    """遍历发布树，返回按 posix 路径排序的条目；符号链接直接拒绝（清单无法描述其落地点）。"""
    entries: list[dict[str, Any]] = []
    for path in release_dir.rglob("*"):
        if path.is_symlink():
            raise ReleaseScriptError(f"symlink not allowed in release tree: {path}")
        if not path.is_file():
            continue
        rel = path.relative_to(release_dir).as_posix()
        if rel in RELEASE_ROOT_SKIP:
            continue
        entries.append({"path": rel, "size": path.stat().st_size, "sha256": sha256_file(path)})
    entries.sort(key=lambda item: item["path"])
    return entries


def load_base_entries(manifest_path: Path) -> list[dict[str, Any]]:
    if not manifest_path.is_file():
        raise ReleaseScriptError(f"base manifest not found: {manifest_path}")
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ReleaseScriptError(f"base manifest is not valid JSON: {manifest_path}") from exc
    files = payload.get("files")
    if not isinstance(files, list):
        raise ReleaseScriptError(f"base manifest has no files list: {manifest_path}")
    return [item for item in files if isinstance(item, dict)]


def diff_entries(
    entries: list[dict[str, Any]], base_entries: list[dict[str, Any]]
) -> tuple[list[str], list[str], list[str]]:
    """按 (path -> size+sha256) 比对；size 变化的文件也算 changed，避免客户端跳过校验。"""
    new_map = {str(item["path"]): (item.get("size"), item.get("sha256")) for item in entries}
    base_map = {str(item["path"]): (item.get("size"), item.get("sha256")) for item in base_entries}
    added = sorted(path for path in new_map if path not in base_map)
    changed = sorted(path for path in new_map if path in base_map and new_map[path] != base_map[path])
    removed = sorted(path for path in base_map if path not in new_map)
    return added, changed, removed


def build_patch_zip(release_dir: Path, rel_paths: list[str], zip_path: Path) -> None:
    """把变更文件打成一个保结构的 zip；按路径排序并固定元数据，保证可重复。"""
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = zip_path.with_name(zip_path.name + ".tmp")
    try:
        with zipfile.ZipFile(temp_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for rel in sorted(set(rel_paths)):
                source = release_dir / rel
                if not source.is_file():
                    raise ReleaseScriptError(f"patch source missing: {rel}")
                info = zipfile.ZipInfo(rel, date_time=FIXED_ZIP_TIME)
                info.create_system = 3  # 固定 UNIX 标记，避免宿主平台影响字节
                info.external_attr = 0o644 << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                with archive.open(info, "w") as sink, source.open("rb") as origin:
                    shutil.copyfileobj(origin, sink, CHUNK_BYTES)
        os.replace(temp_path, zip_path)
    finally:
        temp_path.unlink(missing_ok=True)


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, **JSON_OPTIONS) + "\n"
    temp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temp_path.write_bytes(text.encode("utf-8"))
    os.replace(temp_path, path)


def sign_manifest(manifest_path: Path, key_path: Path) -> Path:
    """用 openssl 生成 <manifest>.sig；Ed25519 只有 -rawin 一条路，RSA/EC 回退 dgst -sha256。"""
    if not key_path.is_file():
        raise ReleaseScriptError(f"signing key not found: {key_path}")
    if shutil.which("openssl") is None:
        raise ReleaseScriptError("openssl not found in PATH")
    sig_path = manifest_path.with_name(manifest_path.name + ".sig")
    temp_path = sig_path.with_name(f"{sig_path.name}.{os.getpid()}.tmp")
    attempts = (
        ["pkeyutl", "-sign", "-rawin", "-inkey", str(key_path), "-in", str(manifest_path), "-out", str(temp_path)],
        ["dgst", "-sha256", "-sign", str(key_path), "-out", str(temp_path), str(manifest_path)],
    )
    errors: list[str] = []
    try:
        for argv in attempts:
            temp_path.unlink(missing_ok=True)
            completed = subprocess.run(
                ["openssl", *argv], capture_output=True, text=True, timeout=OPENSSL_TIMEOUT_S, check=False
            )
            if completed.returncode == 0 and temp_path.is_file() and temp_path.stat().st_size > 0:
                os.replace(temp_path, sig_path)
                return sig_path
            detail = (completed.stderr or completed.stdout).strip().splitlines()
            errors.append(detail[-1] if detail else "unknown error")
    finally:
        temp_path.unlink(missing_ok=True)
    raise ReleaseScriptError("openssl signing failed: " + " | ".join(errors))


def resolve_root(args: argparse.Namespace) -> Path:
    if args.root:
        return Path(args.root).resolve()
    return Path(args.output).resolve().parent.parent


def resolve_generated_at(args: argparse.Namespace) -> str:
    if args.generated_at:
        return args.generated_at
    epoch = os.environ.get("SOURCE_DATE_EPOCH", "")
    if epoch.isdigit():
        return datetime.fromtimestamp(int(epoch), tz=timezone.utc).isoformat(timespec="seconds")
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="manifest_gen.py",
        description="生成 log_monitor 发布清单 / 增量清单 / 增量包",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("release_dir")
    parser.add_argument("version")
    parser.add_argument("output")
    parser.add_argument("--root", default="")
    parser.add_argument("--base", default="")
    parser.add_argument("--base-manifest", default="")
    parser.add_argument("--changes", default="")
    parser.add_argument("--patch", action="store_true")
    parser.add_argument("--patch-dir", default="")
    parser.add_argument("--patch-rel", default="")
    parser.add_argument("--sign", default="")
    parser.add_argument("--generated-at", default="")
    return parser


def run(args: argparse.Namespace) -> int:
    release_dir = Path(args.release_dir).resolve()
    if not release_dir.is_dir():
        raise ReleaseScriptError(f"release dir not found: {release_dir}")
    if not VERSION_PATTERN.match(args.version):
        raise ReleaseScriptError(f"illegal version {args.version!r}: 需要 3 或 4 段点分数字")
    if args.base and args.base != "none" and not VERSION_PATTERN.match(args.base):
        raise ReleaseScriptError(f"illegal base version {args.base!r}")

    root = resolve_root(args)
    output = Path(args.output).resolve()
    entries = scan_tree(release_dir)

    base_entries: list[dict[str, Any]] | None = None
    if args.base:
        if args.base == "none":
            base_entries = []
        else:
            base_path = (
                Path(args.base_manifest) if args.base_manifest else root / "releases" / args.base / "manifest.json"
            )
            base_entries = load_base_entries(base_path)

    patch_info: dict[str, Any] | None = None
    added: list[str] = []
    changed: list[str] = []
    removed: list[str] = []
    if base_entries is not None:
        added, changed, removed = diff_entries(entries, base_entries)
        if args.patch and args.base == "none":
            # 无基线时"增量"就是全量，打包没有意义，还会生成 patches/none__<ver>.zip 这种垃圾名。
            print("[manifest_gen] --base none 时不产出增量包（全量即基线）")
        elif args.patch and (added or changed):
            patch_rel = args.patch_rel or f"patches/{args.base}__{args.version}.zip"
            patch_dir = Path(args.patch_dir) if args.patch_dir else root / "patches"
            zip_path = patch_dir / Path(patch_rel).name
            build_patch_zip(release_dir, added + changed, zip_path)
            patch_info = {
                "path": patch_rel.replace(os.sep, "/"),
                "size": zip_path.stat().st_size,
                "sha256": sha256_file(zip_path),
            }
        elif args.patch:
            print("[manifest_gen] 无变更文件，跳过增量包（不写 patch 字段）")

    manifest: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "app": APP_NAME,
        "version": args.version,
        "generated_at": resolve_generated_at(args),
        "file_count": len(entries),
        "files": entries,
    }
    changes: dict[str, Any] | None = None
    if base_entries is not None:
        changes = {
            "schema": SCHEMA_VERSION,
            "version": args.version,
            "base": "" if args.base == "none" else args.base,
            "added": added,
            "changed": changed,
            "removed": removed,
            "download_count": len(added) + len(changed),
        }
    # patch 字段同时挂两侧：manifest 给下载地址，changes 给"这次到底变了什么"。
    if patch_info is not None and changes is not None:
        changes["patch"] = patch_info
    if patch_info is not None:
        manifest["patch"] = patch_info

    # 落盘顺序即语义：增量清单/增量包先落，manifest 最后落 —— manifest 是客户端唯一可见的翻转点。
    if changes is not None:
        changes_path = Path(args.changes) if args.changes else root / "feed" / f"changes_{args.version}.json"
        write_json_atomic(changes_path, changes)
        print(
            f"[manifest_gen] changes: {changes_path} "
            f"(+{len(added)} ~{len(changed)} -{len(removed)}, base {changes['base'] or 'none'})"
        )
    write_json_atomic(output, manifest)
    print(f"[manifest_gen] manifest: {output} ({len(entries)} files)")
    if patch_info is not None:
        print(f"[manifest_gen] patch: {patch_info['path']} ({patch_info['size']} bytes)")
    if args.sign:
        print(f"[manifest_gen] sig: {sign_manifest(output, Path(args.sign))}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ensure_utf8_stdio()
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except ReleaseScriptError as exc:
        print(f"[manifest_gen] FAILED: {exc}", file=sys.stderr)
        return 3
    except OSError as exc:
        print(f"[manifest_gen] FAILED: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成并发布 log_monitor 对外下载主页与 latest.json（浅紫主题，版式对齐 Asynchronous_Tool 下载站）。

职责：
  1. 本地重算当前版本产物（release zip / 安装包 setup.exe / temp_work 下本地增量包）大小与 SHA256；
  2. SSH 读取 192.168.1.23 落盘文件清单与 SHA256，与本地重算值逐项核对（不一致直接失败）；
  3. 渲染 index.html、/installers/ 页与 latest.json（字段结构对齐 Asynchronous_Tool 8085 的 latest.json）；
  4. 原子上传到服务器 ROOT/site/，并可做全链路 HTTP 校验（状态码/大小/SHA256/页面展示四处一致）。

用法（仓库根）：
  .venv\\Scripts\\python.exe deploy\\publish_download_site.py
  .venv\\Scripts\\python.exe deploy\\publish_download_site.py --skip-http-verify
  .venv\\Scripts\\python.exe deploy\\publish_download_site.py --skip-upload --output-dir temp_work\\download_site
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import html
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_HOST = "192.168.1.23"
DEFAULT_USER = "xuanbin"
DEFAULT_PORT = 22
DEFAULT_PUBLIC_PORT = 8082
DEFAULT_REMOTE_ROOT = "/data/dept/testwork/log_monitor"
DEFAULT_IDENTITY = "~/.ssh/log_monitor_release_ed25519"
DEFAULT_OUTPUT_DIR = REPO_ROOT / "temp_work" / "download_site"
DEFAULT_HISTORY_DIR = REPO_ROOT / "temp_work" / "history_artifacts"
DEFAULT_HISTORY_SOURCES = REPO_ROOT / "deploy" / "history_sources.json"
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:\.\d+)?$")
CONFIG_VERSION_RE = re.compile(r"^VERSION\s*=\s*['\"]([^'\"]+)['\"]", re.MULTILINE)
CHANGELOG_HEADING_RE = re.compile(r"^##\s+v?(\d+\.\d+\.\d+(?:\.\d+)?)(?:\s+\((\d{4}-\d{2}-\d{2})\))?\s*$")
SETUP_NAME_RE = re.compile(r"^log_monitor-(\d+\.\d+\.\d+(?:\.\d+)?)-setup\.exe$")
# 兼容 1.0.6.x tag 的 build_release.py 产物名（log_monitor_v1.0.6.0.zip）与现行命名（log_monitor_<ver>_win64.zip）。
ZIP_NAME_RE = re.compile(r"^log_monitor_(?:v)?(\d+\.\d+\.\d+(?:\.\d+)?)(?:_win64)?\.zip$")
HREF_RE = re.compile(r'href="([^"]+)"')


class DownloadSiteError(Exception):
    """可预期的失败：打印 message 后以非零退出，不打印堆栈。"""


REMOTE_INVENTORY_SCRIPT = r'''
import hashlib, json, sys
from pathlib import Path

root = Path(sys.argv[1])


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def describe(path):
    st = path.stat()
    return {"size": st.st_size, "sha256": sha256_file(path), "mtime": int(st.st_mtime)}


def read_text(path):
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


out = {
    "current": read_text(root / "state" / "current"),
    "previous": read_text(root / "state" / "previous"),
    "releases": [],
    "installers": {},
    "patches": {},
    "manifest_patch": None,
}
try:
    payload = json.loads((root / "feed" / "releases.json").read_text(encoding="utf-8"))
    out["releases"] = [str(item) for item in payload.get("releases", [])]
except (OSError, ValueError):
    pass
for folder in ("installers", "patches"):
    directory = root / folder
    if directory.is_dir():
        for path in sorted(directory.iterdir()):
            if path.is_file() and not path.name.startswith("."):
                out[folder][path.name] = describe(path)
            elif (folder == "installers" and path.is_dir()
                  and path.name != "latest" and not path.name.startswith(".")):
                # 历史版本按 installers/<版本>/ 归档；latest/ 是固定入口软链目录，不重复计入。
                for child in sorted(path.iterdir()):
                    if child.is_file() and not child.name.startswith("."):
                        out[folder][f"{path.name}/{child.name}"] = describe(child)
try:
    manifest = json.loads((root / "feed" / "manifest.json").read_text(encoding="utf-8"))
    if isinstance(manifest.get("patch"), dict):
        out["manifest_patch"] = manifest["patch"]
except (OSError, ValueError):
    pass
print(json.dumps(out, ensure_ascii=False))
'''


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


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def mb(size: int) -> str:
    return f"{size / (1024 * 1024):.2f} MB"


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(content, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def read_config_version(root: Path = REPO_ROOT) -> str:
    text = (root / "config.py").read_text(encoding="utf-8")
    match = CONFIG_VERSION_RE.search(text)
    if not match:
        raise DownloadSiteError("config.py 中未找到 VERSION")
    return match.group(1)


def find_ssh() -> str:
    """Windows 上优先用 Git 自带的 MSYS ssh（已验证可在无控制台子进程里工作）。"""
    if os.name == "nt":
        for candidate in (r"C:\Program Files\Git\usr\bin\ssh.exe", r"C:\Program Files\Git\bin\ssh.exe"):
            if os.path.isfile(candidate):
                return candidate
    return shutil.which("ssh") or "ssh"


def ssh_argv(args: argparse.Namespace, remote_command: str):
    identity = Path(args.identity).expanduser().as_posix()
    return [
        find_ssh(),
        "-i",
        identity,
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "ConnectTimeout=10",
        "-p",
        str(args.port),
        f"{args.user}@{args.host}",
        remote_command,
    ]


def run_remote(args: argparse.Namespace, remote_command: str, stdin_bytes: bytes | None = None):
    return subprocess.run(
        ssh_argv(args, remote_command),
        input=stdin_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )


def decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace").strip()


def collect_remote_inventory(args: argparse.Namespace) -> dict:
    command = f"python3 - {shlex.quote(args.root)}"
    completed = run_remote(args, command, REMOTE_INVENTORY_SCRIPT.encode("utf-8"))
    out = decode(completed.stdout)
    err = decode(completed.stderr)
    if completed.returncode != 0:
        raise DownloadSiteError(f"读取服务器文件清单失败（ssh exit {completed.returncode}）：{err}")
    start = out.find("{")
    if start < 0:
        raise DownloadSiteError(f"服务器清单输出不是 JSON：{out[:200]!r}")
    try:
        payload = json.loads(out[start:])
    except ValueError as exc:
        raise DownloadSiteError(f"服务器清单 JSON 解析失败：{exc}") from exc
    for key in ("installers", "patches", "releases"):
        if key not in payload:
            raise DownloadSiteError(f"服务器清单缺少字段：{key}")
    return payload


def parse_patch_pair(filename: str):
    """从 '<源版本>__<目标版本>.zip' 解析 (源版本, 目标版本)；不符合命名规则返回 None。"""
    stem = filename[:-4] if filename.lower().endswith(".zip") else filename
    if "__" not in stem:
        return None
    src, dst = stem.rsplit("__", 1)
    if VERSION_RE.match(src) and VERSION_RE.match(dst):
        return src, dst
    return None


def version_key(text: str):
    return tuple(int(part) for part in text.split("."))


def artifact_version_kind(filename: str):
    """识别安装包/绿色包文件名，返回 (版本号, 'installer'|'portable_zip')；不识别返回 None。"""
    match = SETUP_NAME_RE.match(filename)
    if match:
        return match.group(1), "installer"
    match = ZIP_NAME_RE.match(filename)
    if match:
        return match.group(1), "portable_zip"
    return None


def load_history_sources(path: Path | None = None) -> dict:
    """读取历史版本来源标注（不含哈希；哈希一律由服务器落盘与本地文件现场重算）。"""
    target = Path(path) if path is not None else DEFAULT_HISTORY_SOURCES
    if not target.is_file():
        return {}
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise DownloadSiteError(f"历史版本来历文件不是合法 JSON：{target} -> {exc}") from exc
    versions = payload.get("versions")
    if not isinstance(versions, dict):
        raise DownloadSiteError(f"历史版本来历文件缺少 versions 对象：{target}")
    return versions


def local_history_artifacts(history_dir: Path | None = None) -> dict:
    """重算本地历史产物目录（与服务器 installers/ 同相对路径）的大小/SHA256。"""
    root = Path(history_dir) if history_dir is not None else DEFAULT_HISTORY_DIR
    if not root.is_dir():
        raise DownloadSiteError(f"本地历史产物目录不存在：{root}")
    result = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.name.startswith("."):
            continue
        rel = path.relative_to(root).as_posix()
        result[rel] = {
            "path": path,
            "name": path.name,
            "size": path.stat().st_size,
            "sha256": sha256_file(path),
        }
    return result


def verify_history_against_remote(current_version: str, remote: dict, local_history: dict,
                                  history_sources: dict | None = None) -> None:
    """历史版本产物逐项核对：服务器落盘重算值 == 本地副本，并校验来源标注完整。"""
    installers = remote.get("installers") or {}
    server_history = {}
    for key, meta in installers.items():
        name = key.rsplit("/", 1)[-1]
        parsed = artifact_version_kind(name)
        if not parsed:
            continue
        version, kind = parsed
        if version == current_version:
            continue
        server_history[f"installers/{key}"] = {
            "key": key, "name": name, "version": version, "kind": kind,
            "size": int(meta["size"]), "sha256": str(meta["sha256"]),
        }
    local_keys = {rel for rel in local_history if rel.startswith("installers/")}
    server_keys = set(server_history)
    missing_local = sorted(server_keys - local_keys)
    extra_local = sorted(local_keys - server_keys)
    if missing_local:
        raise DownloadSiteError("服务器历史产物缺少本地副本用于核对：" + ", ".join(missing_local))
    if extra_local:
        raise DownloadSiteError("本地历史产物未上传到服务器：" + ", ".join(extra_local))
    for rel in sorted(server_keys):
        srv, loc = server_history[rel], local_history[rel]
        if int(srv["size"]) != int(loc["size"]):
            raise DownloadSiteError(
                f"历史产物大小不一致 {rel}: local={loc['size']} remote={srv['size']}")
        if srv["sha256"] != loc["sha256"]:
            raise DownloadSiteError(
                f"历史产物 SHA256 不一致 {rel}: local={loc['sha256']} remote={srv['sha256']}")
        print(f"[verify] 历史产物 local==remote OK {rel} size={srv['size']} sha256={srv['sha256']}")

    sources = history_sources or {}
    versions_on_server = {item["version"] for item in server_history.values()}
    for version, spec in sorted(sources.items()):
        if version == current_version:
            continue
        if version not in versions_on_server:
            raise DownloadSiteError(f"历史版本来历文件登记的版本在服务器缺失：{version}")
        expected_files = set((spec.get("files") or {}).keys())
        actual = [item for item in server_history.values() if item["version"] == version]
        actual_names = {item["name"] for item in actual}
        if not expected_files:
            raise DownloadSiteError(f"历史版本 {version} 缺少来源标注文件清单")
        missing = sorted(expected_files - actual_names)
        extra = sorted(actual_names - expected_files)
        if missing:
            raise DownloadSiteError(f"历史版本 {version} 缺少标注中的产物：{', '.join(missing)}")
        if extra:
            raise DownloadSiteError(f"历史版本 {version} 存在未标注来源的产物：{', '.join(extra)}")
        for kind, reason in (spec.get("missing") or {}).items():
            if any(item["kind"] == kind for item in actual):
                raise DownloadSiteError(f"历史版本 {version} 标注为缺失的 {kind} 实际存在")
            if not str(reason).strip():
                raise DownloadSiteError(f"历史版本 {version} 的缺失项 {kind} 缺少原因说明")
    unlabeled = sorted(versions_on_server - set(sources))
    if unlabeled:
        print(f"[warn] 以下历史版本未登记来源标注：{', '.join(unlabeled)}", file=sys.stderr)


def local_artifacts(version: str, patches_dirs=None) -> dict:
    """重算本地当前版本产物与本地增量包的大小/SHA256。"""
    setup_path = REPO_ROOT / "temp_work" / "_installer_out" / f"log_monitor-{version}-setup.exe"
    zip_path = REPO_ROOT / "release" / f"log_monitor_{version}_win64.zip"
    result = {"installer": None, "portable_zip": None, "patches": {}}
    for key, path in (("installer", setup_path), ("portable_zip", zip_path)):
        if not path.is_file():
            raise DownloadSiteError(f"本地产物不存在：{path}")
        result[key] = {
            "path": path,
            "name": path.name,
            "size": path.stat().st_size,
            "sha256": sha256_file(path),
        }
    candidates = []
    if patches_dirs:
        for folder in patches_dirs:
            candidates.extend(Path(folder).glob(f"*__{version}.zip"))
    else:
        candidates.extend(REPO_ROOT.glob(f"temp_work/*/patches_out/*__{version}.zip"))
        candidates.extend(REPO_ROOT.glob(f"release/patches/*__{version}.zip"))
    for path in sorted({p.resolve() for p in candidates if p.is_file()}):
        if not parse_patch_pair(path.name):
            continue
        result["patches"][path.name] = {
            "path": path,
            "name": path.name,
            "size": path.stat().st_size,
            "sha256": sha256_file(path),
        }
    return result


def verify_against_remote(version: str, previous: str, local: dict, remote: dict) -> None:
    """本地重算值逐项与服务器落盘文件核对；任何缺失/不一致都终止，不生成半真页面。"""
    current = str(remote.get("current") or "")
    if current != version:
        raise DownloadSiteError(
            f"服务器 state/current={current!r} 与本次版本 {version!r} 不一致；请先完成发布或显式传 --version")
    checks = [
        ("安装包", local["installer"]["name"], "installers", local["installer"]),
        ("绿色包", local["portable_zip"]["name"], "installers", local["portable_zip"]),
    ]
    for name, item in sorted(local["patches"].items()):
        checks.append(("本地增量包", name, "patches", item))
    for label, name, folder, local_item in checks:
        remote_item = (remote.get(folder) or {}).get(name)
        if not isinstance(remote_item, dict):
            raise DownloadSiteError(f"服务器 {folder}/ 缺少本次产物 {name}")
        if int(remote_item["size"]) != int(local_item["size"]):
            raise DownloadSiteError(
                f"大小不一致 {folder}/{name}: local={local_item['size']} remote={remote_item['size']}")
        if str(remote_item["sha256"]) != str(local_item["sha256"]):
            raise DownloadSiteError(
                f"SHA256 不一致 {folder}/{name}: local={local_item['sha256']} remote={remote_item['sha256']}")
        print(f"[verify] {label} local==remote OK {folder}/{name} size={local_item['size']} sha256={local_item['sha256']}")
    manifest_patch = remote.get("manifest_patch")
    if isinstance(manifest_patch, dict):
        rel = str(manifest_patch.get("path") or "")
        if rel.startswith("patches/"):
            name = rel[len("patches/"):]
            remote_item = (remote.get("patches") or {}).get(name)
            if not isinstance(remote_item, dict):
                raise DownloadSiteError(f"feed/manifest.json 引用的增量包不在服务器 patches/：{name}")
            if int(remote_item["size"]) != int(manifest_patch.get("size", -1)):
                raise DownloadSiteError(f"增量包大小与 manifest 不一致：{name}")
            if str(remote_item["sha256"]) != str(manifest_patch.get("sha256", "")):
                raise DownloadSiteError(f"增量包 SHA256 与 manifest 不一致：{name}")
            print(f"[verify] feed/manifest patch==patches/{name} OK size={remote_item['size']}")
    primary_name = f"{previous}__{version}.zip" if previous else ""
    if primary_name and primary_name not in (remote.get("patches") or {}):
        print(f"[warn] 服务器 patches/ 暂无主基线增量包 {primary_name}，latest.json 的 patch 将为 null",
              file=sys.stderr)


def parse_changelog(text: str) -> dict:
    sections: dict = {}
    current = None
    for raw in text.splitlines():
        line = raw.rstrip()
        heading = CHANGELOG_HEADING_RE.match(line)
        if heading:
            current = {"version": heading.group(1), "date": heading.group(2) or "", "groups": []}
            sections[current["version"]] = current
            continue
        if current is None:
            continue
        if line.startswith("### "):
            current["groups"].append({"title": line[4:].strip(), "items": []})
        elif line.startswith("- "):
            if not current["groups"]:
                current["groups"].append({"title": "变更内容", "items": []})
            current["groups"][-1]["items"].append(line[2:].strip())
        elif line.strip() and raw[:1].isspace() and current["groups"] and current["groups"][-1]["items"]:
            current["groups"][-1]["items"][-1] += " " + line.strip()
    return sections


def collect_versions(remote: dict) -> list[str]:
    versions = {str(item) for item in remote.get("releases", []) if VERSION_RE.match(str(item))}
    for key in remote.get("installers") or {}:
        parsed = artifact_version_kind(str(key).rsplit("/", 1)[-1])
        if parsed:
            versions.add(parsed[0])
    for name in remote.get("patches") or {}:
        pair = parse_patch_pair(name)
        if pair:
            versions.add(pair[1])
    return sorted(versions, key=version_key, reverse=True)


def entry_for(public_base: str, folder: str, key: str, meta: dict, name: str | None = None) -> dict:
    display_name = name or key.rsplit("/", 1)[-1]
    size = int(meta["size"])
    return {
        "name": display_name,
        "rel": f"{folder}/{key}",
        "url": f"{public_base}/{folder}/{key}",
        "size": size,
        "size_mb": mb(size),
        "sha256": str(meta["sha256"]),
    }


def _latest_entry(item: dict | None) -> dict | None:
    if not isinstance(item, dict):
        return None
    return {key: item[key] for key in ("name", "rel", "url", "size", "size_mb", "sha256")}


def build_model(version: str, previous: str, remote: dict, changelog: dict,
                generated_at: str, public_base: str, feed_base: str,
                history_sources: dict | None = None) -> dict:
    versions = collect_versions(remote)
    installers = remote.get("installers") or {}
    patches = remote.get("patches") or {}
    sources = history_sources or {}
    patch_items = []
    for name, meta in sorted(patches.items()):
        pair = parse_patch_pair(name)
        if not pair:
            continue
        patch_items.append({"name": name, "src": pair[0], "dst": pair[1], "meta": meta})

    installer_records = []
    for key, meta in sorted(installers.items()):
        base = str(key).rsplit("/", 1)[-1]
        parsed = artifact_version_kind(base)
        if not parsed:
            continue
        installer_records.append({
            "key": key, "name": base, "version": parsed[0], "kind": parsed[1], "meta": meta,
        })

    def pick_installer(ver: str, kind: str):
        candidates = [item for item in installer_records if item["version"] == ver and item["kind"] == kind]
        if not candidates:
            return None
        if ver == version:
            # 当前版本固定走 installers/ 顶层文件名（latest/ 软链指向同一层）；
            # 如未来同时存在顶层与版本子目录，优先顶层，避免 latest.json 语义漂移。
            flat = [item for item in candidates if "/" not in item["key"]]
            return sorted(flat, key=lambda item: item["key"])[0] if flat else sorted(
                candidates, key=lambda item: item["key"])[0]
        nested = [item for item in candidates if "/" in item["key"]]
        chosen = nested or candidates
        return sorted(chosen, key=lambda item: item["key"])[0]

    releases = []
    all_files = []
    for ver in versions:
        spec = changelog.get(ver) or {}
        origin_spec = sources.get(ver) or {}
        date = spec.get("date") or ""
        status = ("当前最新", "latest", "st-latest") if ver == version else ("历史正式版", "historical", "st-hist")
        files = []
        setup_file = pick_installer(ver, "installer")
        zip_file = pick_installer(ver, "portable_zip")
        if setup_file:
            files.append({
                "kind": "安装包",
                "os": "Windows 64 位",
                "type": "Windows installer (64-bit)",
                "desc": "一键安装版：Inno Setup 安装，支持应用内增量更新",
                "ver": ver,
                **entry_for(public_base, "installers", setup_file["key"], setup_file["meta"], setup_file["name"]),
            })
        if zip_file:
            files.append({
                "kind": "绿色包",
                "os": "Windows 64 位",
                "type": "Portable zip",
                "desc": "绿色便携版：解压即用，保留 tools/ 目录，支持应用内增量更新",
                "ver": ver,
                **entry_for(public_base, "installers", zip_file["key"], zip_file["meta"], zip_file["name"]),
            })
        for patch in patch_items:
            if patch["dst"] != ver:
                continue
            files.append({
                "kind": "增量包",
                "os": "Windows 64 位",
                "type": f"增量补丁 {patch['src']} → {ver}",
                "desc": f"增量升级包：{patch['src']} → {ver}（仅含新增/变化文件）",
                "ver": ver,
                "src": patch["src"],
                **entry_for(public_base, "patches", patch["name"], patch["meta"]),
            })
        if not files and ver != version:
            continue
        if not date:
            meta = (setup_file or zip_file or {}).get("meta")
            if meta and meta.get("mtime"):
                date = datetime.datetime.fromtimestamp(
                    int(meta["mtime"]), datetime.timezone.utc).strftime("%Y-%m-%d")
        release = {
            "version": ver,
            "date": date,
            "status_zh": status[0],
            "status_en": status[1],
            "status_cls": status[2],
            "files": files,
            "notes": spec.get("groups") or [],
            "source": str(origin_spec.get("source") or ""),
            "source_note": str(origin_spec.get("note") or ""),
            "tag": str(origin_spec.get("tag") or ""),
        }
        releases.append(release)
        for item in files:
            all_files.append({
                "ver": ver,
                "status_zh": status[0],
                "status_en": status[1],
                "status_cls": status[2],
                **item,
            })

    if not any(r["version"] == version for r in releases):
        raise DownloadSiteError(f"服务器找不到当前版本 {version} 的任何安装产物")

    latest_installer = None
    latest_zip = None
    latest_patch = None
    setup_meta = installers.get(f"log_monitor-{version}-setup.exe")
    zip_meta = installers.get(f"log_monitor_{version}_win64.zip")
    if setup_meta:
        latest_installer = entry_for(public_base, "installers", f"log_monitor-{version}-setup.exe", setup_meta)
    if zip_meta:
        latest_zip = entry_for(public_base, "installers", f"log_monitor_{version}_win64.zip", zip_meta)
    if previous and f"{previous}__{version}.zip" in patches:
        latest_patch = entry_for(public_base, "patches", f"{previous}__{version}.zip", patches[f"{previous}__{version}.zip"])
    if latest_installer is None or latest_zip is None:
        raise DownloadSiteError(f"当前版本 {version} 缺少安装包或绿色便携 zip，无法生成下载页")

    history_items = []
    for release in releases:
        ver = release["version"]
        if ver == version:
            continue
        origin_spec = sources.get(ver) or {}
        file_sources = origin_spec.get("files") or {}
        installer_entry = next((item for item in release["files"] if item["kind"] == "安装包"), None)
        zip_entry = next((item for item in release["files"] if item["kind"] == "绿色包"), None)

        def source_label(kind: str, entry: dict | None):
            if not isinstance(entry, dict):
                return None
            return str(file_sources.get(entry["name"]) or origin_spec.get("source")
                       or "服务器已有（来源未归档）")

        history_items.append({
            "version": ver,
            "date": release["date"],
            "tag": release["tag"],
            "source": release["source"] or "服务器已有（来源未归档）",
            "source_note": release["source_note"],
            "sources": {
                "installer": source_label("installer", installer_entry),
                "portable_zip": source_label("portable_zip", zip_entry),
            },
            "installer": _latest_entry(installer_entry),
            "portable_zip": _latest_entry(zip_entry),
            "missing": dict(origin_spec.get("missing") or {}),
        })

    latest_payload = {
        "schema": 1,
        "version": version,
        "previous": previous,
        "generated_at": generated_at,
        "public_base": public_base,
        "feed_base_url": feed_base,
        "installer": latest_installer,
        "portable_zip": latest_zip,
        "patch": latest_patch,
        "history": history_items,
    }
    return {
        "version": version,
        "previous": previous,
        "generated_at": generated_at,
        "public_base": public_base,
        "feed_base_url": feed_base,
        "releases": releases,
        "all_files": all_files,
        "patches": patch_items,
        "latest": latest_payload,
        "history": history_items,
        "history_sources": sources,
    }


KIND_BY_GROUP = (
    ("修复", "修复", "kind-fix"),
    ("新增", "新增", "kind-new"),
    ("限制", "规范", "kind-spec"),
    ("规范", "规范", "kind-spec"),
    ("优化", "优化", "kind-opt"),
)


def group_kind(title: str):
    for keyword, label, css in KIND_BY_GROUP:
        if keyword in title:
            return label, css
    return "优化", "kind-opt"


def format_inline(text: str) -> str:
    escaped = html.escape(text)
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
    return escaped


def render_release_notes(notes: list) -> str:
    if not notes:
        return '<p class="muted">暂未归档该版本的详细变更说明。</p>'
    parts = []
    for group in notes:
        items = [item for item in group.get("items", []) if str(item).strip()]
        if not items:
            continue
        label, css = group_kind(str(group.get("title") or ""))
        rows = "".join(
            f'<tr><td class="chg-kind"><span class="kind-badge {css}">{html.escape(label)}</span></td>'
            f'<td><span class="chg-title">{format_inline(str(item))}</span></td></tr>'
            for item in items
        )
        parts.append(
            f'<h3>{html.escape(str(group.get("title") or "其他改动"))}</h3>'
            '<table><thead><tr><th class="chg-kind">类型</th><th>改动项说明</th></tr></thead>'
            f"<tbody>{rows}</tbody></table>"
        )
    return "\n".join(parts) or '<p class="muted">暂未归档该版本的详细变更说明。</p>'


PAGE_CSS = """
* { box-sizing: border-box; }
body { margin: 0; font-family: "Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC", "Segoe UI", system-ui, sans-serif; background: #f6f3fc; color: #1f2937; }
a { color: #5b3fa8; text-decoration: none; } a:hover { text-decoration: underline; }
code { background: #f3effa; color: #4c2f9a; padding: 1px 5px; border-radius: 4px; font-size: 12px; word-break: break-all; }
.sidebar { position: fixed; left: 0; top: 0; bottom: 0; width: 256px; background: #fff; border-right: 1px solid #e6ddf7; overflow-y: auto; z-index: 20; }
.brand { display: block; background: #6f4fc4; color: #fff; padding: 18px 18px 16px; }
.brand:hover { text-decoration: none; background: #5d3fb0; }
.brand-name { font-size: 17px; font-weight: 700; } .brand-sub { font-size: 12px; opacity: .92; margin-top: 4px; }
.brand-ver { display: inline-block; margin-top: 8px; background: rgba(255,255,255,.2); color: #fff; border-radius: 12px; padding: 2px 10px; font-size: 12px; }
.nav-search { position: sticky; top: 0; background: #fff; padding: 10px 14px 8px; border-bottom: 1px solid #f0eafb; z-index: 2; }
.nav-search input { width: 100%; padding: 7px 10px; border: 1px solid #c9b8ef; border-radius: 6px; font-size: 13px; background: #fdfcff; }
.nav-cat { font-size: 12px; font-weight: 700; color: #6b5b8f; padding: 12px 18px 4px; }
.nav-link { display: flex; justify-content: space-between; align-items: center; gap: 8px; padding: 7px 16px 7px 18px; font-size: 13px; color: #374151; }
.nav-link:hover { background: #f5f0fc; text-decoration: none; }
.nav-item { border-left: 3px solid transparent; }
.nav-item.active { border-left-color: #7c5cc4; background: #efe8fc; }
.nav-item.active .nav-link { color: #4c2f9a; font-weight: 700; }
.nav-pill { font-size: 11px; border-radius: 10px; padding: 1px 7px; font-weight: 400; white-space: nowrap; }
.np-cur { background: #dcfce7; color: #15803d; } .np-tag { background: #ede9fe; color: #6d28d9; } .np-base { background: #e2e8f0; color: #475569; }
.hidden-by-filter { display: none !important; }
.main-area { margin-left: 256px; padding: 22px 28px 44px; }
.content { max-width: 1120px; margin: 0 auto; }
.card { background: #fff; border-radius: 10px; padding: 22px 26px; margin-bottom: 20px; box-shadow: 0 1px 3px rgba(76, 47, 154, .09); }
h1 { font-size: 25px; margin: 0 0 10px; color: #1f1533; } h2 { font-size: 18px; margin: 0 0 12px; color: #1f1533; }
h3 { font-size: 14px; margin: 16px 0 8px; color: #3b2d5e; }
.h2-sub { font-weight: 400; color: #6b5b8f; font-size: 13px; } .muted { color: #5d5470; font-size: 13px; line-height: 1.7; }
.badge { display: inline-block; border-radius: 12px; padding: 3px 11px; font-size: 12px; font-weight: 600; vertical-align: middle; white-space: nowrap; }
.st-latest { background: #dcfce7; color: #15803d; } .st-hist { background: #e9e1fb; color: #4c2f9a; }
.st-tag { background: #ede9fe; color: #6d28d9; } .st-base { background: #e2e8f0; color: #475569; }
.tag-mini { display: inline-block; background: #f3effa; color: #5b3fa8; border-radius: 4px; padding: 1px 6px; font-size: 11px; margin-left: 4px; }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th, td { border-bottom: 1px solid #ece4f8; padding: 10px 9px; text-align: left; vertical-align: middle; word-break: break-word; }
th { background: #f7f4fd; color: #3b2d5e; font-weight: 600; font-size: 12px; } th small { font-weight: 400; color: #6b5b8f; }
tr:hover td { background: #faf7ff; }
.history-table th, .history-table td { vertical-align: top; }
.history-table code { word-break: normal; overflow-wrap: anywhere; }
.hero { background: linear-gradient(135deg, #ffffff 0%, #f1e9ff 100%); border: 1px solid #e0d2f7; border-top: 4px solid #7c5cc4; }
.hero-actions { display: flex; flex-wrap: wrap; gap: 12px; margin: 16px 0 10px; }
.btn-main { display: inline-block; background: #7c5cc4; color: #fff; font-weight: 700; font-size: 15px; padding: 11px 20px; border-radius: 7px; }
.btn-main:hover { background: #6746b3; color: #fff; text-decoration: none; }
.btn-sub { display: inline-block; background: #fff; color: #5b3fa8; font-weight: 600; font-size: 14px; padding: 10px 18px; border: 1px solid #7c5cc4; border-radius: 7px; }
.btn-sub:hover { background: #f4effc; text-decoration: none; }
.btn-dl-sm { display: inline-block; background: #7c5cc4; color: #fff; font-size: 12px; font-weight: 600; padding: 4px 11px; border-radius: 5px; white-space: nowrap; }
.btn-dl-sm:hover { background: #6746b3; color: #fff; text-decoration: none; }
.btn-ghost { display: inline-block; background: #fff; color: #5b3fa8; font-size: 12px; font-weight: 600; padding: 3px 10px; border: 1px solid #c9b8ef; border-radius: 5px; white-space: nowrap; }
.btn-ghost:hover { background: #f3edff; text-decoration: none; }
.btn-row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
.crumbs { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; margin-bottom: 14px; font-size: 13px; color: #6b5b8f; }
.sha-wrap { display: flex; align-items: center; gap: 6px; flex-wrap: nowrap; }
.sha-wrap code { font-size: 11px; background: transparent; padding: 0; }
.copy-btn { border: 1px solid #c9b8ef; background: #fff; color: #5b3fa8; font-size: 11px; border-radius: 4px; padding: 1px 6px; cursor: pointer; white-space: nowrap; }
.copy-btn.copied { background: #dcfce7; color: #15803d; border-color: #86efac; }
.hl-wrap { margin: 8px 0 4px; } .hl-pill { display: inline-block; background: #f4effc; color: #5b3fa8; border: 1px solid #d9c9f5; border-radius: 12px; padding: 3px 10px; font-size: 12px; margin: 2px 6px 2px 0; }
.kind-badge { display: inline-block; border-radius: 4px; padding: 2px 8px; font-size: 12px; font-weight: 600; white-space: nowrap; }
.kind-new { background: #e6f4ea; color: #137333; } .kind-opt { background: #e8f0fe; color: #1967d2; }
.kind-fix { background: #fef3e0; color: #b06000; } .kind-spec { background: #f3e8fd; color: #6b21a8; }
.chg-kind { white-space: nowrap; width: 64px; } .chg-title { font-weight: 600; } .chg-detail { color: #4b5563; font-size: 12px; margin-top: 3px; line-height: 1.6; }
.filter-bar { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-bottom: 14px; }
.filter-bar select, .filter-bar input { padding: 6px 10px; border: 1px solid #c9b8ef; border-radius: 6px; font-size: 13px; background: #fff; }
.pager { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }
.pager .pg-btn { background: #fff; border: 1px solid #c9b8ef; border-radius: 8px; padding: 10px 16px; font-weight: 600; color: #5b3fa8; }
.pager .pg-btn:hover { background: #f4effc; text-decoration: none; }
pre.code-block { background: #241b3a; color: #ede8f8; padding: 14px 16px; border-radius: 8px; overflow-x: auto; font-size: 13px; line-height: 1.6; }
.view-panel[hidden] { display: none !important; } footer { text-align: center; color: #7c7191; font-size: 12px; margin-top: 24px; }
@media (max-width: 900px) { .sidebar { position: static; width: auto; border-right: none; } .main-area { margin-left: 0; padding: 16px 12px 32px; } }
"""

PAGE_JS = r"""
(function () {
  var defaultView = document.body.getAttribute("data-default-view") || "overview";
  function isPanel(id) { var el = id ? document.getElementById(id) : null; return !!(el && el.classList.contains("view-panel")); }
  function filterNav(q) {
    var kw = (q || "").toLowerCase().replace(/\s+/g, "");
    var items = document.querySelectorAll(".nav-item-ver");
    for (var i = 0; i < items.length; i++) {
      var hay = (items[i].getAttribute("data-search") || "").toLowerCase();
      items[i].classList.toggle("hidden-by-filter", !!(kw && hay.indexOf(kw) === -1));
    }
    var groups = document.querySelectorAll("[data-nav-group]");
    for (var g = 0; g < groups.length; g++) {
      var n = groups[g].querySelectorAll(".nav-item-ver:not(.hidden-by-filter)").length;
      groups[g].classList.toggle("hidden-by-filter", !!(kw && n === 0));
    }
  }
  function applyRoute(scrollToTop) {
    var id = (location.hash || "").replace(/^#/, "");
    if (!isPanel(id)) { id = defaultView; }
    var box = document.getElementById("nav-filter");
    if (box && box.value) { box.value = ""; filterNav(""); }
    var panels = document.querySelectorAll(".view-panel");
    for (var i = 0; i < panels.length; i++) { panels[i].hidden = panels[i].id !== id; }
    var items = document.querySelectorAll(".nav-item-ver, .nav-item-top");
    for (var j = 0; j < items.length; j++) {
      var link = items[j].querySelector(".nav-link"), on = link && link.getAttribute("data-view") === id;
      items[j].classList.toggle("active", !!on);
      if (link) { if (on) { link.setAttribute("aria-current", "page"); } else { link.removeAttribute("aria-current"); } }
    }
    if (scrollToTop !== false) { window.scrollTo(0, 0); }
  }
  window.addEventListener("hashchange", function () { applyRoute(true); });
  window.addEventListener("popstate", function () { applyRoute(true); });
  var navBox = document.getElementById("nav-filter");
  if (navBox) { navBox.addEventListener("input", function () { filterNav(navBox.value); }); }
  function filterFiles() {
    var ver = (document.getElementById("ff-ver") || {}).value || "", kind = (document.getElementById("ff-kind") || {}).value || "";
    var kw = ((document.getElementById("ff-kw") || {}).value || "").toLowerCase();
    var rows = document.querySelectorAll("#all-files-body tr[data-ver]"), shown = 0;
    for (var i = 0; i < rows.length; i++) {
      var r = rows[i];
      var ok = (!ver || r.getAttribute("data-ver") === ver) && (!kind || r.getAttribute("data-kind") === kind) &&
        (!kw || (r.getAttribute("data-name") || "").toLowerCase().indexOf(kw) !== -1);
      r.style.display = ok ? "" : "none"; if (ok) { shown++; }
    }
    var cnt = document.getElementById("ff-count");
    if (cnt) { cnt.textContent = "显示 " + shown + " / " + rows.length + " 个文件"; }
  }
  ["ff-ver", "ff-kind", "ff-kw"].forEach(function (fid) {
    var el = document.getElementById(fid);
    if (el) { el.addEventListener("input", filterFiles); el.addEventListener("change", filterFiles); }
  });
  function copySha(txt, btn) {
    var ta = document.createElement("textarea");
    ta.value = txt; ta.style.position = "fixed"; ta.style.left = "-9999px";
    document.body.appendChild(ta); ta.focus(); ta.select();
    try {
      document.execCommand("copy"); btn.textContent = "已复制"; btn.classList.add("copied");
      setTimeout(function () { btn.textContent = "复制"; btn.classList.remove("copied"); }, 1500);
    } catch (e) { btn.textContent = "请手动复制"; }
    document.body.removeChild(ta);
  }
  document.addEventListener("click", function (ev) {
    var t = ev.target, copyBtn = t && t.closest ? t.closest(".copy-btn") : null;
    if (copyBtn) { copySha(copyBtn.getAttribute("data-copy") || "", copyBtn); return; }
    var link = t && t.closest ? t.closest("a[data-focus]") : null;
    if (!link) { return; }
    ev.preventDefault();
    var targetHash = link.getAttribute("href"), focusId = link.getAttribute("data-focus"), targetId = (targetHash || "").replace(/^#/, "");
    if (isPanel(targetId)) {
      history.pushState(null, "", targetHash); applyRoute(false);
      var el = document.getElementById(focusId);
      if (el) { el.scrollIntoView({ behavior: "smooth", block: "start" }); }
    }
  });
  applyRoute(false);
})();
"""


def sha_cell_html(sha: str) -> str:
    sha_esc = html.escape(sha, quote=True)
    return (
        f'<div class="sha-wrap" title="完整 SHA256：{sha_esc}"><code>{sha_esc[:16]}…</code>'
        f'<button type="button" class="copy-btn" data-copy="{sha_esc}">复制</button></div>'
    )


def render_sidebar(ctx: dict) -> str:
    version = html.escape(ctx["version"])
    items = []
    for rel in ctx["releases"]:
        ver = str(rel["version"])
        pill = '<span class="nav-pill np-cur">最新</span>' if rel["status_cls"] == "st-latest" else ""
        search = f"{ver} {rel['status_zh']} {rel['status_en']}"
        vid = f"v-{ver}"
        items.append(
            f'<div class="nav-item nav-item-ver" data-search="{html.escape(search, quote=True)}">'
            f'<a class="nav-link" href="#{html.escape(vid, quote=True)}" data-view="{html.escape(vid, quote=True)}">'
            f"<span>{html.escape(ver)}</span>{pill}</a></div>"
        )
    group = (
        f'<div data-nav-group="1"><div class="nav-cat">正式版本（{len(ctx["releases"])}）</div>{"".join(items)}</div>'
    )
    return f"""<aside class="sidebar" aria-label="版本导航">
  <a class="brand" href="#overview"><div class="brand-name">log_monitor</div>
    <div class="brand-sub">内网下载中心 · 版本日志与文件分发</div><span class="brand-ver">当前版本 {version}</span></a>
  <div class="nav-search"><input id="nav-filter" type="text" placeholder="筛选版本：如 1.0.7 / 1.0.7.5" autocomplete="off"></div>
  <div class="nav-cat">下载与总览</div>
  <div class="nav-item nav-item-top"><a class="nav-link" href="#overview" data-view="overview"><span>下载总览（版本状态）</span></a></div>
  <div class="nav-item nav-item-top"><a class="nav-link" href="#files" data-view="files"><span>全部文件下载表</span></a></div>
  <div class="nav-item nav-item-top"><a class="nav-link" href="#history" data-view="history"><span>历史版本归档（{len(ctx.get("history") or [])}）</span></a></div>
  {group}
  <div class="nav-cat">目录浏览</div>
  <div class="nav-item nav-item-top"><a class="nav-link" href="/installers/"><span>安装包目录 /installers/</span></a></div>
  <div class="nav-item nav-item-top"><a class="nav-link" href="/patches/"><span>增量包目录 /patches/</span></a></div>
  <div class="nav-cat">更新与帮助</div>
  <div class="nav-item nav-item-top"><a class="nav-link" href="#patches" data-view="patches"><span>增量更新与自动更新</span></a></div>
  <div class="nav-item nav-item-top"><a class="nav-link" href="#guide" data-view="guide"><span>SHA256 校验与安装指南</span></a></div>
</aside>"""


def render_overview_view(ctx: dict) -> str:
    version = ctx["version"]
    version_esc = html.escape(version)
    latest = ctx["latest"]
    current = next((r for r in ctx["releases"] if r["version"] == version), {})
    hero_by_kind = {f["kind"]: f for f in current.get("files", []) if f["kind"] in ("安装包", "绿色包")}
    buttons = []
    if "安装包" in hero_by_kind:
        rel_path = html.escape(hero_by_kind["安装包"]["rel"], quote=True)
        buttons.append(f'<a class="btn-main" href="/{rel_path}">Download log_monitor {version_esc}</a>')
    if "绿色包" in hero_by_kind:
        zip_path = html.escape(hero_by_kind["绿色包"]["rel"], quote=True)
        zip_sz = html.escape(hero_by_kind["绿色包"]["size_mb"])
        buttons.append(f'<a class="btn-sub" href="/{zip_path}">绿色便携版 zip（{zip_sz}）</a>')
    patch_line = ""
    patch = latest.get("patch")
    if isinstance(patch, dict):
        patch_line = (
            f' · 增量包：<a href="/{html.escape(patch["rel"], quote=True)}">'
            f'{html.escape(ctx["previous"])} → {version_esc}（{html.escape(patch["size_mb"])}）</a>'
        )
    active_rows = []
    find_rows = []
    for rel in ctx["releases"]:
        ver = html.escape(str(rel["version"]))
        date_esc = html.escape(str(rel.get("date") or ""))
        quick = "".join(
            f'<a class="btn-ghost" style="margin:2px 4px 2px 0" href="/{html.escape(f["rel"], quote=True)}">'
            f'{html.escape(f["kind"])}</a>'
            for f in rel["files"] if f["kind"] in ("安装包", "绿色包")
        ) or '<span class="muted">—</span>'
        active_rows.append(
            f'<tr><td><a href="#v-{ver}" style="font-weight:700">{ver}</a></td>'
            f'<td><span class="badge {rel["status_cls"]}">{html.escape(rel["status_zh"])} · {html.escape(rel["status_en"])}</span></td>'
            f'<td>{date_esc}</td><td>{quick}</td><td><a href="#v-{ver}">版本详情与文件 →</a></td></tr>'
        )
        find_rows.append(
            f'<tr><td><a href="#v-{ver}" style="font-weight:600">log_monitor {ver}</a></td>'
            f'<td>{date_esc}</td><td><div class="btn-row">'
            f'<a class="btn-dl-sm" href="#v-{ver}" data-focus="files-box-{ver}">Download</a>'
            f'<a class="btn-ghost" href="#v-{ver}" data-focus="notes-box-{ver}">Release notes</a></div></td></tr>'
        )
    port_label = urllib.parse.urlsplit(ctx["public_base"]).port or DEFAULT_PUBLIC_PORT
    history = ctx.get("history") or []
    history_file_count = sum(
        (1 if isinstance(item.get("installer"), dict) else 0) + (1 if isinstance(item.get("portable_zip"), dict) else 0)
        for item in history
    )
    latest_rows = []
    for key, label in (("installer", "安装包"), ("portable_zip", "绿色包"), ("patch", "增量包")):
        entry = latest.get(key)
        if not isinstance(entry, dict):
            continue
        href = "/" + html.escape(entry["rel"], quote=True)
        latest_rows.append(
            f'<tr><td>{label}</td>'
            f'<td><a href="{href}"><code>{html.escape(entry["name"])}</code></a></td>'
            f'<td>{sha_cell_html(entry["sha256"])}</td>'
            f'<td style="white-space:nowrap">{html.escape(entry["size_mb"])}</td>'
            f'<td><a class="btn-dl-sm" href="{href}">Download</a></td></tr>'
        )
    return f"""<section class="view-panel" id="overview">
  <div class="card hero"><h1>Download log_monitor {version_esc}</h1>
    <div class="muted">内网分发中心（端口 {port_label}）· 所有下载支持 HTTP Range 断点续传 · 左侧可快速定位任意历史版本的文件与日志</div>
    <div class="hero-actions">{"".join(buttons)}</div>
    <div class="muted">适用 Windows 10/11 64 位 · <a href="#guide">SHA256 校验与安装说明</a> · <a href="#v-{version_esc}" data-focus="notes-box-{version_esc}">阅读 {version_esc} Release notes</a>{patch_line} · 目录浏览：<a href="/installers/">/installers/</a> · <a href="/patches/">/patches/</a></div></div>
  <div class="card" id="current-files"><h2>当前版本文件 <span class="h2-sub">· log_monitor {version_esc} 安装包 / 绿色便携 zip / 增量包（大小与 SHA256 实测）</span></h2>
    <table><thead><tr><th style="width:12%">类型</th><th style="width:36%">文件名（点击直接下载）</th><th style="width:25%">SHA256</th><th style="width:13%">大小</th><th>下载</th></tr></thead>
      <tbody>{"".join(latest_rows)}</tbody></table>
    <p class="muted" style="margin:12px 0 0">完整文件表与筛选见 <a href="#files">全部文件下载表</a>；目录浏览：<a href="/installers/">/installers/</a> · <a href="/patches/">/patches/</a>；机读清单：<a href="/latest.json">latest.json</a>。</p></div>
  <div class="card"><h2>Active releases <span class="h2-sub">· 版本阶段与状态总览</span></h2>
    <table><thead><tr><th>Version<br><small>版本</small></th><th>Status<br><small>阶段状态</small></th><th>Release date<br><small>发布日期</small></th><th>Files<br><small>直接下载已有产物</small></th><th>More<br><small>版本详情</small></th></tr></thead>
      <tbody>{"".join(active_rows) or '<tr><td colspan="5">未配置版本清单</td></tr>'}</tbody></table></div>
  <div class="card" id="history-entry"><h2>历史版本归档 <span class="h2-sub">· 共 {len(history)} 个历史版本 / {history_file_count} 个文件（原始产物与按 tag 重编分开标注）</span></h2>
    <p class="muted" style="margin-top:0">按版本号列出日期、安装包与绿色包的大小、SHA256、来源标注及下载链接；来源标注如实区分「原始产物（服务器已有 / 本地留存）」与「按 tag 重编，非原始发布产物」。所有 SHA256 均由服务器落盘文件重新计算并与本地副本核对。</p>
    <div class="btn-row"><a class="btn-main" href="#history">查看历史版本列表</a><a class="btn-ghost" href="#files">全部文件下载表</a><a class="btn-ghost" href="/latest.json">latest.json（含 history 数组）</a></div></div>
  <div class="card"><h2>Looking for a specific release? <span class="h2-sub">· 按版本号查找</span></h2>
    <p class="muted" style="margin-top:0">点击 <b>Download</b> 直达该版本文件下载表；点击 <b>Release notes</b> 直达该版本变更日志。也可将链接（如 <code>#v-{version_esc}</code>）直接收藏或发给同事。</p>
    <table><thead><tr><th style="width:38%">Release version<br><small>版本号</small></th><th style="width:18%">Release date<br><small>发布日期</small></th><th>Click for more<br><small>下载与版本日志</small></th></tr></thead>
      <tbody>{"".join(find_rows)}</tbody></table></div>
</section>"""


def render_files_view(ctx: dict) -> str:
    rows = []
    options = []
    seeing = set()
    for item in ctx["all_files"]:
        ver = str(item["ver"])
        if ver not in seeing:
            seeing.add(ver)
            options.append(f'<option value="{html.escape(ver, quote=True)}">{html.escape(ver)}</option>')
        href = "/" + html.escape(str(item["rel"]), quote=True)
        ver_q = html.escape(ver, quote=True)
        kind_q = html.escape(str(item["kind"]), quote=True)
        name_q = html.escape(str(item["name"]), quote=True)
        rows.append(
            f'<tr data-ver="{ver_q}" data-kind="{kind_q}" data-name="{name_q}">'
            f'<td><a href="#v-{ver_q}" style="font-weight:700">{html.escape(ver)}</a>'
            f'<br><span class="badge {item["status_cls"]}" style="font-size:11px;padding:1px 7px">{html.escape(item["status_zh"])}</span></td>'
            f'<td>{html.escape(str(item["kind"]))}<br><small class="muted">{html.escape(str(item["os"]))}</small></td>'
            f'<td><a href="{href}"><code>{name_q}</code></a><br><small class="muted">{html.escape(str(item["desc"]))}</small></td>'
            f'<td>{sha_cell_html(str(item["sha256"]))}</td><td style="white-space:nowrap">{html.escape(str(item["size_mb"]))}</td>'
            f'<td><a class="btn-dl-sm" href="{href}">Download</a></td></tr>'
        )
    total = len(rows)
    return f"""<section class="view-panel" id="files" hidden>
  <div class="card"><h2>全部版本文件下载表 <span class="h2-sub">· Files（共 {total} 个真实内网文件）</span></h2>
    <p class="muted" style="margin-top:0">只列出服务器磁盘真实存在的安装包、绿色便携包与增量包；点击 SHA256 旁「复制」获取完整 64 位校验值。想查看某版本的完整日志与说明，点左侧版本号即可。</p>
    <div class="filter-bar"><label>版本 <select id="ff-ver"><option value="">全部版本</option>{"".join(options)}</select></label>
      <label>文件类型 <select id="ff-kind"><option value="">全部类型</option><option value="安装包">安装包 setup.exe</option><option value="绿色包">绿色便携 zip</option><option value="增量包">增量包 patches zip</option></select></label>
      <input id="ff-kw" type="text" placeholder="输入文件名关键字筛选…" style="min-width:220px"><span class="muted" id="ff-count">显示 {total} / {total} 个文件</span></div>
    <table><thead><tr><th style="width:12%">版本</th><th style="width:14%">类型 / 平台</th><th style="width:34%">文件名与说明</th><th style="width:20%">SHA256</th><th style="width:11%">大小</th><th style="width:9%">下载</th></tr></thead>
      <tbody id="all-files-body">{"".join(rows)}</tbody></table></div>
</section>"""


def render_history_view(ctx: dict) -> str:
    history = ctx.get("history") or []
    rows = []
    for item in history:
        ver = str(item["version"])
        ver_q = html.escape(ver, quote=True)
        date_esc = html.escape(str(item.get("date") or ""))
        tag = str(item.get("tag") or "")
        tag_html = f'<br><small class="muted">tag <code>{html.escape(tag)}</code></small>' if tag else ""
        note = str(item.get("source_note") or "")
        for idx, (key, kind_label) in enumerate((("installer", "安装包"), ("portable_zip", "绿色包"))):
            entry = item.get(key)
            if isinstance(entry, dict):
                href = "/" + html.escape(str(entry["rel"]), quote=True)
                file_cell = (
                    f'<div class="btn-row"><a href="{href}"><code>{html.escape(str(entry["name"]))}</code></a>'
                    f'<a class="btn-dl-sm" href="{href}">Download</a></div>'
                )
                size_cell = html.escape(str(entry["size_mb"]))
                sha_cell = sha_cell_html(str(entry["sha256"]))
                source_label = str((item.get("sources") or {}).get(key) or item.get("source") or "")
            else:
                reason = str((item.get("missing") or {}).get(key) or "该版本未提供此产物")
                file_cell = f'<span class="muted">{html.escape(reason)}</span>'
                size_cell = '<span class="muted">—</span>'
                sha_cell = '<span class="muted">—</span>'
                source_label = reason
            source_html = f'<span>{html.escape(source_label)}</span>'
            if idx == 0 and note:
                source_html += f'<br><small class="muted">{html.escape(note)}</small>'
            prefix = ""
            if idx == 0:
                prefix = (
                    f'<td rowspan="2"><a href="#v-{ver_q}" style="font-weight:700">{html.escape(ver)}</a>'
                    f'<br><span class="badge st-hist">历史正式版</span>{tag_html}</td>'
                    f'<td rowspan="2" style="white-space:nowrap">{date_esc}</td>'
                )
            rows.append(
                f'<tr data-history-ver="{ver_q}">{prefix}<td>{kind_label}</td>'
                f'<td>{file_cell}</td><td style="white-space:nowrap">{size_cell}</td>'
                f'<td>{sha_cell}</td><td>{source_html}</td></tr>'
            )
    body = "".join(rows) or '<tr><td colspan="7">暂无历史版本产物</td></tr>'
    return f"""<section class="view-panel" id="history" hidden>
  <div class="card"><h2>历史版本归档 <span class="h2-sub">· History（共 {len(history)} 个历史版本，按版本号倒序）</span></h2>
    <p class="muted" style="margin-top:0">版本号、发布日期、安装包 / 绿色包大小与 SHA256、来源标注、下载链接均来自服务器落盘实测；「按 tag 重编，非原始发布产物」已如实标注，缺失项直接写明原因。历史版本归档在服务器 <code>installers/&lt;版本号&gt;/</code>（既有原始产物仍保留在 <code>installers/</code> 顶层）。</p>
    <table class="history-table"><thead><tr><th style="width:12%">版本号<br><small>Version</small></th><th style="width:10%">日期</th><th style="width:7%">类型</th><th style="width:24%">文件与下载链接</th><th style="width:9%">大小</th><th style="width:18%">SHA256</th><th style="width:20%">来源标注</th></tr></thead>
      <tbody>{body}</tbody></table>
    <p class="muted" style="margin:12px 0 0">机读清单 <a href="/latest.json">latest.json</a> 的 <code>history</code> 数组逐项提供同样的版本号/日期/来源/安装包/绿色包/缺失原因；目录浏览：<a href="/installers/">/installers/</a> · <a href="/patches/">/patches/</a>。</p></div>
</section>"""


def _version_files_table_html(files: list) -> str:
    if not files:
        return '<p class="muted">该节点暂未提供文件下载。</p>'
    rows = []
    for item in files:
        href = "/" + html.escape(str(item["rel"]), quote=True)
        name_q = html.escape(str(item["name"]), quote=True)
        rows.append(
            f'<tr><td><a href="{href}"><code>{name_q}</code></a></td><td>{html.escape(str(item["os"]))}</td>'
            f'<td>{html.escape(str(item["type"]))}<br><small class="muted">{html.escape(str(item["desc"]))}</small></td>'
            f'<td>{sha_cell_html(str(item["sha256"]))}</td><td style="white-space:nowrap">{html.escape(str(item["size_mb"]))}</td>'
            f'<td><a class="btn-dl-sm" href="{href}">Download</a></td></tr>'
        )
    return (
        '<table><thead><tr><th style="width:26%">Version<br><small>文件名（点击直接下载）</small></th>'
        '<th style="width:11%">OS<br><small>平台</small></th><th style="width:20%">Description<br><small>说明</small></th>'
        '<th style="width:21%">SHA256</th><th style="width:11%">Size<br><small>大小</small></th><th>Download</th>'
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table>"
    )


def _version_section_html(rel: dict, idx: int, releases: list, ctx: dict) -> str:
    total = len(releases)
    ver = str(rel["version"])
    ver_esc = html.escape(ver)
    date_esc = html.escape(str(rel.get("date") or ""))
    newer = releases[idx - 1] if idx > 0 else None
    older = releases[idx + 1] if idx + 1 < total else None
    files = rel["files"]
    left_pg = (
        f'<a class="pg-btn" href="#v-{html.escape(str(newer["version"]), quote=True)}">← 较新版本：{html.escape(str(newer["version"]))}</a>'
        if newer else "<span></span>"
    )
    right_pg = (
        f'<a class="pg-btn" href="#v-{html.escape(str(older["version"]), quote=True)}">更早版本：{html.escape(str(older["version"]))} →</a>'
        if older else "<span></span>"
    )
    notes_body = render_release_notes(rel.get("notes") or [])
    source_line = ""
    if rel.get("source"):
        source_line = f'<div class="muted" style="margin-top:6px">来源标注：{html.escape(str(rel["source"]))}'
        if rel.get("source_note"):
            source_line += f' · {html.escape(str(rel["source_note"]))}'
        source_line += "</div>"
    return f"""<section class="view-panel" id="v-{ver_esc}" hidden>
  <div class="crumbs"><div><a href="#overview">← 返回下载总览</a> · <a href="#files">全部文件下载表</a> · <a href="/">站点首页</a></div>
    <div>机读清单：<a href="/latest.json">latest.json</a> · 目录浏览：<a href="/installers/">/installers/</a> · <a href="/patches/">/patches/</a></div></div>
  <div class="card"><h1>log_monitor {ver_esc} <span class="badge {rel["status_cls"]}">{html.escape(rel["status_zh"])} · {html.escape(rel["status_en"])}</span></h1>
    <div class="muted">发布日期：{date_esc} · 版本号：<code>{ver_esc}</code> · 所属基线：{html.escape(ctx["previous"]) if ver == ctx["version"] else "—"}</div>{source_line}
    <div style="margin-top:14px" class="btn-row"><a class="btn-ghost" href="#v-{ver_esc}" data-focus="files-box-{ver_esc}">↓ 文件下载 Files</a>
      <a class="btn-ghost" href="#v-{ver_esc}" data-focus="notes-box-{ver_esc}">↓ 变更日志 Release notes</a>
      <a class="btn-ghost" href="/latest.json">latest.json</a>
      <a class="btn-ghost" href="/installers/">安装包目录</a></div></div>
  <div class="card" id="files-box-{ver_esc}"><h2>Files <span class="h2-sub">· 版本文件下载（{len(files)} 个文件）</span></h2>{_version_files_table_html(files)}</div>
  <div class="card" id="notes-box-{ver_esc}"><h2>Release notes <span class="h2-sub">· 版本变更日志（log_monitor {ver_esc}）</span></h2>{notes_body}</div>
  <div class="card pager">{left_pg}<div class="muted">第 {idx + 1} / {total} 个版本 · <a href="#overview">返回版本列表</a></div>{right_pg}</div>
</section>"""


def render_version_views(ctx: dict) -> str:
    return "\n".join(
        _version_section_html(rel, idx, ctx["releases"], ctx)
        for idx, rel in enumerate(ctx["releases"])
    )


def render_patches_view(ctx: dict) -> str:
    version = html.escape(ctx["version"])
    known_versions = {str(r["version"]) for r in ctx["releases"]}
    rows = []
    for patch in sorted(ctx["patches"], key=lambda p: (version_key(p["dst"]), version_key(p["src"])), reverse=True):
        href = "/patches/" + html.escape(patch["name"], quote=True)
        dst = html.escape(patch["dst"])
        notes = (
            f'<a href="#v-{dst}">查看 {dst} 变更说明</a>'
            if patch["dst"] in known_versions else '<span class="muted">暂未归档</span>'
        )
        size_text = mb(int(patch["meta"]["size"]))
        entry = entry_for(ctx["public_base"], "patches", patch["name"], patch["meta"])
        rows.append(
            f'<tr><td><code>{html.escape(patch["name"])}</code></td>'
            f'<td style="white-space:nowrap">{html.escape(size_text)}</td>'
            f'<td>{sha_cell_html(entry["sha256"])}</td>'
            f'<td>{notes}</td><td><a class="btn-dl-sm" href="{href}">Download</a></td></tr>'
        )
    latest = ctx["latest"]
    patch = latest.get("patch")
    latest_line = (
        f'<a href="/{html.escape(patch["rel"], quote=True)}">{html.escape(ctx["previous"])} → {version}（{html.escape(patch["size_mb"])}）</a>'
        if isinstance(patch, dict) else "暂无"
    )
    feed_base = html.escape(ctx["feed_base_url"])
    return f"""<section class="view-panel" id="patches" hidden>
  <div class="card" id="patch-table"><h2>增量更新包（patches） <span class="h2-sub">· 基线 {html.escape(ctx["previous"])} → {version}</span></h2>
    <p class="muted">最新补丁：{latest_line} · 目录浏览：<a href="/patches/">/patches/</a>。历史早期版本没有增量包，请直接在左侧选择该版本下载完整包。</p>
    <table><thead><tr><th>更新包文件</th><th style="width:12%">大小</th><th style="width:21%">SHA256</th><th style="width:22%">变更说明</th><th style="width:12%">下载</th></tr></thead>
      <tbody>{"".join(rows) or '<tr><td colspan="5">暂无补丁文件</td></tr>'}</tbody></table></div>
  <div class="card"><h2>客户端应用内增量更新（自动更新源）</h2>
    <p class="muted">客户端默认更新源为 <code>feed_base_url = {feed_base}</code>（用户态 nginx 只读站点，与自动更新源共用 8082），启动后自动检测新版本并按清单只下载变化文件。<br>
    当前 feed 清单：<a href="/feed/manifest.json">/feed/manifest.json</a> · 变更清单：<a href="/feed/changes_{version}.json">/feed/changes_{version}.json</a> · 历史版本索引：<a href="/feed/releases.json">/feed/releases.json</a><br>
    版本文件树：<code>/releases/{version}/&lt;path&gt;</code> · 最新入口：<a href="/installers/latest/setup.exe">/installers/latest/setup.exe</a> · <a href="/installers/latest/log_monitor_win64.zip">/installers/latest/log_monitor_win64.zip</a></p></div>
</section>"""


def render_guide_view(ctx: dict) -> str:
    version = html.escape(ctx["version"])
    setup_name = f"log_monitor-{ctx['version']}-setup.exe"
    return f"""<section class="view-panel" id="guide" hidden>
  <div class="card"><h2>下载后如何校验 SHA256</h2>
    <p class="muted">在 Files 下载表点击「复制」按钮拿到完整 64 位 SHA256，然后在 Windows PowerShell 中执行（把路径换成你下载的文件）：</p>
    <pre class="code-block">Get-FileHash "C:\\Users\\你的用户名\\Downloads\\{html.escape(setup_name)}" -Algorithm SHA256</pre>
    <p class="muted">把输出中的 <code>Hash</code> 与 Files 表里的完整 SHA256 比对（大小写不敏感），完全一致即说明文件下载完整、未被改动。机读清单 <a href="/latest.json">/latest.json</a> 也提供同样的 size 与 sha256 字段。</p></div>
  <div class="card"><h2>三种下载产物怎么选</h2>
    <table><thead><tr><th style="width:22%">文件类型</th><th>适用场景与使用方式</th></tr></thead><tbody>
        <tr><td><b>安装包（setup.exe）</b></td><td>日常测试主力推荐。双击安装到 <code>%LOCALAPPDATA%\\Programs\\log_monitor</code>，后续支持应用内自动增量更新（8082 源）。</td></tr>
        <tr><td><b>绿色便携版（win64 zip）</b></td><td>不想安装、或需要同时保留多个历史版本并排对比时使用。解压到任意可写目录直接运行，保留 <code>tools/</code> 目录，同样支持在线增量更新。</td></tr>
        <tr><td><b>增量包（patches zip）</b></td><td>旧版本手动升级用：<code>patches/&lt;源版本&gt;__&lt;目标版本&gt;.zip</code> 只含新增/变化文件，由客户端按 <code>changes_&lt;version&gt;.json</code> 清单应用。</td></tr>
      </tbody></table>
    <p class="muted">服务边界：本站由用户态 nginx（属主 xuanbin）提供只读静态服务，支持断点续传与 Range；目录浏览：<a href="/installers/">/installers/</a>（安装包与版本文件页）、<a href="/patches/">/patches/</a>（增量包原始目录列表）；当前版本 {version}。</p></div>
</section>"""


def build_page(ctx: dict, default_view: str, title: str) -> str:
    version = str(ctx["version"])
    ver_esc = html.escape(version)
    gen_esc = html.escape(str(ctx["generated_at"]))
    public_base = html.escape(ctx["public_base"])
    if default_view == "files":
        sub_note = (
            "当前在 <b>/installers/</b> 文件下载视图（默认展示全部版本文件表），"
            "点左侧任意版本可立即切换查看该版本文件与日志。"
        )
    else:
        sub_note = (
            f'支持 Range 断点续传 · 安装包下载页：<a href="/installers/">{public_base}/installers/</a>'
            ' · 机读清单：<a href="/latest.json">latest.json</a>'
            ' · 目录浏览：<a href="/patches/">/patches/</a>'
        )
    sections = [
        render_overview_view(ctx),
        render_files_view(ctx),
        render_history_view(ctx),
        render_version_views(ctx),
        render_patches_view(ctx),
        render_guide_view(ctx),
    ]
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title><style>{PAGE_CSS}</style></head>
<body data-default-view="{default_view}">
{render_sidebar(ctx)}
<div class="main-area"><div class="content"><div class="muted" style="margin-bottom:14px">{sub_note} · 生成时间（UTC）：{gen_esc}</div>
    {"".join(sections)}
    <footer>log_monitor 内网分发中心 · 当前版本 {ver_esc} · 左栏导航 + 版本详情与版本日志分离呈现</footer></div></div>
<noscript><style>.view-panel[hidden] {{ display: block !important; }} .sidebar {{ display: none; }} .main-area {{ margin-left: 0; }}</style></noscript>
<script>{PAGE_JS}</script>
</body>
</html>
"""


def render_outputs(ctx: dict) -> dict:
    version = str(ctx["version"])
    return {
        "index.html": build_page(ctx, "overview", f"log_monitor {version} · 下载与版本日志"),
        "installers_index.html": build_page(ctx, "files", "log_monitor 安装包与版本文件下载中心"),
        "installers_site/index.html": build_page(ctx, "files", "log_monitor 安装包与版本文件下载中心"),
        "latest.json": json.dumps(ctx["latest"], ensure_ascii=False, indent=2) + "\n",
    }


def write_outputs(output_dir: Path, outputs: dict) -> None:
    for rel, content in outputs.items():
        atomic_write(output_dir / rel, content)


def build_tar_gz(files: dict) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for rel, content in files.items():
            data = content.encode("utf-8")
            info = tarfile.TarInfo(name=rel)
            info.size = len(data)
            info.mtime = int(time.time())
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def upload_site(args: argparse.Namespace, outputs: dict) -> None:
    nonce = time.strftime("%Y%m%d%H%M%S")
    incoming = f"{args.root}/temp/site_incoming.{nonce}"
    payload = build_tar_gz(outputs)
    completed = run_remote(args, f"mkdir -p {shlex.quote(incoming)} && tar -xzf - -C {shlex.quote(incoming)}",
                           stdin_bytes=payload)
    if completed.returncode != 0:
        raise DownloadSiteError(f"上传站点文件失败：{decode(completed.stderr)}")
    root = shlex.quote(args.root)
    inc = shlex.quote(incoming)
    command = (
        f"mkdir -p {root}/site/installers_site && "
        f"mv {inc}/index.html {root}/site/index.html && "
        f"mv {inc}/installers_index.html {root}/site/installers_index.html && "
        f"mv {inc}/installers_site/index.html {root}/site/installers_site/index.html && "
        f"mv {inc}/latest.json {root}/site/latest.json && "
        f"rm -rf {inc}"
    )
    completed = run_remote(args, command)
    if completed.returncode != 0:
        raise DownloadSiteError(f"落盘站点文件失败：{decode(completed.stderr)}")
    print(f"[site] 已原子更新服务器 {args.root}/site/（index.html / latest.json / installers_site/index.html）")


def http_fetch(url: str, timeout: float = 60.0, headers: dict | None = None) -> dict:
    request = urllib.request.Request(url, headers=headers or {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            body = response.read()
            return {
                "status": response.status,
                "content_type": response.headers.get("Content-Type", ""),
                "content_length": response.headers.get("Content-Length", ""),
                "body": body,
            }
    except urllib.error.HTTPError as exc:
        return {
            "status": exc.code,
            "content_type": exc.headers.get("Content-Type", "") if exc.headers else "",
            "content_length": exc.headers.get("Content-Length", "") if exc.headers else "",
            "body": exc.read(),
        }


def http_digest(url: str, timeout: float = 300.0) -> dict:
    request = urllib.request.Request(url, headers={"Accept-Encoding": "identity"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            digest = hashlib.sha256()
            total = 0
            for chunk in iter(lambda: response.read(1024 * 1024), b""):
                digest.update(chunk)
                total += len(chunk)
            return {
                "status": response.status,
                "content_type": response.headers.get("Content-Type", ""),
                "content_length": response.headers.get("Content-Length", ""),
                "size": total,
                "sha256": digest.hexdigest(),
            }
    except urllib.error.HTTPError as exc:
        return {"status": exc.code, "size": 0, "sha256": "", "content_length": "", "content_type": ""}


def extract_links(base_url: str, page_url: str, body_text: str) -> list[str]:
    links = []
    for raw in HREF_RE.findall(body_text):
        href = html.unescape(raw)
        if href.startswith("#") or href.startswith("mailto:") or href.startswith("javascript:"):
            continue
        absolute = urllib.parse.urljoin(page_url, href)
        parsed = urllib.parse.urlsplit(absolute)
        base = urllib.parse.urlsplit(base_url)
        if parsed.scheme not in ("http", "https") or parsed.netloc != base.netloc:
            continue
        clean = urllib.parse.urlunsplit(("", "", parsed.path or "/", "", ""))
        if clean not in links:
            links.append(clean)
    return links


def verify_http(base_url: str, ctx: dict, local: dict, evidence_dir: Path | None,
                history_local: dict | None = None) -> dict:
    """全链路 HTTP 校验：主页/清单/所有下载/目录浏览/页面展示值与本地、服务器、latest.json 一致。"""
    base_url = base_url.rstrip("/")
    local_expected = {
        f"installers/{local['installer']['name']}": (local["installer"]["size"], local["installer"]["sha256"]),
        f"installers/{local['portable_zip']['name']}": (local["portable_zip"]["size"], local["portable_zip"]["sha256"]),
    }
    for name, item in local["patches"].items():
        local_expected[f"patches/{name}"] = (item["size"], item["sha256"])
    for rel, item in (history_local or {}).items():
        local_expected[rel] = (int(item["size"]), str(item["sha256"]))
    page_url = f"{base_url}/"
    home = http_fetch(f"{base_url}/")
    checks = []
    errors = []
    home_html = home["body"].decode("utf-8", errors="replace")
    if home["status"] != 200 or "text/html" not in home["content_type"] or "utf-8" not in home["content_type"].lower():
        errors.append(f"主页状态/编码异常：status={home['status']} content-type={home['content_type']}")
    latest_resp = http_fetch(f"{base_url}/latest.json")
    latest_remote = None
    if latest_resp["status"] != 200:
        errors.append(f"latest.json 状态异常：{latest_resp['status']}")
    else:
        try:
            latest_remote = json.loads(latest_resp["body"].decode("utf-8"))
        except ValueError as exc:
            errors.append(f"latest.json 不是合法 JSON：{exc}")
    if latest_remote is not None and latest_remote != ctx["latest"]:
        errors.append("latest.json 内容与本次生成值不一致")
    installers_page = http_fetch(f"{base_url}/installers/")
    patches_page = http_fetch(f"{base_url}/patches/")
    for label, resp in (("/installers/", installers_page), ("/patches/", patches_page)):
        if resp["status"] != 200 or "text/html" not in resp["content_type"]:
            errors.append(f"目录页 {label} 状态异常：status={resp['status']} content-type={resp['content_type']}")
    installers_html = installers_page["body"].decode("utf-8", errors="replace")
    patches_html = patches_page["body"].decode("utf-8", errors="replace")

    expected_files = {}
    for item in ctx["all_files"]:
        expected_files["/" + str(item["rel"])] = {
            "size": int(item["size"]),
            "sha256": str(item["sha256"]),
            "size_mb": str(item["size_mb"]),
            "name": str(item["name"]),
        }
    latest_aliases = {
        "/installers/latest/setup.exe": ctx["latest"].get("installer"),
        "/installers/latest/log_monitor_win64.zip": ctx["latest"].get("portable_zip"),
    }
    for alias, entry in latest_aliases.items():
        if isinstance(entry, dict):
            expected_files[alias] = {
                "size": int(entry["size"]),
                "sha256": str(entry["sha256"]),
                "size_mb": str(entry["size_mb"]),
                "name": str(entry["name"]),
            }
    latest_entries = {}
    for key in ("installer", "portable_zip", "patch"):
        entry = ctx["latest"].get(key)
        if isinstance(entry, dict):
            latest_entries["/" + str(entry["rel"])] = entry
    history_entries = {}
    for item in ctx["latest"].get("history") or []:
        for key in ("installer", "portable_zip"):
            entry = item.get(key)
            if isinstance(entry, dict):
                history_entries["/" + str(entry["rel"])] = entry

    all_links = []
    for page, text in ((page_url, home_html), (f"{base_url}/installers/", installers_html),
                       (f"{base_url}/patches/", patches_html)):
        for link in extract_links(base_url, page, text):
            if link not in all_links:
                all_links.append(link)

    tested = {}
    for link in all_links:
        url = f"{base_url}{link}"
        expected = expected_files.get(link)
        if expected:
            digest = http_digest(url)
            ok = (digest["status"] == 200 and digest["size"] == expected["size"]
                  and digest["sha256"] == expected["sha256"])
            record = {
                "rel": link.lstrip("/"),
                "url": url,
                "status": digest["status"],
                "downloaded_size": digest["size"],
                "downloaded_sha256": digest["sha256"],
                "expected_size": expected["size"],
                "expected_sha256": expected["sha256"],
                "expected_size_mb": expected["size_mb"],
                "in_latest_json": link in latest_entries,
                "in_latest_history": link in history_entries,
                "ok": ok,
            }
            if not ok:
                errors.append(f"文件 HTTP 校验失败 {link}: status={digest['status']} size={digest['size']} sha={digest['sha256']}")
            local_pair = local_expected.get(link.lstrip("/"))
            if local_pair is not None:
                record["local_size"] = local_pair[0]
                record["local_sha256"] = local_pair[1]
                if (local_pair[0], local_pair[1]) != (expected["size"], expected["sha256"]):
                    errors.append(f"本地文件与服务器/页面值不一致 {link}")
            page_text = home_html + installers_html
            record["page_sha_present"] = f'data-copy="{expected["sha256"]}"' in page_text
            record["page_size_present"] = expected["size_mb"] in page_text
            record["page_link_present"] = f'href="{link}"' in page_text
            if not (record["page_sha_present"] and record["page_size_present"] and record["page_link_present"]):
                errors.append(f"页面展示值与真实文件不一致 {link}")
            if link in latest_entries:
                entry = latest_entries[link]
                record["latest_json_size"] = entry["size"]
                record["latest_json_sha256"] = entry["sha256"]
                record["latest_json_url"] = entry["url"]
                if entry["size"] != expected["size"] or entry["sha256"] != expected["sha256"]:
                    errors.append(f"latest.json 与文件真实值不一致 {link}")
                if entry["url"] != url:
                    errors.append(f"latest.json URL 与实测地址不一致 {link}: {entry['url']}")
            if link in history_entries:
                entry = history_entries[link]
                record["latest_history_size"] = entry["size"]
                record["latest_history_sha256"] = entry["sha256"]
                record["latest_history_url"] = entry["url"]
                if entry["size"] != expected["size"] or entry["sha256"] != expected["sha256"]:
                    errors.append(f"latest.json.history 与文件真实值不一致 {link}")
                if entry["url"] != url:
                    errors.append(f"latest.json.history URL 与实测地址不一致 {link}: {entry['url']}")
            tested[link] = record
            checks.append(record)
        else:
            resp = http_fetch(url)
            ok = resp["status"] == 200
            if not ok:
                errors.append(f"页面链接 HTTP 校验失败 {link}: status={resp['status']}")
            checks.append({"url": url, "status": resp["status"], "content_type": resp["content_type"], "ok": ok})

    # 当前版本四项（安装包/绿色 zip/主基线增量包）必须同时满足：本地重算、服务器文件、
    # latest.json、页面展示、HTTP 下载全部一致。
    for key in ("installer", "portable_zip", "patch"):
        entry = ctx["latest"].get(key)
        if not isinstance(entry, dict):
            if key in ("installer", "portable_zip"):
                errors.append(f"latest.json 缺少 {key}")
            continue
        link = "/" + str(entry["rel"])
        record = tested.get(link)
        if record is None:
            errors.append(f"latest.json 指向的文件未出现在页面下载链接中：{link}")
            continue
        if key in ("installer", "portable_zip"):
            local_pair = local_expected.get(str(entry["rel"]))
            if local_pair is None or local_pair != (entry["size"], entry["sha256"]):
                errors.append(f"latest.json.{key} 与本地文件重算值不一致：{entry['rel']}")
        elif str(entry["rel"]) == f"patches/{ctx['previous']}__{ctx['version']}.zip" and entry["rel"] in local_expected:
            if local_expected[entry["rel"]] != (entry["size"], entry["sha256"]):
                errors.append(f"latest.json.patch 与本地增量包不一致：{entry['rel']}")

    # 历史版本数组：每个可下载文件都必须出现在页面链接与实测记录中，哈希与 URL 一致。
    for item in ctx["latest"].get("history") or []:
        ver = str(item.get("version"))
        if item.get("source") and html.escape(str(item["source"])) not in home_html:
            errors.append(f"页面未展示历史版本 {ver} 的来源标注")
        for key in ("installer", "portable_zip"):
            entry = item.get(key)
            if not isinstance(entry, dict):
                continue
            link = "/" + str(entry["rel"])
            record = tested.get(link)
            if record is None:
                errors.append(f"latest.json.history 指向的文件未出现在页面下载链接中：{link}")
                continue
            local_pair = local_expected.get(str(entry["rel"]))
            if local_pair is None or local_pair != (entry["size"], entry["sha256"]):
                errors.append(f"latest.json.history.{ver}.{key} 与本地文件重算值不一致：{entry['rel']}")

    # 目录浏览：/installers/<版本>/ 等子目录 autoindex 必须可用（nginx autoindex）。
    dir_checks = []
    browse_dirs = {"/installers/", "/patches/"}
    for item in ctx["all_files"]:
        rel = str(item.get("rel") or "")
        parts = rel.split("/")
        if len(parts) >= 3 and parts[0] == "installers":
            browse_dirs.add(f"/installers/{parts[1]}/")
    browse_dirs.add("/installers/latest/")
    for path in sorted(browse_dirs):
        resp = http_fetch(f"{base_url}{path}")
        ok = resp["status"] == 200 and "text/html" in resp["content_type"]
        dir_checks.append({
            "path": path, "url": f"{base_url}{path}", "status": resp["status"],
            "content_type": resp["content_type"], "ok": ok,
        })
        if not ok:
            errors.append(f"目录浏览异常 {path}: status={resp['status']} content-type={resp['content_type']}")

    range_check = None
    installer = ctx["latest"].get("installer")
    if isinstance(installer, dict):
        range_resp = http_fetch(installer["url"], headers={"Range": "bytes=0-99"})
        range_check = {
            "url": installer["url"],
            "status": range_resp["status"],
            "bytes": len(range_resp["body"]),
            "ok": range_resp["status"] == 206 and len(range_resp["body"]) == 100,
        }
        if not range_check["ok"]:
            errors.append(f"Range 请求异常：status={range_resp['status']} bytes={len(range_resp['body'])}")

    if evidence_dir is not None:
        evidence_dir.mkdir(parents=True, exist_ok=True)
        evidence = {
            "base_url": base_url,
            "verified_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "home_status": home["status"],
            "home_content_type": home["content_type"],
            "latest_json_status": latest_resp["status"],
            "installers_page_status": installers_page["status"],
            "patches_page_status": patches_page["status"],
            "dir_checks": dir_checks,
            "range_check": range_check,
            "checks": checks,
            "errors": errors,
        }
        atomic_write(evidence_dir / "http_verification.json",
                     json.dumps(evidence, ensure_ascii=False, indent=2) + "\n")
        atomic_write(evidence_dir / "served_index.html", home_html)
        atomic_write(evidence_dir / "served_latest.json", latest_resp["body"].decode("utf-8", errors="replace"))
        atomic_write(evidence_dir / "served_patches_index.html", patches_html)
    print(f"[http] 校验链接 {len(checks)} 条，文件下载 {len(tested)} 个，错误 {len(errors)} 个")
    for item in tested.values():
        print(f"[http] {'OK' if item['ok'] else 'FAIL'} {item['rel']} status={item['status']} "
              f"size={item['downloaded_size']} sha256={item['downloaded_sha256']}")
    if errors:
        raise DownloadSiteError("HTTP 校验失败：\n" + "\n".join(errors))
    return {"checks": checks, "errors": errors}


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="生成并发布 log_monitor 下载主页与 latest.json 到 192.168.1.23:8082")
    parser.add_argument("--version", default="", help="版本号（默认取 config.py VERSION）")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--user", default=DEFAULT_USER)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="SSH 端口（默认 22）")
    parser.add_argument("--identity", default=DEFAULT_IDENTITY, help="SSH 私钥路径（xuanbin）")
    parser.add_argument("--root", default=DEFAULT_REMOTE_ROOT, help="服务器发布根目录")
    parser.add_argument("--public-base", default="", help="对外访问基址（默认 http://<host>:8082）")
    parser.add_argument("--feed-base", default="", help="更新源基址（默认同 public-base）")
    parser.add_argument("--output-dir", default=str(DEFAULT_OUTPUT_DIR), help="本地渲染输出目录")
    parser.add_argument("--patches-dir", action="append", default=None, help="本地增量包目录（可重复；默认自动搜 temp_work/*/patches_out）")
    parser.add_argument("--history-dir", default=str(DEFAULT_HISTORY_DIR), help="本地历史产物目录（镜像服务器 installers/ 相对路径）")
    parser.add_argument("--history-sources", default=str(DEFAULT_HISTORY_SOURCES), help="历史版本来历标注 JSON")
    parser.add_argument("--skip-upload", action="store_true", help="只本地渲染，不上传服务器")
    parser.add_argument("--skip-http-verify", action="store_true", help="上传后跳过全链路 HTTP 校验与证据保存")
    parser.add_argument("--evidence-dir", default="", help="HTTP 校验证据输出目录")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    ensure_utf8_stdio()
    args = parse_args(argv)
    version = args.version or read_config_version()
    if not VERSION_RE.match(version):
        raise DownloadSiteError(f"版本号格式非法：{version!r}（需 3 或 4 段点分数字）")
    identity = Path(args.identity).expanduser()
    if not identity.is_file():
        raise DownloadSiteError(f"SSH 私钥不存在：{identity}")
    public_base = (args.public_base or f"http://{args.host}:{DEFAULT_PUBLIC_PORT}").rstrip("/")
    feed_base = (args.feed_base or public_base).rstrip("/")

    local = local_artifacts(version, args.patches_dir)
    remote = collect_remote_inventory(args)
    previous = str(remote.get("previous") or "")
    verify_against_remote(version, previous, local, remote)
    history_sources = load_history_sources(Path(args.history_sources))
    history_local = local_history_artifacts(Path(args.history_dir))
    verify_history_against_remote(version, remote, history_local, history_sources)

    changelog_path = REPO_ROOT / "CHANGELOG.md"
    changelog = parse_changelog(changelog_path.read_text(encoding="utf-8")) if changelog_path.is_file() else {}
    generated_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    ctx = build_model(version, previous, remote, changelog, generated_at, public_base, feed_base,
                      history_sources=history_sources)
    outputs = render_outputs(ctx)
    output_dir = Path(args.output_dir)
    write_outputs(output_dir, outputs)
    print(f"[site] 本地渲染完成：{output_dir} version={version} previous={previous} "
          f"versions={len(ctx['releases'])} history={len(ctx['history'])} "
          f"files={len(ctx['all_files'])} patches={len(ctx['patches'])}")

    if args.skip_upload:
        print("[site] --skip-upload：跳过上传与 HTTP 校验")
        return 0
    upload_site(args, outputs)
    if args.skip_http_verify:
        print("[site] --skip-http-verify：跳过 HTTP 校验")
    else:
        evidence_dir = Path(args.evidence_dir).resolve() if args.evidence_dir else None
        verify_http(public_base, ctx, local, evidence_dir, history_local)
    print(f"[site] done: {public_base}/ version={version}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except DownloadSiteError as exc:
        print(f"[site] FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1)

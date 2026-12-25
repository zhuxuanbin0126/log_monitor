#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把本地 release 树发布到 192.168.1.23 的 log_monitor 分发目录（在线/增量更新服务）。

默认流程（xuanbin 身份，专用密钥 ~/.ssh/log_monitor_release_ed25519）：
  1. 读取 config.py 的 VERSION（或 --version），收集 release/ 文件（排除 __pycache__/*.pyc）
  2. 顶层 zip 作为基线安装包上传到 installers/，其余文件打 tar 流上传到 ROOT/temp/incoming.*
  3. 调服务端 bin/publish_release.sh <version> <incoming> --base <baseline|none> [--patch]
  4. 调 bin/verify_feed.sh 校验；再用 HTTP 读 feed/manifest.json 核对版本与文件数

用法（仓库根）:
  .venv\\Scripts\\python.exe deploy\\publish_to_server.py --dry-run
  .venv\\Scripts\\python.exe deploy\\publish_to_server.py            # 自动取服务器 state/current 作 base
  .venv\\Scripts\\python.exe deploy\\publish_to_server.py --base none # 首次发布
"""

from __future__ import annotations

import argparse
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
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_HOST = "192.168.1.23"
DEFAULT_USER = "xuanbin"
DEFAULT_PORT = 22
DEFAULT_REMOTE_ROOT = "/data/dept/testwork/log_monitor"
DEFAULT_IDENTITY = "~/.ssh/log_monitor_release_ed25519"
DEFAULT_FEED_PORT = 8082
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:\.\d+)?$")
CONFIG_VERSION_RE = re.compile(r"^VERSION\s*=\s*['\"]([^'\"]+)['\"]", re.MULTILINE)
EXCLUDE_DIRS = {"__pycache__", ".pytest_cache"}
EXCLUDE_SUFFIXES = {".pyc", ".pyo"}
#: 发布树根下遗留的安装包/校验文件不得混入在线更新文件树（安装包单独进 installers/）。
EXCLUDE_ROOT_NAMES = {"setup.exe", "CHECKSUMS.txt"}
#: 下载页固定「最新」入口：installers/latest/<固定名> -> ../<版本化文件名>，发版时自动重指，回滚由 rollback.sh 重指。
LATEST_DIR = "installers/latest"
LATEST_ZIP_NAME = "log_monitor_win64.zip"
LATEST_SETUP_NAME = "setup.exe"


class PublishError(Exception):
    """可预期的失败：打印 message 后以非零退出，不打印堆栈。"""


def read_config_version(root: Path = REPO_ROOT) -> str:
    text = (root / "config.py").read_text(encoding="utf-8")
    match = CONFIG_VERSION_RE.search(text)
    if not match:
        raise PublishError("config.py 中未找到 VERSION")
    return match.group(1)


def collect_entries(source: Path):
    """返回 (发布树文件列表, 顶层 zip 安装包列表)；列表元素为 (绝对路径, posix 相对路径)。"""
    if not source.is_dir():
        raise PublishError(f"源目录不存在：{source}")
    files = []
    installers = []
    for path in sorted(source.rglob("*")):
        rel = path.relative_to(source)
        if any(part in EXCLUDE_DIRS for part in rel.parts):
            continue
        if not path.is_file():
            continue
        if path.suffix.lower() in EXCLUDE_SUFFIXES:
            continue
        if len(rel.parts) == 1 and path.name in EXCLUDE_ROOT_NAMES:
            continue
        if len(rel.parts) == 1 and path.suffix.lower() == ".zip":
            installers.append((path, rel.as_posix()))
            continue
        files.append((path, rel.as_posix()))
    if not files:
        raise PublishError(f"源目录没有可发布文件：{source}")
    return files, installers


def default_setup_exe(version: str):
    """未显式传 --setup-exe 时，自动使用 installer 默认输出目录里的当前版本安装包。"""
    candidate = (REPO_ROOT / "temp_work" / "_installer_out"
                 / f"log_monitor-{version}-setup.exe")
    return candidate if candidate.is_file() else None


def build_tar_gz(entries) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for path, arcname in entries:
            info = archive.gettarinfo(str(path), arcname=arcname)
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            with path.open("rb") as handle:
                archive.addfile(info, handle)
    return buffer.getvalue()


def latest_installer_links(installers, setup_exe) -> dict:
    """本次发布要挂到 installers/latest/ 的固定名 -> 版本化文件名；未上传的产物流空由命令清理。"""
    links = {}
    if installers:
        links[LATEST_ZIP_NAME] = installers[0][1]
    if setup_exe is not None:
        links[LATEST_SETUP_NAME] = setup_exe.name
    return links


def latest_links_command(root: str, links: dict) -> str:
    """生成远端更新 latest 软链的命令：两个固定入口都以原子 ln -sfn 指向本次上传物。"""
    latest = f"{root}/{LATEST_DIR}"
    parts = [f"mkdir -p {shlex.quote(latest)}"]
    for stable, target in links.items():
        parts.append(
            f"ln -sfn {shlex.quote('../' + target)} {shlex.quote(f'{latest}/{stable}')}")
    for stable in (LATEST_ZIP_NAME, LATEST_SETUP_NAME):
        if stable not in links:
            parts.append(f"rm -f {shlex.quote(f'{latest}/{stable}')}")
    parts.append(f"ls -l {shlex.quote(latest)}")
    return " && ".join(parts)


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
    completed = subprocess.run(
        ssh_argv(args, remote_command),
        input=stdin_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    return completed


def decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace").strip()


def run_checked(args, remote_command: str, label: str, stdin_bytes: bytes | None = None) -> str:
    completed = run_remote(args, remote_command, stdin_bytes)
    out = decode(completed.stdout)
    err = decode(completed.stderr)
    if out:
        print(out)
    if err:
        print(err, file=sys.stderr)
    if completed.returncode != 0:
        raise PublishError(f"{label} 失败（ssh exit {completed.returncode}）")
    return out


def query_remote_current(args: argparse.Namespace) -> str:
    command = f"cat {shlex.quote(args.root + '/state/current')} 2>/dev/null || true"
    completed = run_remote(args, command)
    if completed.returncode != 0:
        detail = decode(completed.stderr)
        raise PublishError(f"无法查询服务器当前版本（ssh exit {completed.returncode}）：{detail}")
    return decode(completed.stdout)


def fetch_json(url: str, attempts: int = 3, timeout: float = 10.0):
    last_error = None
    for index in range(attempts):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001 - 汇总最后一次失败原因
            last_error = exc
            if index + 1 < attempts:
                time.sleep(1.0)
    raise PublishError(f"HTTP 读取失败 {url}: {last_error}")


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="发布 log_monitor 版本到 192.168.1.23 内部分发服务")
    parser.add_argument("--version", default="", help="版本号（默认取 config.py VERSION）")
    parser.add_argument("--source", default=str(REPO_ROOT / "release"), help="本地发布树（默认 release/）")
    parser.add_argument(
        "--setup-exe", default="",
        help="Inno Setup 安装版 setup.exe 路径，上传到 installers/（缺省自动查找 temp_work/_installer_out/log_monitor-<version>-setup.exe）")
    parser.add_argument("--base", default="", help="基线版本或 none；默认取服务器 state/current")
    parser.add_argument("--no-patch", action="store_true", help="不产出 patches/<base>__<version>.zip")
    parser.add_argument("--force", action="store_true", help="允许覆盖已发布的同版本号（同版重发须显式给 --base）")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--user", default=DEFAULT_USER)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--identity", default=DEFAULT_IDENTITY, help="SSH 私钥路径（xuanbin）")
    parser.add_argument("--root", default=DEFAULT_REMOTE_ROOT)
    parser.add_argument("--feed-url", default="", help="feed 基址（默认 http://<host>:8082）")
    parser.add_argument("--dry-run", action="store_true", help="只打印计划，不连服务器")
    return parser.parse_args(argv)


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


def main(argv=None) -> int:
    ensure_utf8_stdio()
    args = parse_args(argv)
    version = args.version or read_config_version()
    if not VERSION_RE.match(version):
        raise PublishError(f"版本号格式非法：{version!r}（需 3 或 4 段点分数字）")
    source = Path(args.source).resolve()
    files, installers = collect_entries(source)
    total_bytes = sum(path.stat().st_size for path, _ in files)
    installer_bytes = sum(path.stat().st_size for path, _ in installers)
    feed_url = (args.feed_url or f"http://{args.host}:{DEFAULT_FEED_PORT}").rstrip("/")

    print(f"[publish] version={version} source={source}")
    print(f"[publish] 发布树：{len(files)} 个文件，{total_bytes / 1024 / 1024:.2f} MB（已排除 __pycache__/*.pyc/顶层 zip）")
    for path, arcname in installers:
        print(f"[publish] 基线安装包：{arcname}（{path.stat().st_size / 1024 / 1024:.2f} MB -> installers/）")

    base: str | None = args.base
    if not base:
        if args.dry_run:
            base = None
            print("[publish] base=<auto: 服务器 state/current，空则 none>（dry-run 不查询）")
        else:
            base = query_remote_current(args) or "none"
    if base is not None:
        if base != "none" and not VERSION_RE.match(base):
            raise PublishError(f"基线版本格式非法：{base!r}")
        if base == version:
            raise PublishError("基线版本与本次版本相同：同版重发请显式指定 --base <更早版本> 或 --base none")
    make_patch = (base is None or base != "none") and not args.no_patch

    nonce = time.strftime("%Y%m%d%H%M%S")
    incoming = f"{args.root}/temp/incoming.{version}.{nonce}"
    print(f"[publish] base={base if base is not None else '<auto>'} patch={'yes' if make_patch else 'no'} incoming={incoming}")

    publish_cmd = (
        f"bash {shlex.quote(args.root + '/bin/publish_release.sh')} {shlex.quote(version)} "
        f"{shlex.quote(incoming)} --base {shlex.quote(base if base is not None else '<base>')} --root {shlex.quote(args.root)}"
    )
    if make_patch:
        publish_cmd += " --patch"
    if args.force:
        publish_cmd += " --force"

    setup_exe = Path(args.setup_exe).resolve() if args.setup_exe else default_setup_exe(version)
    if setup_exe is not None and not setup_exe.is_file():
        raise PublishError(f"--setup-exe 文件不存在：{setup_exe}")
    if args.dry_run:
        print(f"[publish] dry-run ssh: mkdir -p {incoming} && tar -xzf - -C {incoming}  ({len(files)} files)")
        if setup_exe is not None:
            print(f"[publish] dry-run setup.exe -> {args.root}/installers/{setup_exe.name}")
        links = latest_installer_links(installers, setup_exe)
        print(f"[publish] dry-run latest: {args.root}/{LATEST_DIR} -> {links}")
        print(f"[publish] dry-run ssh: {publish_cmd}")
        print(f"[publish] dry-run ssh: bash {args.root}/bin/verify_feed.sh --root {args.root}")
        print(f"[publish] dry-run http: {feed_url}/feed/manifest.json")
        return 0

    identity = Path(args.identity).expanduser()
    if not identity.is_file():
        raise PublishError(f"SSH 私钥不存在：{identity}")

    payload = build_tar_gz(files)
    print(f"[publish] 上传发布树 tar.gz {len(payload) / 1024 / 1024:.2f} MB ...")
    run_checked(
        args,
        f"mkdir -p {shlex.quote(incoming)} && tar -xzf - -C {shlex.quote(incoming)}",
        "上传发布树",
        stdin_bytes=payload,
    )

    try:
        run_checked(args, publish_cmd, "服务端 publish_release.sh")
        for path, arcname in installers:
            data = build_tar_gz([(path, arcname)])
            run_checked(
                args,
                f"mkdir -p {shlex.quote(args.root + '/installers')} && tar -xzf - -C {shlex.quote(args.root + '/installers')}",
                "上传基线安装包",
                stdin_bytes=data,
            )
            print(f"[publish] installer -> {args.root}/installers/{arcname}")
        if setup_exe is not None:
            data = build_tar_gz([(setup_exe, setup_exe.name)])
            run_checked(
                args,
                f"mkdir -p {shlex.quote(args.root + '/installers')} && tar -xzf - -C {shlex.quote(args.root + '/installers')}",
                "上传安装版 setup.exe",
                stdin_bytes=data,
            )
            print(f"[publish] setup.exe -> {args.root}/installers/{setup_exe.name}")
        links = latest_installer_links(installers, setup_exe)
        run_checked(args, latest_links_command(args.root, links), "更新 installers/latest 软链")
        print(f"[publish] latest 下载入口已更新：{links}")
    finally:
        run_remote(args, f"rm -rf {shlex.quote(incoming)}")

    verify_out = run_checked(args, f"bash {shlex.quote(args.root + '/bin/verify_feed.sh')} --root {shlex.quote(args.root)}", "verify_feed.sh")
    if "[verify] OK" not in verify_out:
        raise PublishError("verify_feed.sh 输出中没有 [verify] OK")

    manifest = fetch_json(f"{feed_url}/feed/manifest.json")
    if manifest.get("app") != "log_monitor":
        raise PublishError(f"manifest.app 不是 log_monitor：{manifest.get('app')!r}")
    if manifest.get("version") != version:
        raise PublishError(f"manifest.version={manifest.get('version')!r} 与发布版本 {version!r} 不一致")
    expected = {arcname for _, arcname in files}
    actual = {str(item.get("path")) for item in manifest.get("files", []) if isinstance(item, dict)}
    if actual != expected:
        missing = sorted(expected - actual)[:5]
        extra = sorted(actual - expected)[:5]
        raise PublishError(f"HTTP manifest 文件集与上传不一致：missing={missing} extra={extra}")
    print(f"[publish] HTTP manifest OK: {feed_url}/feed/manifest.json version={version} files={len(actual)}")

    try:
        changes = fetch_json(f"{feed_url}/feed/changes_{version}.json")
        print(
            "[publish] changes: "
            f"+{len(changes.get('added', []))} ~{len(changes.get('changed', []))} "
            f"-{len(changes.get('removed', []))} download_count={changes.get('download_count')}"
            + (f" patch={changes['patch']['path']}" if isinstance(changes.get("patch"), dict) else " patch=none")
        )
    except PublishError as exc:
        print(f"[publish] 提示：changes 清单读取失败（不影响发布）：{exc}", file=sys.stderr)

    print(f"[publish] done: {version} (base {base})")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except PublishError as exc:
        print(f"[publish] FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1)

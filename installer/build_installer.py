#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 release/log_monitor_<version>_win64.zip 打成 Inno Setup 安装版 setup.exe。

用法（仓库根）：
    .venv\\Scripts\\python.exe installer\\build_installer.py --list
    .venv\\Scripts\\python.exe installer\\build_installer.py
"""

from __future__ import annotations

import argparse
import io
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALLER_DIR = Path(__file__).resolve().parent
ISS_PATH = INSTALLER_DIR / "log_monitor.iss"
STAGE_DIR = ROOT / "temp_work" / "_installer_stage"
DEFAULT_OUT_DIR = ROOT / "temp_work" / "_installer_out"
ISCC_TIMEOUT_S = 600
WINGET_HINT = "winget install --id JRSoftware.InnoSetup -e --source winget"
VERSION_RE = re.compile(r"^VERSION\s*=\s*['\"]([^'\"]+)['\"]", re.MULTILINE)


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


def read_version() -> str:
    match = VERSION_RE.search((ROOT / "config.py").read_text(encoding="utf-8"))
    if not match:
        raise SystemExit("[错误] config.py 中未找到 VERSION")
    return match.group(1)


def find_iscc(explicit: str) -> Path:
    if explicit:
        target = Path(explicit).expanduser()
        if target.is_file():
            return target.resolve()
        raise SystemExit(f"[错误] --iscc 文件不存在：{target}")
    local = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        shutil.which("ISCC.exe") or "",
        str(Path(local) / "Programs" / "Inno Setup 6" / "ISCC.exe") if local else "",
        r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        r"C:\Program Files\Inno Setup 6\ISCC.exe",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return Path(candidate).resolve()
    raise SystemExit(f"[错误] 找不到 ISCC.exe。安装：{WINGET_HINT}")


def stage_payload(zip_path: Path) -> Path:
    if STAGE_DIR.exists():
        shutil.rmtree(STAGE_DIR)
    STAGE_DIR.mkdir(parents=True)
    payload = STAGE_DIR / "payload"
    payload.mkdir()
    with zipfile.ZipFile(zip_path) as archive:
        archive.extractall(payload)
    entries = list(payload.iterdir())
    if len(entries) == 1 and entries[0].is_dir():
        inner = entries[0]
        for child in list(inner.iterdir()):
            child.rename(payload / child.name)
        inner.rmdir()
    return payload


def ensure_iss_bom() -> None:
    """ISCC 编译会抹掉 .iss 的 UTF-8 BOM；每次编译前补回，避免中文路径乱码。"""
    data = ISS_PATH.read_bytes()
    if not data.startswith(b"\xef\xbb\xbf"):
        ISS_PATH.write_bytes(b"\xef\xbb\xbf" + data)


def main(argv=None) -> int:
    ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description="构建 log_monitor 安装版 setup.exe（Inno Setup）")
    parser.add_argument("--zip", default="", help="发布 zip 路径（缺省 release/log_monitor_<version>_win64.zip）")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="setup.exe 输出目录")
    parser.add_argument("--version", default="", help="覆盖版本号（缺省读 config.py VERSION）")
    parser.add_argument("--iscc", default="", help="ISCC.exe 路径")
    parser.add_argument("--list", action="store_true", help="只打印计划")
    args = parser.parse_args(argv)

    version = args.version or read_version()
    zip_path = Path(args.zip).resolve() if args.zip else ROOT / "release" / f"log_monitor_{version}_win64.zip"
    if not zip_path.is_file():
        raise SystemExit(f"[错误] 找不到发布 zip：{zip_path}（先运行 tools/build_release.py）")
    out_dir = Path(args.out_dir).resolve()
    iscc = find_iscc(args.iscc)
    setup_exe = out_dir / f"log_monitor-{version}-setup.exe"
    print(f"[installer] version={version} zip={zip_path} ({zip_path.stat().st_size / 1048576:.1f} MB)")
    print(f"[installer] iscc={iscc} output={setup_exe}")
    if args.list:
        return 0

    payload = stage_payload(zip_path)
    staged = [p for p in payload.rglob("*") if p.is_file()]
    print(f"[installer] 载荷已解压：{len(staged)} 个文件，{sum(p.stat().st_size for p in staged) / 1048576:.1f} MB")
    out_dir.mkdir(parents=True, exist_ok=True)
    ensure_iss_bom()
    command = [str(iscc), f"/DAppVersion={version}", f"/DOutputDir={out_dir}",
               f"/DStagePayloadDir={payload}", str(ISS_PATH)]
    completed = subprocess.run(command, capture_output=True, timeout=ISCC_TIMEOUT_S, check=False)
    output = ((completed.stdout or b"") + (completed.stderr or b"")).decode("utf-8", errors="replace")
    print(output.strip()[-3000:])
    if completed.returncode != 0 or not setup_exe.is_file():
        raise SystemExit(f"[错误] ISCC 编译失败（exit {completed.returncode}），未生成 {setup_exe}")
    ensure_iss_bom()
    print(f"[installer] 产物：{setup_exe}（{setup_exe.stat().st_size / 1048576:.1f} MB）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

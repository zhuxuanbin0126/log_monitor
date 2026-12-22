"""增量下载器：Range 断点续传 + 重试 + 磁盘预检 + 流式 sha256 校验。只写 stage 目录。"""

from __future__ import annotations

import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .contract import FileEntry
from .errors import DownloadError, InsufficientDiskError, IntegrityError
from .settings import UpdateSettings
from .verifier import sha256_file

ProgressCallback = Callable[[int, int, str], None]


@dataclass(frozen=True)
class FetchResult:
    path: str
    downloaded_bytes: int
    resumed: bool


def _headers(settings: UpdateSettings, *, range_start: int | None = None) -> dict[str, str]:
    headers = {"User-Agent": "LogMonitor-Updater/1"}
    if settings.feed_token:
        headers["X-Feed-Token"] = settings.feed_token
    if range_start is not None:
        headers["Range"] = f"bytes={range_start}-"
    return headers


def preflight_disk(stage_root: Path, entries: list[FileEntry], *, min_free: int) -> None:
    need = sum(max(entry.size, 0) for entry in entries) + min_free
    free = shutil.disk_usage(stage_root).free
    if free < need:
        raise InsufficientDiskError(
            "磁盘空间不足，未写入任何文件",
            detail=f"需要 {need} 字节（含 {min_free} 预留），可用 {free} 字节",
        )


def _download_one(
    base_url: str,
    entry: FileEntry,
    stage_root: Path,
    settings: UpdateSettings,
    on_progress: ProgressCallback | None,
) -> FetchResult:
    target = stage_root / entry.path
    part = target.with_name(target.name + ".part")
    target.parent.mkdir(parents=True, exist_ok=True)
    existing = part.stat().st_size if part.is_file() else 0
    if existing > entry.size:
        part.unlink()
        existing = 0
    resumed = existing > 0
    url = f"{base_url.rstrip('/')}/{urllib.parse.quote(entry.path, safe='/')}"
    timeout = settings.connect_timeout + settings.read_timeout
    last_error: Exception | None = None
    for attempt in range(1, settings.max_retries + 1):
        try:
            request = urllib.request.Request(url, headers=_headers(settings, range_start=existing if resumed else None))
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status = response.status
                if status == 200:
                    mode = "wb"
                    offset = 0
                    resumed = False
                elif status == 206 and resumed:
                    mode = "ab"
                    offset = existing
                else:
                    raise DownloadError(f"HTTP {status}: {entry.path}", detail=f"attempt {attempt}")
                with part.open(mode) as handle:
                    written = offset
                    while True:
                        chunk = response.read(settings.chunk_size)
                        if not chunk:
                            break
                        handle.write(chunk)
                        written += len(chunk)
                        if on_progress:
                            on_progress(written, entry.size, entry.path)
            if part.stat().st_size != entry.size:
                raise DownloadError(f"下载字节数不符: {entry.path}", detail=f"期望 {entry.size}，实际 {part.stat().st_size}")
            digest = sha256_file(part)
            if digest != entry.sha256:
                part.unlink()  # 不可续传的脏 part 直接丢弃
                raise IntegrityError(f"下载哈希不符: {entry.path}", detail=f"期望 {entry.sha256}，实际 {digest}")
            part.replace(target)
            return FetchResult(path=entry.path, downloaded_bytes=entry.size, resumed=resumed)
        except IntegrityError:
            raise
        except (urllib.error.URLError, OSError, TimeoutError, DownloadError) as exc:
            last_error = exc
            if attempt < settings.max_retries:
                time.sleep(settings.retry_backoff_seconds * attempt)
    raise DownloadError(f"下载失败（重试 {settings.max_retries} 次）: {entry.path}", detail=str(last_error or ""))


def download_entries(
    entries: list[FileEntry],
    stage_root: Path,
    base_url: str,
    settings: UpdateSettings,
    on_progress: ProgressCallback | None = None,
) -> list[FetchResult]:
    stage_root.mkdir(parents=True, exist_ok=True)
    preflight_disk(stage_root, entries, min_free=settings.min_free_bytes)
    return [_download_one(base_url, entry, stage_root, settings, on_progress) for entry in entries]

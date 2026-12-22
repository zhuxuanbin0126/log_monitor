"""feed 元数据拉取：manifest / 签名 / changes（零第三方依赖，标准库 urllib）。"""

from __future__ import annotations

import time
import urllib.error
import urllib.request
from pathlib import Path

from .contract import CHANGES_REL_TEMPLATE, FEED_MANIFEST_REL, ChangeSet, ReleaseManifest
from .errors import DownloadError, ManifestError, VersionError
from .settings import UpdateSettings
from .verifier import verify_signature


def _headers(settings: UpdateSettings, *, accept: str = "application/json") -> dict[str, str]:
    headers = {"User-Agent": "LogMonitor-Updater/1", "Accept": accept}
    if settings.feed_token:
        headers["X-Feed-Token"] = settings.feed_token
    return headers


def _get_bytes(base_url: str, rel: str, settings: UpdateSettings, *, accept: str = "application/json") -> bytes:
    url = f"{base_url.rstrip('/')}/{rel}"
    request = urllib.request.Request(url, headers=_headers(settings, accept=accept))
    timeout = settings.connect_timeout + settings.read_timeout
    last_error: Exception | None = None
    for attempt in range(1, settings.max_retries + 1):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                if response.status == 404:
                    return b""  # 签名/changes 可选，交给调用方判空
                if response.status != 200:
                    raise DownloadError(f"HTTP {response.status}: {url}", detail=f"attempt {attempt}")
                return response.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return b""
            last_error = exc
            if attempt < settings.max_retries:
                time.sleep(settings.retry_backoff_seconds * attempt)
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            last_error = exc
            if attempt < settings.max_retries:
                time.sleep(settings.retry_backoff_seconds * attempt)
    raise DownloadError(f"拉取失败（重试 {settings.max_retries} 次）: {url}", detail=str(last_error or ""))


def fetch_manifest(
    base_url: str,
    settings: UpdateSettings,
    *,
    public_key: bytes | None = None,
) -> ReleaseManifest:
    body = _get_bytes(base_url, FEED_MANIFEST_REL, settings)
    if not body:
        raise ManifestError(f"manifest 不存在: {base_url.rstrip('/')}/{FEED_MANIFEST_REL}")
    if public_key is not None:
        sig = _get_bytes(base_url, FEED_MANIFEST_REL + ".sig", settings, accept="*/*")
        if not sig:
            raise ManifestError("已配置验签但服务端无 manifest.json.sig")
        verify_signature(body, sig, public_key)
    return ReleaseManifest.from_json(body.decode("utf-8"))


def fetch_changes(base_url: str, version: str, settings: UpdateSettings) -> ChangeSet | None:
    body = _get_bytes(base_url, CHANGES_REL_TEMPLATE.format(version=version), settings)
    return ChangeSet.from_json(body.decode("utf-8")) if body else None


def load_public_key(path: str | Path) -> bytes | None:
    if not path:
        return None
    key_path = Path(path)
    if not key_path.is_file():
        raise VersionError(f"公钥文件不存在: {key_path}")
    return key_path.read_bytes()

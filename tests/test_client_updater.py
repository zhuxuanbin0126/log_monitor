"""客户端在线/增量更新器（business.update）的回归测试。"""

import hashlib
import json
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

from business.update import apply_pending_update, compare_versions, is_user_data_path, startup_check
from business.update.contract import LOCAL_STAGE_DIR, ReleaseManifest
from business.update.errors import IntegrityError
from business.update.orchestrator import UpdateManager, stage_manifest_path
from business.update.settings import UpdateSettings


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _FeedHandler(BaseHTTPRequestHandler):
    root: Path = Path(".")
    range_requests: list[str] = []

    def do_GET(self):  # noqa: N802
        rel = unquote(urlsplit(self.path).path).lstrip("/")
        target = self.root / rel
        if not target.is_file():
            self.send_error(404)
            return
        data = target.read_bytes()
        range_header = self.headers.get("Range", "")
        if range_header.startswith("bytes=") and range_header.endswith("-"):
            start = int(range_header[6:-1])
            self.range_requests.append(rel)
            chunk = data[start:]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
        else:
            chunk = data
            self.send_response(200)
        self.send_header("Content-Length", str(len(chunk)))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        self.wfile.write(chunk)

    def log_message(self, fmt, *args):
        pass


def _start_feed(root: Path):
    class Handler(_FeedHandler):
        pass

    Handler.root = root
    Handler.range_requests = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, thread, Handler


def _make_release(root: Path, version: str, files: dict[str, bytes]) -> dict:
    release = root / "releases" / version
    release.mkdir(parents=True, exist_ok=True)
    entries = []
    for rel, data in sorted(files.items()):
        path = release / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        entries.append({"path": rel, "size": len(data), "sha256": _sha256(data)})
    manifest = {"schema": 1, "app": "log_monitor", "version": version,
                "generated_at": "2026-12-22T00:00:00+00:00",
                "file_count": len(entries), "files": entries}
    (root / "feed").mkdir(parents=True, exist_ok=True)
    (root / "feed" / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return manifest


def test_contract_version_and_forbidden_paths():
    assert compare_versions("1.0.7.10", "1.0.7.9") == 1
    assert compare_versions("1.0.7.0", "1.0.7") == 0
    assert compare_versions("1.0.7.0", "1.0.7.1") == -1
    assert is_user_data_path("output/logs/app.log")
    assert is_user_data_path(".update_state/state.json")
    assert is_user_data_path("device_monitoring_data.json")
    assert not is_user_data_path("tools/run.sh")
    assert not is_user_data_path("log_monitor.exe")


def test_incremental_download_and_pending_apply(tmp_path):
    feed_root = tmp_path / "feed_root"
    v1 = {"log_monitor.exe": b"EXE-V1-0123456789", "tools/run.sh": b"sh v1", "device_info.json": b"{}"}
    v2 = {"log_monitor.exe": b"EXE-V2-0123456789", "tools/run.sh": b"sh v1", "device_info.json": b"{}",
          "README.md": b"new doc"}
    m1 = _make_release(feed_root, "1.0.7.0", v1)
    changes = {"schema": 1, "version": "1.0.7.1", "base": "1.0.7.0",
               "added": ["README.md"], "changed": ["log_monitor.exe"], "removed": [], "download_count": 2}
    (feed_root / "feed" / "changes_1.0.7.1.json").write_text(json.dumps(changes), encoding="utf-8")
    m2 = _make_release(feed_root, "1.0.7.1", v2)

    httpd, thread, handler = _start_feed(feed_root)
    app = tmp_path / "app"
    app.mkdir()
    for rel, data in v1.items():
        target = app / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    try:
        settings = UpdateSettings(feed_base_url=f"http://127.0.0.1:{httpd.server_address[1]}",
                                  min_free_bytes=0, retry_backoff_seconds=0.01)
        manager = UpdateManager(app, settings, current_version="1.0.7.0")
        result = manager.run()
        assert result.check.available and result.check.latest == "1.0.7.1"
        assert set(result.downloaded) == {"README.md", "log_monitor.exe"}
        stage = app / LOCAL_STAGE_DIR / "1.0.7.1"
        assert (stage / "README.md").read_bytes() == b"new doc"
        assert stage_manifest_path(app, "1.0.7.1").is_file()
        assert (app / "log_monitor.exe").read_bytes() == b"EXE-V1-0123456789"

        applied = apply_pending_update(app, "1.0.7.0")
        assert applied == "1.0.7.1"
        assert (app / "log_monitor.exe").read_bytes() == b"EXE-V2-0123456789"
        assert (app / "README.md").read_bytes() == b"new doc"
        assert (app / "tools" / "run.sh").read_bytes() == b"sh v1"
        assert not stage.exists() and not stage_manifest_path(app, "1.0.7.1").exists()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_range_resume_and_tampered_download(tmp_path):
    feed_root = tmp_path / "feed_root"
    payload = b"ABCDEFGHIJ" * 20
    manifest = _make_release(feed_root, "1.0.7.1", {"tools/run.sh": payload})
    httpd, thread, handler = _start_feed(feed_root)
    app = tmp_path / "app"
    app.mkdir()
    try:
        settings = UpdateSettings(feed_base_url=f"http://127.0.0.1:{httpd.server_address[1]}",
                                  min_free_bytes=0, retry_backoff_seconds=0.01)
        manager = UpdateManager(app, settings, current_version="1.0.7.0")
        # 预置半截 .part，验证 Range 续传而不是整文件重下
        stage = app / LOCAL_STAGE_DIR / "1.0.7.1"
        stage.mkdir(parents=True)
        part = stage / "tools" / "run.sh.part"
        part.parent.mkdir(parents=True)
        part.write_bytes(payload[:100])
        result = manager.run()
        assert result.downloaded == ("tools/run.sh",)
        assert (stage / "tools" / "run.sh").read_bytes() == payload
        assert "releases/1.0.7.1/tools/run.sh" in handler.range_requests

        # 清单哈希与文件不符时，下载阶段必须报错且不应用
        bad = dict(manifest)
        bad["files"] = [{"path": "tools/run.sh", "size": len(payload), "sha256": "0" * 64}]
        (feed_root / "feed" / "manifest.json").write_text(json.dumps(bad), encoding="utf-8")
        shutil.rmtree(app / LOCAL_STAGE_DIR)
        try:
            manager.run()
            assert False, "should fail on sha256 mismatch"
        except IntegrityError:
            assert not (app / "tools" / "run.sh").exists()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_startup_check_silent_on_unreachable_feed(tmp_path):
    outcome = startup_check(tmp_path, current_version="1.0.7.1",
                            settings=UpdateSettings(feed_base_url="http://127.0.0.1:1", max_retries=1,
                                                    connect_timeout=0.2, read_timeout=0.2))
    assert outcome.skipped and not outcome.available

"""在线/增量更新服务端脚本（deploy/server）与本地发布脚本的回归测试。"""

import hashlib
import http.client
import http.server
import importlib.util
import io
import json
import tarfile
import threading
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "deploy"
SERVER = DEPLOY / "server"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _manifest_gen():
    return _load("log_monitor_manifest_gen", SERVER / "manifest_gen.py")


def _feed_server():
    return _load("log_monitor_feed_server", SERVER / "feed_server.py")


def _publisher():
    return _load("log_monitor_publish_to_server", DEPLOY / "publish_to_server.py")


def test_manifest_gen_incremental_patch(tmp_path):
    manifest_gen = _manifest_gen()
    root = tmp_path / "root"
    rel1 = root / "releases" / "1.0.0"
    rel2 = root / "releases" / "1.0.1"
    rel1.mkdir(parents=True)
    rel2.mkdir(parents=True)
    (rel1 / "keep.txt").write_text("same", encoding="utf-8")
    (rel1 / "changed.txt").write_text("v1", encoding="utf-8")
    (rel1 / "removed.txt").write_text("bye", encoding="utf-8")
    (rel2 / "keep.txt").write_text("same", encoding="utf-8")
    (rel2 / "changed.txt").write_text("v2", encoding="utf-8")
    (rel2 / "added.txt").write_text("new", encoding="utf-8")
    feed = root / "feed"

    assert manifest_gen.main([
        str(rel1), "1.0.0", str(feed / "manifest.json"), "--root", str(root),
        "--base", "none", "--generated-at", "2026-01-01T00:00:00+00:00",
    ]) == 0
    first = json.loads((feed / "manifest.json").read_text(encoding="utf-8"))
    assert first["app"] == "log_monitor"
    assert first["schema"] == 1 and first["file_count"] == 3
    assert [item["path"] for item in first["files"]] == ["changed.txt", "keep.txt", "removed.txt"]
    (rel1 / "manifest.json").write_text(
        (feed / "manifest.json").read_text(encoding="utf-8"), encoding="utf-8"
    )

    assert manifest_gen.main([
        str(rel2), "1.0.1", str(feed / "manifest.json"), "--root", str(root),
        "--base", "1.0.0", "--patch", "--generated-at", "2026-01-02T00:00:00+00:00",
    ]) == 0
    second = json.loads((feed / "manifest.json").read_text(encoding="utf-8"))
    changes = json.loads((feed / "changes_1.0.1.json").read_text(encoding="utf-8"))
    assert second["file_count"] == 3
    assert changes["base"] == "1.0.0" and changes["version"] == "1.0.1"
    assert changes["added"] == ["added.txt"]
    assert changes["changed"] == ["changed.txt"]
    assert changes["removed"] == ["removed.txt"]
    assert changes["download_count"] == 2
    patch = root / "patches" / "1.0.0__1.0.1.zip"
    assert patch.is_file()
    assert changes["patch"]["path"] == "patches/1.0.0__1.0.1.zip"
    assert changes["patch"]["sha256"] == hashlib.sha256(patch.read_bytes()).hexdigest()
    assert second["patch"]["size"] == patch.stat().st_size
    with zipfile.ZipFile(patch) as archive:
        assert sorted(archive.namelist()) == ["added.txt", "changed.txt"]
        assert archive.read("changed.txt") == b"v2"


def _start_feed_server(root, token=""):
    feed_server = _feed_server()
    handler = feed_server.build_handler(root, token)
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, thread


def _request(port, path, method="GET", headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, headers=headers or {})
        response = conn.getresponse()
        body = response.read()
        return response.status, dict(response.getheaders()), body
    finally:
        conn.close()


def test_feed_server_range_whitelist_and_token(tmp_path):
    root = tmp_path / "root"
    (root / "feed").mkdir(parents=True)
    (root / "releases" / "1.0.0").mkdir(parents=True)
    (root / "source").mkdir()
    (root / "bin").mkdir()
    payload = b"0123456789" * 10
    (root / "feed" / "manifest.json").write_bytes(payload)
    (root / "releases" / "1.0.0" / "a.txt").write_bytes(b"a")
    (root / "source" / "secret.txt").write_bytes(b"secret")
    (root / "bin" / "feed_server.py").write_bytes(b"print(1)")

    httpd, thread = _start_feed_server(root)
    port = httpd.server_address[1]
    try:
        status, headers, body = _request(port, "/feed/manifest.json")
        assert status == 200 and body == payload
        assert headers.get("Accept-Ranges") == "bytes"
        assert int(headers.get("Content-Length", "0")) == len(payload)

        status, headers, body = _request(port, "/feed/manifest.json", headers={"Range": "bytes=10-19"})
        assert status == 206 and body == payload[10:20]
        assert headers.get("Content-Range") == f"bytes 10-19/{len(payload)}"

        status, headers, body = _request(port, "/feed/manifest.json", method="HEAD")
        assert status == 200 and body == b""
        assert int(headers.get("Content-Length", "0")) == len(payload)

        status, headers, _ = _request(port, "/feed/manifest.json", headers={"Range": "bytes=9999-"})
        assert status == 416 and headers.get("Content-Range") == f"bytes */{len(payload)}"

        assert _request(port, "/releases/1.0.0/a.txt")[0] == 200
        assert _request(port, "/source/secret.txt")[0] == 404
        assert _request(port, "/bin/feed_server.py")[0] == 404
        assert _request(port, "/feed/%2e%2e/state/current")[0] == 404
        assert _request(port, "/feed/")[0] == 404
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)

    httpd, thread = _start_feed_server(root, token="s3cret")
    port = httpd.server_address[1]
    try:
        assert _request(port, "/feed/manifest.json")[0] == 401
        assert _request(port, "/feed/manifest.json", headers={"X-Feed-Token": "wrong"})[0] == 401
        assert _request(port, "/feed/manifest.json", headers={"X-Feed-Token": "s3cret"})[0] == 200
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_publish_helper_collects_entries_without_pycache(tmp_path):
    publisher = _publisher()
    source = tmp_path / "release"
    (source / "tools" / "__pycache__").mkdir(parents=True)
    (source / "a.txt").write_text("a", encoding="utf-8")
    (source / "tools" / "b.py").write_text("print(1)", encoding="utf-8")
    (source / "tools" / "__pycache__" / "b.cpython-311.pyc").write_bytes(b"pyc")
    (source / "stale.pyc").write_bytes(b"pyc")
    (source / "log_monitor_1.0.7.0_win64.zip").write_bytes(b"zip")
    (source / "setup.exe").write_bytes(b"setup")
    (source / "CHECKSUMS.txt").write_text("legacy", encoding="utf-8")

    files, installers = publisher.collect_entries(source)
    assert [arc for _, arc in files] == ["a.txt", "tools/b.py"]
    assert [arc for _, arc in installers] == ["log_monitor_1.0.7.0_win64.zip"]
    archive_bytes = publisher.build_tar_gz(files)
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
        assert archive.getnames() == ["a.txt", "tools/b.py"]
        assert archive.extractfile("tools/b.py").read() == b"print(1)"

    version = publisher.read_config_version(ROOT)
    assert publisher.VERSION_RE.match(version)


def test_publish_latest_installer_links_are_stable():
    publisher = _publisher()
    zip_entry = (Path("unused"), "log_monitor_1.0.7.5_win64.zip")
    setup = Path("unused") / "log_monitor-1.0.7.5-setup.exe"
    links = publisher.latest_installer_links([zip_entry], setup)
    assert links == {
        "log_monitor_win64.zip": "log_monitor_1.0.7.5_win64.zip",
        "setup.exe": "log_monitor-1.0.7.5-setup.exe",
    }
    command = publisher.latest_links_command("/data/root", links)
    assert "/data/root/installers/latest" in command
    assert "ln -sfn ../log_monitor-1.0.7.5-setup.exe" in command
    assert "ln -sfn ../log_monitor_1.0.7.5_win64.zip" in command
    # 本次未上传的产物必须清掉旧软链，避免 latest 指向上一版本的安装包
    missing = publisher.latest_links_command("/data/root", publisher.latest_installer_links([], None))
    assert "rm -f /data/root/installers/latest/setup.exe" in missing
    assert "rm -f /data/root/installers/latest/log_monitor_win64.zip" in missing

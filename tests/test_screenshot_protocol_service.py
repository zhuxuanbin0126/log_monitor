"""协议截图（预览用）：只走协议、落盘命名、存档查找。

真机交互被打桩，不接触设备。
"""

import os

import business.screenshot_service as ss


def _fake_protocol(monkeypatch, ok=True, record=None):
    def fake(ip, target_file):
        if record is not None:
            record.append((ip, target_file))
        if not ok:
            return False
        os.makedirs(os.path.dirname(target_file), exist_ok=True)
        with open(target_file, "wb") as handle:
            handle.write(b"\xff\xd8jpeg")
        return True

    monkeypatch.setattr(ss.ScreenshotService, "_try_protocol_screenshot", staticmethod(fake))


def test_capture_protocol_only_saves_under_device_dir(monkeypatch, tmp_path):
    record = []
    _fake_protocol(monkeypatch, record=record)

    result = ss.ScreenshotService.capture_protocol_only("A3L-0001", "1.2.3.4", str(tmp_path))

    assert result.success is True
    local = result.data.replace("/", os.sep)
    assert os.path.isfile(local)
    assert os.path.dirname(local) == os.path.join(str(tmp_path), "A3L-0001")
    assert os.path.basename(local).startswith("A3L-0001_")
    assert os.path.basename(local).endswith(".jpg")
    assert record and record[0][0] == "1.2.3.4"


def test_capture_protocol_only_fails_without_adb_fallback(monkeypatch, tmp_path):
    _fake_protocol(monkeypatch, ok=False)

    result = ss.ScreenshotService.capture_protocol_only("A3L-0001", "1.2.3.4", str(tmp_path))

    assert result.success is False
    assert "协议截图不可用" in result.error
    assert not any(
        name.endswith(".jpg")
        for _, _, files in os.walk(str(tmp_path)) for name in files
    )


def test_find_latest_screenshot_scans_all_known_dirs(tmp_path):
    old_dir = tmp_path / "screenshot"
    new_dir = tmp_path / "output" / "screenshot"
    for base, name, stamp in ((old_dir, "A3L-0001_old.jpg", 1_700_000_000),
                              (new_dir, "A3L-0001_new.png", 1_800_000_000)):
        target = base / "A3L-0001" / name
        target.parent.mkdir(parents=True)
        target.write_bytes(b"x")
        os.utime(target, (stamp, stamp))

    latest = ss.ScreenshotService.find_latest_screenshot(
        "A3L-0001", [str(old_dir), str(new_dir)])
    assert latest is not None
    assert latest.endswith("A3L-0001_new.png")

    assert ss.ScreenshotService.find_latest_screenshot("D16-0001", [str(old_dir)]) is None
    assert ss.ScreenshotService.find_latest_screenshot("A3L-0001", []) is None

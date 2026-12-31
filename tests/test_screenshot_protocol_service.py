"""协议截图（预览用）：只走协议、落盘命名、存档查找、机型分流与不支持提示。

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


def test_screenshot_capability_routes_by_model():
    android = ss.get_screenshot_capability("A3L-00-A0121")
    assert android.supported is True
    assert android.link == ss.SCREENSHOT_LINK_ANDROID

    for device_id in ("C08L-00-A0920", "C16L-D00-A1100", "D16-0001",
                      "D36-0001", "Q910-0001"):
        linux = ss.get_screenshot_capability(device_id)
        assert linux.supported is True, device_id
        assert linux.link == ss.SCREENSHOT_LINK_LINUX

    for device_id in ("A7-00-0001", "A8-00-0001"):
        unsupported = ss.get_screenshot_capability(device_id)
        assert unsupported.supported is False
        assert "未启用截图能力" in unsupported.reason

    unknown = ss.get_screenshot_capability("XYZ-00-0001")
    assert unknown.supported is False
    assert "未在 device_info.json 中配置" in unknown.reason


def test_screenshot_support_status_reports_unsupported_and_channel_reasons():
    enabled, notice = ss.screenshot_support_status(["C08L-00-A0920"])
    assert enabled is True
    assert "GetScreenshot2" in notice and "10001" in notice

    enabled, notice = ss.screenshot_support_status(["A3L-00-A0121"])
    assert enabled is True
    assert "ReadBack ScreenShot" in notice

    enabled, reason = ss.screenshot_support_status(["A7-00-0001"])
    assert enabled is False
    assert "A7-00-0001" in reason and "未启用截图能力" in reason

    enabled, reason = ss.screenshot_support_status(
        ["C08L-00-A0920"], channel_enabled=False)
    assert enabled is False
    assert "10001" in reason and "关闭" in reason

    enabled, reason = ss.screenshot_support_status([])
    assert enabled is False
    assert "勾选" in reason


def test_capture_protocol_only_routes_linux_and_android(monkeypatch, tmp_path):
    calls = []

    def fake_linux(ip, target_file):
        calls.append(("linux", ip, target_file))
        with open(target_file, "wb") as handle:
            handle.write(b"\xff\xd8linux")
        return True, ""

    def fake_android(ip, target_file):
        calls.append(("android", ip, target_file))
        with open(target_file, "wb") as handle:
            handle.write(b"\xff\xd8android")
        return True

    monkeypatch.setattr(ss.ScreenshotService, "_try_linux_screenshot",
                        staticmethod(fake_linux))
    monkeypatch.setattr(ss.ScreenshotService, "_try_protocol_screenshot",
                        staticmethod(fake_android))

    linux_result = ss.ScreenshotService.capture_protocol_only(
        "C08L-00-A0920", "192.168.80.190", str(tmp_path))
    android_result = ss.ScreenshotService.capture_protocol_only(
        "A3L-00-A0121", "192.168.80.216", str(tmp_path))

    assert linux_result.success is True
    assert android_result.success is True
    assert [call[0] for call in calls] == ["linux", "android"]
    assert calls[0][2].replace("\\", "/").startswith(
        str(tmp_path).replace("\\", "/") + "/C08L-00-A0920/")


def test_capture_screenshot_linux_success_uses_existing_naming(monkeypatch, tmp_path):
    def fake_linux(ip, target_file):
        with open(target_file, "wb") as handle:
            handle.write(b"\xff\xd8linux")
        return True, ""

    monkeypatch.setattr(ss.ScreenshotService, "_try_linux_screenshot",
                        staticmethod(fake_linux))
    result = ss.ScreenshotService.capture_screenshot(
        "C08L-00-A0920", "192.168.80.190", "", "Linux", str(tmp_path))
    assert result.success is True
    local = result.data.replace("/", os.sep)
    assert os.path.isfile(local)
    assert os.path.dirname(local) == os.path.join(str(tmp_path), "C08L-00-A0920")
    assert os.path.basename(local).startswith("C08L-00-A0920_")
    assert local.endswith(".jpg")


def test_capture_screenshot_linux_failure_does_not_fallback_to_adb(monkeypatch, tmp_path):
    def fake_linux(ip, target_file):
        return False, "设备不支持 GetScreenshot2（result=kUnsupportMethod）"

    def fail_adb(*_args, **_kwargs):
        raise AssertionError("Linux 截图失败不得回落 adb")

    monkeypatch.setattr(ss.ScreenshotService, "_try_linux_screenshot",
                        staticmethod(fake_linux))
    monkeypatch.setattr(ss.ToolService, "adb_connect", staticmethod(fail_adb))
    result = ss.ScreenshotService.capture_screenshot(
        "C08L-00-A0920", "192.168.80.190", "", "Linux", str(tmp_path))
    assert result.success is False
    assert "Linux 协议截图失败" in result.error
    assert "kUnsupportMethod" in result.error


def test_capture_screenshot_unsupported_model_fails_without_adb(monkeypatch, tmp_path):
    def fail_adb(*_args, **_kwargs):
        raise AssertionError("不支持机型不得回落 adb")

    monkeypatch.setattr(ss.ToolService, "adb_connect", staticmethod(fail_adb))
    result = ss.ScreenshotService.capture_screenshot(
        "A7-00-0001", "192.168.80.217", "", "Android", str(tmp_path))
    assert result.success is False
    assert "A7-00-0001" in result.error
    assert "未启用截图能力" in result.error

    preview = ss.ScreenshotService.capture_protocol_only(
        "XYZ-00-0001", "192.168.80.218", str(tmp_path))
    assert preview.success is False
    assert "未在 device_info.json 中配置" in preview.error


class _PreviewWindow:
    """仅提供 preview_screenshot 所需属性的主窗口替身。"""

    def __init__(self, device, listen_10001=True):
        self.device_list_view = type(
            "_ListView", (), {"get_selected_devices_info": lambda _self: [device]})()
        self.control_panel = type(
            "_Panel", (), {"screenshot_path": "./shots"})()
        self.comm_settings = type(
            "_Comm", (), {"listen_android_10001": listen_10001})()
        self.logs = []

    def log(self, message, **_kwargs):
        self.logs.append(message)


def test_preview_screenshot_rejects_unsupported_and_channel_off(monkeypatch):
    from ui.main_window import MainWindow

    opened = []
    monkeypatch.setattr(
        "ui.main_window.ScreenshotPreviewDialog",
        lambda *args, **kwargs: opened.append((args, kwargs)))

    unsupported = _PreviewWindow({"id": "A7-00-0001", "ip": "192.168.80.217"})
    MainWindow.preview_screenshot(unsupported)
    assert not opened
    assert unsupported.logs and "无法预览截图" in unsupported.logs[-1]
    assert "A7-00-0001" in unsupported.logs[-1]
    assert "未启用截图能力" in unsupported.logs[-1]

    channel_off = _PreviewWindow(
        {"id": "C08L-00-A0920", "ip": "192.168.80.190"}, listen_10001=False)
    MainWindow.preview_screenshot(channel_off)
    assert not opened
    assert channel_off.logs and "10001" in channel_off.logs[-1]
    assert "关闭" in channel_off.logs[-1]


def ss_screenshot_path():
    from config import DEFAULT_SCREENSHOT_PATH
    return DEFAULT_SCREENSHOT_PATH


def test_preview_screenshot_opens_dialog_for_linux_device(monkeypatch):
    from ui.main_window import MainWindow

    opened = []

    class _FakeDialog:
        def __init__(self, device_id, ip, save_dir, search_dirs=None, parent=None):
            opened.append((device_id, ip, save_dir, list(search_dirs or [])))

        def exec(self):
            return 0

    monkeypatch.setattr("ui.main_window.ScreenshotPreviewDialog", _FakeDialog)
    window = _PreviewWindow({"id": "C08L-00-A0920", "ip": "192.168.80.190"})
    MainWindow.preview_screenshot(window)
    assert opened == [(
        "C08L-00-A0920", "192.168.80.190", "./shots",
        ["./shots", ss_screenshot_path()])]

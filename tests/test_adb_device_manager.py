"""ADBDeviceManager 纯逻辑测试（不触网、不调用外部程序）。"""

import pytest

import service.adb_device_manager as adm
from service.adb_device_manager import ADBDeviceManager
from service.adb_service import ADBService


def test_classify_device():
    assert ADBDeviceManager.classify_device('H16-00-0001') == 'android'
    assert ADBDeviceManager.classify_device('A3L-00-0001') == 'android'
    assert ADBDeviceManager.classify_device('D16-00-0001') == 'linux'
    assert ADBDeviceManager.classify_device('C08L-00-0001') == 'linux'
    assert ADBDeviceManager.classify_device('UNKNOWN-00-0001') == 'unknown'


def test_q910_is_a_supported_linux_model():
    """Q910 为定制款 Linux 机型：纳入支持清单，但归类为 linux（不走协议/ADB 提权）。"""
    from config import supported_dev_types
    from service.device_utils import is_android_device

    assert 'Q910' in supported_dev_types
    assert is_android_device('Q910-D26-002B8') is False
    assert ADBDeviceManager.classify_device('Q910-D26-002B8') == 'linux'


def test_status_cache_roundtrip():
    device_id = 'H16-00-CACHE-TEST'
    ADBDeviceManager.set_cached_status(device_id, '开启')
    assert ADBDeviceManager.get_cached_status(device_id) == '开启'
    ADBDeviceManager.set_cached_status(device_id, '未开启')
    assert ADBDeviceManager.get_cached_status(device_id) == '未开启'


def test_should_use_adb_requires_android_and_enabled():
    android_id = 'H16-00-SHOULD-TEST'
    ADBDeviceManager.set_cached_status(android_id, '开启')
    assert ADBDeviceManager.should_use_adb(android_id) is True

    ADBDeviceManager.set_cached_status(android_id, '未开启')
    assert ADBDeviceManager.should_use_adb(android_id) is False

    ADBDeviceManager.set_cached_status('D16-00-SHOULD-TEST', '开启')
    assert ADBDeviceManager.should_use_adb('D16-00-SHOULD-TEST') is False


# ---------------------------------------------------------------- 权限拒绝自动提权

def test_execute_adb_command_roots_and_retries_on_permission_denied(monkeypatch):
    """adb shell 是 uid=shell，/data 下 0600 文件读不了 → 自动 adb root 后重跑一次。"""
    calls = []

    def fake_run(cmd, **_kw):
        calls.append(cmd)
        if len(calls) == 1:
            return "", "wc: /data/swich_counter.csv: Permission denied", 1
        return "2 /data/swich_counter.csv", "", 0

    monkeypatch.setattr(adm, "run_command", fake_run)
    monkeypatch.setattr(
        ADBDeviceManager, "_root_and_reconnect",
        classmethod(lambda cls, ip, serial: "192.168.80.9:5555"))

    stdout, stderr, rc = ADBDeviceManager.execute_adb_command(
        "192.168.80.9", "192.168.80.9:5555", "wc -l /data/swich_counter.csv")

    assert len(calls) == 2                       # 首跑 + 提权后重跑
    assert "192.168.80.9:5555" in calls[0]
    assert "192.168.80.9:5555" in calls[1]       # root 后 serial 不变
    assert (stdout, stderr, rc) == ("2 /data/swich_counter.csv", "", 0)


def test_execute_adb_command_does_not_root_on_other_errors(monkeypatch):
    """非权限类失败不应触发 adb root（避免每条命令都重启 adbd）。"""
    calls = []

    def fake_run(cmd, **_kw):
        calls.append(cmd)
        return "", "error: device offline", 1

    monkeypatch.setattr(adm, "run_command", fake_run)
    monkeypatch.setattr(
        ADBDeviceManager, "_root_and_reconnect",
        classmethod(lambda cls, ip, serial: pytest.fail("不应触发 adb root")))

    stdout, stderr, rc = ADBDeviceManager.execute_adb_command(
        "192.168.80.9", "192.168.80.9:5555", "echo hi")

    assert len(calls) == 1
    assert rc == 1


# ---------------------------------------------------------------- 临时 ADB 透传

def test_enable_internet_adb_passes_temp_timer_and_mode(monkeypatch):
    seen = []

    def fake_enable(host, **kwargs):
        seen.append((host, kwargs))
        return True, "ok"

    monkeypatch.setattr(adm, "protocol_enable_wireless_adb", fake_enable)
    monkeypatch.setattr(
        ADBDeviceManager, "_verify_adb_connect",
        classmethod(lambda cls, ip, device_id: (True, "1.2.3.4:5555", "ok")))
    monkeypatch.setattr(
        ADBDeviceManager, "_enable_internet_adb_via_plink",
        classmethod(lambda cls, *a, **k: pytest.fail("不应走 plink 兜底")))

    ok, _ = ADBDeviceManager.enable_internet_adb(
        "1.2.3.4", "pwd", "A3L-00-A0121",
        timer_ms=600000, adb_mode="usb,tcp")

    assert ok is True
    assert seen == [("1.2.3.4", {"timer_ms": 600000, "adb_mode": "usb,tcp"})]


def test_enable_internet_adb_default_keeps_tcp_permanent(monkeypatch):
    """不传 timer_ms/adb_mode 时调用参数与改造前一致（纯位置参数、默认永久 tcp）。"""
    seen = []

    def fake_enable(host, **kwargs):
        seen.append((host, kwargs))
        return True, "ok"

    monkeypatch.setattr(adm, "protocol_enable_wireless_adb", fake_enable)
    monkeypatch.setattr(
        ADBDeviceManager, "_verify_adb_connect",
        classmethod(lambda cls, ip, device_id: (True, "1.2.3.4:5555", "ok")))

    ok, _ = ADBDeviceManager.enable_internet_adb("1.2.3.4", "pwd", "A3L-00-A0121")

    assert ok is True
    assert seen == [("1.2.3.4", {})]


def test_enable_internet_adb_plink_fallback_receives_timer(monkeypatch):
    plink_calls = []

    monkeypatch.setattr(adm, "protocol_enable_wireless_adb",
                        lambda host, **kwargs: (False, "不支持"))
    monkeypatch.setattr(
        ADBDeviceManager, "_enable_internet_adb_via_plink",
        classmethod(lambda cls, ip, password, timer_ms=None: plink_calls.append(timer_ms)))
    monkeypatch.setattr(
        ADBDeviceManager, "_verify_adb_connect",
        classmethod(lambda cls, ip, device_id: (True, "1.2.3.4:5555", "ok")))

    ok, _ = ADBDeviceManager.enable_internet_adb(
        "1.2.3.4", "pwd", "A3L-00-A0121",
        timer_ms=600000, adb_mode="usb,tcp")

    assert ok is True
    assert plink_calls == [600000]


def test_ensure_adb_connected_forwards_timer_and_mode(monkeypatch):
    calls = []
    pooled = [None, "1.2.3.4:5555"]

    monkeypatch.setattr(
        ADBDeviceManager, "_get_pooled_connection",
        classmethod(lambda cls, ip: pooled.pop(0) if pooled else None))
    monkeypatch.setattr(ADBDeviceManager, "_put_pooled_connection",
                        classmethod(lambda cls, ip, serial: None))
    monkeypatch.setattr(ADBService, "disconnect_device",
                        staticmethod(lambda ip: ("", "", 0)))
    monkeypatch.setattr(ADBService, "connect",
                        staticmethod(lambda ip: ("", "failed", 1)))
    monkeypatch.setattr(adm.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(
        ADBDeviceManager, "enable_internet_adb",
        classmethod(lambda cls, ip, password, device_id, timer_ms=None, adb_mode=None:
                    (calls.append((ip, password, device_id, timer_ms, adb_mode))
                     or (True, "ok"))))

    ok, serial = ADBDeviceManager.ensure_adb_connected(
        "1.2.3.4", "pwd", "A3L-00-A0121",
        timer_ms=600000, adb_mode="usb,tcp")

    assert ok is True and serial == "1.2.3.4:5555"
    assert calls == [("1.2.3.4", "pwd", "A3L-00-A0121", 600000, "usb,tcp")]


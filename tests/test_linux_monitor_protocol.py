"""Linux 协议时间 / 校时 / 播放器启动次数 业务层单测（纯离线打桩）。"""

import threading
import time
from datetime import datetime, timezone

import business.device_monitor_service as dms
from data_models import OperationResult
from service.protocol import linux_sdk1


def _service():
    service = dms.DeviceMonitorService.__new__(  # pylint: disable=no-value-for-parameter
        dms.DeviceMonitorService)
    service.base_dir = "."
    service.device_data = {}
    service._state_lock = threading.RLock()  # pylint: disable=protected-access
    return service


def test_linux_protocol_time_parses_utc_and_handles_failures(monkeypatch):
    service = _service()
    monkeypatch.setattr(
        linux_sdk1, "get_time_info",
        lambda _ip: ({"time": "2026-12-24 14:13:08"}, ""))
    device_dt = service._linux_protocol_time(  # pylint: disable=protected-access
        "C08L-00-A0920", "192.168.81.110")
    assert device_dt == datetime(2026, 12, 24, 14, 13, 8, tzinfo=timezone.utc)

    monkeypatch.setattr(linux_sdk1, "get_time_info", lambda _ip: ({}, "kUnsupportMethod"))
    assert service._linux_protocol_time(  # pylint: disable=protected-access
        "C08L-00-A0920", "192.168.81.110") is None

    monkeypatch.setattr(linux_sdk1, "get_time_info", lambda _ip: ({"time": "bad"}, ""))
    assert service._linux_protocol_time(  # pylint: disable=protected-access
        "C08L-00-A0920", "192.168.81.110") is None


def test_get_device_time_info_prefers_linux_protocol(monkeypatch):
    clock = datetime.now(timezone.utc)
    monkeypatch.setattr(
        linux_sdk1, "get_time_info",
        lambda _ip: ({"time": clock.strftime("%Y-%m-%d %H:%M:%S")}, ""))
    service = _service()
    monkeypatch.setattr(
        service, "_legacy_status",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("不应回落 SSH")))

    formatted, time_diff = service.get_device_time_info(
        "192.168.81.110", "pwd", "C08L-00-A0920")

    assert formatted != "N/A"
    assert isinstance(time_diff, int) and abs(time_diff) <= 5


def test_get_device_time_info_linux_falls_back_to_legacy(monkeypatch):
    monkeypatch.setattr(linux_sdk1, "get_time_info", lambda _ip: ({}, "timeout"))
    service = _service()
    seen = []

    def fake_legacy(*_a):
        seen.append(1)
        return str(int(time.time())), "up 1 day"

    monkeypatch.setattr(service, "_legacy_status", fake_legacy)

    formatted, _time_diff = service.get_device_time_info(
        "192.168.81.110", "pwd", "C08L-00-A0920")

    assert seen == [1]
    assert formatted != "N/A"


def test_set_time_over_linux_protocol_success(monkeypatch):
    now_utc = datetime.now(timezone.utc)
    replies = iter([
        ({"timezone": "(UTC+08:00)Beijing,Chongqing,HongKong,Urumchi",
          "summer": "false", "sync": "none", "time": "2026-12-24 14:13:08",
          "server_list": ""}, ""),
        ({"timezone": "(UTC+08:00)Beijing,Chongqing,HongKong,Urumchi",
          "summer": "false", "sync": "none",
          "time": now_utc.strftime("%Y-%m-%d %H:%M:%S"),
          "server_list": ""}, ""),
    ])
    monkeypatch.setattr(linux_sdk1, "get_time_info", lambda _ip: next(replies))
    seen = {}

    def fake_set(ip, timezone_text, time_utc, **kwargs):
        seen.update(ip=ip, timezone=timezone_text, time=time_utc, kwargs=kwargs)
        return True, "kSuccess"

    monkeypatch.setattr(linux_sdk1, "set_time_info", fake_set)
    service = _service()

    result = service._set_time_over_linux_protocol(  # pylint: disable=protected-access
        "192.168.81.110", "C08L-00-A0920")

    assert isinstance(result, OperationResult) and result.success is True
    assert "协议" in result.data
    assert seen["timezone"].startswith("(UTC+08:00)")
    assert seen["kwargs"]["sync"] == "none"
    assert seen["kwargs"]["summer"] is False


def test_set_time_over_linux_protocol_returns_none_when_not_effective(monkeypatch):
    service = _service()
    monkeypatch.setattr(linux_sdk1, "get_time_info", lambda _ip: ({}, "timeout"))
    assert service._set_time_over_linux_protocol(  # pylint: disable=protected-access
        "192.168.81.110", "C08L-00-A0920") is None

    current = {"timezone": "(UTC+08:00)Beijing", "summer": "false",
               "sync": "none", "time": "2026-12-24 14:13:08", "server_list": ""}
    monkeypatch.setattr(linux_sdk1, "get_time_info", lambda _ip: (current, ""))
    monkeypatch.setattr(linux_sdk1, "set_time_info",
                        lambda *_a, **_k: (False, "kPermissionDenied"))
    assert service._set_time_over_linux_protocol(  # pylint: disable=protected-access
        "192.168.81.110", "C08L-00-A0920") is None

    # 回读时间偏差超过阈值 → 判未生效
    stale = dict(current)
    replies = iter([(current, ""), (stale, "")])
    monkeypatch.setattr(linux_sdk1, "get_time_info", lambda _ip: next(replies))
    monkeypatch.setattr(linux_sdk1, "set_time_info",
                        lambda *_a, **_k: (True, "kSuccess"))
    monkeypatch.setattr(service, "TIME_VERIFY_TOLERANCE_SECONDS", 5)
    assert service._set_time_over_linux_protocol(  # pylint: disable=protected-access
        "192.168.81.110", "C08L-00-A0920") is None


def test_ntptime_checkout_time_linux_prefers_protocol(monkeypatch):
    service = _service()
    calls = []
    monkeypatch.setattr(dms, "USE_PROTOCOL_QUERY", True)
    monkeypatch.setattr(
        service, "_set_time_over_linux_protocol",
        lambda ip, dev: (calls.append(("protocol", ip, dev)),
                         OperationResult(True, data="协议校时"))[1])
    monkeypatch.setattr(
        service, "_set_time_over_ssh",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("协议成功不应回落 SSH")))

    result = service.ntptime_checkout_time(
        "192.168.81.110", "pwd", "C08L-00-A0920", "Linux")

    assert result.success is True and "协议校时" in result.data
    assert calls == [("protocol", "192.168.81.110", "C08L-00-A0920")]


def test_get_start_count_linux_returns_value_or_staged_error(monkeypatch):
    service = _service()
    seen = []

    def fake_read(ip, password, device_id):
        seen.append((ip, password, device_id))
        return "7", ""

    monkeypatch.setattr(dms.ssh_service, "read_linux_start_count", fake_read)
    assert service.get_start_count(
        "192.168.81.110", "pwd", "C08L-00-A0920") == "7"
    assert seen == [("192.168.81.110", "pwd", "C08L-00-A0920")]

    monkeypatch.setattr(dms.ssh_service, "read_linux_start_count",
                        lambda *_a: ("", "脚本执行阶段失败: 不支持"))
    value = service.get_start_count("192.168.81.110", "pwd", "C08L-00-A0920")
    assert value.startswith("Error:") and "脚本执行阶段失败" in value

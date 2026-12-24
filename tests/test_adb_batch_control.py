"""ADB 批量开/关：worker 逐台容错与选择资格校验测试。"""

from service.adb_device_manager import ADBDeviceManager


def test_check_adb_toggle_eligibility_allows_only_all_android():
    ok, reason = ADBDeviceManager.check_adb_toggle_eligibility([
        {"id": "A3L-00-A0121", "ip": "192.168.80.216"},
        {"id": "H16-00-0001", "ip": "192.168.80.217"},
    ])
    assert ok is True
    assert reason == ""


def test_check_adb_toggle_eligibility_rejects_empty_selection():
    ok, reason = ADBDeviceManager.check_adb_toggle_eligibility([])
    assert ok is False
    assert "勾选" in reason


def test_non_android_selection_disables_adb_action():
    """选择中包含 Linux（非 Android）设备时禁用并说明原因。"""
    ok, reason = ADBDeviceManager.check_adb_toggle_eligibility([
        {"id": "A3L-00-A0121", "ip": "192.168.80.216"},
        {"id": "C16L-D24-0F308", "ip": "192.168.80.10"},
    ])
    assert ok is False
    assert "Android" in reason
    assert "C16L-D24-0F308" in reason


def _run_worker(worker):
    done = []
    finished = []
    worker.device_done.connect(lambda d, ok, msg: done.append((d, ok, msg)))
    worker.finished_signal.connect(lambda ok, total: finished.append((ok, total)))
    worker.run()
    return done, finished


def test_adb_worker_batch_partial_failure_continues(monkeypatch):
    """单台失败/异常不阻断后续设备，逐台回报并汇总成功数。"""
    from ui.workers import adb_enable_worker as worker_mod

    calls = []

    def fake_set_development(ip, mode, timer_ms):
        calls.append((ip, mode, timer_ms))
        if ip == "10.0.0.2":
            return False, "设备无响应"
        if ip == "10.0.0.3":
            raise RuntimeError("boom")
        return True, f"已开启 {ip}"

    monkeypatch.setattr(worker_mod, "set_development", fake_set_development)
    worker = worker_mod.AdbControlWorker(
        [("A3L-1", "10.0.0.1"), ("A3L-2", "10.0.0.2"),
         ("A3L-3", "10.0.0.3"), ("A3L-4", "10.0.0.4")],
        action="enable", timer_ms=0)
    done, finished = _run_worker(worker)

    assert calls == [
        ("10.0.0.1", "usb,tcp", 0),
        ("10.0.0.2", "usb,tcp", 0),
        ("10.0.0.3", "usb,tcp", 0),
        ("10.0.0.4", "usb,tcp", 0),
    ]
    assert [item[0] for item in done] == ["A3L-1", "A3L-2", "A3L-3", "A3L-4"]
    assert [item[1] for item in done] == [True, False, False, True]
    assert done[1][2] == "设备无响应"
    assert "boom" in done[2][2]
    assert finished == [(2, 4)]


def test_adb_worker_disable_calls_disable_all_and_enable_passes_timer(monkeypatch):
    from ui.workers import adb_enable_worker as worker_mod

    disabled = []
    monkeypatch.setattr(worker_mod, "disable_all_adb",
                        lambda ip: (disabled.append(ip) or (True, "已关闭")))
    worker = worker_mod.AdbControlWorker([("A3L-1", "10.0.0.1")], action="disable")
    done, finished = _run_worker(worker)
    assert disabled == ["10.0.0.1"]
    assert done == [("A3L-1", True, "已关闭")]
    assert finished == [(1, 1)]

    enabled = []
    monkeypatch.setattr(worker_mod, "set_development",
                        lambda ip, mode, timer: (enabled.append((ip, mode, timer))
                                                 or (True, "ok")))
    worker = worker_mod.AdbControlWorker([("A3L-1", "10.0.0.1")],
                                         action="enable", timer_ms=60000)
    _run_worker(worker)
    assert enabled == [("10.0.0.1", "usb,tcp", 60000)]

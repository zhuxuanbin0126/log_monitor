"""离线设备处理：派发前 TCP 探测 + 汇总里的「离线未完成」口径（不触网）。"""

import threading
import types

import ui.serial_query_manager as sqm
from ui.query_result_presenter import QueryResultPresenter


class _Conn:
    """最小可用的 socket 替身（支持 with 语句）。"""

    def __init__(self, addr):
        self.addr = addr

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def _patch_create(monkeypatch, open_port):
    opened = []

    def fake_create(addr, timeout=None):  # pylint: disable=unused-argument
        opened.append(addr)
        if addr[1] != open_port:
            raise OSError("connection refused")
        return _Conn(addr)

    monkeypatch.setattr(sqm.socket, "create_connection", fake_create)
    return opened


def test_probe_android_accepts_adb_port(monkeypatch):
    """协议端口不通但网络 ADB 5555 通 → 视为在线，不再白等协议超时。"""
    opened = _patch_create(monkeypatch, open_port=5555)

    assert sqm.SerialQueryManager._probe_device("H16-00-0001", "10.0.0.5") is True
    assert [port for _ip, port in opened] == [sqm.PROTOCOL_PORT, 5555]


def test_probe_linux_only_tries_ssh(monkeypatch):
    opened = _patch_create(monkeypatch, open_port=22)

    assert sqm.SerialQueryManager._probe_device("C16L-D24-0F308", "10.0.0.6") is True
    assert [port for _ip, port in opened] == [22]


def test_linux_start_count_dispatches_to_service(monkeypatch):
    """Linux 启动次数查询：不再短路，交给业务层用 SSH 脚本取数。"""
    import business.device_monitor_service as dms

    monkeypatch.setattr(
        dms.DeviceMonitorService, "get_start_count",
        lambda self, ip, password, device_id: "5")

    manager = sqm.SerialQueryManager.__new__(  # pylint: disable=no-value-for-parameter
        sqm.SerialQueryManager)
    manager.query_type = "start_count"
    manager._current_device = ""
    manager.switch_log_file = None
    manager.custom_file_paths = None
    manager.query_count = [0]
    manager._csv_lock = threading.Lock()
    manager._set_state = lambda *args, **kwargs: None
    emitted = []
    manager.result_signal = types.SimpleNamespace(
        emit=lambda device_id, results: emitted.append((device_id, results)))
    manager.state_signal = types.SimpleNamespace(emit=lambda *args: None)
    manager.error_signal = types.SimpleNamespace(emit=lambda *args: None)

    manager._process_single_device("C08L-00-A0920", "192.168.81.110", "pwd", "Linux")

    assert emitted == [("C08L-00-A0920", {"start_count": "5"})]


def test_linux_start_count_requires_ssh_precheck(monkeypatch):
    """Linux 启动次数派发前先做 SSH 预检（协议临时开启），不再直接判不支持。"""
    task = _GlobalTaskStub()
    monkeypatch.setattr(sqm, "GLOBAL_TASK", task)
    seen = []
    monkeypatch.setattr(
        sqm.ssh_service, "ensure_ssh_available",
        lambda ip, device_id, **_kw: (seen.append((ip, device_id)), (True, "SSH 可用"))[1])
    manager = _parallel_manager("start_count")
    dispatched = []
    monkeypatch.setattr(
        manager, "_process_single_device",
        lambda *args, **kwargs: dispatched.append((args, kwargs)))
    device = ("C08L-00-A0920", "192.168.81.110", "pwd", "Linux")

    manager._process_parallel([device], 1, 1)

    assert seen == [("192.168.81.110", "C08L-00-A0920")]
    assert dispatched == [((("C08L-00-A0920", "192.168.81.110", "pwd", "Linux")),
                            {"needs_adb": False})]
    assert task.done == [device]


def test_linux_screenshot_skips_ssh_precheck(monkeypatch):
    """Linux 截图走 10001 GetScreenshot2 协议，派发前不做 SSH 预检。"""
    task = _GlobalTaskStub()
    monkeypatch.setattr(sqm, "GLOBAL_TASK", task)

    def fail_precheck(*_args, **_kwargs):
        raise AssertionError("Linux 截图不应触发 SSH 预检")

    monkeypatch.setattr(sqm.ssh_service, "ensure_ssh_available", fail_precheck)
    assert "screenshot" in sqm.SerialQueryManager.LINUX_PROTOCOL_ONLY_TYPES
    manager = _parallel_manager("screenshot")
    dispatched = []
    monkeypatch.setattr(
        manager, "_process_single_device",
        lambda *args, **kwargs: dispatched.append((args, kwargs)))
    device = ("C08L-00-A0920", "192.168.81.110", "pwd", "Linux")

    manager._process_parallel([device], 1, 1)

    assert dispatched == [
        (("C08L-00-A0920", "192.168.81.110", "pwd", "Linux"), {"needs_adb": False})
    ]
    assert task.done == [device]
    assert manager.offline_devices == []


def test_probe_reports_offline_when_no_port_answers(monkeypatch):
    _patch_create(monkeypatch, open_port=None)      # 所有端口都失败

    assert sqm.SerialQueryManager._probe_device("H8-26-A0657", "10.0.0.7") is False
    assert sqm.SerialQueryManager._probe_device("D16-DB00-A0045", "10.0.0.8") is False


def test_summary_lists_offline_devices_separately():
    logs = []
    presenter = QueryResultPresenter(lambda msg, **kw: logs.append(msg))
    presenter.show_summary(
        'all', 12, ['A'] * 9, ['C'],
        elapsed='9.2s',
        offline=[('H8-26-A0657', '192.168.81.141', 'pwd', 'Android'),
                 ('D16-DB00-A0045', '192.168.80.127', 'pwd', 'Linux')],
    )
    text = "\n".join(logs)

    assert '离线未完成: 2 台' in text
    assert 'H8-26-A0657(192.168.81.141)' in text
    assert '继续执行上一个任务' in text
    assert '查询成功: 9 台' in text and '查询失败: 1 台' in text


def test_legacy_android_task_uses_temp_usb_tcp_adb(monkeypatch):
    """协议不可用的安卓任务：派发前置开启传临时时长 + usb,tcp 双模式。"""
    import business.device_monitor_service as dms

    calls = []

    class _FakeMonitor:
        def __init__(self, dev_type):
            self.dev_type = dev_type

        def upgrade_program(self, *args, **kwargs):  # pylint: disable=unused-argument
            return types.SimpleNamespace(message="ok")

    monkeypatch.setattr(dms, "DeviceMonitorService", _FakeMonitor)
    monkeypatch.setattr(sqm.ADBService, "disconnect_device",
                        staticmethod(lambda ip: ("", "", 0)))
    monkeypatch.setattr(sqm.SerialQueryManager, "msleep",
                        staticmethod(lambda ms: None))
    monkeypatch.setattr(sqm.ADBDeviceManager, "get_cached_status",
                        classmethod(lambda cls, device_id: "未开启"))
    monkeypatch.setattr(
        sqm.ADBDeviceManager, "ensure_adb_connected",
        classmethod(lambda cls, ip, password, device_id, **kwargs:
                    (calls.append((ip, password, device_id, kwargs)) or (False, ""))))

    manager = sqm.SerialQueryManager.__new__(  # pylint: disable=no-value-for-parameter
        sqm.SerialQueryManager)
    manager.query_type = "upgrade_program"
    manager.switch_log_file = None
    manager.custom_file_paths = None
    manager.query_count = [0]
    manager._csv_lock = threading.Lock()
    manager._current_device = ""
    manager._set_state = lambda *args, **kwargs: None
    signal_stub = types.SimpleNamespace(emit=lambda *args: None)
    manager.state_signal = signal_stub
    manager.result_signal = signal_stub
    manager.error_signal = signal_stub

    manager._process_single_device(
        "A3L-00-A0121", "10.0.0.9", "pwd", "Android", needs_adb=True)

    assert calls == [(
        "10.0.0.9", "pwd", "A3L-00-A0121",
        {"timer_ms": sqm.ADB_TIMER_TEMP_MS, "adb_mode": sqm.ADB_MODE_BOTH},
    )]


# ---------------------------------------------------------------- SSH 前置预检

def _ssh_manager(query_type):
    manager = sqm.SerialQueryManager.__new__(  # pylint: disable=no-value-for-parameter
        sqm.SerialQueryManager)
    manager.query_type = query_type
    return manager


def test_linux_precheck_reports_manual_ssh_prompt_with_device_identity(monkeypatch):
    """常规系列 SSH 不可用：必须明确提示人工开启（含设备 ID/IP），不得静默失败。"""
    seen = []

    def fake_ensure(ip, device_id, **_kw):
        seen.append((ip, device_id))
        return False, (f"设备 {device_id} ({ip}) SSH 不可用（TCP 22 不可达）："
                       f"该机型为常规系列（Linux），不支持 MagicPlayer 协议，"
                       f"无法远程开启 SSH，请人工开启 SSH 后重试")

    monkeypatch.setattr(sqm.ssh_service, "ensure_ssh_available", fake_ensure)

    proceed, notice = _ssh_manager("output_log")._ensure_ssh_before_dispatch(
        "D16-DB00-A0045", "192.168.80.127")

    assert proceed is False
    assert seen == [("192.168.80.127", "D16-DB00-A0045")]
    assert notice and notice.startswith("SSH:")
    assert "D16-DB00-A0045" in notice and "192.168.80.127" in notice
    assert "人工开启 SSH" in notice


def test_linux_precheck_proceeds_silently_when_ssh_available(monkeypatch):
    monkeypatch.setattr(sqm.ssh_service, "ensure_ssh_available",
                        lambda ip, device_id, **_kw: (True, f"SSH 可用（{ip}）"))

    proceed, notice = _ssh_manager("output_log")._ensure_ssh_before_dispatch(
        "C16L-D24-0F308", "10.0.0.6")

    assert (proceed, notice) == (True, None)


def test_android_precheck_skips_ssh_for_protocol_only_task(monkeypatch):
    calls = []
    monkeypatch.setattr(sqm.ssh_service, "ensure_ssh_available",
                        lambda *a, **k: (calls.append(1), (False, "x"))[1])

    proceed, notice = _ssh_manager("all")._ensure_ssh_before_dispatch(
        "A3L-00-A0121", "10.0.0.9")

    assert (proceed, notice) == (True, None)
    assert calls == []


def test_android_ssh_task_reports_protocol_stage_failure_but_continues(monkeypatch):
    """协议可用机型：探测失败→协议开启失败按阶段告警，但不阻断其它通道。"""
    seen = []

    def fake_ensure(ip, device_id, **_kw):
        seen.append((ip, device_id))
        return False, (f"设备 {device_id} ({ip}) SSH 不可用（TCP 22 不可达），"
                       f"协议开启 SSH 失败：设备无响应")

    monkeypatch.setattr(sqm.ssh_service, "ensure_ssh_available", fake_ensure)

    proceed, notice = _ssh_manager("output_log")._ensure_ssh_before_dispatch(
        "A3L-00-A0121", "10.0.0.9")

    assert proceed is True                       # 仍继续走协议/ADB
    assert seen == [("10.0.0.9", "A3L-00-A0121")]
    assert notice and notice.startswith("SSH:")
    assert "协议开启 SSH 失败" in notice
    assert "A3L-00-A0121" in notice and "10.0.0.9" in notice


def test_android_ssh_task_reports_protocol_enable_success(monkeypatch):
    monkeypatch.setattr(
        sqm.ssh_service, "ensure_ssh_available",
        lambda ip, device_id, **_kw: (
            True,
            f"设备 {device_id} ({ip}) SSH 原不可用，"
            f"已通过协议开启 SSH（临时 1800000ms）并重新连通"))

    proceed, notice = _ssh_manager("clean_switch")._ensure_ssh_before_dispatch(
        "A3L-00-A0121", "10.0.0.9")

    assert proceed is True
    assert notice and notice.startswith("SSH:")
    assert "已通过协议开启 SSH" in notice and "1800000ms" in notice


class _SignalStub:
    def __init__(self):
        self.emitted = []

    def emit(self, *args):
        self.emitted.append(args)


class _GlobalTaskStub:
    def __init__(self):
        self.current = None
        self.done = []

    def set_current(self, value):
        self.current = value

    def mark_done(self, device_info):
        self.done.append(device_info)

    def should_stop(self):
        return False


def _parallel_manager(query_type):
    manager = sqm.SerialQueryManager.__new__(  # pylint: disable=no-value-for-parameter
        sqm.SerialQueryManager)
    manager.query_type = query_type
    manager.offline_devices = []
    manager.is_running = True
    manager.query_count = [0]
    manager._csv_lock = threading.Lock()
    manager._current_device = ""
    manager.state_signal = _SignalStub()
    manager.result_signal = _SignalStub()
    manager.error_signal = _SignalStub()
    manager.progress_signal = _SignalStub()
    manager.switch_log_file = None
    manager.custom_file_paths = None
    manager._set_state = lambda *args, **kwargs: None
    return manager


def test_linux_ssh_failure_emits_explicit_notice_and_skips_dispatch(monkeypatch):
    """常规系列 SSH 预检失败：UI 收到含 ID/IP 的明确提示，且不派发任务。"""
    task = _GlobalTaskStub()
    monkeypatch.setattr(sqm, "GLOBAL_TASK", task)
    monkeypatch.setattr(
        sqm.ssh_service, "ensure_ssh_available",
        lambda ip, device_id, **_kw: (
            False,
            f"设备 {device_id} ({ip}) SSH 不可用（TCP 22 不可达）："
            f"该机型为常规系列（Linux），不支持 MagicPlayer 协议，"
            f"无法远程开启 SSH，请人工开启 SSH 后重试"))
    manager = _parallel_manager("output_log")
    monkeypatch.setattr(
        manager, "_process_single_device",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("SSH 不可用时不应派发任务")))
    device = ("D16-DB00-A0045", "192.168.80.127", "pwd", "Linux")

    count = manager._process_parallel([device], 1, 1)

    assert count == 1
    assert manager.offline_devices == [device]     # 保留补跑资格
    assert task.done == []                        # 未标记完成，可续跑
    notices = [args[1] for args in manager.state_signal.emitted
               if len(args) > 1 and str(args[1]).startswith("SSH:")]
    assert notices and "D16-DB00-A0045" in notices[0]
    assert "192.168.80.127" in notices[0] and "人工开启 SSH" in notices[0]


def test_linux_ssh_available_dispatches_task(monkeypatch):
    task = _GlobalTaskStub()
    monkeypatch.setattr(sqm, "GLOBAL_TASK", task)
    monkeypatch.setattr(sqm.ssh_service, "ensure_ssh_available",
                        lambda ip, device_id, **_kw: (True, f"SSH 可用（{ip}）"))
    manager = _parallel_manager("output_log")
    calls = []
    monkeypatch.setattr(manager, "_process_single_device",
                        lambda *args, **kwargs: calls.append((args, kwargs)))
    device = ("C16L-D24-0F308", "10.0.0.6", "pwd", "Linux")

    count = manager._process_parallel([device], 1, 1)

    assert count == 1
    assert calls == [
        (("C16L-D24-0F308", "10.0.0.6", "pwd", "Linux"), {"needs_adb": False})
    ]
    assert task.done == [device]
    assert manager.offline_devices == []

"""批量任务进度、日志时间戳与设备列表列全选测试（离屏、不触网）。"""

import os
import re
import time
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest


def _qt_app():
    try:
        from PySide6.QtWidgets import QApplication
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"PySide6 不可用: {exc}")
    try:
        return QApplication.instance() or QApplication([])
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"Qt 离屏环境不可用: {exc}")


@pytest.fixture(scope="module")
def qapp():
    return _qt_app()


def _pump_until(qapp, predicate, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    qapp.processEvents()
    return bool(predicate())


# ---------------------------------------------------------------- 列「全部显示」

def test_column_show_all_toggles_columns_and_refresh_readback(qapp):
    from ui.device_list_view import DeviceListView
    from ui.main_window import MainWindow

    view = DeviceListView()
    table = view.device_table
    optional = sorted(view.column_checkboxes)
    assert optional == list(range(3, 12))
    assert view.show_all_columns_check.text() == "全部显示"
    assert view.show_all_columns_check.isChecked() is False
    for column in optional:
        assert table.isColumnHidden(column) is (column not in (3, 4))

    ssh_checked = []
    view.column_checkboxes[11].checkStateChanged.connect(lambda _state: ssh_checked.append(True))
    view.show_all_columns_check.setChecked(True)

    assert all(box.isChecked() for box in view.column_checkboxes.values())
    assert all(not table.isColumnHidden(column) for column in optional)
    assert ssh_checked, "全选应触发 SSH 列勾选信号（主窗口据此回读状态）"
    # 主窗口的 SSH 列可见判断随之变为 True
    fake_window = SimpleNamespace(device_list_view=view)
    assert MainWindow._ssh_column_visible(fake_window) is True  # pylint: disable=protected-access

    # 全选后刷新表格：默认隐藏列（有线ADB/SSH）内容正常写入且仍可见
    view.update_device_table([{
        "id": "A3L-00-A0121", "ip": "10.0.0.1", "password": "p",
        "mac_address": "AA", "device_name": "dev", "system_type": "Android",
        "ota_version": "1.0", "main_version": "2.0",
        "adb_status": "开启", "adb_usb_status": "未开启", "ssh_status": "开启",
    }])
    assert table.item(0, 10).text() == "未开启"
    assert table.item(0, 11).text() == "开启"
    assert table.isColumnHidden(10) is False and table.isColumnHidden(11) is False

    # 再次操作取消全选：可选列全部隐藏，必显示列（0/1/2）保持可见
    view.show_all_columns_check.setChecked(False)
    assert all(not box.isChecked() for box in view.column_checkboxes.values())
    assert all(table.isColumnHidden(column) for column in optional)
    for column in (0, 1, 2):
        assert table.isColumnHidden(column) is False

    # 逐列勾选全部后「全部显示」自动同步为已勾选；取消一列后同步为未勾选
    for box in view.column_checkboxes.values():
        box.setChecked(True)
    assert view.show_all_columns_check.isChecked() is True
    view.column_checkboxes[5].setChecked(False)
    assert view.show_all_columns_check.isChecked() is False


# ---------------------------------------------------------------- 时间戳格式

def test_logs_default_to_timestamp_format(qapp):
    from ui.main_window import MainWindow
    from ui.result_display_view import ResultDisplayView

    view = ResultDisplayView()
    view.log("普通日志")
    view.log("警告日志", is_warning=True)
    lines = view.get_log_text().splitlines()
    pattern = re.compile(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] ")
    assert len(lines) == 2
    assert all(pattern.match(line) for line in lines)
    assert lines[0].endswith("普通日志") and lines[1].endswith("警告日志")

    captured = []

    def _capture(message, is_error=False, is_warning=False, stamp=False):
        captured.append((message, is_error, is_warning, stamp))

    fake = MainWindow.__new__(MainWindow)  # pylint: disable=no-value-for-parameter
    fake.result_display_view = SimpleNamespace(log=_capture)
    MainWindow.log(fake, "关键步骤")
    assert captured[-1] == ("关键步骤", False, False, True)


# ---------------------------------------------------------------- 批量进度信号

def test_adb_worker_progress_partial_failure_and_interrupt(monkeypatch):
    from ui.workers import adb_enable_worker as worker_mod

    def fake_set_development(ip, _mode, _timer_ms):
        if ip == "10.0.0.2":
            return False, "设备无响应"
        return True, f"已开启 {ip}"

    monkeypatch.setattr(worker_mod, "set_development", fake_set_development)
    worker = worker_mod.AdbControlWorker(
        [("A3L-1", "10.0.0.1"), ("A3L-2", "10.0.0.2"), ("A3L-3", "10.0.0.3")],
        action="enable", timer_ms=0)
    progress, elapsed, done, finished = [], [], [], []
    worker.progress_count.connect(lambda d, t: progress.append((d, t)))
    worker.device_elapsed.connect(lambda device_id, seconds: elapsed.append((device_id, seconds)))
    worker.device_done.connect(lambda device_id, ok, message: done.append((device_id, ok, message)))
    worker.finished_signal.connect(lambda ok, total: finished.append((ok, total)))
    worker.run()

    assert progress == [(1, 3), (2, 3), (3, 3)]
    assert finished == [(2, 3)]
    assert [item[1] for item in done] == [True, False, True]
    assert [item[0] for item in elapsed] == ["A3L-1", "A3L-2", "A3L-3"]
    assert all(seconds >= 0 for _device_id, seconds in elapsed)

    # 中断：处理完第一台后停止，进度停在已处理数 1/3（不推进到 3/3）
    stopped = worker_mod.AdbControlWorker(
        [("A3L-1", "10.0.0.1"), ("A3L-2", "10.0.0.2"), ("A3L-3", "10.0.0.3")],
        action="enable", timer_ms=0)
    progress2 = []
    stopped.progress_count.connect(lambda d, t: progress2.append((d, t)))
    stopped.device_done.connect(lambda *_args: stopped.stop())
    stopped.run()
    assert stopped.was_stopped is True
    assert progress2 == [(1, 3)]


def test_ssh_worker_progress_partial_failure(monkeypatch):
    from service import ssh_service
    from service.protocol import set_query
    from ui.main_window import SshControlWorker

    def fake_set_ssh(ip, _enable, _timer_ms=None):
        if ip == "10.0.0.9":
            return False, "协议返回 kUnsupportMethod"
        return True, "已开启"

    monkeypatch.setattr(set_query, "set_ssh", fake_set_ssh)
    monkeypatch.setattr(ssh_service, "set_linux_ssh", lambda *a, **k: (True, "已开启"))
    worker = SshControlWorker(
        [("A3L-00-A0121", "10.0.0.1"), ("C08L-00-A0920", "10.0.0.2"),
         ("B8H-26-00265", "10.0.0.9")],
        action="enable", timer_ms=0)
    progress, done = [], []
    worker.progress_count.connect(lambda d, t: progress.append((d, t)))
    worker.device_done.connect(lambda device_id, ok, message: done.append((device_id, ok, message)))
    worker.run()

    assert progress == [(1, 3), (2, 3), (3, 3)]
    assert [ok for _device_id, ok, _message in done] == [True, True, False]


def test_protocol_program_worker_progress_partial_failure_and_interrupt(monkeypatch):
    from ui.workers import protocol_program_worker as worker_mod

    def fake_send(device_id, _ip, _password, _path, progress=None, cancel_event=None):
        if device_id.endswith("-2"):
            return SimpleNamespace(success=False, error="下发校验失败", message="")
        return SimpleNamespace(success=True, error="", message=f"{device_id} 成功")

    monkeypatch.setattr(worker_mod.ProtocolProgramService, "send_program",
                        staticmethod(fake_send))
    worker = worker_mod.ProtocolProgramWorker([
        ("A3L-1", "10.0.0.1", "p", "/tmp/a"),
        ("A3L-2", "10.0.0.2", "p", "/tmp/a"),
        ("A3L-3", "10.0.0.3", "p", "/tmp/a"),
    ])
    progress, done, elapsed, finished = [], [], [], []
    worker.progress_count.connect(lambda d, t: progress.append((d, t)))
    worker.item_done.connect(lambda device_id, ok, message: done.append((device_id, ok, message)))
    worker.device_elapsed.connect(lambda device_id, seconds: elapsed.append(device_id))
    worker.finished_all.connect(lambda ok, total: finished.append((ok, total)))
    worker.run()

    assert progress == [(1, 3), (2, 3), (3, 3)]
    assert finished == [(2, 3)]
    assert [ok for _device_id, ok, _message in done] == [True, False, True]
    assert elapsed == ["A3L-1", "A3L-2", "A3L-3"]

    stopped = worker_mod.ProtocolProgramWorker([
        ("A3L-1", "10.0.0.1", "p", "/tmp/a"),
        ("A3L-2", "10.0.0.2", "p", "/tmp/a"),
    ])
    progress2 = []
    stopped.progress_count.connect(lambda d, t: progress2.append((d, t)))
    stopped.item_done.connect(lambda *_args: stopped.stop())
    stopped.run()
    assert stopped.was_stopped is True
    assert progress2 == [(1, 2)]


def test_program_export_worker_progress_partial_failure_and_interrupt(monkeypatch, tmp_path):
    from ui.workers import program_export_worker as worker_mod

    def fake_export(device_id, _ip, _password, _base):
        if device_id.endswith("-2"):
            return SimpleNamespace(success=False, error="拉取失败", data="")
        target = tmp_path / device_id / "project.tar.gz"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"payload")
        return SimpleNamespace(success=True, error="", data=str(target))

    monkeypatch.setattr(worker_mod.ProgramExportService, "export_program",
                        staticmethod(fake_export))
    monkeypatch.setattr(worker_mod, "parse_package", lambda *a, **k: SimpleNamespace())
    worker = worker_mod.ProgramExportWorker(
        [("A3L-1", "10.0.0.1", "p"), ("A3L-2", "10.0.0.2", "p"), ("A3L-3", "10.0.0.3", "p")],
        str(tmp_path))
    progress, done, elapsed = [], [], []
    worker.progress_count.connect(lambda d, t: progress.append((d, t)))
    worker.item_done.connect(lambda device_id, ok, message: done.append((device_id, ok, message)))
    worker.device_elapsed.connect(lambda device_id, seconds: elapsed.append(device_id))
    worker.run()

    assert progress == [(1, 3), (2, 3), (3, 3)]
    assert [ok for _device_id, ok, _message in done] == [True, False, True]
    assert elapsed == ["A3L-1", "A3L-2", "A3L-3"]

    stopped = worker_mod.ProgramExportWorker(
        [("A3L-1", "10.0.0.1", "p"), ("A3L-2", "10.0.0.2", "p")], str(tmp_path))
    progress2 = []
    stopped.progress_count.connect(lambda d, t: progress2.append((d, t)))
    stopped.item_done.connect(lambda *_args: stopped.stop())
    stopped.run()
    assert stopped.was_stopped is True
    assert progress2 == [(1, 2)]


# ---------------------------------------------------------------- 主窗口离屏集成

_DEVICE_ID_RE = re.compile(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] ")


def _demo_devices(count=20):
    return [
        {
            "id": f"A3L-00-A{index:04d}",
            "ip": f"10.0.0.{index}",
            "password": "pwd",
            "mac_address": f"AA:BB:CC:DD:EE:{index:02d}",
            "device_name": f"演示设备{index}",
            "system_type": "Android",
            "ota_version": "1.0",
            "main_version": "2.0",
            "adb_status": "开启",
            "adb_usb_status": "关闭",
            "ssh_status": "开启",
        }
        for index in range(1, count + 1)
    ]


def _progress_values(messages, label, total):
    pattern = re.compile(rf"{re.escape(label)}\s+(\d+)/{total}")
    values = []
    for message in messages:
        match = pattern.search(message or "")
        if match:
            values.append(int(match.group(1)))
    return values


def _assert_monotonic(values, total):
    assert values, "状态栏未收到任何进度更新"
    assert values == sorted(values), f"进度非单调递增: {values}"
    assert values[0] in (0, 1), values
    assert values[-1] == total, values
    assert len(set(values)) >= 2
    assert set(range(1, total + 1)).issubset(set(values)), values


def test_mainwindow_offscreen_progress_logs_and_layout_preview(qapp, monkeypatch):
    import ui.main_window as mw_module
    import ui.serial_query_manager as sqm
    import ui.workers.monitor_first_check_worker as first_check_mod
    from service.task_control import TaskControl
    from ui.control_panel import ControlPanel

    monkeypatch.setattr(mw_module.MainWindow, "_start_startup_update_check", lambda self: None)
    monkeypatch.setattr(mw_module.MainWindow, "_restore_pending_task", lambda self: None)
    monkeypatch.setattr(mw_module.FileService, "init_log_files",
                        staticmethod(lambda *_a, **_k: None))
    monkeypatch.setattr(mw_module.QMessageBox, "question",
                        staticmethod(lambda *_a, **_k: mw_module.QMessageBox.StandardButton.No))

    class FakeMonitorService:
        def __init__(self, dev_type):
            self.dev_type = dev_type
            self.device_data = {}

        def check_device_status(self, device_id, _ip, _password,
                                monitor_time=True, monitor_boot=True,
                                monitor_start_count=True):
            time.sleep(0.004)
            if device_id.endswith("0005"):
                raise RuntimeError("模拟离线")
            self.device_data[device_id] = {
                "initial_card_time": "2026-10-19 10:00:00",
                "initial_boot_time": "2026-10-18 09:00",
                "initial_start_count": "2",
                "initial_time_diff": 1,
            }
            if device_id.endswith("0007"):
                return [{"type": "启动时间误差", "process": "演示", "difference": "10s"}]
            return []

        def capture_screenshot(self, *_a, **_k):  # pragma: no cover - 本用例关闭截图
            raise AssertionError("未开启截图")

    monkeypatch.setattr(first_check_mod, "DeviceMonitorService", FakeMonitorService)

    task = TaskControl(checkpoint_path=None)
    monkeypatch.setattr(mw_module, "GLOBAL_TASK", task)
    monkeypatch.setattr(sqm, "GLOBAL_TASK", task)
    monkeypatch.setattr(sqm, "get_device_status", lambda _ip: {"ok": True})
    monkeypatch.setattr(sqm.SerialQueryManager, "_probe_device",
                        staticmethod(lambda *_a, **_k: True))

    def fake_process_single(manager_self, device_id, ip, password, system_type,
                            needs_adb=False):
        time.sleep(0.008)
        if device_id.endswith("0012"):
            elapsed_msg = f"查询设备 {device_id} ({ip}) 时出错: 模拟查询失败"
            manager_self.error_signal.emit(device_id, elapsed_msg)
            return
        manager_self.result_signal.emit(device_id, {
            "device_time": {"formatted_remote_time": "2026-10-19 10:00:00", "time_diff": 1},
            "boot_time": {"formatted_uptime": "1天2时", "boot_time": "2026-10-18T09:00:00"},
            "start_count": "2",
            "sum_switch": f"{device_id} 当前开关机次数为：10 网络开关机次数为：4",
            "switch_count": 10,
            "network_count": 4,
        })

    monkeypatch.setattr(sqm.SerialQueryManager, "_process_single_device",
                        fake_process_single)

    window = mw_module.MainWindow()
    try:
        devices = _demo_devices(20)
        window.devices = [dict(item) for item in devices]
        window.device_list_view.update_device_table(devices)
        window.device_list_view.set_selected_devices({item["id"] for item in devices})

        messages = []
        window.statusBar().messageChanged.connect(messages.append)

        # 1) 首次检查：20 台设备，第 5 台离线、第 7 台报错
        window.start_monitor(60, True, True, True, False, "./shots")
        assert _pump_until(qapp, lambda: window.monitor_check_worker is None, 8.0)
        first_values = _progress_values(messages, "首次检查", 20)
        _assert_monotonic(first_values, 20)
        assert any("首次检查 完成 20/20" in message for message in messages), messages[-3:]

        log_text = window.result_display_view.get_log_text()
        log_lines = [line for line in log_text.splitlines() if line.strip()]
        assert log_lines and all(_DEVICE_ID_RE.match(line) for line in log_lines)
        assert any("首次检查完成：已处理 20/20 台" in line and "总耗时" in line
                   for line in log_lines)
        assert any("首次检查失败设备：A3L-00-A0005" in line and "模拟离线" in line
                   for line in log_lines)
        assert any("首次检查失败设备：A3L-00-A0007" in line and "存在错误" in line
                   for line in log_lines)

        # 2) 批量查询全部：20 台，第 12 台失败
        messages.clear()
        window._export_cached_query_results = lambda *_a, **_k: ""  # pylint: disable=protected-access
        window.query_selected("all")
        assert _pump_until(
            qapp,
            lambda: (window.serial_manager is not None
                     and not window.serial_manager.isRunning()
                     and window._task_started_at is None),
            8.0)
        query_values = _progress_values(copy_messages(messages), "查询全部", 20)
        _assert_monotonic(query_values, 20)
        assert any("查询全部 完成 20/20" in message
                   and "成功 19，失败 1" in message for message in messages), messages[-3:]

        log_text = window.result_display_view.get_log_text()
        log_lines = [line for line in log_text.splitlines() if line.strip()]
        assert any("失败设备：A3L-00-A0012" in line and "模拟查询失败" in line
                   for line in log_lines)
        assert any("查询汇总" in line for line in log_lines)
        assert all(_DEVICE_ID_RE.match(line) for line in log_lines)

        # 3) 渲染控制面板与主窗口（1280×720、1920×1080）
        out_dir = Path(__file__).resolve().parent.parent / "output" / "layout_preview"
        out_dir.mkdir(parents=True, exist_ok=True)
        for width, height in ((1280, 720), (1920, 1080)):
            window.showNormal()
            window.resize(width, height)
            window.show()
            qapp.processEvents()
            pixmap = window.grab()
            assert (pixmap.width(), pixmap.height()) == (width, height)
            target = out_dir / f"main_window_{width}x{height}.png"
            assert pixmap.save(str(target)) and target.stat().st_size > 0

            panel = ControlPanel()
            panel.resize(width, height)
            panel.show()
            qapp.processEvents()
            try:
                panel_pixmap = panel.grab()
                assert (panel_pixmap.width(), panel_pixmap.height()) == (width, height)
                panel_target = out_dir / f"control_panel_{width}x{height}.png"
                assert panel_pixmap.save(str(panel_target))
                assert panel_target.stat().st_size > 0
            finally:
                panel.close()
                qapp.processEvents()
    finally:
        window.close()
        qapp.processEvents()


def copy_messages(messages):
    """复制状态栏消息列表，避免持续回调时遍历可变列表。"""
    return list(messages)

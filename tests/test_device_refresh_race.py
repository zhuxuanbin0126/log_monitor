"""设备刷新竞争回归：扫描进行中连续变更筛选条件（离屏，不触网）。

复现旧实现的两类崩溃路径：
1. 旧线程的 queued ``finished_signal`` 把已经指向新代次的 ``controller._thread`` 置空，
   新 QThread 被 Python GC 时仍在运行 → ``QThread: Destroyed while thread is still running``；
2. 旧代次的设备/补全结果在筛选条件变更后继续回写新代次的设备表。

本文件用假找卡线程 + 假补全管理器，只验证控制器/主窗口的代次隔离与线程生命周期。
"""

import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from PySide6.QtCore import QObject, QThread, QTimer, Signal, qInstallMessageHandler
from PySide6.QtWidgets import QApplication


DEVICES = (
    ("H16-26-A0419", "192.168.81.94"),
    ("A3L-00-A0121", "192.168.80.216"),
    ("Q910-00-0001", "192.168.81.111"),
)

_FORBIDDEN_QT_MESSAGES = (
    "QThread: Destroyed while thread is still running",
    "wrapped C/C++ object",
    "QThreadPool: Destroyed while thread is still running",
    "Timers cannot be stopped from another thread",
)


@pytest.fixture(scope="module")
def qapp():
    try:
        return QApplication.instance() or QApplication([])
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"Qt 离屏环境不可用: {exc}")


class _StubDiscoveryThread(QThread):
    """假找卡线程：慢速逐个上报设备，模拟 UDP 扫描尚未结束。"""

    progress_signal = Signal(str)
    raw_list_signal = Signal(list)
    device_found = Signal(str, str)
    error_signal = Signal(str)
    finished_signal = Signal()

    def __init__(self, dev_type, targets=None, timeout=60):
        super().__init__()
        self.dev_type = dev_type
        self._stop_flag = False
        self.was_stopped = False

    def stop(self):
        self._stop_flag = True

    def run(self):
        from service.device_utils import is_supported_device

        self.progress_signal.emit("正在扫描设备...")
        for device_id, ip in DEVICES:
            if self._stop_flag:
                self.was_stopped = True
                return
            self.msleep(8)
            if self._stop_flag:
                self.was_stopped = True
                return
            self.device_found.emit(device_id, ip)
        # 让扫描窗口保持得足够长，覆盖 50 次连续筛选输入
        for _ in range(40):
            if self._stop_flag:
                self.was_stopped = True
                return
            self.msleep(5)
        # 与 DiscoveryThread._format_lines 同口径：raw_list 只含当前筛选通过的设备
        lines = [f"{device_id} {ip}" for device_id, ip in DEVICES
                 if is_supported_device(device_id, self.dev_type)]
        self.raw_list_signal.emit(lines)


class _StubInfoManager(QObject):
    """假设备信息补全池：异步产出完整字段，可被 stop() 取消后续结果。"""

    taskCompleted = Signal(object)
    allTasksCompleted = Signal()

    def __init__(self, pattern, max_workers=8, queue_size=512):
        super().__init__()
        self.pattern = pattern
        self._pending = 0
        self._stopped = False
        self._idle_emitted = True
        self.pool = self
        self.submitted = []

    def activeThreadCount(self):
        return self._pending

    def waitForDone(self, timeout_ms=0):  # pylint: disable=unused-argument
        return self._pending == 0

    def has_pending(self):
        return self._pending > 0

    def submit_task(self, line):
        if self._stopped:
            return
        parts = line.split()
        device_id, ip = parts[0], parts[1]
        self.submitted.append(device_id)
        self._pending += 1
        self._idle_emitted = False
        QTimer.singleShot(6, lambda d=device_id, i=ip: self._finish(d, i))

    def _finish(self, device_id, ip):
        self._pending = max(0, self._pending - 1)
        if self._stopped:
            return
        self.taskCompleted.emit({
            'id': device_id, 'ip': ip, 'password': 'pw',
            'mac_address': 'AA:BB:CC:DD:EE:FF', 'device_name': device_id,
            'system_type': 'Android', 'ota_version': '1.0',
            'main_version': '1.0', 'adb_status': '未知',
            'adb_usb_status': '未知', 'ssh_status': '未知',
        })
        if self._pending == 0:
            self._idle_emitted = True
            self.allTasksCompleted.emit()

    def stop(self, timeout_ms=0):  # pylint: disable=unused-argument
        self._stopped = True
        return True


def _pump_until(app, predicate, timeout_seconds=5.0):
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    app.processEvents()
    return bool(predicate())


def test_stale_generation_callbacks_are_dropped(qapp):
    """代次校验：旧代次的找卡/补全回调不得写入当前代次状态或发信号。"""
    from ui.device_refresh_controller import DeviceRefreshController

    controller = DeviceRefreshController()
    rows, ready = [], []
    controller.device_row_updated.connect(rows.append)
    controller.devices_ready.connect(ready.append)
    controller._dev_type = "H16"              # pylint: disable=protected-access
    controller._generation = 5                # pylint: disable=protected-access
    controller._finished_emitted = False      # pylint: disable=protected-access

    # pylint: disable=protected-access
    controller._on_device_info({"id": "H16-26-A0419", "ip": "192.168.81.94"},
                               generation=4)
    controller._on_raw_list(["H16-26-A0419 192.168.81.94"], generation=4)
    controller._on_all_tasks_completed(generation=4)
    # pylint: enable=protected-access

    assert rows == []
    assert ready == []
    assert controller._submit_done is False   # pylint: disable=protected-access
    assert controller._devices == []          # pylint: disable=protected-access


def test_sender_bound_generation_drops_old_manager_signals(qapp):
    """旧补全池的 queued 信号经 sender 绑定代次识别后丢弃，不写新代次设备表。"""
    from ui.device_refresh_controller import DeviceRefreshController

    controller = DeviceRefreshController()
    controller._generation = 2                 # pylint: disable=protected-access
    controller._dev_type = "A3L"               # pylint: disable=protected-access
    rows, ready = [], []
    controller.device_row_updated.connect(rows.append)
    controller.devices_ready.connect(ready.append)

    old_manager = _StubInfoManager("A3L")
    old_manager._controller_generation = 1     # pylint: disable=protected-access
    old_manager.taskCompleted.connect(controller._on_device_info)
    old_manager.allTasksCompleted.connect(controller._on_all_tasks_completed)
    # pylint: disable=protected-access
    old_manager.taskCompleted.emit({"id": "H16-26-A0419", "ip": "192.168.81.94"})
    old_manager.allTasksCompleted.emit()
    # pylint: enable=protected-access

    assert rows == []
    assert ready == []
    assert controller._devices == []           # pylint: disable=protected-access


def test_background_discovery_epoch_drops_stale_result(qapp, monkeypatch):
    """心跳停止/重启瞬间的旧探测结果按代次丢弃；重启时会重置停止标志。"""
    from ui.workers.background_discovery_worker import BackgroundDiscovery

    discovery = BackgroundDiscovery()
    seen = []
    discovery.changed.connect(lambda added, removed: seen.append((added, removed)))
    monkeypatch.setattr(discovery._worker, "isRunning", lambda: True)  # pylint: disable=protected-access

    # pylint: disable=protected-access
    discovery._epoch = 2
    discovery._on_probed_result(1, [("H16-26-A0419", "192.168.81.94")])
    assert seen == []
    discovery._on_probed_result(2, [("H16-26-A0419", "192.168.81.94")])
    assert len(seen) == 1

    # 停止后再次 start：worker 的停止标志必须被清掉（旧实现会立即空转退出）
    discovery._worker._stop = True
    started = []
    monkeypatch.setattr(discovery._worker, "isRunning", lambda: False)
    monkeypatch.setattr(discovery._worker, "start", lambda: started.append(1))
    discovery.start()
    assert discovery._worker._stop is False
    assert discovery._worker._epoch == discovery._epoch
    assert started == [1]
    # pylint: enable=protected-access


def test_rapid_filter_changes_during_scan_no_crash_and_final_table_matches(qapp):
    """扫描进行中连续 50 次变更筛选：不崩、无 Qt 警告、最终表格只含最后一次筛选结果。"""
    import ui.device_refresh_controller as controller_module
    import ui.main_window as mw_module

    # 不读写真实监控数据/自动更新；不触网（假找卡线程 + 假补全池）
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(mw_module.MainWindow, "_start_startup_update_check",
                        lambda self: None)
    monkeypatch.setattr(mw_module.MainWindow, "_restore_pending_task", lambda self: None)
    monkeypatch.setattr(controller_module, "GetDeviceInfoManager", _StubInfoManager)
    created = []

    def _create_thread(self, dev_type, targets):
        thread = _StubDiscoveryThread(dev_type, targets)
        created.append(thread)
        return thread

    monkeypatch.setattr(controller_module.DeviceRefreshController, "_create_thread",
                        _create_thread)

    qt_messages = []
    old_handler = qInstallMessageHandler(
        lambda _mode, _context, message: qt_messages.append(message))
    exceptions = []
    old_excepthook = sys.excepthook
    sys.excepthook = lambda exc_type, exc, tb: exceptions.append(f"{exc_type}: {exc}")

    window = None
    try:
        window = mw_module.MainWindow()
        window.control_panel.refresh_button.click()   # 启动一轮扫描
        assert _pump_until(qapp, window.refresh_controller.is_busy, 2.0)
        assert not window.control_panel.refresh_button.isEnabled()

        final_filter = "A3L"
        for index in range(50):
            text = "H16" if index % 2 == 0 else final_filter
            if index == 49:
                text = final_filter
            window.control_panel.dev_type_combo.setCurrentText(text)
            qapp.processEvents()
            time.sleep(0.002)

        done = _pump_until(
            qapp,
            lambda: (not window.refresh_controller.is_busy()
                     and not window._dev_type_debounce.isActive()
                     and window.control_panel.refresh_button.isEnabled()),
            6.0)
        assert done, "最后一轮扫描未在超时内收尾"
        devices = window.device_list_view.get_devices()
        assert [item['id'] for item in devices] == ["A3L-00-A0121"]

        # 表格实际渲染内容与最后筛选一致
        assert window.device_list_view.device_table.rowCount() == 1
        assert window.device_list_view.device_table.item(0, 1).text() == "A3L-00-A0121"
        # 至少发生过一次“扫描进行中被新筛选取代”
        assert created, "未实际启动找卡线程"
    finally:
        if window is not None:
            window.close()
            qapp.processEvents()
        sys.excepthook = old_excepthook
        qInstallMessageHandler(old_handler)
        monkeypatch.undo()

    bad_messages = [message for message in qt_messages
                    if any(pattern in message for pattern in _FORBIDDEN_QT_MESSAGES)]
    assert not bad_messages, bad_messages
    assert not exceptions, exceptions


def test_repeated_refresh_supersede_keeps_single_flight(qapp):
    """控制器层：扫描进行中连续 50 次 refresh，旧代次被取代且任意时刻至多一条扫描线程。"""
    import ui.device_refresh_controller as controller_module
    from ui.device_refresh_controller import DeviceRefreshController

    live = {"now": 0, "max": 0, "created": 0}

    class _TrackedThread(_StubDiscoveryThread):
        def run(self):
            live["now"] += 1
            live["max"] = max(live["max"], live["now"])
            try:
                super().run()
            finally:
                live["now"] -= 1

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(controller_module, "GetDeviceInfoManager", _StubInfoManager)

    def _create(self, dev_type, targets):
        live["created"] += 1
        return _TrackedThread(dev_type, targets)

    monkeypatch.setattr(controller_module.DeviceRefreshController, "_create_thread", _create)
    controller = DeviceRefreshController()
    ready = []
    controller.devices_ready.connect(ready.append)
    try:
        for index in range(50):
            controller.refresh("A3L" if index % 2 else "H16")
            qapp.processEvents()
            time.sleep(0.001)
        controller.refresh("A3L")
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            qapp.processEvents()
            if not controller.is_busy() and ready:
                break
            time.sleep(0.005)
        qapp.processEvents()
        assert not controller.is_busy()
        assert live["created"] >= 1
        assert live["max"] <= 1, f"扫描线程发生并发: max={live['max']}"
        assert ready, "最后一轮扫描未产出设备列表"
        assert sorted(item["id"] for item in ready[-1]) == ["A3L-00-A0121"]
    finally:
        controller.stop()
        qapp.processEvents()
        monkeypatch.undo()


def test_close_window_while_scan_and_info_running_cleans_up(qapp):
    """关窗时扫描线程与补全池仍在跑：closeEvent 必须安全收尾，无 QThread 析构警告。"""
    import ui.device_refresh_controller as controller_module
    import ui.main_window as mw_module

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(mw_module.MainWindow, "_start_startup_update_check",
                        lambda self: None)
    monkeypatch.setattr(mw_module.MainWindow, "_restore_pending_task", lambda self: None)
    monkeypatch.setattr(controller_module, "GetDeviceInfoManager", _StubInfoManager)
    monkeypatch.setattr(controller_module.DeviceRefreshController, "_create_thread",
                        lambda self, dev_type, targets: _StubDiscoveryThread(dev_type, targets))

    qt_messages = []
    old_handler = qInstallMessageHandler(
        lambda _mode, _context, message: qt_messages.append(message))
    window = None
    try:
        window = mw_module.MainWindow()
        window.control_panel.refresh_button.click()
        assert _pump_until(qapp, window.refresh_controller.is_busy, 2.0)
        time.sleep(0.02)   # 让设备发现与信息补全任务都进入在途状态
        qapp.processEvents()
        window.close()
        qapp.processEvents()
    finally:
        qInstallMessageHandler(old_handler)
        monkeypatch.undo()

    bad_messages = [message for message in qt_messages
                    if any(pattern in message for pattern in _FORBIDDEN_QT_MESSAGES)]
    assert not bad_messages, bad_messages

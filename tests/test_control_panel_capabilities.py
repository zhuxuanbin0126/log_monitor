"""查询/控制面板：能力→控件映射、禁用原因与状态切换一致性测试。"""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest


def _qt_app():
    try:
        from PySide6.QtWidgets import QApplication
    except Exception as exc:  # pragma: no cover - 无 GUI 依赖环境
        pytest.skip(f"PySide6 不可用: {exc}")
    try:
        return QApplication.instance() or QApplication([])
    except Exception as exc:  # pragma: no cover - Linux CI 缺 libEGL 等
        pytest.skip(f"Qt 离屏环境不可用: {exc}")


@pytest.fixture(scope="module")
def qapp():
    return _qt_app()


def test_capability_reason_reaches_tooltip_and_status(qapp):
    from ui.control_panel import CAP_START_COUNT, ControlPanel

    panel = ControlPanel()
    messages = []
    panel.status_message.connect(messages.append)

    # 默认无选中设备：按能力禁用，且 tooltip 说明原因
    assert not panel.query_start_count_button.isEnabled()
    assert "请先勾选设备" in panel.query_start_count_button.toolTip()

    panel.set_capability_enabled(CAP_START_COUNT, False, "仅 Android 设备支持")
    assert not panel.query_start_count_button.isEnabled()
    assert "仅 Android 设备支持" in panel.query_start_count_button.toolTip()
    assert messages and "仅 Android 设备支持" in messages[-1]

    panel.set_capability_enabled(CAP_START_COUNT, True)
    assert panel.query_start_count_button.isEnabled()
    assert panel.query_start_count_button.toolTip() == ""


def test_dangerous_buttons_and_existing_signals(qapp):
    from ui.control_panel import CAP_COUNT_INIT, ControlPanel

    panel = ControlPanel()
    clicked = []
    panel.query_selected_clicked.connect(clicked.append)
    panel.query_all_button.click()
    panel.query_clean_switch_button.click()
    panel.set_capability_enabled(CAP_COUNT_INIT, True)
    panel.query_count_init_button.click()

    assert clicked == ["all", "clean_switch", "count_init"]
    assert panel.clear_history_button.property("danger") is True
    assert panel.query_count_init_button.property("danger") is True
    assert panel.query_clean_switch_button.property("danger") is True
    assert panel.disable_adb_button.property("danger") is True
    assert panel.disable_ssh_button.property("danger") is True


def test_state_switches_stay_consistent(qapp):
    from ui.control_panel import (
        CAP_CLEAR_HISTORY, CAP_SCREENSHOT, CAP_START_COUNT, ControlPanel,
    )

    panel = ControlPanel()
    panel.set_capability_enabled(CAP_START_COUNT, True)
    panel.set_capability_enabled(CAP_SCREENSHOT, True)
    assert panel.query_all_button.isEnabled()
    assert panel.query_start_count_button.isEnabled()

    panel.set_task_running(True)
    assert panel.stop_task_button.isEnabled()
    assert not panel.query_all_button.isEnabled()
    assert not panel.query_start_count_button.isEnabled()
    assert not panel.query_screenshot_button.isEnabled()
    assert not panel.start_monitor_button.isEnabled()
    assert not panel.stop_monitor_button.isEnabled()
    assert "监控或任务进行中" in panel.query_all_button.toolTip()

    panel.set_resume_available(True, 2)
    assert not panel.resume_task_button.isEnabled()
    assert "剩余 2 台" in panel.resume_task_button.text()

    panel.set_task_running(False)
    assert not panel.stop_task_button.isEnabled()
    assert panel.query_all_button.isEnabled()
    assert panel.query_start_count_button.isEnabled()
    assert panel.resume_task_button.isEnabled()

    panel.set_monitor_status(True)
    assert panel.stop_monitor_button.isEnabled()
    assert panel.stop_task_button.isEnabled()
    assert not panel.query_all_button.isEnabled()
    assert not panel.resume_task_button.isEnabled()

    panel.set_first_check_running(True)
    assert not panel.stop_monitor_button.isEnabled()
    assert panel.stop_task_button.isEnabled()
    assert not panel.start_monitor_button.isEnabled()

    panel.set_first_check_running(False)
    panel.set_task_running(False)
    assert panel.query_all_button.isEnabled()
    assert panel.start_monitor_button.isEnabled()
    assert not panel.stop_monitor_button.isEnabled()

    panel.set_capability_enabled(CAP_CLEAR_HISTORY, False, "清理历史数据任务进行中…")
    assert not panel.clear_history_button.isEnabled()
    panel.set_task_running(True)
    panel.set_capability_enabled(CAP_CLEAR_HISTORY, True)
    assert not panel.clear_history_button.isEnabled()
    panel.set_task_running(False)
    assert panel.clear_history_button.isEnabled()


def test_scan_running_blocks_launch_but_keeps_filter_editable(qapp):
    """扫描期间：刷新/操作按钮禁用，筛选输入框保持可编辑（变更由主窗口合并）。"""
    from ui.control_panel import CAP_SCREENSHOT, ControlPanel

    panel = ControlPanel()
    panel.set_capability_enabled(CAP_SCREENSHOT, True)
    panel.set_scan_running(True)
    assert not panel.refresh_button.isEnabled()
    assert not panel.query_all_button.isEnabled()
    assert not panel.start_monitor_button.isEnabled()
    assert panel.dev_type_combo.isEnabled()
    assert "设备列表扫描进行中" in panel.query_all_button.toolTip()

    panel.set_scan_running(False)
    assert panel.refresh_button.isEnabled()
    assert panel.query_all_button.isEnabled()
    assert panel.start_monitor_button.isEnabled()


def test_layout_fits_common_width_without_clipping(qapp):
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QPushButton
    from ui.control_panel import ControlPanel

    panel = ControlPanel()
    assert panel.sizeHint().width() <= 960
    for width in (960, 1280):
        panel.resize(width, 400)
        panel.show()
        qapp.processEvents()
        try:
            for button in panel.findChildren(QPushButton):
                if not button.isVisible():
                    continue
                pos = button.mapTo(panel, QPoint(0, 0))
                assert pos.x() >= 0
                assert pos.x() + button.width() <= panel.width(), button.text()
            # 顶部工具条（含任务按钮）在 1280 下同处一行、不裁切
            row_y = panel.refresh_button.mapTo(panel, QPoint(0, 0)).y()
            for widget in (panel.comm_button, panel.refresh_status_label,
                           panel.stop_task_button, panel.resume_task_button,
                           panel.clear_history_button):
                pos = widget.mapTo(panel, QPoint(0, 0))
                assert abs(pos.y() - row_y) <= 6, widget
                assert pos.x() + widget.width() <= panel.width(), widget
        finally:
            panel.close()


def test_mainwindow_device_capability_mapping(qapp):
    from ui.control_panel import (
        CAP_COUNT_INIT, CAP_EXPORT_PROGRAM, CAP_SCREENSHOT, CAP_SEND_PROGRAM,
        CAP_START_COUNT,
    )
    from ui.main_window import MainWindow

    class _FakeListView:
        def __init__(self, devices):
            self.devices = devices

        def get_selected_devices_info(self):
            return list(self.devices)

    class _FakePanel:
        def __init__(self):
            self.states = {}

        def set_capability_enabled(self, capability, enabled, reason=""):
            self.states[capability] = (bool(enabled), reason)

    class _FakeWindow:
        _device_model = staticmethod(MainWindow._device_model)

        def __init__(self, devices):
            self.device_list_view = _FakeListView(devices)
            self.control_panel = _FakePanel()

        @staticmethod
        def _refresh_protocol_send_enabled():
            pass

        @staticmethod
        def _refresh_adb_controls_enabled():
            pass

        @staticmethod
        def _refresh_ssh_controls_enabled():
            pass

    def _states(devices):
        fake = _FakeWindow(devices)
        MainWindow._refresh_device_capabilities(fake)
        return fake.control_panel.states

    android = _states([{"id": "A3L-00-A0121", "ip": "192.168.80.216"}])
    assert android[CAP_START_COUNT][0] is True
    assert android[CAP_SCREENSHOT][0] is True
    assert android[CAP_SEND_PROGRAM][0] is True
    assert android[CAP_EXPORT_PROGRAM][0] is True
    assert android[CAP_COUNT_INIT][0] is True

    linux = _states([{"id": "C08L-00-A0920", "ip": "192.168.81.110"}])
    assert linux[CAP_START_COUNT][0] is True
    assert linux[CAP_SCREENSHOT][0] is True
    # 旧「发送节目」仅 Android 可用；Linux 改用「协议发送节目」
    assert linux[CAP_SEND_PROGRAM][0] is False
    assert "Android" in linux[CAP_SEND_PROGRAM][1]
    assert "协议发送节目" in linux[CAP_SEND_PROGRAM][1]

    for model in ("C16L", "D16", "D36"):
        regular = _states([{"id": f"{model}-00-0001", "ip": "192.168.81.110"}])
        assert regular[CAP_START_COUNT][0] is True, model

    # Q910 为 C36 定制版 Linux 常规系列：与其它 Linux 机型能力一致
    q910 = _states([{"id": "Q910-00-0001", "ip": "192.168.81.111"}])
    assert q910[CAP_START_COUNT][0] is True
    assert q910[CAP_SEND_PROGRAM][0] is False
    assert "Android" in q910[CAP_SEND_PROGRAM][1]
    assert "协议发送节目" in q910[CAP_SEND_PROGRAM][1]
    assert q910[CAP_EXPORT_PROGRAM][0] is True
    assert q910[CAP_COUNT_INIT][0] is True

    # 未知机型无法判断能力 → 禁用并说明原因
    unknown = _states([{"id": "XYZ-00-0001", "ip": "192.168.81.112"}])
    assert unknown[CAP_START_COUNT][0] is False
    assert "未知设备类型" in unknown[CAP_START_COUNT][1]

    # A7 是 Android 但不在截图支持机型列表
    a7 = _states([{"id": "A7-00-0001", "ip": "192.168.80.217"}])
    assert a7[CAP_START_COUNT][0] is True
    assert a7[CAP_SCREENSHOT][0] is False


def test_screenshot_supported_models():
    from business.screenshot_service import is_screenshot_supported

    assert is_screenshot_supported("A3L-00-A0121") is True
    assert is_screenshot_supported("C08L-00-A0920") is True
    assert is_screenshot_supported("A7-00-0001") is False


def test_control_panel_has_no_duplicate_screenshot_model_list():
    """截图支持面只保留 business.screenshot_service 单源，面板不再写死机型清单。"""
    import ui.control_panel as control_panel

    assert not hasattr(control_panel, "SCREENSHOT_SUPPORTED_DEV_TYPES")
    assert not hasattr(control_panel, "is_screenshot_supported")


def test_protocol_target_problem_guides_split_and_rejects_unsupported():
    from ui.main_window import MainWindow

    android = {"id": "A3L-00-A0121", "ip": "192.168.80.216"}
    linux = {"id": "C08L-00-A0920", "ip": "192.168.81.110"}

    assert MainWindow._protocol_target_problem([android]) == ""
    assert MainWindow._protocol_target_problem([linux]) == ""

    # 混合选择：明确提示拆分，分别说明两条协议链路
    mixed = MainWindow._protocol_target_problem([android, linux])
    assert "拆分" in mixed
    assert "MagicPlayer" in mixed and "SDK1" in mixed
    assert "A3L-00-A0121" in mixed and "C08L-00-A0920" in mixed

    # Q910 按 Linux 常规系列同等对待：可走 Linux SDK1 协议发送节目
    q910 = MainWindow._protocol_target_problem(
        [{"id": "Q910-00-0001", "ip": "192.168.81.111"}])
    assert q910 == ""

    # 未知型号不支持
    unknown = MainWindow._protocol_target_problem(
        [{"id": "XYZ-00-0001", "ip": "192.168.81.112"}])
    assert "XYZ-00-0001" in unknown

    # IP 未就绪
    no_ip = MainWindow._protocol_target_problem([{"id": "C08L-00-A0920", "ip": ""}])
    assert "IP 未就绪" in no_ip

    assert "勾选" in MainWindow._protocol_target_problem([])


def test_protocol_send_falls_back_to_ssh_for_linux_probe_failure(qapp):
    from ui.control_panel import ControlPanel

    panel = ControlPanel()
    messages = []
    panel.status_message.connect(messages.append)
    notice = "协议不可用，将回落 SSH 导入（需要设备密码）"

    panel.set_protocol_send_enabled(True, notice)
    assert panel.protocol_program_button.isEnabled()
    assert notice in panel.protocol_program_button.toolTip()
    assert notice in messages[-1]

    panel.set_protocol_send_enabled(True)
    assert notice not in panel.protocol_program_button.toolTip()

    panel.set_protocol_send_enabled(False, "设备密码为空")
    assert not panel.protocol_program_button.isEnabled()
    assert "设备密码为空" in panel.protocol_program_button.toolTip()
    assert "部分操作不可用" in messages[-1]


def test_protocol_availability_linux_fallback_rules(qapp):
    from ui.main_window import MainWindow

    class _FakePanel:
        def __init__(self):
            self.calls = []

        def set_protocol_send_enabled(self, enabled, reason=""):
            self.calls.append((bool(enabled), reason))

    class _FakeWindow:
        def __init__(self):
            self.control_panel = _FakePanel()

        def _apply(self, selected, cached):
            MainWindow._apply_protocol_availability(self, selected, cached)
            return self.control_panel.calls[-1]

    linux = {"id": "C08L-00-A0920", "ip": "192.168.81.110", "password": "pwd"}
    fake = _FakeWindow()
    enabled, reason = fake._apply([linux], {"C08L-00-A0920": False})
    assert enabled is True
    assert reason == "协议不可用，将回落 SSH 导入（需要设备密码）"

    # 无密码无法回落 SSH 导入 → 禁用并说明原因
    no_password = dict(linux, password="")
    enabled, reason = fake._apply([no_password], {"C08L-00-A0920": False})
    assert enabled is False
    assert "设备密码为空" in reason and "C08L-00-A0920" in reason

    # 无 SSH 能力（未知机型）→ 禁用并说明原因
    enabled, reason = fake._apply(
        [{"id": "XYZ-00-0001", "ip": "192.168.81.112", "password": "pwd"}],
        {"XYZ-00-0001": False})
    assert enabled is False
    assert "无 SSH 能力" in reason

    # Android 协议不可用仍保持禁用（不走 SSH 兜底）
    android = {"id": "A3L-00-A0121", "ip": "192.168.80.216", "password": "pwd"}
    enabled, reason = fake._apply([android], {"A3L-00-A0121": False})
    assert enabled is False
    assert "协议通道不可用" in reason and "A3L-00-A0121" in reason


def test_protocol_probe_worker_dispatches_by_device_type(monkeypatch):
    from ui.workers import protocol_program_worker as worker_mod

    calls = []
    monkeypatch.setattr(worker_mod, "get_device_status",
                        lambda ip: calls.append(("android", ip)) or {"ok": True})
    monkeypatch.setattr("service.protocol.linux_sdk1.probe_protocol",
                        lambda ip: calls.append(("linux", ip)) or True)
    done = []
    worker = worker_mod.ProtocolProbeWorker(
        1, [("A3L-00-A0121", "192.168.80.216"), ("C08L-00-A0920", "192.168.81.110")])
    worker.done.connect(lambda token, results: done.append((token, results)))
    worker.run()
    assert done == [(1, {"A3L-00-A0121": True, "C08L-00-A0920": True})]
    assert calls == [("android", "192.168.80.216"), ("linux", "192.168.81.110")]

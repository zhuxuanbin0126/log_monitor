"""UI 布局（无空白/无裁切）、SSH 列位置、通信管理弹窗与心跳周期测试。"""

import os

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


def test_control_panel_compact_and_comm_button_before_status(qapp):
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QPushButton, QSizePolicy
    from ui.control_panel import ControlPanel

    panel = ControlPanel()
    assert panel.sizePolicy().verticalPolicy() == QSizePolicy.Policy.Maximum
    assert panel.comm_button.text() == "通信管理"
    # 手动找卡已收进通信管理弹窗，不再占据顶部第一行
    assert not hasattr(panel, "manual_find_check")
    assert not hasattr(panel, "manual_targets_edit")

    panel.resize(1280, panel.sizeHint().height())
    panel.show()
    qapp.processEvents()
    try:
        comm_pos = panel.comm_button.mapTo(panel, QPoint(0, 0))
        label_pos = panel.refresh_status_label.mapTo(panel, QPoint(0, 0))
        assert comm_pos.x() < label_pos.x()
        for button in panel.findChildren(QPushButton):
            if not button.isVisible():
                continue
            pos = button.mapTo(panel, QPoint(0, 0))
            assert pos.x() >= 0 and pos.y() >= 0
            assert pos.x() + button.width() <= panel.width(), button.text()
            assert pos.y() + button.height() <= panel.height(), button.text()
            assert button.width() >= button.minimumSizeHint().width(), button.text()
    finally:
        panel.close()


def test_top_row_left_aligned_and_monitor_options_in_first_row(qapp):
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QCheckBox
    from ui.control_panel import ControlPanel

    panel = ControlPanel()
    panel.resize(1280, panel.sizeHint().height())
    panel.show()
    qapp.processEvents()
    try:
        def pos_of(widget):
            return widget.mapTo(panel, QPoint(0, 0))

        def x_of(widget):
            return pos_of(widget).x()

        refresh_x = x_of(panel.refresh_button)
        comm_x = x_of(panel.comm_button)
        status_x = x_of(panel.refresh_status_label)
        stop_x = x_of(panel.stop_task_button)
        resume_x = x_of(panel.resume_task_button)
        clear_x = x_of(panel.clear_history_button)
        assert refresh_x < comm_x < status_x < stop_x < resume_x < clear_x
        # 设备类型 → 刷新 → 通信管理 → 设备数 → 任务按钮 顺序紧跟左对齐，末尾 stretch 留白
        top_row = (
            panel.refresh_button, panel.comm_button, panel.refresh_status_label,
            panel.stop_task_button, panel.resume_task_button, panel.clear_history_button,
        )
        for prev, nxt in zip(top_row, top_row[1:]):
            gap = x_of(nxt) - (x_of(prev) + prev.width())
            assert 0 <= gap < 20, (prev.text() if hasattr(prev, "text") else prev, gap)
        assert clear_x + panel.clear_history_button.width() < panel.width()

        # 顶部一行不换行：控件垂直中心对齐、均在面板宽度内
        center_y = pos_of(panel.refresh_button).y() + panel.refresh_button.height() / 2
        for widget in (panel.dev_type_label, panel.dev_type_combo, *top_row):
            pos = pos_of(widget)
            assert abs(pos.y() + widget.height() / 2 - center_y) <= 6, widget
            assert pos.x() >= 0 and pos.x() + widget.width() <= panel.width(), widget
        # 设备数标签变长（刷新完成/增减提示）时仍不挤压或裁切
        panel.update_refresh_status("当前设备数: 12 (增加2台)")
        qapp.processEvents()
        assert x_of(panel.clear_history_button) + panel.clear_history_button.width() < panel.width()
        assert pos_of(panel.resume_task_button).y() + panel.resume_task_button.height() == (
            pos_of(panel.stop_task_button).y() + panel.stop_task_button.height())

        spin_y = panel.delay_spin.mapTo(panel, QPoint(0, 0)).y()
        spin_right = panel.delay_spin.mapTo(panel, QPoint(0, 0)).x() + panel.delay_spin.width()
        for checkbox in panel.findChildren(QCheckBox):
            pos = checkbox.mapTo(panel, QPoint(0, 0))
            assert pos.x() > spin_right, checkbox.text()
            assert abs(pos.y() - spin_y) <= 12, checkbox.text()
            assert checkbox.width() >= checkbox.minimumSizeHint().width(), checkbox.text()
            assert pos.x() + checkbox.width() <= panel.width(), checkbox.text()
        shot_pos = panel.screenshot_path_button.mapTo(panel, QPoint(0, 0))
        assert abs(shot_pos.y() - spin_y) <= 12
    finally:
        panel.close()


def test_group_positions_titles_and_no_empty_task_group(qapp):
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QGroupBox, QPushButton
    from ui.control_panel import ControlPanel

    panel = ControlPanel()
    panel.resize(1280, panel.sizeHint().height())
    panel.show()
    qapp.processEvents()
    try:
        left_titles = [panel.query_group.title(), panel.program_group.title()]
        right_titles = [panel.maintenance_group.title(), panel.service_group.title()]
        assert left_titles == ["查询", "节目"]
        assert right_titles == ["设置", "运维服务"]
        # 「任务控制」分组已清空并删除，不留空框
        assert not hasattr(panel, "task_group")
        groups = panel.findChildren(QGroupBox)
        assert [g.title() for g in groups] == ["监控控制", "查询", "节目", "设置", "运维服务"]
        assert all(g.findChildren(QPushButton) for g in groups)
        assert "任务控制" not in [g.title() for g in groups]

        def pos_of(widget):
            return widget.mapTo(panel, QPoint(0, 0))

        assert pos_of(panel.program_group).x() < pos_of(panel.maintenance_group).x()
        assert pos_of(panel.query_group).y() < pos_of(panel.program_group).y()
        # 任务按钮已移到顶部工具条，不再属于任何分组
        for button in (panel.stop_task_button, panel.resume_task_button,
                       panel.clear_history_button):
            assert button.parentWidget() is panel
        assert panel.clear_history_button.property("danger") is True
    finally:
        panel.close()


def test_service_group_adb_ssh_aligned_and_hint_text_removed(qapp):
    from ui.control_panel import ControlPanel

    panel = ControlPanel()
    panel.resize(1280, panel.sizeHint().height())
    panel.show()
    qapp.processEvents()
    try:
        assert panel.adb_duration_edit.width() == panel.ssh_duration_edit.width()
        buttons = (panel.enable_adb_button, panel.disable_adb_button,
                   panel.enable_ssh_button, panel.disable_ssh_button)
        widths = {button.width() for button in buttons}
        assert len(widths) == 1
        for button in buttons:
            assert button.width() >= button.minimumSizeHint().width()
        for label in (panel.adb_duration_label, panel.ssh_duration_label):
            assert "0=永久" not in label.text() and "0=长期" not in label.text()
        for widget in (panel.adb_duration_edit, panel.ssh_duration_edit,
                       panel.enable_adb_button, panel.disable_adb_button,
                       panel.enable_ssh_button, panel.disable_ssh_button):
            assert "0=永久" not in widget.toolTip() and "0=长期" not in widget.toolTip()
    finally:
        panel.close()


def test_service_group_single_row_adb_ssh_adjacent_equal_width(qapp):
    """ADB/SSH 同排并列：组内紧邻、输入框与按钮等宽、1280/1920 不裁切不换行。"""
    from PySide6.QtCore import QPoint
    from ui.control_panel import ControlPanel

    panel = ControlPanel()
    widgets = (
        panel.enable_adb_button, panel.adb_duration_label,
        panel.adb_duration_edit, panel.disable_adb_button,
        panel.enable_ssh_button, panel.ssh_duration_label,
        panel.ssh_duration_edit, panel.disable_ssh_button,
    )
    controls = (
        panel.enable_adb_button, panel.adb_duration_edit, panel.disable_adb_button,
        panel.enable_ssh_button, panel.ssh_duration_edit, panel.disable_ssh_button,
    )
    for width in (1280, 1920):
        panel.resize(width, panel.sizeHint().height())
        panel.show()
        qapp.processEvents()
        try:
            positions = [widget.mapTo(panel, QPoint(0, 0)) for widget in widgets]
            # 同一行、垂直居中对齐
            centers = {pos.y() + widget.height() / 2
                       for pos, widget in zip(positions, widgets)}
            assert max(centers) - min(centers) <= 1, centers
            # 输入框与四个按钮等宽对齐
            assert {widget.width() for widget in controls} == {controls[0].width()}
            assert panel.enable_adb_button.height() == panel.adb_duration_edit.height()
            # 顺序：ADB 组在前、SSH 组并列在后；组内紧邻（无大片空白）
            for index in range(len(widgets) - 1):
                left = positions[index].x() + widgets[index].width()
                gap = positions[index + 1].x() - left
                assert 0 <= gap <= 14, (widgets[index], widgets[index + 1], gap)
            # 不裁切
            assert positions[-1].x() + widgets[-1].width() <= panel.width()
            assert panel.sizeHint().width() <= 960
        finally:
            panel.close()


def test_refresh_logs_two_timestamped_lines_for_discovery_and_completion():
    from types import SimpleNamespace
    from ui.main_window import MainWindow

    logs = []

    def _capture(message, **kwargs):
        logs.append((message, kwargs))

    def _noop(*_args, **_kwargs):
        return None

    def _update(devices):
        fake.devices = devices

    def _last_stats():
        return {'found': 3, 'queued': 2, 'table': 2, 'filtered': 1, 'elapsed': 12.34}

    fake = MainWindow.__new__(MainWindow)  # pylint: disable=no-value-for-parameter
    fake.log = _capture
    fake._filtered_devices = []          # pylint: disable=protected-access
    fake._discovered_count = 0           # pylint: disable=protected-access
    fake.update_device_list = _update
    fake.control_panel = SimpleNamespace(update_refresh_status=_noop)
    fake.background_discovery = SimpleNamespace(seed=_noop)
    fake._sync_background_discovery = _noop   # pylint: disable=protected-access
    fake._schedule_ssh_status_readback = _noop  # pylint: disable=protected-access
    fake.refresh_controller = SimpleNamespace(last_stats=_last_stats)

    MainWindow.on_discovery_completed(fake, {
        'found': 3, 'queued': 2, 'filtered': 1})
    MainWindow.on_devices_ready(
        fake, [{'id': 'A3L-1', 'ip': '10.0.0.1'}, {'id': 'Q910-2', 'ip': '10.0.0.2'}])

    assert len(logs) == 2
    assert all(kwargs.get('stamp') is True for _msg, kwargs in logs)
    discovery_msg, completion_msg = logs[0][0], logs[1][0]
    assert "设备发现完成" in discovery_msg
    assert "发现 3 台" in discovery_msg and "入队 2 台" in discovery_msg and "过滤 1 台" in discovery_msg
    assert "设备列表信息加载完成" in completion_msg
    assert "入表 2 台" in completion_msg and "总耗时" in completion_msg
    assert "设备列表已刷新" not in discovery_msg + completion_msg


def test_device_list_ssh_column_after_wired_adb_and_hidden_by_default(qapp):
    from ui.device_list_view import DeviceListView

    view = DeviceListView()
    headers = [view.device_table.horizontalHeaderItem(i).text()
               for i in range(view.device_table.columnCount())]
    assert headers[10] == "有线ADB"
    assert headers[11] == "SSH"
    assert view.device_table.isColumnHidden(11) is True
    assert view.device_table.isColumnHidden(10) is True
    assert [view.column_checkboxes[i].text() for i in sorted(view.column_checkboxes)][-2:] == [
        "有线ADB", "SSH"]
    assert view.column_checkboxes[11].isChecked() is False

    view.update_device_table([{
        "id": "A3L-00-A0121", "ip": "10.0.0.1", "password": "p",
        "mac_address": "AA", "device_name": "dev", "system_type": "Android",
        "ota_version": "1.0", "main_version": "2.0", "ssh_status": "开启",
    }])
    assert view.device_table.item(0, 11).text() == "开启"
    view.toggle_column_visibility(11, view.column_checkboxes[11].checkState())
    view.column_checkboxes[11].setChecked(True)
    assert view.device_table.isColumnHidden(11) is False


def test_comm_manager_dialog_defaults_and_persistence_fields(qapp):
    from ui.dialogs.comm_manager_dialog import CommManagerDialog
    from service.comm_settings import CommSettings

    dialog = CommManagerDialog(CommSettings(
        listen_linux_9527=False, listen_android_10001=True,
        heartbeat_interval_seconds=5, manual_find_enabled=True,
        manual_targets="192.168.1.10"))
    assert dialog.windowTitle() == "通信管理"
    assert dialog.listen_linux_check.text() == "监听 9527（Linux 设备）"
    assert dialog.listen_android_check.text() == "监听 10001（Android 设备 / Linux 截图）"
    assert "GetScreenshot2" in dialog.listen_android_check.toolTip()
    assert "10001" in dialog.listen_android_check.toolTip()
    assert dialog.listen_linux_check.isChecked() is False
    assert dialog.listen_android_check.isChecked() is True
    assert dialog.heartbeat_spin.value() == 5
    assert dialog.manual_find_check.isChecked() is True
    assert dialog.manual_targets_edit.isEnabled() is True
    assert dialog.manual_targets_edit.text() == "192.168.1.10"

    dialog.listen_linux_check.setChecked(True)
    dialog.heartbeat_spin.setValue(9)
    dialog.manual_targets_edit.setText("192.168.1.20")
    result = dialog.settings()
    assert result.listen_linux_9527 is True
    assert result.listen_android_10001 is True
    assert result.heartbeat_interval_seconds == 9
    assert result.manual_find_enabled is True
    assert result.manual_targets == "192.168.1.20"

    dialog.manual_find_check.setChecked(False)
    assert dialog.manual_targets_edit.isEnabled() is False
    assert dialog.refresh_requested() is False


def test_binding_heartbeat_interval_updates_immediately():
    from ui.workers.background_discovery_worker import BackgroundDiscovery

    discovery = BackgroundDiscovery(interval_ms=5000)
    assert discovery.heartbeat_interval_seconds == 5.0
    discovery.set_heartbeat_interval(12)
    assert discovery.heartbeat_interval_seconds == 12.0


def test_startup_auto_update_scheduling_and_silent_failure(monkeypatch):
    from types import SimpleNamespace

    import ui.main_window as main_window

    scheduled = []
    monkeypatch.setattr(
        main_window, "QTimer",
        SimpleNamespace(singleShot=lambda ms, cb: scheduled.append((ms, cb))))
    fake = main_window.MainWindow.__new__(  # pylint: disable=no-value-for-parameter
        main_window.MainWindow)
    fake._closing = False
    fake._start_startup_update_check()
    assert len(scheduled) == 1 and scheduled[0][0] >= 0

    # 失败静默：只写文件日志，不弹窗、不写界面日志
    ui_logs = []
    fake.log = lambda *a, **k: ui_logs.append(a)
    warnings = []
    monkeypatch.setattr(main_window.logger, "warning",
                        lambda *a, **k: warnings.append(a))
    fake._on_startup_update_failed("network down")
    assert ui_logs == []
    assert warnings and "network down" in str(warnings[-1])

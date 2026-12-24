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

    panel.resize(1280, 349)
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
    assert dialog.listen_android_check.text() == "监听 10001（Android 设备）"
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

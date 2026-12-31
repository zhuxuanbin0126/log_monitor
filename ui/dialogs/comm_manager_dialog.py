#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""通信管理对话框：手动找卡 + 监听 9527/10001 开关 + 心跳包周期。

保存后由主窗口持久化并立即应用（无需重启）；不放置与通信无关的功能。
"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPushButton, QSpinBox, QVBoxLayout,
)

from config import (
    COMM_HEARTBEAT_INTERVAL_SECONDS_MAX, COMM_HEARTBEAT_INTERVAL_SECONDS_MIN,
)
from service.comm_settings import CommSettings
from service.discovery.manual_finder import format_target_spec_hint, parse_ip_spec


class CommManagerDialog(QDialog):
    """「通信管理」弹窗。"""

    def __init__(self, settings=None, parent=None):
        super().__init__(parent)
        self._settings = (settings or CommSettings()).normalized()
        self._refresh_requested = False
        self.setWindowTitle("通信管理")
        self.setMinimumWidth(540)
        self._init_ui()

    def _init_ui(self):
        layout = QVBoxLayout(self)

        # 通信监听开关 + 心跳周期
        listen_box = QGroupBox("通信监听（保存后立即生效）")
        listen_layout = QVBoxLayout(listen_box)

        self.listen_linux_check = QCheckBox("监听 9527（Linux 设备）")
        self.listen_linux_check.setToolTip(
            "开启后允许对 Linux 常规系列设备使用 9527 协议通道\n"
            "（SSH 开关/回读、协议发送节目等）；关闭后相关按钮禁用并提示原因")
        self.listen_linux_check.setChecked(self._settings.listen_linux_9527)

        self.listen_android_check = QCheckBox("监听 10001（Android 设备 / Linux 截图）")
        self.listen_android_check.setToolTip(
            "开启后允许使用 10001 协议通道：Android 设备（MagicPlayer：查询/校时/截图/\n"
            "协议发送节目/ADB 与 SSH 开关等）与 Linux 常规系列截图（GetScreenshot2）；\n"
            "关闭后协议相关操作禁用，Android 查询回落 ADB/SSH、Linux 截图不可用")
        self.listen_android_check.setChecked(self._settings.listen_android_10001)

        heartbeat_row = QHBoxLayout()
        heartbeat_label = QLabel("心跳包周期(秒):")
        self.heartbeat_spin = QSpinBox()
        self.heartbeat_spin.setRange(COMM_HEARTBEAT_INTERVAL_SECONDS_MIN,
                                     COMM_HEARTBEAT_INTERVAL_SECONDS_MAX)
        self.heartbeat_spin.setValue(self._settings.heartbeat_interval_seconds)
        self.heartbeat_spin.setSuffix(" 秒")
        self.heartbeat_spin.setMinimumWidth(100)
        self.heartbeat_spin.setToolTip(
            "按自定义周期发送 UDP 广播探测包，监听设备在线/上下线情况（默认 5 秒）\n"
            "监控运行期间后台心跳暂停（避免与监控取数竞争），监控停止后恢复")
        heartbeat_label.setBuddy(self.heartbeat_spin)
        heartbeat_row.addWidget(heartbeat_label)
        heartbeat_row.addWidget(self.heartbeat_spin)
        heartbeat_row.addStretch()

        note = QLabel(
            "监听开关控制对应协议端口的通信；关闭后仅停用该协议通道并给出原因，"
            "不影响 ADB/SSH 数据通道。心跳包周期用于后台广播探测设备在线情况。")
        note.setWordWrap(True)
        note.setStyleSheet("color: #666;")

        listen_layout.addWidget(self.listen_linux_check)
        listen_layout.addWidget(self.listen_android_check)
        listen_layout.addLayout(heartbeat_row)
        listen_layout.addWidget(note)
        layout.addWidget(listen_box)

        # 手动找卡（原顶部控件收进弹窗）
        manual_box = QGroupBox("手动找卡")
        manual_layout = QVBoxLayout(manual_box)

        self.manual_find_check = QCheckBox("手动找卡")
        self.manual_find_check.setToolTip(
            "勾选后按目标定向找卡；目标为空时仍走普通刷新（广播找卡）")
        self.manual_find_check.setChecked(self._settings.manual_find_enabled)
        self.manual_find_check.checkStateChanged.connect(self.on_manual_find_toggled)

        self.manual_targets_edit = QLineEdit(self._settings.manual_targets)
        self.manual_targets_edit.setPlaceholderText(
            "如 192.168.80.6 ｜ 192.168.80.1-192.168.80.50 ｜ 192.168.80.0/24")
        self.manual_targets_edit.setToolTip(format_target_spec_hint())
        self.manual_targets_edit.setMinimumWidth(360)
        self.manual_targets_edit.setEnabled(self._settings.manual_find_enabled)
        self.manual_targets_edit.returnPressed.connect(self.on_manual_find_clicked)

        manual_note = QLabel(
            "支持单 IP / 区间 / CIDR，多个目标用逗号或空格分隔；"
            "目标为空时仍按普通广播找卡。")
        manual_note.setWordWrap(True)
        manual_note.setStyleSheet("color: #666;")

        manual_layout.addWidget(self.manual_find_check)
        manual_layout.addWidget(self.manual_targets_edit)
        manual_layout.addWidget(manual_note)
        layout.addWidget(manual_box)

        # 底部按钮
        button_row = QHBoxLayout()
        self.manual_find_button = QPushButton("按目标找卡")
        self.manual_find_button.setToolTip("保存设置并按目标开始找卡")
        self.manual_find_button.clicked.connect(self.on_manual_find_clicked)
        self.apply_button = QPushButton("保存并应用")
        self.apply_button.setDefault(True)
        self.apply_button.clicked.connect(self.accept)
        cancel_button = QPushButton("取消")
        cancel_button.clicked.connect(self.reject)
        button_row.addWidget(self.manual_find_button)
        button_row.addStretch()
        button_row.addWidget(self.apply_button)
        button_row.addWidget(cancel_button)
        layout.addLayout(button_row)

    def on_manual_find_toggled(self, state):
        """勾选/取消「手动找卡」：目标输入框随之可用/禁用。"""
        enabled = state == Qt.CheckState.Checked
        self.manual_targets_edit.setEnabled(enabled)
        if enabled:
            self.manual_targets_edit.setFocus()

    def on_manual_find_clicked(self):
        """校验目标后保存并请求主窗口立即执行找卡。"""
        if self.manual_find_check.isChecked():
            targets = self.manual_targets_edit.text().strip()
            if targets:
                try:
                    parse_ip_spec(targets)
                except ValueError as exc:
                    QMessageBox.warning(
                        self, "手动找卡",
                        f"手动找卡目标格式错误：{exc}\n\n{format_target_spec_hint()}")
                    return
        self._refresh_requested = True
        self.accept()

    def settings(self) -> CommSettings:
        """按当前控件值生成设置对象。"""
        return CommSettings(
            listen_linux_9527=self.listen_linux_check.isChecked(),
            listen_android_10001=self.listen_android_check.isChecked(),
            heartbeat_interval_seconds=self.heartbeat_spin.value(),
            manual_find_enabled=self.manual_find_check.isChecked(),
            manual_targets=self.manual_targets_edit.text().strip(),
        ).normalized()

    def refresh_requested(self) -> bool:
        """是否由「按目标找卡」按钮触发（保存后立即执行找卡）。"""
        return self._refresh_requested

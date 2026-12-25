#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""发送节目确认对话框"""

import os

from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QLabel,
                              QLineEdit, QPushButton, QGroupBox, QGridLayout,
                              QFileDialog, QScrollArea, QWidget, QMessageBox)

from business.boo_program import is_boo_file
from business.program_package import PROGRAM_ARCHIVE, describe_package, find_exported_package

from .program_parse_dialog import ProgramParseDialog
from ..workers.program_export_worker import ProgramParseWorker


class UpgradeConfirmDialog(QDialog):
    """发送节目确认对话框

    节目文件来源优先级（与「节目导出」对齐）：
    1. 导出目录里该型号最新导出的 ``<导出目录>/<设备ID>/project.tar.gz``；
    2. 否则沿用默认发送文件 ``<program>/<型号>_project.tar.gz``，并把导出目录作为
       浏览起始位置，同时明确告知「有/没有、路径在哪」。
    """

    def __init__(self, selected_devices_info, default_program_path, export_base=None, parent=None,
                 allow_boo=False):
        super().__init__(parent)
        self.selected_devices_info = selected_devices_info
        self.default_program_path = default_program_path
        self.export_base = export_base
        self.allow_boo = bool(allow_boo)
        self.file_paths = {}          # 设备型号 -> 本地文件路径（对外交付口径）
        self.path_edits = {}          # 设备型号 -> 输入框（唯一真源，避免按文件名反推型号）
        self.file_info_labels = {}    # 设备型号 -> 文件信息/存在性提示
        self.source_devices = {}      # 设备型号 -> 导出包来源设备ID
        self.exported_infos = {}      # 设备型号 -> 已导出的节目包基础信息
        self._parse_workers = set()

        self.setWindowTitle("协议发送节目确认" if self.allow_boo else "发送节目确认")
        self.setMinimumWidth(700)
        self.setMinimumHeight(500)

        self._group_by_config()
        self._init_ui()

    def _group_by_config(self):
        """按配置分组设备"""
        from device_config import get_upgrade_grouped_configs

        device_types = []
        for device_info in self.selected_devices_info:
            device_id = device_info['id']
            dev_type_prefix = device_id.split('-')[0] if '-' in device_id else device_id
            device_types.append(dev_type_prefix)

        self.grouped_configs = get_upgrade_grouped_configs(device_types)

    def _init_ui(self):
        """初始化UI界面"""
        layout = QVBoxLayout(self)

        title_label = QLabel(f"已选中 {len(self.selected_devices_info)} 台设备，按配置分组如下：")
        title_label.setStyleSheet("font-weight: bold; font-size: 14px; padding: 5px;")
        layout.addWidget(title_label)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll_content = QWidget()
        scroll_layout = QVBoxLayout(scroll_content)

        for config_sig, group_data in self.grouped_configs.items():
            config = group_data["config"]
            devices = group_data["devices"]
            sys_type = group_data.get("system_type", "")

            if config:
                title = f"{sys_type} ({len(devices)}台)"
            else:
                title = f"设备: {', '.join(devices)} (无发送节目配置)"

            group_box = QGroupBox(title)
            group_layout = QGridLayout(group_box)

            if config:
                devices_label = QLabel("设备型号: " + ", ".join(devices))
                devices_label.setWordWrap(True)
                group_layout.addWidget(devices_label, 0, 0, 1, 4)

                row = 1
                for dev_type in devices:
                    program_name = config["program_name"].replace("{model}", dev_type)
                    remote_dir = config["remote_dir"]
                    restart_cmd = config.get("restart_cmd", "")
                    pre_commands = config.get("pre_commands", [])

                    prog_label = QLabel(f"节目文件 ({dev_type}):")
                    if self.allow_boo:
                        prog_label.setToolTip("协议发送支持压缩包节目文件（*.tar.gz）与 HDPlayer 节目文件（*.boo）")
                    group_layout.addWidget(prog_label, row, 0)

                    remote_label = QLabel(f"-> {remote_dir}/{program_name}")
                    remote_label.setStyleSheet("color: gray;")
                    group_layout.addWidget(remote_label, row, 1)

                    # 本地文件路径（下一行）
                    path_edit = QLineEdit()
                    default_path = self._default_path(dev_type, program_name)
                    path_edit.setText(default_path)
                    path_edit.setMinimumWidth(350)
                    self.path_edits[dev_type] = path_edit
                    self.file_paths[dev_type] = default_path
                    group_layout.addWidget(path_edit, row + 1, 0, 1, 2)

                    # 浏览按钮（下一行）
                    browse_btn = QPushButton("\u6d4f\u89c8...")
                    browse_btn.clicked.connect(lambda checked, edit=path_edit, dt=dev_type:
                                              self._on_browse_file(edit, dt, program_name))
                    group_layout.addWidget(browse_btn, row + 1, 3)

                    # 解析节目包（与导出同一套解析，结果在独立窗口展示）
                    parse_btn = QPushButton("\u89e3\u6790")
                    parse_btn.clicked.connect(lambda checked, dt=dev_type: self._on_parse_file(dt))
                    group_layout.addWidget(parse_btn, row + 1, 2)

                    # 文件存在性 / 基础信息（大小、修改时间、来源设备）
                    info_label = QLabel()
                    info_label.setWordWrap(True)
                    self.file_info_labels[dev_type] = info_label
                    group_layout.addWidget(info_label, row + 2, 0, 1, 4)
                    self._refresh_file_hint(dev_type)

                    row += 3  # 每个设备占3行

                if pre_commands:
                    pre_label = QLabel("\u524d\u7f6e\u547d\u4ee4:")
                    pre_label.setStyleSheet("font-weight: bold; padding-top: 5px;")
                    group_layout.addWidget(pre_label, row, 0, 1, 4)
                    row += 1
                    for cmd in pre_commands:
                        cmd_text = QLabel(f"  {cmd}")
                        cmd_text.setStyleSheet("color: #666;")
                        group_layout.addWidget(cmd_text, row, 0, 1, 4)
                        row += 1

                restart_label = QLabel(f"\u91cd\u542f\u547d\u4ee4: {restart_cmd}")
                restart_label.setStyleSheet("color: blue; padding-top: 5px;")
                group_layout.addWidget(restart_label, row, 0, 1, 4)
            else:
                no_config_label = QLabel("\u672a\u5728 device_info.json \u4e2d\u627e\u5230\u6b64\u8bbe\u5907\u7684\u53d1\u9001\u8282\u76ee\u914d\u7f6e")
                no_config_label.setStyleSheet("color: red; padding: 5px;")
                group_layout.addWidget(no_config_label, 1, 0, 1, 4)

            scroll_layout.addWidget(group_box)

        scroll_layout.addStretch()
        scroll.setWidget(scroll_content)
        layout.addWidget(scroll)

        hint_text = "\u63d0\u793a: \u914d\u7f6e\u6765\u6e90\u4e8e device_info.json, \u53ef\u70b9\u51fb\u201c\u6d4f\u89c8...\u201d\u6309\u94ae\u81ea\u5b9a\u4e49\u672c\u5730\u8282\u76ee\u6587\u4ef6\u8def\u5f84"
        if self.allow_boo:
            hint_text += "\uff1b\u534f\u8bae\u53d1\u9001\u652f\u6301\u538b\u7f29\u5305\u8282\u76ee\u6587\u4ef6\uff08*.tar.gz\uff09\u4e0e boo \u8282\u76ee\u6587\u4ef6\uff08*.boo\uff09"
        info_label = QLabel(hint_text)
        info_label.setStyleSheet("color: gray; padding: 5px;")
        info_label.setWordWrap(True)
        layout.addWidget(info_label)

        btn_layout = QHBoxLayout()
        btn_layout.addStretch()

        confirm_btn = QPushButton("\u786e\u8ba4\u53d1\u9001")
        confirm_btn.setMinimumWidth(120)
        confirm_btn.setStyleSheet("background-color: #4CAF50; color: white; padding: 8px;")
        confirm_btn.clicked.connect(self._on_confirm)

        cancel_btn = QPushButton("\u53d6\u6d88")
        cancel_btn.setMinimumWidth(120)
        cancel_btn.clicked.connect(self.reject)

        btn_layout.addWidget(confirm_btn)
        btn_layout.addWidget(cancel_btn)
        layout.addLayout(btn_layout)

    # ---------------------------------------------------------------- 节目文件来源

    def _default_path(self, dev_type, program_name):
        """默认节目文件：优先已导出的节目包，否则沿用 program 目录的发送文件名。"""
        exported = find_exported_package(self.export_base, dev_type) if self.export_base else None
        self.exported_infos[dev_type] = exported
        if exported and exported.exists:
            self.source_devices[dev_type] = exported.source_device
            return exported.path
        return os.path.join(self.default_program_path, program_name)

    def _refresh_file_hint(self, dev_type):
        """刷新该型号的文件存在性提示与基础信息（大小 / 修改时间 / 来源设备）。"""
        label = self.file_info_labels.get(dev_type)
        path_edit = self.path_edits.get(dev_type)
        if label is None or path_edit is None:
            return
        path = path_edit.text().strip()
        source = self.source_devices.get(dev_type, "")
        info = describe_package(path, source)
        if info.exists:
            source_text = f"，来源设备 {source}" if source else ""
            kind_text = "boo 节目文件" if is_boo_file(path) else "压缩包节目包"
            label.setText(f"\u2713 \u5df2\u52a0\u8f7d（{kind_text}）：{info.size_text}，"
                          f"修改于 {info.modified_at}{source_text}")
            label.setStyleSheet("color: #28A745; padding-top: 2px;")
            return
        hint = f"\u2717 \u6587\u4ef6\u4e0d\u5b58\u5728: {path}"
        exported = self.exported_infos.get(dev_type)
        if self.export_base and not (exported and exported.exists):
            hint += (f"\uff08\u672a\u627e\u5230\u672c\u6b21\u5bfc\u51fa\u7684\u8282\u76ee\u5305\uff0c"
                     f"\u5e94\u4e3a {os.path.join(self.export_base, '<设备ID>', PROGRAM_ARCHIVE)}\uff09")
        label.setText(hint)
        label.setStyleSheet("color: #CC0000; padding-top: 2px;")

    def _initial_dir(self, dev_type):
        """浏览起始目录：当前文件所在目录 → 该型号导出目录 → 导出根目录 → program 目录。"""
        current = self.path_edits.get(dev_type)
        if current is not None and os.path.isfile(current.text().strip()):
            return os.path.dirname(current.text().strip())
        exported = self.exported_infos.get(dev_type)
        if exported and exported.exists:
            return os.path.dirname(exported.path)
        if self.export_base and os.path.isdir(self.export_base):
            return self.export_base
        return self.default_program_path

    def _on_browse_file(self, path_edit, dev_type, program_name):
        """浏览选择文件（协议发送模式同时支持 .tar.gz 与 .boo）"""
        if self.allow_boo:
            file_filter = ("节目文件 (*.tar.gz *.boo);;压缩包节目文件 (*.tar.gz);;"
                           "boo 节目文件 (*.boo);;All Files (*)")
        else:
            file_filter = "TAR.GZ Files (*.tar.gz);;All Files (*)"
        file_path, _ = QFileDialog.getOpenFileName(
            self, f"选择 {dev_type} 的节目文件", self._initial_dir(dev_type), file_filter
        )

        if file_path:
            path_edit.setText(file_path)
            self.file_paths[dev_type] = file_path
            # 手工选的文件不再算「导出包来源」
            self.source_devices[dev_type] = ""
            self._refresh_file_hint(dev_type)

    # ---------------------------------------------------------------- 解析节目包

    def _on_parse_file(self, dev_type):
        """解析当前节目文件（后台线程，避免大包卡界面）。"""
        path_edit = self.path_edits.get(dev_type)
        path = path_edit.text().strip() if path_edit is not None else ""
        if not os.path.isfile(path):
            QMessageBox.warning(self, "无法解析", f"节目文件不存在，请先选择或用「导出节目」导出:\n{path}")
            return
        worker = ProgramParseWorker(path, self.source_devices.get(dev_type, ""), self)
        worker.done.connect(self._on_parsed)
        worker.finished.connect(self._on_parse_worker_finished)
        self._parse_workers.add(worker)
        worker.start()

    def _on_parse_worker_finished(self):
        """解析线程真正退出后（built-in finished 队列回调）在主线程回收。"""
        worker = self.sender()
        if worker is not None:
            self._release_parse_worker(worker)

    def _on_parsed(self, ok, info, error):
        if not ok:
            QMessageBox.warning(self, "解析失败", error or "节目包解析失败")
            return
        ProgramParseDialog([info], self).exec()

    def _release_parse_worker(self, worker):
        self._parse_workers.discard(worker)
        worker.deleteLater()

    def closeEvent(self, event):  # noqa: N802 (Qt 命名)
        """关闭前等在途解析线程收尾（不强杀线程）。"""
        for worker in list(self._parse_workers):
            worker.wait()
        super().closeEvent(event)

    # ---------------------------------------------------------------- 确认

    def _on_confirm(self):
        """确认按钮点击"""
        missing_files = []
        for dev_type, path_edit in self.path_edits.items():
            filepath = path_edit.text().strip()
            self.file_paths[dev_type] = filepath
            if not os.path.exists(filepath):
                missing_files.append(f"{dev_type}: {filepath}")

        if missing_files:
            QMessageBox.warning(self, "文件不存在",
                              f"以下节目文件不存在，请检查路径:\n\n" + "\n".join(missing_files))
            return

        self.accept()

    def get_file_paths(self):
        """获取用户自定义的文件路径"""
        return self.file_paths.copy()

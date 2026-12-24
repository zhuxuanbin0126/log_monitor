#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""节目文件解析结果窗口：基础信息 + 节目结构 + 素材/插件清单。

数据来源见 :mod:`business.program_package`（Android/Linux 压缩包节目文件）与
:mod:`business.boo_program`（HDPlayer ``.boo`` 节目文件），都产出同一结构
:class:`PackageInfo`；窗口按 ``source_kind`` / ``device_kind`` 动态适配展示。
条目多时用表格/树控件自带滚动，不额外做分页。
"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QComboBox, QDialog, QFormLayout, QGroupBox,
                               QHBoxLayout, QHeaderView, QLabel, QPushButton,
                               QTableWidget, QTableWidgetItem, QTabWidget,
                               QTextEdit, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout)

from business.program_package import PackageInfo, format_size


class ProgramParseDialog(QDialog):
    """展示一个或多个节目包的解析结果；多包时顶部可切换。"""

    def __init__(self, packages, parent=None):
        super().__init__(parent)
        self._packages = [pkg for pkg in (packages or []) if isinstance(pkg, PackageInfo)]
        self.setWindowTitle("节目文件解析结果")
        self.setMinimumSize(960, 660)
        self._init_ui()
        if self._packages:
            self._show_package(self._packages[0])

    # ---------------------------------------------------------------- UI

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)

        if len(self._packages) > 1:
            picker = QHBoxLayout()
            picker.addWidget(QLabel("节目文件:"))
            self._package_combo = QComboBox()
            for pkg in self._packages:
                source = pkg.source_device or "本地"
                self._package_combo.addItem(f"{source} — {pkg.path}")
            self._package_combo.currentIndexChanged.connect(self._on_package_changed)
            picker.addWidget(self._package_combo, 1)
            layout.addLayout(picker)

        layout.addWidget(self._build_basic_group())

        self._tabs = QTabWidget()
        self._structure_tree = QTreeWidget()
        self._structure_tree.setHeaderLabels(["节目 / 区域 / 插件", "分辨率", "尺寸/时长"])
        self._structure_tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self._tabs.addTab(self._structure_tree, "节目结构")

        self._asset_table = QTableWidget(0, 5)
        self._asset_table.setHorizontalHeaderLabels(
            ["素材文件", "MD5", "引用控件", "状态", "路径（设备端 / boo 源）"])
        self._asset_table.horizontalHeader().setSectionResizeMode(
            4, QHeaderView.ResizeMode.Stretch)
        self._asset_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._tabs.addTab(self._asset_table, "素材清单")

        self._hint_text = QTextEdit()
        self._hint_text.setReadOnly(True)
        self._tabs.addTab(self._hint_text, "解析提示")
        layout.addWidget(self._tabs, 1)

        buttons = QHBoxLayout()
        buttons.addStretch()
        close_button = QPushButton("关闭")
        close_button.setMinimumWidth(120)
        close_button.clicked.connect(self.accept)
        buttons.addWidget(close_button)
        layout.addLayout(buttons)

    def _build_basic_group(self) -> QGroupBox:
        group = QGroupBox("基础信息")
        self._basic_form = QFormLayout(group)
        self._basic_labels = {}
        self._basic_key_labels = {}
        for key in ("节目文件", "文件类型", "DeviceModel", "来源设备", "大小", "修改时间",
                    "节目分辨率", "节目/区域/插件", "插件构成", "素材"):
            key_label = QLabel(f"{key}:")
            label = QLabel("-")
            label.setWordWrap(True)
            self._basic_labels[key] = label
            self._basic_key_labels[key] = key_label
            self._basic_form.addRow(key_label, label)
        return group

    # ---------------------------------------------------------------- 填充

    def _on_package_changed(self, index: int) -> None:
        if 0 <= index < len(self._packages):
            self._show_package(self._packages[index])

    def _show_package(self, pkg: PackageInfo) -> None:
        resolution = (f"{pkg.screen_width} x {pkg.screen_height}"
                      if pkg.screen_width and pkg.screen_height else "未声明")
        is_boo = pkg.source_kind == "boo"
        is_linux = pkg.device_kind == "linux"
        if is_boo:
            kind_label = "boo 节目文件"
        elif is_linux:
            kind_label = "Linux 节目包（.boo + md5 素材）"
        else:
            kind_label = "压缩包节目文件"
        detail = pkg.program_xml or ("未知工程" if is_linux else "未知 XML")
        self._basic_labels["节目文件"].setText(f"{pkg.path}（{detail}）")
        self._basic_labels["文件类型"].setText(kind_label)
        self._basic_key_labels["DeviceModel"].setVisible(is_linux)
        self._basic_labels["DeviceModel"].setVisible(is_linux)
        self._basic_labels["DeviceModel"].setText(pkg.device_model or "未声明")
        self._basic_labels["来源设备"].setText(pkg.source_device or "本地文件")
        self._basic_labels["大小"].setText(pkg.size_text)
        self._basic_labels["修改时间"].setText(pkg.modified_at or "-")
        self._basic_labels["节目分辨率"].setText(resolution)
        widget_total = sum(pkg.widget_counts.values())
        if is_linux:
            self._basic_labels["节目/区域/插件"].setText(
                f"{len(pkg.programs)} 个节目 / {pkg.area_count} 个区域 / {widget_total} 个插件")
        else:
            self._basic_labels["节目/区域/插件"].setText(
                f"{len(pkg.programs)} / {pkg.area_count} / {widget_total}")
        counts = pkg.widget_counts
        plugin_text = "、".join(f"{name}×{count}" for name, count in sorted(counts.items()))
        self._basic_labels["插件构成"].setText(plugin_text or "（无控件）")
        asset_text = (f"{len(pkg.assets)} 个素材" if is_linux
                      else f"{len(pkg.assets)} 个引用")
        if pkg.missing_assets:
            missing_label = "本地缺失" if is_boo else "包内缺失"
            asset_text += f"，其中 {len(pkg.missing_assets)} 个{missing_label}"
        mismatch_count = sum(1 for asset in pkg.assets if asset.md5_mismatch)
        if mismatch_count:
            asset_text += f"，其中 {mismatch_count} 个 md5 不符"
        self._basic_labels["素材"].setText(asset_text)

        self._fill_structure(pkg)
        self._fill_assets(pkg)
        self._fill_hints(pkg)
        self._tabs.setTabText(1, f"素材清单（{len(pkg.assets)}）")
        self._tabs.setTabText(2, f"解析提示（{len(pkg.warnings)}）")

    def _fill_structure(self, pkg: PackageInfo) -> None:
        self._structure_tree.clear()
        for program in pkg.programs:
            node = QTreeWidgetItem([program.name, "", f"{program.duration_ms / 1000:.1f} s"])
            for area in program.areas:
                area_item = QTreeWidgetItem([
                    f"{area.name}  ({area.x},{area.y})",
                    f"{area.width}x{area.height}",
                    f"{len(area.widgets)} 个插件",
                ])
                for widget in area.widgets:
                    area_item.addChild(QTreeWidgetItem([
                        f"{widget.label}（{widget.type}）: {widget.name}", "", ""]))
                node.addChild(area_item)
            self._structure_tree.addTopLevelItem(node)
        self._structure_tree.expandAll()

    def _fill_assets(self, pkg: PackageInfo) -> None:
        self._asset_table.setRowCount(0)
        is_boo = pkg.source_kind == "boo"
        is_linux = pkg.device_kind == "linux"
        self._asset_table.setHorizontalHeaderLabels([
            "素材文件", "MD5", "引用控件", "状态",
            "路径（包内 / boo 源）" if is_linux else "路径（设备端 / boo 源）",
        ])
        for asset in pkg.assets:
            row = self._asset_table.rowCount()
            self._asset_table.insertRow(row)
            mismatch = asset.md5_mismatch
            name_item = QTableWidgetItem(asset.logical_name or asset.filename)
            if not asset.in_package or mismatch:
                name_item.setForeground(Qt.GlobalColor.red)
            self._asset_table.setItem(row, 0, name_item)
            self._asset_table.setItem(row, 1, QTableWidgetItem(asset.md5 or "-"))
            self._asset_table.setItem(row, 2, QTableWidgetItem(f"{asset.kind}: {asset.location}"))
            size_text = format_size(asset.size_bytes) if asset.size_bytes is not None else "-"
            if is_linux:
                if not asset.in_package:
                    status = "包内缺失"
                elif mismatch:
                    status = f"md5 不符（{size_text}）"
                else:
                    status = f"包内（{size_text}）"
            elif asset.in_package:
                status = f"本地存在（{size_text}）" if is_boo else f"包内（{size_text}）"
            else:
                status = "本地缺失" if is_boo else "包内缺失"
            self._asset_table.setItem(row, 3, QTableWidgetItem(status))
            if is_linux:
                path_text = asset.package_path or asset.local_path or asset.device_path
            elif is_boo:
                path_text = asset.local_path or asset.device_path
            else:
                path_text = asset.device_path
            self._asset_table.setItem(row, 4, QTableWidgetItem(path_text))
        if not pkg.assets:
            self._asset_table.setRowCount(1)
            self._asset_table.setItem(0, 0, QTableWidgetItem("（节目内没有素材引用）"))

    def _fill_hints(self, pkg: PackageInfo) -> None:
        is_boo = pkg.source_kind == "boo"
        is_linux = pkg.device_kind == "linux"
        if is_linux:
            lines = [
                f"Linux 节目包: {pkg.path}",
                f"boo 工程: {pkg.program_xml or '未定位'}",
                f"DeviceModel: {pkg.device_model or '未声明'}",
                f"节目数: {len(pkg.programs)}，素材数: {len(pkg.assets)}",
                f"boo 素材引用条目: {len(pkg.file_list)}",
            ]
        else:
            lines = [
                f"{'boo 文件' if is_boo else '节目 XML'}: {pkg.program_xml or '未定位'}",
                f"{'boo 素材引用' if is_boo else '素材清单（FileList.xml）'}条目: {len(pkg.file_list)}",
            ]
        counts = pkg.widget_counts
        if counts:
            plugin_text = "、".join(f"{k}×{v}" for k, v in sorted(counts.items()))
            lines.append(f"插件构成: {plugin_text}")
        if pkg.warnings:
            lines.append("")
            lines.extend(f"· {warning}" for warning in pkg.warnings)
        else:
            lines.append("")
            lines.append("· 未发现异常")
        self._hint_text.setPlainText("\n".join(lines))

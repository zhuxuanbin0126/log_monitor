#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""截图预览窗口（单图）。

交互照参考项目（``screenshot_preview.py``）的手感：标题带分辨率、滚轮缩放、
Esc 关闭、深色底 + 滚动条查看大图。不同点：本窗口**只走协议截图**，
并在窗口内提供「截图」按钮重新获取一张。

打开即：有截图存档 → 直接读存档；没有 → 自动抓一张（并注明是本次新抓）。
"""

import os

from PySide6.QtCore import QEvent, QSize, Qt
from PySide6.QtGui import QKeySequence, QPixmap, QShortcut, QWheelEvent
from PySide6.QtWidgets import (QApplication, QDialog, QHBoxLayout, QLabel,
                               QPushButton, QScrollArea, QVBoxLayout)

from business.screenshot_service import ScreenshotService
from service.logging_service import get_logger
from ui.workers.protocol_screenshot_worker import ProtocolScreenshotWorker

logger = get_logger(__name__)


class ScreenshotPreviewDialog(QDialog):
    """单张截图预览（可从窗口内重新截图）。"""

    ZOOM_STEP = 1.15
    """滚轮每格缩放倍数（与参考项目一致）。"""

    _active_workers = set()
    """在途截图线程的强引用：窗口关闭后线程仍可能收尾，不能让它被 GC 掉。"""

    def __init__(self, device_id, ip, screenshot_path, search_dirs=None, parent=None):
        """``screenshot_path`` 是新截图落盘目录；``search_dirs`` 是查找存档的目录列表。"""
        super().__init__(parent)
        self._device_id = device_id
        self._ip = ip
        self._screenshot_path = screenshot_path
        self._search_dirs = list(search_dirs or [screenshot_path])
        self._pixmap = None
        self._zoom_factor = 1.0
        self._worker = None
        self._resized_once = False

        self._init_ui()
        self._load_initial()

    # ---------------------------------------------------------------- UI

    def _init_ui(self) -> None:
        self.setWindowTitle(f"{self._device_id} 截图预览")
        self.setMinimumSize(420, 320)
        self.resize(900, 640)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self._scroll_area = QScrollArea()
        self._scroll_area.setWidgetResizable(False)
        self._scroll_area.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._scroll_area.setStyleSheet("QScrollArea { background-color: #1E1E1E; border: none; }")
        # 滚轮用于缩放（滚动条拖动查看），故在视口上装事件过滤器
        self._scroll_area.viewport().installEventFilter(self)

        self._image_label = QLabel("正在查找截图 ...")
        self._image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._image_label.setStyleSheet("color: #999; font-size: 14px;")
        self._scroll_area.setWidget(self._image_label)
        layout.addWidget(self._scroll_area, 1)

        bottom = QHBoxLayout()
        bottom.setContentsMargins(8, 4, 8, 6)
        self._hint_label = QLabel("滚轮缩放 | 拖动滚动条查看 | Esc 关闭")
        self._hint_label.setStyleSheet("color: #888; font-size: 12px;")
        self._hint_label.setWordWrap(True)
        bottom.addWidget(self._hint_label, 1)

        self._capture_button = QPushButton("截图")
        self._capture_button.setMinimumWidth(88)
        self._capture_button.setToolTip("走协议截图重新获取一张（覆盖前不会弹确认）")
        self._capture_button.clicked.connect(self._on_capture_clicked)
        bottom.addWidget(self._capture_button)

        close_button = QPushButton("关闭")
        close_button.setMinimumWidth(88)
        close_button.clicked.connect(self.close)
        bottom.addWidget(close_button)
        layout.addLayout(bottom)

        QShortcut(QKeySequence(Qt.Key.Key_Escape), self, self.close)

    # ---------------------------------------------------------------- 载入

    def _load_initial(self) -> None:
        """有存档就读存档，没有就自动抓一张。"""
        latest = ScreenshotService.find_latest_screenshot(self._device_id, self._search_dirs)
        if latest:
            self._show_image(latest, prefix="存档截图")
            return
        self._capture(first=True)

    def _on_capture_clicked(self) -> None:
        self._capture(first=False)

    def _capture(self, first: bool) -> None:
        """启动协议截图（后台线程；窗口内按钮同时禁用）。"""
        if self._worker is not None and self._worker.isRunning():
            return
        self._capture_button.setEnabled(False)
        self._set_hint("正在协议截图 ...", color="#0078D4")
        worker = ProtocolScreenshotWorker(self._device_id, self._ip, self._screenshot_path)
        worker.done.connect(self._on_capture_done)
        worker.finished.connect(self._on_capture_worker_finished)
        type(self)._active_workers.add(worker)
        self._worker = worker
        worker.start()

    def _on_capture_worker_finished(self) -> None:
        """线程真正退出后（built-in finished 队列回调）在主线程回收。"""
        worker = self.sender()
        if worker is not None:
            self._release_worker(worker)

    def _release_worker(self, worker) -> None:
        self._active_workers.discard(worker)
        if self._worker is worker:
            self._worker = None
        worker.deleteLater()

    def _on_capture_done(self, success, path, error) -> None:
        self._capture_button.setEnabled(True)
        if not success:
            tip = f"✗ {error}"
            if self._pixmap is None:
                tip += "（暂无可用截图）"
                self._image_label.setText("暂无截图")
            else:
                tip += "（保留上一张）"
            self._set_hint(tip, color="#CC0000")
            return
        self._show_image(path, prefix="本次新抓")

    def _show_image(self, path, prefix: str) -> None:
        pixmap = QPixmap(path)
        if pixmap.isNull():
            self._pixmap = None
            self._image_label.setText("无法加载截图图片")
            self._set_hint(f"✗ 无法加载截图: {path}", color="#CC0000")
            return
        self._pixmap = pixmap
        self._zoom_factor = 1.0
        self._image_label.setStyleSheet("")
        self._apply_zoom()
        self.setWindowTitle(
            f"{self._device_id} · {pixmap.width()}x{pixmap.height()} · 截图预览")
        if not self._resized_once:
            self._fit_window_to(pixmap)
            self._resized_once = True
        size_kb = os.path.getsize(path) / 1024 if os.path.isfile(path) else 0
        self._set_hint(f"✓ {prefix}：{path}（{size_kb:.0f} KB）", color="#28A745")

    def _fit_window_to(self, pixmap: QPixmap) -> None:
        """窗口大小 = 图片分辨率 + 边距，但不超过屏幕可用区域的 90%（参考项目口径）。"""
        screen = QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            max_w, max_h = int(avail.width() * 0.9), int(avail.height() * 0.9)
        else:
            max_w, max_h = 1920, 1080
        self.resize(min(pixmap.width() + 24, max_w), min(pixmap.height() + 80, max_h))

    def _set_hint(self, text: str, color: str = "#888888") -> None:
        self._hint_label.setText(text)
        self._hint_label.setStyleSheet(f"color: {color}; font-size: 12px;")

    # ---------------------------------------------------------------- 缩放

    def _apply_zoom(self) -> None:
        if self._pixmap is None:
            return
        width = int(self._pixmap.width() * self._zoom_factor)
        height = int(self._pixmap.height() * self._zoom_factor)
        scaled = self._pixmap.scaled(
            QSize(width, height),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self._image_label.setPixmap(scaled)
        self._image_label.resize(scaled.size())

    def _zoom_by(self, steps: int) -> None:
        factor = self.ZOOM_STEP ** steps
        self._zoom_factor = max(0.1, min(self._zoom_factor * factor, 10.0))
        self._apply_zoom()

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802 (Qt 命名)
        self._zoom_by(1 if event.angleDelta().y() > 0 else -1)
        event.accept()

    def closeEvent(self, event):  # noqa: N802 (Qt 命名)
        """关闭前等协议截图线程收尾，避免窗口销毁后在跑线程失去接收者。"""
        worker = self._worker
        if worker is not None:
            for signal in (worker.done, worker.finished):
                try:
                    signal.disconnect()
                except (TypeError, RuntimeError):
                    pass
            if worker.isRunning():
                worker.wait()
            self._worker = None
            type(self)._active_workers.discard(worker)
            worker.deleteLater()
        super().closeEvent(event)

    def eventFilter(self, watched, event):  # noqa: N802 (Qt 命名)
        """滚动区视口上的滚轮也用于缩放（否则会被滚动条吃掉）。"""
        if watched is self._scroll_area.viewport() and event.type() == QEvent.Type.Wheel:
            self._zoom_by(1 if event.angleDelta().y() > 0 else -1)
            return True
        return super().eventFilter(watched, event)

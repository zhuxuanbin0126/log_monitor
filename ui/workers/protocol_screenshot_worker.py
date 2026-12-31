#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""协议截图后台线程（预览窗口用：重新获取一张屏幕截图）。

按设备型号自动分流（由 :meth:`ScreenshotService.capture_protocol_only` 判定）：
Android → ``ReadBack ScreenShot``；Linux 常规系列 → ``GetScreenshot2``
（HSDKProtocol，TCP 10001）。只走协议通道、不回落 adb。
"""

from PySide6.QtCore import QThread, Signal

from business.screenshot_service import ScreenshotService
from service.logging_service import get_logger

logger = get_logger(__name__)


class ProtocolScreenshotWorker(QThread):
    """抓一张协议截图并存档，完成后回传本地路径。"""

    done = Signal(bool, str, str)
    """``(是否成功, 本地图片路径, 失败原因)``。"""

    def __init__(self, device_id, ip, screenshot_path, parent=None):
        super().__init__(parent)
        self._device_id = device_id
        self._ip = ip
        self._screenshot_path = screenshot_path

    def run(self) -> None:
        try:
            result = ScreenshotService.capture_protocol_only(
                self._device_id, self._ip, self._screenshot_path)
        except Exception as exc:  # pylint: disable=broad-except
            logger.exception("[截图预览] 协议截图异常: %s", self._device_id)
            self.done.emit(False, "", f"协议截图异常: {exc}")
            return
        if result.success:
            self.done.emit(True, result.data or "", "")
            return
        self.done.emit(False, "", result.error or "协议截图失败")

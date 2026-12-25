#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""ADB 开关后台线程：对选中的 Android 设备批量下发协议 ``Set Development``。

开启发送的报文与官方消息模板一致：

    {"ask": {"Development": {"adbMode": "usb,tcp", "adbTimer": 0,
                             "omsEnable": false, "omsTimer": 0}},
     "module": "Set", "tag": "Development", ...}

``adbTimer`` 为 0 表示**永久开启**，>0 为毫秒级临时时长（由调用方把秒换算为毫秒）；
关闭发送 ``adbMode="usb,tcp", adbTimer=1``。``kPermissionDenied`` 时由
:func:`service.protocol.set_query.set_development` 自动走 KeyEvent 解锁后重发。
"""

import time

from PySide6.QtCore import QThread, Signal

from service.logging_service import get_logger
from ..format_utils import format_duration
from service.protocol.set_query import (
    ADB_MODE_BOTH, ADB_TIMER_ON, disable_all_adb, set_development,
)

logger = get_logger(__name__)


class AdbControlWorker(QThread):
    """逐台下发 ``Set Development`` 批量开/关 Android 设备的 usb+tcp ADB。"""

    progress_signal = Signal(str)
    device_done = Signal(str, bool, str)   # device_id, 是否成功, 说明
    finished_signal = Signal(int, int)     # 成功数, 总数
    progress_count = Signal(int, int)      # 已处理台数（成功+失败）, 总台数
    device_elapsed = Signal(str, float)    # device_id, 单台耗时（秒）

    def __init__(self, devices, action="enable", timer_ms=ADB_TIMER_ON, parent=None):
        """
        Args:
            devices: ``[(device_id, ip), ...]``（调用方需自行筛出 Android 设备）
            action: ``"enable"`` 开启 / ``"disable"`` 关闭
            timer_ms: 开启时的 ``adbTimer`` 毫秒值（0=不自动关闭，>0=临时；关闭时忽略）
        """
        super().__init__(parent)
        if action not in ("enable", "disable"):
            raise ValueError(f"非法 action: {action!r}")
        self._devices = list(devices)
        self.action = action
        self._timer_ms = int(timer_ms)
        self._should_stop = False

    def stop(self) -> None:
        """请求停止（协作式，当前设备处理完即退出）。"""
        self._should_stop = True

    @property
    def was_stopped(self) -> bool:
        """是否因「中断任务」提前退出（供 UI 汇总说明，区分于真正的失败）。"""
        return self._should_stop

    def run(self) -> None:
        ok_count = 0
        total = len(self._devices)
        done = 0
        verb = "开启" if self.action == "enable" else "关闭"
        for device_id, ip in self._devices:
            if self._should_stop:
                break
            self.progress_signal.emit(f"正在{verb} {device_id} ({ip}) 的 ADB ...")
            started = time.monotonic()
            try:
                if self.action == "enable":
                    ok, message = set_development(ip, ADB_MODE_BOTH, self._timer_ms)
                else:
                    ok, message = disable_all_adb(ip)
            except Exception as exc:  # pylint: disable=broad-except
                logger.warning("设备 %s 协议%s ADB 异常: %s", device_id, verb, exc)
                ok, message = False, f"协议异常: {exc}"
            elapsed = time.monotonic() - started
            logger.info("设备 %s %s ADB %s，耗时 %s",
                        device_id, verb, "成功" if ok else "失败",
                        format_duration(elapsed))
            if ok:
                ok_count += 1
            done += 1
            self.device_elapsed.emit(device_id, elapsed)
            self.device_done.emit(device_id, ok, message)
            self.progress_count.emit(done, total)
        self.finished_signal.emit(ok_count, total)

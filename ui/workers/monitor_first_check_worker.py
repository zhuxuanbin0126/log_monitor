#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""首次监控检查后台线程：并发检测选中设备在线状态与可选截图。

网络取数全部在本线程 + 滑动窗口线程池里完成，GUI 只收信号；``stop()`` 为
协作式中断：不再派发新设备，已在跑的当台收尾后保留结果。
"""

import threading

from PySide6.QtCore import QThread, Signal

from business.device_monitor_service import (
    DeviceMonitorService, check_devices_first_time,
)


class MonitorFirstCheckWorker(QThread):
    """并行执行「开始监控」前的首次设备检查（并发上限 QUERY_MAX_WORKERS）。"""

    progress_signal = Signal(int, int)   # 已完成台数, 总台数
    log_signal = Signal(str)             # 逐台/阶段日志
    finished_signal = Signal(object)     # check_devices_first_time 的结果字典

    def __init__(self, selected_devices, dev_type, monitor_time, monitor_boot,
                 monitor_start_count, capture_screenshot, screenshot_path,
                 parent=None):
        super().__init__(parent)
        self._devices = [dict(info) for info in selected_devices]
        self._dev_type = dev_type
        self._monitor_time = monitor_time
        self._monitor_boot = monitor_boot
        self._monitor_start_count = monitor_start_count
        self._capture_screenshot = capture_screenshot
        self._screenshot_path = screenshot_path
        self._stop_event = threading.Event()

    def stop(self) -> None:
        """请求中断（协作式，不再派发新设备）。"""
        self._stop_event.set()

    @property
    def was_stopped(self) -> bool:
        """是否因「中断任务」提前收尾。"""
        return self._stop_event.is_set()

    def run(self) -> None:
        total = len(self._devices)
        try:
            monitor_service = DeviceMonitorService(self._dev_type)
            result = check_devices_first_time(
                self._devices, monitor_service,
                self._monitor_time, self._monitor_boot, self._monitor_start_count,
                self._capture_screenshot, self._screenshot_path,
                should_stop=self._stop_event.is_set,
                on_progress=self.progress_signal.emit,
                on_log=self.log_signal.emit,
            )
        except Exception as exc:  # pylint: disable=broad-except
            # 兜底：线程本身异常也要发 finished_signal，避免 GUI 永远等不到收尾
            result = {
                'devices': [],
                'total': total,
                'checked': 0,
                'stopped': self._stop_event.is_set(),
                'first_time_data': {},
                'online_count': 0,
                'offline_count': 0,
                'error_count': 0,
                'time_failed_devices': [],
                'boot_failed_devices': [],
                'start_count_failed_devices': [],
                'screenshot_failed_devices': [],
                'error': str(exc),
            }
            self.log_signal.emit(f"首次检查线程异常: {exc}")
        self.finished_signal.emit(result)

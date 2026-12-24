#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""后台批量回读设备 SSH 开启状态（供设备列表「SSH」列展示）。

只在「SSH」列可见 / 刷新设备后触发；并发有界（默认 8），失败统一回落
``未知``，不阻塞主流程。逐台回报 ``device_status(device_id, status)``。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed

from PySide6.QtCore import QThread, Signal

from service.logging_service import get_logger

logger = get_logger(__name__)

DEFAULT_MAX_WORKERS = 8


class SshStatusWorker(QThread):
    """批量回读设备 SSH 状态的后台线程。"""

    device_status = Signal(str, str)   # device_id, "开启"/"未开启"/"未知"
    finished_all = Signal()

    def __init__(self, devices, max_workers: int = DEFAULT_MAX_WORKERS, parent=None):
        super().__init__(parent)
        self._devices = []
        for info in devices or []:
            if not isinstance(info, dict):
                continue
            device_id = str(info.get("id", "") or "")
            ip = str(info.get("ip", "") or "")
            if device_id and ip:
                self._devices.append((device_id, ip))
        self._max_workers = max(1, int(max_workers))
        self._should_stop = False

    def stop(self) -> None:
        self._should_stop = True

    def _read_one(self, pair):
        device_id, ip = pair
        if self._should_stop:
            return None
        try:
            from service.ssh_status import read_ssh_status
            status = read_ssh_status(device_id, ip)
        except Exception as exc:  # pylint: disable=broad-except
            logger.debug("回读 %s SSH 状态异常: %s", device_id, exc)
            status = "未知"
        return device_id, status

    def run(self) -> None:
        try:
            if not self._devices or self._should_stop:
                return
            workers = min(self._max_workers, len(self._devices))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(self._read_one, pair) for pair in self._devices]
                for future in as_completed(futures):
                    if self._should_stop:
                        break
                    try:
                        result = future.result()
                    except Exception as exc:  # pylint: disable=broad-except
                        logger.debug("SSH 状态回读任务异常: %s", exc)
                        continue
                    if result:
                        self.device_status.emit(result[0], result[1])
        finally:
            self.finished_all.emit()

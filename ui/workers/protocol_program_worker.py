#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""协议发送节目后台线程：逐台「解析校验 → 协议下发 → 回读校验」
（Device 类型由 ProtocolProgramService 自动分流：Android PlayTask / Linux SDK1）。"""

from PySide6.QtCore import QThread, Signal

import threading

from business.protocol_program_service import ProtocolProgramService
from service.logging_service import get_logger
from service.protocol import get_device_status

logger = get_logger(__name__)


class ProtocolProgramWorker(QThread):
    """逐台协议发送节目；设备/网络 I/O 全在线程内完成，GUI 只收信号。"""

    progress = Signal(str)
    """阶段提示（写入结果区）。"""
    item_done = Signal(str, bool, str)
    """``(设备ID, 是否成功, 文案)``，每台一条。"""
    finished_all = Signal(int, int)
    """``(成功台数, 总台数)``。"""

    def __init__(self, devices, parent=None):
        """``devices``: ``[(device_id, ip, password, package_path), ...]``。"""
        super().__init__(parent)
        self._devices = [tuple(device) for device in devices]
        self._cancel_event = threading.Event()

    def stop(self) -> None:
        """请求中断（协作式：当前设备在文件/数据块边界收尾后停止）。"""
        self._cancel_event.set()

    @property
    def was_stopped(self) -> bool:
        return self._cancel_event.is_set()

    def run(self) -> None:
        ok_count = 0
        total = len(self._devices)
        for device_id, ip, password, package_path in self._devices:
            if self._cancel_event.is_set():
                self.progress.emit("已中断：剩余设备未发送")
                break
            if not package_path:
                self.item_done.emit(
                    device_id, False,
                    f"{device_id} 协议发送失败（选择节目文件）: 未提供该型号的节目文件路径")
                continue
            self.progress.emit(f"[{device_id}] 开始协议发送节目（{package_path}）")
            try:
                result = ProtocolProgramService.send_program(
                    device_id, ip, password, package_path,
                    progress=self.progress.emit, cancel_event=self._cancel_event)
            except Exception as exc:  # pylint: disable=broad-except
                logger.exception("[协议发送] %s 线程异常", device_id)
                self.item_done.emit(device_id, False, f"{device_id} 协议发送失败（异常阶段）: {exc}")
                continue
            if result.success:
                ok_count += 1
                self.item_done.emit(device_id, True, result.message)
            else:
                self.item_done.emit(device_id, False, result.error or "协议发送失败")
        self.finished_all.emit(ok_count, total)


class ProtocolProbeWorker(QThread):
    """后台探测选中设备的协议通道可用性（Android 10001 / Linux 9527）。"""

    done = Signal(int, object)
    """``(token, {device_id: bool})``；token 用于丢弃过期的选择结果。"""

    def __init__(self, token: int, devices, parent=None):
        """``devices``: ``[(device_id, ip), ...]``。"""
        super().__init__(parent)
        self._token = int(token)
        self._devices = [tuple(device) for device in devices]

    def run(self) -> None:
        from service.device_utils import is_android_device
        from service.protocol.linux_sdk1 import probe_protocol

        results = {}
        for device_id, ip in self._devices:
            try:
                if is_android_device(device_id):
                    results[device_id] = get_device_status(ip) is not None
                else:
                    results[device_id] = bool(probe_protocol(ip))
            except Exception:  # pylint: disable=broad-except
                results[device_id] = False
        self.done.emit(self._token, results)

#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""节目导出后台线程：逐台「设备端打包 → 拉取本地 → 解析节目包」。

线程纪律：设备/磁盘 I/O 全在 worker 线程，GUI 只收信号；解析也在本线程做
（含大节目的 tar 索引遍历，放主线程会冻结界面）。
"""

from PySide6.QtCore import QThread, Signal

import os

from business.boo_program import BooProgramError, is_boo_file, parse_boo_package
from business.program_export_service import ProgramExportService
from business.program_package import ProgramPackageError, PackageInfo, format_size, parse_package
from service.logging_service import get_logger

logger = get_logger(__name__)


class ProgramExportWorker(QThread):
    """逐台导出节目，成功的包就地解析，最后一次性交付解析结果。"""

    progress = Signal(str)
    """阶段提示（写入结果区）。"""
    item_done = Signal(str, bool, str)
    """``(设备ID, 是否成功, 文案)``，每台一条。"""
    finished_all = Signal(object)
    """``List[PackageInfo]``：导出且解析成功的节目包（可能为空）。"""

    def __init__(self, devices, export_base, parent=None):
        """``devices``: ``[(device_id, ip, password), ...]``。"""
        super().__init__(parent)
        self._devices = [tuple(device) for device in devices]
        self._export_base = export_base
        self._should_stop = False

    def stop(self) -> None:
        """请求中断（协作式：当前设备处理完即停）。"""
        self._should_stop = True

    def should_stop(self) -> bool:
        return self._should_stop

    def run(self) -> None:
        parsed: list = []
        for device_id, ip, password in self._devices:
            if self._should_stop:
                self.progress.emit("已中断：剩余设备未导出")
                break
            self.progress.emit(f"[{device_id}] 设备端打包节目 ...")
            result = ProgramExportService.export_program(device_id, ip, password, self._export_base)
            if not result.success:
                self.item_done.emit(device_id, False, result.error or "导出失败")
                continue

            local_file = result.data
            size = format_size(os.path.getsize(local_file))
            self.item_done.emit(device_id, True, f"{device_id} 节目已导出: {local_file}（{size}）")

            self.progress.emit(f"[{device_id}] 解析节目包（结构与素材清单）...")
            try:
                parsed.append(parse_package(local_file, source_device=device_id))
            except ProgramPackageError as exc:
                self.item_done.emit(
                    device_id, False, f"{device_id} 节目包已导出但{exc.stage}失败: {exc.message}")
            except Exception as exc:  # pylint: disable=broad-except
                logger.exception("[节目导出] %s 解析异常", device_id)
                self.item_done.emit(device_id, False, f"{device_id} 节目包解析异常: {exc}")

        self.finished_all.emit(parsed)


class ProgramParseWorker(QThread):
    """解析单个节目文件（按扩展名分流压缩包 / boo，供对话框按需解析，避免主线程卡顿）。

    压缩包（``.tar.gz``）由 :func:`parse_package` 按包内容自动识别 Android/Linux。
    """

    done = Signal(bool, object, str)
    """``(是否成功, PackageInfo|None, 失败原因)``。"""

    def __init__(self, path: str, source_device: str = "", parent=None):
        super().__init__(parent)
        self._path = path
        self._source_device = source_device

    def run(self) -> None:
        try:
            if is_boo_file(self._path):
                info = parse_boo_package(self._path, source_device=self._source_device)
            else:
                info = parse_package(self._path, source_device=self._source_device)
            self.done.emit(True, info, "")
        except (ProgramPackageError, BooProgramError) as exc:
            self.done.emit(False, None, f"{exc.stage}失败: {exc.message}")
        except Exception as exc:  # pylint: disable=broad-except
            logger.exception("[节目解析] 异常: %s", self._path)
            self.done.emit(False, None, f"解析异常: {exc}")

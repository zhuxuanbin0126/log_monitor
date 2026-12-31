#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""通信管理设置：监听 9527/10001 开关、心跳周期与手动找卡偏好。

沿用项目现有配置方式：默认值来自 ``config.py``，用户修改后以 JSON 落盘到
``output/comm_settings.json``（临时文件 + 原子替换）；读取失败/字段非法一律
回落默认值，绝不影响主流程。设置保存后由 ``apply_runtime_flags`` 同步到运行时
协议开关，修改后立即生效（无需重启）。
"""

from __future__ import annotations

import importlib
import json
import os
import sys
from dataclasses import asdict, dataclass
from typing import Optional

from config import (
    COMM_HEARTBEAT_INTERVAL_SECONDS_DEFAULT,
    COMM_HEARTBEAT_INTERVAL_SECONDS_MAX,
    COMM_HEARTBEAT_INTERVAL_SECONDS_MIN,
    COMM_SETTINGS_FILE,
)
from service.logging_service import get_logger

logger = get_logger(__name__)


@dataclass
class CommSettings:
    """通信管理可持久化设置。"""

    listen_linux_9527: bool = True
    listen_android_10001: bool = True
    heartbeat_interval_seconds: int = COMM_HEARTBEAT_INTERVAL_SECONDS_DEFAULT
    manual_find_enabled: bool = False
    manual_targets: str = ""

    def normalized(self) -> "CommSettings":
        """约束取值：心跳周期夹在上下限内，布尔/字符串统一类型。"""
        try:
            seconds = int(self.heartbeat_interval_seconds)
        except (TypeError, ValueError):
            seconds = COMM_HEARTBEAT_INTERVAL_SECONDS_DEFAULT
        seconds = max(COMM_HEARTBEAT_INTERVAL_SECONDS_MIN,
                      min(COMM_HEARTBEAT_INTERVAL_SECONDS_MAX, seconds))
        return CommSettings(
            listen_linux_9527=bool(self.listen_linux_9527),
            listen_android_10001=bool(self.listen_android_10001),
            heartbeat_interval_seconds=seconds,
            manual_find_enabled=bool(self.manual_find_enabled),
            manual_targets=str(self.manual_targets or ""),
        )

    @classmethod
    def from_dict(cls, raw) -> "CommSettings":
        if not isinstance(raw, dict):
            return cls()
        known = set(cls.__dataclass_fields__)
        values = {key: value for key, value in raw.items() if key in known}
        try:
            return cls(**values).normalized()
        except (TypeError, ValueError):
            return cls()


_CURRENT: Optional[CommSettings] = None


def load_comm_settings(path: Optional[str] = None) -> CommSettings:
    """读取通信设置；文件缺失或损坏时返回默认值（不抛异常）。"""
    target = path or COMM_SETTINGS_FILE
    if not os.path.isfile(target):
        return CommSettings()
    try:
        with open(target, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
        return CommSettings.from_dict(raw)
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("读取通信设置失败，使用默认值: %s（%s）", target, exc)
        return CommSettings()


def save_comm_settings(settings: CommSettings, path: Optional[str] = None) -> bool:
    """原子写入通信设置；写失败仅记日志并返回 False（不影响运行）。"""
    global _CURRENT
    settings = (settings or CommSettings()).normalized()
    target = path or COMM_SETTINGS_FILE
    try:
        folder = os.path.dirname(target)
        if folder:
            os.makedirs(folder, exist_ok=True)
        temp = f"{target}.tmp"
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(asdict(settings), handle, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(temp, target)
        if path is None:
            _CURRENT = settings
        return True
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("保存通信设置失败（仅本次内存生效）: %s（%s）", target, exc)
        return False


def current_settings() -> CommSettings:
    """当前生效设置（进程内缓存；首次调用从磁盘加载）。"""
    global _CURRENT
    if _CURRENT is None:
        _CURRENT = load_comm_settings()
    return _CURRENT


def set_current_settings(settings: CommSettings) -> CommSettings:
    """更新进程内缓存（不落盘；落盘由 :func:`save_comm_settings` 负责）。"""
    global _CURRENT
    _CURRENT = (settings or CommSettings()).normalized()
    return _CURRENT


def is_channel_enabled(device_id, settings: Optional[CommSettings] = None) -> bool:
    """该设备所属类型的协议通道是否已开启（9527=Linux，10001=Android）。

    未知型号不做通道拦截（由各能力自身的机型校验给出禁用原因）。
    """
    config = settings or current_settings()
    from service.device_utils import is_android_device  # 延迟导入避免循环
    if is_android_device(device_id):
        return bool(config.listen_android_10001)
    from service.ssh_service import is_linux_device  # 延迟导入避免循环
    if is_linux_device(device_id):
        return bool(config.listen_linux_9527)
    return True


def apply_runtime_flags(settings: Optional[CommSettings] = None) -> None:
    """把 10001 监听开关同步到运行期协议开关（立即生效，无需重启）。

    这些模块在导入时执行了 ``from config import USE_PROTOCOL_QUERY``，绑定的是
    模块级名字；这里仅更新内存中的模块属性，不修改任何源文件。Linux 9527 的
    开关在 UI 入口 / 预检处按设备类型单独判断（避免干扰 Android 的 SSH 自动开启）。
    """
    config = (settings or current_settings()).normalized()
    android_enabled = bool(config.listen_android_10001)
    for module_name in (
        "service.tool_service",
        "service.adb_device_manager",
        "business.device_monitor_service",
        "business.screenshot_service",
    ):
        module = sys.modules.get(module_name)
        if module is None:
            try:
                module = importlib.import_module(module_name)
            except Exception as exc:  # pylint: disable=broad-except
                logger.debug("同步协议开关跳过模块 %s: %s", module_name, exc)
                continue
        if hasattr(module, "USE_PROTOCOL_QUERY"):
            setattr(module, "USE_PROTOCOL_QUERY", android_enabled)
    logger.info("通信设置已应用：监听 9527（Linux）=%s，监听 10001（Android/Linux 截图）=%s，心跳周期=%s 秒",
                "开" if config.listen_linux_9527 else "关",
                "开" if config.listen_android_10001 else "关",
                config.heartbeat_interval_seconds)

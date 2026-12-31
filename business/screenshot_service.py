#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""设备截图服务 - 负责捕获设备屏幕截图

按设备型号自动选择协议链路（支持面统一由 ``device_info.json`` 的
``截图能力`` 字段维护，不在多处硬编码机型列表）：

- Android → ``ReadBack{target:"ScreenShot", fileTransferMode:2}`` 经 Socket
  文件通道回传整屏图片（免 adb、免 root）；该链路沿用原有协议优先 + adb
  ``screencap`` 回落流程。
- Linux 常规系列 → HSDKProtocol ``GetScreenshot2``（TCP 10001，与 HDPlayer
  ``ScreenShotTran`` 同链路），仅走协议，不回落 adb。
- 未启用截图能力的机型：直接返回明确原因，不静默失败、不回落 adb。

落盘路径与命名规则保持不变：``<目录>/<设备ID>/<设备ID>_<时间戳>.jpg``。
"""

import os
import time
from dataclasses import dataclass
from datetime import datetime
from typing import List, Tuple

from config import USE_PROTOCOL_QUERY
from data_models import OperationResult
from device_config import get_device_config
from service.logging_service import get_logger
from service.screenshot_service import LinuxScreenshotError, capture_linux_screenshot
from service.tool_service import ToolService

logger = get_logger(__name__)

SCREENSHOT_LINK_ANDROID = "android"
SCREENSHOT_LINK_LINUX = "linux"
_SCREENSHOT_CAPABILITY_FIELD = "截图能力"
_SCREENSHOT_LINK_LABELS = {
    SCREENSHOT_LINK_ANDROID: "Android 协议截图（ReadBack ScreenShot，TCP 10001）",
    SCREENSHOT_LINK_LINUX: "Linux 常规系列协议截图（GetScreenshot2/HSDKProtocol，TCP 10001）",
}


@dataclass(frozen=True)
class ScreenshotCapability:
    """机型截图能力判定结果（``link`` 仅在支持时非空）。"""

    supported: bool
    link: str = ""
    reason: str = ""

    @property
    def link_label(self) -> str:
        return _SCREENSHOT_LINK_LABELS.get(self.link, "")


def _device_model(device_id) -> str:
    text = str(device_id or "").strip()
    return text.split("-")[0] if "-" in text else text


def get_screenshot_capability(device_id) -> ScreenshotCapability:
    """按 ``device_info.json.截图能力`` 判定该设备是否支持截图及链路。"""
    text = str(device_id or "").strip()
    if not text:
        return ScreenshotCapability(False, reason="设备 ID 为空")
    model = _device_model(text)
    try:
        config = get_device_config(model)
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("读取机型 %s 截图能力失败: %s", model, exc)
        config = None
    if not config:
        return ScreenshotCapability(
            False, reason=f"机型 {model} 未在 device_info.json 中配置")
    raw = str(config.get(_SCREENSHOT_CAPABILITY_FIELD, "") or "").strip().lower()
    if raw in (SCREENSHOT_LINK_ANDROID, SCREENSHOT_LINK_LINUX):
        return ScreenshotCapability(True, link=raw)
    if raw in ("none", "不支持", "false"):
        return ScreenshotCapability(False, reason=f"机型 {model} 未启用截图能力")
    if not raw:
        return ScreenshotCapability(False, reason=f"机型 {model} 未配置截图能力")
    return ScreenshotCapability(
        False, reason=f"机型 {model} 截图能力配置无效: {raw}")


def is_screenshot_supported(device_id) -> bool:
    """该设备是否支持截图（机型在 device_info.json 中启用了截图能力）。"""
    return get_screenshot_capability(device_id).supported


def screenshot_support_status(device_ids, *, channel_enabled: bool = True
                              ) -> Tuple[bool, str]:
    """聚合选中设备的截图能力与 10001 通道开关。

    Returns:
        ``(是否可用, 原因/链路提示)``：不可用时为明确禁用原因（含具体设备），
        可用时为链路提示（Android/Linux 各自链路，均使用 TCP 10001）。
    """
    ids = [str(device_id) for device_id in (device_ids or [])
           if str(device_id).strip()]
    if not ids:
        return False, "请先勾选设备"
    capabilities = [(device_id, get_screenshot_capability(device_id))
                    for device_id in ids]
    unsupported = [
        f"{device_id}（{capability.reason}）"
        for device_id, capability in capabilities if not capability.supported
    ]
    if unsupported:
        return False, ("仅部分 Android 机型与 Linux 常规系列支持截图；当前设备不支持: "
                       + "、".join(unsupported))
    if not channel_enabled:
        return False, ("通信管理中已关闭 10001 监听，无法协议截图"
                       "（Android ReadBack ScreenShot 与 Linux GetScreenshot2 均使用 TCP 10001）")
    links: List[str] = []
    for _device_id, capability in capabilities:
        if capability.link and capability.link not in links:
            links.append(capability.link)
    notice = "；".join(f"截图链路：{_SCREENSHOT_LINK_LABELS[link]}"
                      for link in links if link in _SCREENSHOT_LINK_LABELS)
    return True, notice


class ScreenshotService:
    """设备截图业务服务类"""

    @staticmethod
    def find_latest_screenshot(device_id, directories):
        """在多个截图存档目录里找该设备**最新**的一张；没有返回 ``None``。

        「截图」任务（默认 ``./screenshot``）与「监控」（界面可配的截图目录）落盘
        目录不同，预览要两边都看得到，故按目录列表逐个扫。
        """
        latest = None
        for directory in directories or []:
            device_dir = os.path.join(directory or "", device_id)
            if not device_dir or not os.path.isdir(device_dir):
                continue
            for name in os.listdir(device_dir):
                if not name.lower().endswith((".jpg", ".jpeg", ".png")):
                    continue
                path = os.path.join(device_dir, name)
                if not os.path.isfile(path):
                    continue
                if latest is None or os.path.getmtime(path) > os.path.getmtime(latest):
                    latest = path
        return latest

    @staticmethod
    def _new_screenshot_file(device_id, screenshot_path):
        device_dir = os.path.join(screenshot_path, device_id)
        os.makedirs(device_dir, exist_ok=True)
        timestamp = datetime.now().strftime('%Y_%m_%d_%H_%M_%S')
        return os.path.join(device_dir, f"{device_id}_{timestamp}.jpg")

    @staticmethod
    def _try_linux_screenshot(ip, target_file) -> Tuple[bool, str]:
        """Linux 常规系列 GetScreenshot2 协议截图并落盘；返回 ``(成功, 失败原因)``。"""
        if not USE_PROTOCOL_QUERY:
            return False, "通信管理中已关闭 10001 监听，无法协议截图"
        try:
            image = capture_linux_screenshot(ip)
        except LinuxScreenshotError as exc:
            logger.warning("设备 %s Linux 协议截图失败: %s", ip, exc)
            return False, str(exc)
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning("设备 %s Linux 协议截图异常: %s", ip, exc)
            return False, f"Linux 协议截图异常: {exc}"
        if not image:
            return False, "Linux 协议截图未返回图片数据"
        try:
            with open(target_file, 'wb') as file_handle:
                file_handle.write(image)
        except OSError as exc:
            return False, f"截图保存失败: {exc}"
        logger.info("设备 %s Linux 协议截图成功: %s 字节 -> %s",
                    ip, len(image), target_file)
        return True, ""

    @staticmethod
    def capture_protocol_only(device_id, ip, screenshot_path="./screenshot") -> OperationResult:
        """**只走对应机型的协议截图**，不回落 adb。

        命名与落盘沿用既有截图逻辑：``<目录>/<设备ID>/<设备ID>_<时间戳>.jpg``。
        """
        capability = get_screenshot_capability(device_id)
        if not capability.supported:
            return OperationResult(
                False, error=f"设备 {device_id} 协议截图不可用（{capability.reason}）")
        target_file = ScreenshotService._new_screenshot_file(device_id, screenshot_path)
        if capability.link == SCREENSHOT_LINK_LINUX:
            ok, error = ScreenshotService._try_linux_screenshot(ip, target_file)
            if ok:
                return OperationResult(True, data=target_file.replace('\\', '/'))
            return OperationResult(False, error=f"设备 {device_id} 协议截图不可用（{error}）")
        if ScreenshotService._try_protocol_screenshot(ip, target_file):
            return OperationResult(True, data=target_file.replace('\\', '/'))
        return OperationResult(
            False, error=f"设备 {device_id} 协议截图不可用（不支持协议或协议通道未连通）")

    @staticmethod
    def _try_protocol_screenshot(ip, target_file) -> bool:
        """Android 协议截图并落盘；成功返回 True（失败返回 False，由调用方回落 adb）。"""
        try:
            from service.protocol import query_screenshot, screenshot_supported
            if not screenshot_supported(ip):
                logger.info("设备 %s 未确认支持协议（支持面缓存为负），直接走 adb 截图", ip)
                return False
            logger.info("设备 %s 开始协议截图（ReadBack ScreenShot/Socket 文件通道）", ip)
            image = query_screenshot(ip)
        except Exception as exc:  # pylint: disable=broad-except
            logger.info("设备 %s 协议截图异常，回落 adb: %s", ip, exc)
            return False
        if not image:
            logger.info("设备 %s 协议截图未取到图片数据，回落 adb", ip)
            return False
        with open(target_file, 'wb') as file_handle:
            file_handle.write(image)
        logger.info("设备 %s 协议截图成功: %s 字节 -> %s", ip, len(image), target_file)
        return True

    @staticmethod
    def capture_screenshot(device_id, ip, password, system_type, screenshot_path="./screenshot") -> OperationResult:
        """捕获设备屏幕截图，返回 OperationResult（成功时 data 为文件路径）。"""
        os.makedirs(screenshot_path, exist_ok=True)
        capability = get_screenshot_capability(device_id)
        if not capability.supported:
            return OperationResult(False, error=f"设备 {device_id} 截图失败：{capability.reason}")

        try:
            screenshot_file = ScreenshotService._new_screenshot_file(device_id, screenshot_path)

            if capability.link == SCREENSHOT_LINK_LINUX:
                ok, error = ScreenshotService._try_linux_screenshot(ip, screenshot_file)
                if ok:
                    return OperationResult(True, data=screenshot_file.replace('\\', '/'))
                return OperationResult(
                    False, error=f"设备 {device_id} Linux 协议截图失败: {error}")

            remote_file = "/sdcard/screenshot.png"

            # Android 协议优先：ReadBack ScreenShot（Socket 文件通道，整屏图片直出、免 adb）
            if USE_PROTOCOL_QUERY and ScreenshotService._try_protocol_screenshot(ip, screenshot_file):
                return OperationResult(True, data=screenshot_file.replace('\\', '/'))
            logger.info("设备 %s 协议截图不可用，回落 adb screencap", device_id)

            stdout, stderr, returncode = ToolService.adb_connect(ip)
            if returncode != 0:
                return OperationResult(False, error=f"连接设备失败: {stderr}")

            stdout, stderr, returncode = ToolService.adb_screencap(ip, remote_file)
            if returncode != 0:
                if "device unauthorized" in stderr:
                    try:
                        ToolService.execute_command(device_id, ip, password, "setprop service.adb.tcp.port 5555", ".")
                        ToolService.execute_command(device_id, ip, password, "stop adbd", ".")
                        ToolService.execute_command(device_id, ip, password, "start adbd", ".")
                        time.sleep(3)
                        ToolService.adb_disconnect()
                        time.sleep(1)
                        stdout, stderr, returncode = ToolService.adb_connect(ip)
                        if returncode != 0:
                            return OperationResult(False, error=f"重新连接设备失败: {stderr}")
                        stdout, stderr, returncode = ToolService.adb_screencap(ip, remote_file)
                        if returncode != 0:
                            return OperationResult(False, error=f"执行截图命令失败: {stderr}")
                    except Exception as e:
                        return OperationResult(False, error=f"处理设备授权失败: {str(e)}")
                else:
                    return OperationResult(False, error=f"执行截图命令失败: {stderr}")

            stdout, stderr, returncode = ToolService.adb_pull_file(ip, remote_file, screenshot_file)
            if returncode != 0:
                return OperationResult(False, error=f"拉取截图文件失败: {stderr}")

            ToolService.adb_rm_file(ip, remote_file)
            ToolService.adb_disconnect()

            screenshot_file = screenshot_file.replace('\\', '/')
            return OperationResult(True, data=screenshot_file)
        except Exception as e:
            return OperationResult(False, error=f"截图失败: {str(e)}")


__all__ = [
    "SCREENSHOT_LINK_ANDROID",
    "SCREENSHOT_LINK_LINUX",
    "ScreenshotCapability",
    "ScreenshotService",
    "get_screenshot_capability",
    "is_screenshot_supported",
    "screenshot_support_status",
]

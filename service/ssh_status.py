#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""回读设备 SSH 开启状态（设备列表「SSH」列的数据来源）。

- Android：MagicPlayer 协议 ``Get Development``（TCP 10001）里的 ``sshEnable``；
- Linux 常规系列：SDK 1.0 协议 ``GetSshEnable``（TCP 9527）；
- Q910 未声明 9527 能力 / 对应通道在「通信管理」中关闭 / 协议不可达 → ``未知``。

只读查询，失败不抛异常（返回 ``未知``），调用方在后台线程里批量执行。
"""

from __future__ import annotations

from typing import Optional

from service.comm_settings import is_channel_enabled
from service.device_utils import is_android_device
from service.logging_service import get_logger

logger = get_logger(__name__)

SSH_STATUS_ON = "开启"
SSH_STATUS_OFF = "未开启"
SSH_STATUS_UNKNOWN = "未知"


def parse_ssh_enable(value) -> Optional[bool]:
    """把协议返回的 sshEnable 字段归一为 bool；无法识别返回 None。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes", "on", "开启"):
            return True
        if text in ("false", "0", "no", "off", "关闭", "未开启"):
            return False
    return None


def read_android_ssh_status(host: str, *, connect_timeout=None,
                            recv_timeout=None) -> str:
    """经 MagicPlayer ``Get Development`` 回读 Android 设备 SSH 开关状态。"""
    from service.protocol.get_query import extract_reply_data, query_keys
    kwargs = {}
    if connect_timeout is not None:
        kwargs["connect_timeout"] = connect_timeout
    if recv_timeout is not None:
        kwargs["recv_timeout"] = recv_timeout
    try:
        parsed = query_keys(host, ["Development"], **kwargs)
    except Exception as exc:  # pylint: disable=broad-except
        logger.debug("回读 %s Android SSH 状态异常: %s", host, exc)
        return SSH_STATUS_UNKNOWN
    data = extract_reply_data(parsed)
    development = data.get("Development") if isinstance(data, dict) else None
    if not isinstance(development, dict):
        return SSH_STATUS_UNKNOWN
    enabled = parse_ssh_enable(development.get("sshEnable"))
    if enabled is None:
        return SSH_STATUS_UNKNOWN
    return SSH_STATUS_ON if enabled else SSH_STATUS_OFF


def read_linux_ssh_status(host: str, *, connect_timeout=None,
                          recv_timeout=None) -> str:
    """经 SDK 1.0 ``GetSshEnable`` 回读 Linux 设备 SSH 开关状态。"""
    from service.protocol import linux_sdk1
    kwargs = {}
    if connect_timeout is not None:
        kwargs["connect_timeout"] = connect_timeout
    if recv_timeout is not None:
        kwargs["recv_timeout"] = recv_timeout
    try:
        enabled, _timer_ms, error = linux_sdk1.get_ssh_enable(host, **kwargs)
    except Exception as exc:  # pylint: disable=broad-except
        logger.debug("回读 %s Linux SSH 状态异常: %s", host, exc)
        return SSH_STATUS_UNKNOWN
    if error or enabled is None:
        logger.debug("回读 %s Linux SSH 状态失败: %s", host, error or "无结果")
        return SSH_STATUS_UNKNOWN
    return SSH_STATUS_ON if enabled else SSH_STATUS_OFF


def read_ssh_status(device_id: str, host: str, *, settings=None) -> str:
    """按设备类型回读 SSH 开启状态；不可读/通道关闭返回 ``未知``。"""
    host = (host or "").strip()
    if not device_id or not host:
        return SSH_STATUS_UNKNOWN
    if not is_channel_enabled(device_id, settings):
        return SSH_STATUS_UNKNOWN
    if is_android_device(device_id):
        return read_android_ssh_status(host)
    from service.ssh_service import is_linux_device  # 延迟导入避免循环
    if not is_linux_device(device_id):
        return SSH_STATUS_UNKNOWN
    dev_type = str(device_id).split("-")[0]
    if dev_type == "Q910":
        return SSH_STATUS_UNKNOWN
    return read_linux_ssh_status(host)

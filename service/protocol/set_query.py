#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""MagicPlayer Set 消息（协议下发设置项）。

当前用于「开启 / 关闭 ADB」：走协议下发 ``Set Development`` 配置项（协议设置参数
``Development``，见设备端 ``Development`` 配置）：

    ask = {"Development": {"adbMode": "usb|tcp|usb,tcp", "adbTimer": 0|1}}
    module = "Set"   tag = "Development"

``adbTimer``：``0``（或 ``<=0``）= 开启（永久）；``1`` = 关闭（设备端「计时=1
即关闭」的技巧）；``>1`` = 临时开启并在该毫秒数后自动关闭。

SSH 开关在同一设置项下（仅下发 SSH 字段，避免顺带改动 ADB/运维服务）::

    ask = {"Development": {"sshEnable": True, "sshTimer": 1800000}}
    module = "Set"   tag = "Development"

``sshTimer`` 单位 ms：``>0`` 倒计时自动关闭，``<=0`` 永久开启。

消息必须带完整字段（``ask`` / ``key`` / ``log`` / ``module`` / ``tag`` / ``uuid`` /
``version``），缺 ``log`` 或 ``key`` 时设备端对 ``Set Development`` 不生效；
``reply.result == kPermissionDenied`` 时需先发 ``KeyEvent``（``ask="Test"``）解锁，
再用**解锁 key** 重发一次。新固件要求加密通道，老固件不支持时回退明文。
"""

import uuid as _uuid
from typing import Optional, Tuple

from config import (
    PROTOCOL_CONNECT_TIMEOUT, PROTOCOL_PORT, PROTOCOL_RECV_TIMEOUT,
)
from service.logging_service import get_logger

from .client import send_request
from .command_query import message_needs_encryption
from .envelope import DEFAULT_VERSION, build_envelope
from .frame import TYPE_REQUEST, build_frame, parse_multi_frame_response

logger = get_logger(__name__)

DEVELOPMENT_SETTING = "Development"
"""ADB 开关所在的协议设置项名"""

DEVELOPMENT_KEY = "5826c641cd23a1119769a442ce716b06"
"""设备开发者授权 key（Set Development 必须携带，否则设备端不生效）"""

KEYEVENT_UNLOCK_KEY = "ab6304930fe27524a3c31527a90e4297"
"""设备锁解锁 key（KeyEvent 解锁用）"""

ADB_MODE_USB = "usb"
ADB_MODE_TCP = "tcp"
ADB_MODE_BOTH = "usb,tcp"

ADB_TIMER_ON = 0
ADB_TIMER_OFF = 1
ADB_TIMER_TEMP_MS = 1_800_000
"""发节目前置临时开启 ADB 的时长（30 分钟，单位 ms）。

``adbTimer > 0`` 时由设备侧倒计时自动关闭（上位机不回收）；取 30 分钟以覆盖
多台设备批量发节目的耗时（legacy 池并发 4 台、大文件推送较慢），又明显短于永久开启。
"""

SSH_TIMER_TEMP_MS = 1_800_000
"""执行检查/任务前临时开启 SSH 的时长（30 分钟，单位 ms）。

``sshTimer > 0`` 时由设备侧倒计时自动关闭（上位机不回收），避免长期暴露 SSH。
"""

_PERMISSION_DENIED = "kPermissionDenied"


def adb_timer_ms_from_seconds(value) -> int:
    """ADB 开启时长换算：非负整数秒 → 协议 ``adbTimer`` 毫秒。

    ``0`` 秒换算后仍为 ``0``（协议 ``adbTimer <= 0`` 表示永久开启）；``N > 0`` 换算为
    ``N * 1000``（设备侧倒计时自动关闭）。接受整数或纯 ASCII 数字字符串；非法输入
    抛 :class:`ValueError`。
    """
    if isinstance(value, bool):
        raise ValueError("ADB 时长必须为非负整数秒")
    if isinstance(value, str):
        text = value.strip()
        if not text or not text.isascii() or not text.isdigit():
            raise ValueError(f"ADB 时长必须为非负整数秒: {value!r}")
        seconds = int(text)
    elif isinstance(value, int):
        seconds = value
    else:
        raise ValueError(f"ADB 时长必须为非负整数秒: {value!r}")
    if seconds < 0:
        raise ValueError(f"ADB 时长不能为负数: {seconds}")
    return seconds * 1000


def build_development_message(adb_mode: str, adb_timer: int = ADB_TIMER_ON,
                              key: str = DEVELOPMENT_KEY, *,
                              oms_enable: bool = False,
                              oms_timer: int = 0,
                              ssh_enable: Optional[bool] = None,
                              ssh_timer: Optional[int] = None) -> dict:
    """构造完整的 ``Set Development`` 消息（含 key / log / tag）。

    报文形如::

        {"ask": {"Development": {"adbMode": "usb,tcp", "adbTimer": 0,
                                 "omsEnable": false, "omsTimer": 0}},
         "module": "Set", "tag": "Development", ...}

    ``omsEnable`` / ``omsTimer`` 一并下发（默认关闭运维服务），与官方消息模板一致。
    ``ssh_enable`` / ``ssh_timer`` 仅在显式传入时并入 ``ask``，保证既有 ADB 报文逐键不变。
    """
    body = {
        "adbMode": adb_mode,
        "adbTimer": int(adb_timer),
        "omsEnable": bool(oms_enable),
        "omsTimer": int(oms_timer),
    }
    if ssh_enable is not None:
        body["sshEnable"] = bool(ssh_enable)
    if ssh_timer is not None:
        body["sshTimer"] = int(ssh_timer)
    return build_envelope("Set", {DEVELOPMENT_SETTING: body},
                          tag=DEVELOPMENT_SETTING, key=key, version=DEFAULT_VERSION)


def build_ssh_message(ssh_enable: bool = True,
                      ssh_timer: Optional[int] = None,
                      key: str = DEVELOPMENT_KEY) -> dict:
    """构造仅含 SSH 字段的 ``Set Development`` 消息。

    不携带 adbMode/adbTimer/oms 字段，避免开启 SSH 时顺带改动 ADB/运维服务状态
    （协议字段均为可选）；关闭 SSH 时不带 ``sshTimer``。
    """
    body = {"sshEnable": bool(ssh_enable)}
    if ssh_enable and ssh_timer is not None:
        body["sshTimer"] = int(ssh_timer)
    return build_envelope("Set", {DEVELOPMENT_SETTING: body},
                          tag=DEVELOPMENT_SETTING, key=key, version=DEFAULT_VERSION)


def build_keyevent_unlock_message() -> dict:
    """构造 ``KeyEvent`` 解锁消息（``ask="Test"`` + 解锁 key）。"""
    return {
        "module": "KeyEvent",
        "ask": "Test",
        "key": KEYEVENT_UNLOCK_KEY,
        "uuid": str(_uuid.uuid4()),
        "version": DEFAULT_VERSION,
    }


def _send(host: str, message: dict, port: int, connect_timeout: float,
          recv_timeout: float) -> Optional[dict]:
    """发送 Set 消息并解析回复：优先加密通道，失败后明文重试一次（不循环）。"""
    frame = build_frame(message, TYPE_REQUEST)
    if message_needs_encryption(message):
        try:
            raw = send_request(host, frame, port=port,
                               connect_timeout=connect_timeout,
                               recv_timeout=recv_timeout, encrypt=True)
        except Exception as exc:  # pylint: disable=broad-except
            logger.debug("Set %s 加密发送异常: %s", message.get("tag", "?"), exc)
            raw = b""
        response = parse_multi_frame_response(raw) if raw else None
        # 只有加密通道拿到 kSuccess 才算成功；无响应/协议错误/kUnsafeMessage/其它失败
        # 均回退明文重试一次（老固件兼容），明文结果直接返回，不再循环重试。
        if _result_of(response) == "kSuccess":
            return response
        logger.debug("Set %s 加密通道失败（%s），明文重试一次",
                     message.get("tag", "?"), _result_of(response) or "无有效回复")

    raw = send_request(host, frame, port=port,
                       connect_timeout=connect_timeout, recv_timeout=recv_timeout)
    if not raw:
        return None
    return parse_multi_frame_response(raw)


def _result_of(response: Optional[dict]) -> str:
    """取回复的 result 码；结构不符返回空串。"""
    if not isinstance(response, dict):
        return ""
    reply = response.get("reply")
    if not isinstance(reply, dict):
        return ""
    return str(reply.get("result", ""))


def _send_with_unlock(host: str, build_message, port: int, connect_timeout: float,
                      recv_timeout: float) -> Tuple[Optional[dict], str]:
    """发送 Development 设置消息；返回 ``(response, 错误说明)``。

    ``build_message(key)`` 负责按 key 构造报文；``kPermissionDenied`` 时先发
    ``KeyEvent`` 解锁，再用**解锁 key** 重发一次（与设备端语义一致）。
    """
    response = _send(host, build_message(DEVELOPMENT_KEY), port,
                     connect_timeout, recv_timeout)
    if response is None:
        return None, "设备无响应（协议未返回或解析失败）"

    if _result_of(response) != _PERMISSION_DENIED:
        return response, ""

    logger.info("Set Development 返回 kPermissionDenied，尝试 KeyEvent 解锁后重发")
    unlock = _send(host, build_keyevent_unlock_message(), port,
                   connect_timeout, recv_timeout)
    if _result_of(unlock) != "kSuccess":
        return None, "设备拒绝（kPermissionDenied，且 KeyEvent 解锁失败）"

    response = _send(host, build_message(KEYEVENT_UNLOCK_KEY), port,
                     connect_timeout, recv_timeout)
    if response is None:
        return None, "解锁后重发失败（设备无响应）"
    return response, ""


def set_development(host: str, adb_mode: str,
                    adb_timer: int = ADB_TIMER_ON, *, oms_enable: bool = False,
                    oms_timer: int = 0, port: int = PROTOCOL_PORT,
                    connect_timeout: float = PROTOCOL_CONNECT_TIMEOUT,
                    recv_timeout: float = PROTOCOL_RECV_TIMEOUT
                    ) -> Tuple[bool, str]:
    """通过协议下发 ``Set Development`` 开启/关闭 ADB。

    Args:
        host: 设备 IP
        adb_mode: ``usb``（有线）/ ``tcp``（无线）/ ``usb,tcp``（两者都开）
        adb_timer: ``0``（或 ``<=0``）开启（永久）/ ``1`` 关闭 / ``>1`` 临时开启（毫秒后自动关闭）
        oms_enable / oms_timer: 运维服务开关与时长（一并下发，默认关闭）
        port: 协议端口
        connect_timeout / recv_timeout: 收发超时

    Returns:
        ``(是否成功, 结果说明)``

    Raises:
        ValueError: ``adb_mode`` 非法
    """
    if adb_mode not in (ADB_MODE_USB, ADB_MODE_TCP, ADB_MODE_BOTH):
        raise ValueError(f"非法 adbMode: {adb_mode!r}")

    adb_timer = int(adb_timer)
    verb = "关闭" if adb_timer == ADB_TIMER_OFF else "开启"
    timer_desc = f"，临时 {adb_timer}ms" if adb_timer > ADB_TIMER_OFF else ""
    response, error = _send_with_unlock(
        host,
        lambda key: build_development_message(
            adb_mode, adb_timer, key=key,
            oms_enable=oms_enable, oms_timer=oms_timer),
        port, connect_timeout, recv_timeout)
    if error:
        return False, error

    result = _result_of(response)
    if result == "kSuccess":
        return True, f"已通过协议{verb} ADB（{adb_mode}{timer_desc}）"
    return False, f"协议返回非成功结果: {result or '空'}"


def set_ssh(host: str, enable: bool = True,
            timer_ms: Optional[int] = SSH_TIMER_TEMP_MS, *,
            port: int = PROTOCOL_PORT,
            connect_timeout: float = PROTOCOL_CONNECT_TIMEOUT,
            recv_timeout: float = PROTOCOL_RECV_TIMEOUT) -> Tuple[bool, str]:
    """通过协议下发 ``Set Development`` 开启/关闭 SSH。

    Args:
        host: 设备 IP
        enable: ``True`` 开启 / ``False`` 关闭
        timer_ms: 开启时的临时时长（ms）：``>0`` 设备侧倒计时自动关闭，
            ``<=0`` 或 ``None`` 永久开启；关闭 SSH 时忽略
        port / connect_timeout / recv_timeout: 协议收发参数

    Returns:
        ``(是否成功, 结果说明)``；加密优先、失败回退明文的行为复用 :func:`_send`。
    """
    enable = bool(enable)
    effective_timer = None
    if enable:
        effective_timer = None if timer_ms is None else int(timer_ms)
    verb = "开启" if enable else "关闭"
    timer_desc = (f"（临时 {effective_timer}ms）"
                  if effective_timer is not None and effective_timer > 0 else "")
    response, error = _send_with_unlock(
        host,
        lambda key: build_ssh_message(enable, effective_timer, key=key),
        port, connect_timeout, recv_timeout)
    if error:
        return False, error

    result = _result_of(response)
    if result == "kSuccess":
        return True, f"已通过协议{verb} SSH{timer_desc}"
    return False, f"协议返回非成功结果: {result or '空'}"


def enable_wireless_adb(host: str, *, adb_mode: str = ADB_MODE_TCP,
                        timer_ms: int = ADB_TIMER_ON, **kwargs) -> Tuple[bool, str]:
    """协议开启网络 ADB（默认 ``adbMode="tcp"``、永久；可指定模式与临时时长）。"""
    return set_development(host, adb_mode, timer_ms, **kwargs)


def disable_wireless_adb(host: str, **kwargs) -> Tuple[bool, str]:
    """协议关闭无线 ADB（``adbMode="tcp"`` + ``adbTimer=1``）。"""
    return set_development(host, ADB_MODE_TCP, ADB_TIMER_OFF, **kwargs)


def disable_all_adb(host: str, **kwargs) -> Tuple[bool, str]:
    """协议关闭全部 ADB（``adbMode="usb,tcp"`` + ``adbTimer=1``）。"""
    return set_development(host, ADB_MODE_BOTH, ADB_TIMER_OFF, **kwargs)


def enable_wired_adb(host: str, **kwargs) -> Tuple[bool, str]:
    """协议开启有线 ADB（``adbMode="usb"``，永久）。"""
    return set_development(host, ADB_MODE_USB, ADB_TIMER_ON, **kwargs)


def enable_all_adb(host: str, **kwargs) -> Tuple[bool, str]:
    """协议同时开启有线 + 无线 ADB（``adbMode="usb,tcp"``）。"""
    return set_development(host, ADB_MODE_BOTH, ADB_TIMER_ON, **kwargs)

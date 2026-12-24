#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""Linux 常规系列 SDK 1.0 消息协议（TCP 9527）——XML SDK 能力封装。

已覆盖：设备信息/名称/MAC（GetDeviceInfo/GetDeviceName/GetEth0Info）、时间读写
（GetTimeInfo/SetTimeInfo）、SSH 开关（GetSshEnable/SetSshEnable，受保护通道）、
媒体文件管理（AddFiles/GetFiles/DeleteFiles，含延迟响应轮询）。

与 Android 的 MagicPlayer 协议（TCP 10001，12 字节 JSON 帧）完全互斥，因此独立成模块，
不修改现有 Android 链路；可复用的部分直接沿用现有分层：

- 加密：:mod:`service.protocol.crypto`（``HAesProtocolCrypto`` 同公式：MD5("HUIDUSDK" +
  PC盐hex + 设备盐hex)、固定 IV、AES-128-CBC/PKCS7）；
- 并发：:func:`service.protocol.client.host_lock`（按设备串行收发）；
- 超时：``config.PROTOCOL_CONNECT_TIMEOUT`` / ``config.PROTOCOL_RECV_TIMEOUT``。

协议依据（官方基准，2026-12-23）：
- ``HDPlayer_TransportProtocol_V1.md`` §一~§三：4 字节帧头 ``[Len:u16][Cmd:u16]``（小端，
  Len 含 4 字节头）；握手 ``0x0B``(version=0x1000009) → ``0x0C``，``0x300`` → ``0x301``
  (status=0 成功，非 0 设备被占用)；XML 经内容通道 ``0x200/0x202/0x204`` ↔
  ``0x201/0x203/0x205`` 承载；受保护消息 ``0x2201/0x2202`` 交换盐值 + ``0x2105/0x2106``
  AES 分片（单片 ≤9204，总长 16 倍数且 ≤2MiB）。
- ``HDPlayer_ApplicationProtocol_V1.md`` §24：``GetSshEnable`` 走普通 XML；
  ``SetSshEnable`` 必须走受保护通道，参数 ``<item sshEnable="true|false" sshTimer="ms"/>``，
  其中关闭 = false/0、临时开启 = true/>0、永久开启 = true/0。
"""

import os
import socket
import struct
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from xml.sax.saxutils import quoteattr

from config import PROTOCOL_CONNECT_TIMEOUT, PROTOCOL_RECV_TIMEOUT
from service.logging_service import get_logger

from .client import host_lock
from .crypto import SALT_SIZE, decrypt_aes, derive_key, encrypt_aes

logger = get_logger(__name__)

LINUX_PROTOCOL_PORT = 9527
"""Linux 常规系列 SDK 1.0 消息协议端口（与 Android 10001 互斥）"""

CMD_VERSION_ASK = 0x0B
CMD_VERSION_ANSWER = 0x0C
CMD_TRAN_IN_ASK = 0x300
CMD_TRAN_IN_ANSWER = 0x301
CMD_HEARTBEAT_ASK = 0x5F
CMD_HEARTBEAT_ANSWER = 0x60
CMD_CONTENT_START_ASK = 0x200
CMD_CONTENT_START_ANSWER = 0x201
CMD_CONTENT_DATA_ASK = 0x202
CMD_CONTENT_DATA_ANSWER = 0x203
CMD_CONTENT_END_ASK = 0x204
CMD_CONTENT_END_ANSWER = 0x205
CMD_SWAP_SALT_ASK = 0x2201
CMD_SWAP_SALT_ANSWER = 0x2202
CMD_AES_MSG_ASK = 0x2105
CMD_AES_MSG_ANSWER = 0x2106

PROTOCOL_VERSION = 0x1000009
"""上位机版本协商请求值（官方 Transport §二A）"""

REQUEST_GUID_PLACEHOLDER = "##GUID"
"""XML SDK 请求 guid 占位（真机接受占位原样返回）"""

IN_CMD_XML_TASK = 0
HEADER_SIZE = 4
CONTENT_HEADER_SIZE = 6
AES_HEADER_SIZE = 12
MAX_TCP_PACKET = 9 * 1024
CONTENT_CHUNK_MAX = MAX_TCP_PACKET - CONTENT_HEADER_SIZE
AES_CHUNK_MAX = 9204
AES_TOTAL_MAX = 2 * 1024 * 1024
MAX_SSH_TIMER_MS = 0xFFFFFFFF
"""协议 sshTimer 为 32 位毫秒数上限（约 49.7 天）"""

PROTOCOL_ATTEMPTS = 2
"""瞬时网络/超时失败最多尝试次数（1 次重试；协议级拒绝不重试）"""

MEDIA_FILE_MODULE = "Media File"
"""媒体文件管理 XML 方法所属模块（官方 §25）"""

MEDIA_PENDING_RESULTS = frozenset({
    "", "kDelayRespond", "kDownloadingFile", "kProcessing",
})
"""AddFiles 延迟响应语义：首次可能没有最终 result，不能当作完成"""

RESULT_HINTS = {
    "kUnsupportMethod": "设备固件不支持该方法（kUnsupportMethod）",
    "kInvalidMethod": "设备不识别该方法名（kInvalidMethod）",
    "kPermissionDenied": "设备拒绝写入（kPermissionDenied，需设备写权限）",
    "kParseXmlFailed": "设备解析 XML 失败（kParseXmlFailed）",
    "kInvalidParam": "设备判定参数无效（kInvalidParam）",
    "kProcessError": "设备处理失败（kProcessError）",
    "kUnsupportDeviceType": "设备型号不支持该方法（kUnsupportDeviceType）",
}


class LinuxProtocolError(OSError):
    """Linux SDK 1.0 协议栈错误；``retryable`` 标记是否值得重连重试一次。"""

    def __init__(self, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.retryable = bool(retryable)


# ---------------------------------------------------------------- 帧构造

def build_h4_frame(cmd: int, payload: bytes = b"") -> bytes:
    """4 字节头帧 ``[len:u16][cmd:u16]+payload``，len 含 4 字节头（小端）。"""
    return struct.pack("<HH", HEADER_SIZE + len(payload), int(cmd)) + payload


def build_content_frame(cmd: int, in_cmd: int, data: bytes = b"") -> bytes:
    """内容通道帧 ``[len:u16][cmd:u16][inCmd:u16]+data``（小端）。"""
    return struct.pack("<HHH", CONTENT_HEADER_SIZE + len(data), int(cmd),
                       int(in_cmd)) + data


def build_aes_frame(cmd: int, total: int, offset: int, chunk: bytes) -> bytes:
    """AES 分片帧 ``[len:u16][cmd:u16][total:u32][offset:u32]+chunk``（小端）。"""
    return struct.pack("<HHII", AES_HEADER_SIZE + len(chunk), int(cmd),
                       int(total), int(offset)) + chunk


def build_xml_request(method: str, params_xml: str = "",
                      guid: str = REQUEST_GUID_PLACEHOLDER,
                      module: str = "") -> str:
    """构造官方 XML SDK 请求 ``<sdk guid="..."><in method="...">params</in></sdk>``。"""
    params = (params_xml or "").strip()
    attrs = f' method="{method}"'
    if module:
        attrs += f' module="{module}"'
    if params:
        inner = f'    <in{attrs}>{params}</in>'
    else:
        inner = f'    <in{attrs}/>'
    return (f'<?xml version="1.0" encoding="utf-8"?>\n'
            f'<sdk guid="{guid}">\n{inner}\n</sdk>')


def build_ssh_set_params(enable: bool, timer_ms: int = 0) -> str:
    """构造 ``SetSshEnable`` 的 ``<item>`` 参数（小写布尔 + 十进制毫秒）。"""
    return (f'<item sshEnable="{str(bool(enable)).lower()}" '
            f'sshTimer="{int(timer_ms)}"/>')


def build_time_set_params(timezone: str, time_utc: str, *,
                          summer: Any = False, sync: str = "none",
                          server_list: str = "") -> str:
    """构造 ``SetTimeInfo`` 参数；设备源码 sync 取字符串（none/auto/network…）。"""
    zone = (timezone or "").strip()
    time_text = (time_utc or "").strip()
    if not zone:
        raise ValueError("timezone 不能为空")
    if not time_text:
        raise ValueError("time 不能为空")
    if isinstance(summer, bool):
        summer_text = "true" if summer else "false"
    else:
        summer_text = (str(summer or "").strip().lower() or "false")
    parts = [
        f'<timezone value={quoteattr(zone)}/>',
        f'<summer enable={quoteattr(summer_text)}/>',
        f'<sync value={quoteattr(str(sync or "none"))}/>',
        f'<time value={quoteattr(time_text)}/>',
    ]
    if server_list:
        parts.append(f'<server list={quoteattr(str(server_list))}/>')
    return "".join(parts)


def build_media_files_params(files: Iterable[Dict[str, Any]]) -> str:
    """构造 ``AddFiles`` 的 ``<files>`` 参数（XML 特殊字符按属性转义）。"""
    rows: List[str] = []
    for item in files:
        if not isinstance(item, dict):
            raise ValueError("媒体文件项必须为 dict")
        missing = [
            key for key in ("remote", "md5", "size", "type")
            if not str(item.get(key, "")).strip()
        ]
        if missing:
            raise ValueError("媒体文件缺少字段: " + ", ".join(missing))
        attrs = [f'remote={quoteattr(str(item.get("remote", "")))}']
        name = str(item.get("name", "")).strip()
        if name:
            attrs.append(f'name={quoteattr(name)}')
        attrs.append(f'md5={quoteattr(str(item.get("md5", "")))}')
        attrs.append(f'size={quoteattr(str(item.get("size", "")))}')
        attrs.append(f'type={quoteattr(str(item.get("type", "")))}')
        rows.append("<file " + " ".join(attrs) + "/>")
    return "<files>" + "".join(rows) + "</files>"


def build_delete_files_params(names: Iterable[str]) -> str:
    """构造 ``DeleteFiles`` 的 ``<files>`` 参数。"""
    rows: List[str] = []
    for name in names:
        text = str(name or "").strip()
        if text:
            rows.append(f'<file name={quoteattr(text)}/>')
    if not rows:
        raise ValueError("DeleteFiles 文件名为空")
    return "<files>" + "".join(rows) + "</files>"


def _parse_media_file_nodes(out: ET.Element) -> List[Dict[str, str]]:
    files_node = _child_by_tag(out, "files")
    items: List[Dict[str, str]] = []
    if files_node is None:
        return items
    for node in files_node:
        if node.tag.rsplit("}", 1)[-1] == "file":
            items.append({key: (node.get(key) or "").strip() for key in node.attrib})
    return items


def parse_add_files_response(xml_text: str) -> Tuple[str, List[Dict[str, str]], str]:
    """解析 ``AddFiles`` 响应 → ``(result, failed_items, error)``。

    ``result`` 可能为空（延迟响应语义，最终结果稍后产生），调用方不得当作成功。
    """
    root, error = _parse_sdk_root(xml_text)
    if error:
        return "", [], error
    out = _find_out_element(root, "AddFiles")
    if out is None:
        return "", [], "响应缺少 AddFiles out 节点"
    result = (out.get("result") or "").strip()
    failed = [
        {"md5": item.get("md5", ""), "code": item.get("code", "")}
        for item in _parse_media_file_nodes(out)
    ]
    return result, failed, ""


def parse_get_files_response(xml_text: str) -> Tuple[List[Dict[str, str]], str]:
    """解析 ``GetFiles`` 响应 → 媒体文件列表（name/md5/size/existSize/type）。"""
    result, error = parse_out_result(xml_text, "GetFiles")
    if error:
        return [], error
    if result != "kSuccess":
        return [], describe_result(result)
    root, error = _parse_sdk_root(xml_text)
    if error:
        return [], error
    out = _find_out_element(root, "GetFiles")
    if out is None:
        return [], "响应缺少 GetFiles out 节点"
    return _parse_media_file_nodes(out), ""


def parse_delete_files_response(xml_text: str) -> Tuple[str, List[Dict[str, str]], str]:
    """解析 ``DeleteFiles`` 响应 → ``(result, items, error)``。"""
    result, error = parse_out_result(xml_text, "DeleteFiles")
    if error:
        return "", [], error
    root, error = _parse_sdk_root(xml_text)
    if error:
        return "", [], error
    out = _find_out_element(root, "DeleteFiles")
    if out is None:
        return "", [], "响应缺少 DeleteFiles out 节点"
    items = _parse_media_file_nodes(out)
    return result, items, ""


# ---------------------------------------------------------------- 响应解析

def describe_result(result: str) -> str:
    """把 ``out.result`` 非成功码转成可读原因（保留原码便于排查）。"""
    text = (result or "").strip()
    if not text:
        return "设备返回空 result"
    hint = RESULT_HINTS.get(text)
    return f"{hint}" if hint else f"协议返回非成功结果: {text}"


def parse_out_result(xml_text: str, method: str) -> Tuple[str, str]:
    """从响应 XML 取指定方法 ``<out result="...">``；返回 ``(result, error)``。"""
    raw = (xml_text or "").strip()
    if not raw:
        return "", "设备返回空 XML"
    try:
        root = ET.fromstring(raw)
    except (ET.ParseError, ValueError) as exc:
        return "", f"响应 XML 解析失败: {exc}"
    if root.tag.rsplit("}", 1)[-1] != "sdk":
        return "", f"响应根节点非 sdk: {root.tag}"
    outs = [node for node in root if node.tag.rsplit("}", 1)[-1] == "out"]
    if not outs:
        error_node = next(
            (node for node in root if node.tag.rsplit("}", 1)[-1] == "error"), None)
        detail = "".join(error_node.itertext()).strip() if error_node is not None else ""
        return "", f"响应缺少 out 节点{f'（{detail}）' if detail else ''}"
    matched = [node for node in outs if node.get("method") == method]
    target = matched[0] if matched else (outs[0] if len(outs) == 1 else None)
    if target is None:
        return "", f"响应缺少方法 {method} 的 out 节点"
    result = (target.get("result") or "").strip()
    if not result:
        return "", f"方法 {method} 响应缺少 result"
    return result, ""


def _parse_sdk_root(xml_text: str) -> Tuple[Optional[ET.Element], str]:
    """解析响应 XML 根节点（要求 ``sdk``）。"""
    raw = (xml_text or "").strip()
    if not raw:
        return None, "设备返回空 XML"
    try:
        root = ET.fromstring(raw)
    except (ET.ParseError, ValueError) as exc:
        return None, f"响应 XML 解析失败: {exc}"
    if root.tag.rsplit("}", 1)[-1] != "sdk":
        return None, f"响应根节点非 sdk: {root.tag}"
    return root, ""


def _find_out_element(root: ET.Element, method: str) -> Optional[ET.Element]:
    """在 sdk 根下按方法名找 out 节点（单 out 时允许缺 method 属性）。"""
    outs = [node for node in root if node.tag.rsplit("}", 1)[-1] == "out"]
    matched = [node for node in outs if node.get("method") == method]
    if matched:
        return matched[0]
    return outs[0] if len(outs) == 1 else None


def _child_by_tag(node: ET.Element, tag: str) -> Optional[ET.Element]:
    for child in node:
        if child.tag.rsplit("}", 1)[-1] == tag:
            return child
    return None


def _attr_text(node: Optional[ET.Element], name: str) -> str:
    if node is None:
        return ""
    return (node.get(name) or "").strip()


def parse_device_info_response(xml_text: str) -> Tuple[Dict[str, str], str]:
    """解析 ``GetDeviceInfo`` → 设备基础字段（含 ``main_version`` = version@app）。"""
    result, error = parse_out_result(xml_text, "GetDeviceInfo")
    if error:
        return {}, error
    if result != "kSuccess":
        return {}, describe_result(result)
    root, error = _parse_sdk_root(xml_text)
    if error:
        return {}, error
    out = _find_out_element(root, "GetDeviceInfo")
    if out is None:
        return {}, "响应缺少 GetDeviceInfo out 节点"
    device = _child_by_tag(out, "device")
    version = _child_by_tag(out, "version")
    screen = _child_by_tag(out, "screen")
    info = {
        "device_id": _attr_text(device, "id"),
        "device_name": _attr_text(device, "name"),
        "model": _attr_text(device, "model"),
        "cpu": _attr_text(device, "cpu"),
        "main_version": _attr_text(version, "app"),
        "hardware_version": _attr_text(version, "hardware"),
        "fpga_version": _attr_text(version, "fpga"),
        "kernel_version": _attr_text(version, "kernel"),
        "screen_width": _attr_text(screen, "width"),
        "screen_height": _attr_text(screen, "height"),
        "rotation": _attr_text(screen, "rotation"),
    }
    return info, ""


def parse_device_name_response(xml_text: str) -> Tuple[str, str]:
    """解析 ``GetDeviceName`` → ``<name value="..."/>``。"""
    result, error = parse_out_result(xml_text, "GetDeviceName")
    if error:
        return "", error
    if result != "kSuccess":
        return "", describe_result(result)
    root, error = _parse_sdk_root(xml_text)
    if error:
        return "", error
    out = _find_out_element(root, "GetDeviceName")
    if out is None:
        return "", "响应缺少 GetDeviceName out 节点"
    name = _attr_text(_child_by_tag(out, "name"), "value")
    if not name:
        return "", "响应缺少 name value"
    return name, ""


def parse_eth0_info_response(xml_text: str) -> Tuple[Dict[str, str], str]:
    """解析 ``GetEth0Info`` → ``mac_address`` 等有线网络字段。"""
    result, error = parse_out_result(xml_text, "GetEth0Info")
    if error:
        return {}, error
    if result != "kSuccess":
        return {}, describe_result(result)
    root, error = _parse_sdk_root(xml_text)
    if error:
        return {}, error
    out = _find_out_element(root, "GetEth0Info")
    if out is None:
        return {}, "响应缺少 GetEth0Info out 节点"
    mac = _attr_text(_child_by_tag(out, "mac"), "addr")
    if not mac:
        return {}, "响应缺少 mac addr"
    return {"mac_address": mac}, ""


def parse_time_info_response(xml_text: str) -> Tuple[Dict[str, str], str]:
    """解析 ``GetTimeInfo`` → timezone/summer/sync/time/server_list（time 为 UTC 字符串）。"""
    result, error = parse_out_result(xml_text, "GetTimeInfo")
    if error:
        return {}, error
    if result != "kSuccess":
        return {}, describe_result(result)
    root, error = _parse_sdk_root(xml_text)
    if error:
        return {}, error
    out = _find_out_element(root, "GetTimeInfo")
    if out is None:
        return {}, "响应缺少 GetTimeInfo out 节点"
    time_text = _attr_text(_child_by_tag(out, "time"), "value")
    if not time_text:
        return {}, "响应缺少 time value"
    return {
        "timezone": _attr_text(_child_by_tag(out, "timezone"), "value"),
        "summer": _attr_text(_child_by_tag(out, "summer"), "enable"),
        "sync": _attr_text(_child_by_tag(out, "sync"), "value"),
        "time": time_text,
        "server_list": _attr_text(_child_by_tag(out, "server"), "list"),
    }, ""


def parse_ssh_enable_response(xml_text: str) -> Tuple[Optional[bool], Optional[int], str]:
    """解析 ``GetSshEnable`` 响应 → ``(ssh_enable, ssh_timer_ms, error)``。"""
    result, error = parse_out_result(xml_text, "GetSshEnable")
    if error:
        return None, None, error
    if result != "kSuccess":
        return None, None, describe_result(result)
    try:
        root = ET.fromstring((xml_text or "").strip())
    except (ET.ParseError, ValueError) as exc:
        return None, None, f"响应 XML 解析失败: {exc}"
    out = next((node for node in root if node.tag.rsplit("}", 1)[-1] == "out"), None)
    item = None
    if out is not None:
        item = next((node for node in out if node.tag.rsplit("}", 1)[-1] == "item"), None)
    if item is None:
        return None, None, "响应缺少 item 节点"
    raw_enable = item.get("sshEnable")
    raw_timer = item.get("sshTimer")
    if raw_enable is None or raw_timer is None:
        return None, None, "响应 item 缺少 sshEnable/sshTimer 属性"
    lowered = raw_enable.strip().lower()
    if lowered in ("true", "1"):
        enable = True
    elif lowered in ("false", "0"):
        enable = False
    else:
        return None, None, f"响应 sshEnable 取值非法: {raw_enable!r}"
    try:
        timer_ms = int(raw_timer.strip())
    except (TypeError, ValueError):
        return None, None, f"响应 sshTimer 取值非法: {raw_timer!r}"
    if timer_ms < 0:
        return None, None, f"响应 sshTimer 为负数: {timer_ms}"
    return enable, timer_ms, ""


# ---------------------------------------------------------------- TCP 会话

class LinuxSdk1Session:
    """Linux SDK 1.0 TCP 会话（两级握手 + 内容通道 XML + AES 受保护通道）。"""

    def __init__(self, host: str, *, port: int = LINUX_PROTOCOL_PORT,
                 connect_timeout: float = PROTOCOL_CONNECT_TIMEOUT,
                 recv_timeout: float = PROTOCOL_RECV_TIMEOUT,
                 tran_in: bool = True):
        self.host = host
        self.port = int(port)
        self.connect_timeout = float(connect_timeout)
        self.recv_timeout = float(recv_timeout)
        self.tran_in = bool(tran_in)
        self._sock: Optional[socket.socket] = None
        self._buf = b""
        self._aes_key: Optional[bytes] = None
        self.device_version = 0

    def __enter__(self) -> "LinuxSdk1Session":
        self.connect()
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def connect(self) -> None:
        """建立 TCP 连接并完成 ``0x0B/0x0C`` + ``0x300/0x301(status=0)`` 两级握手。"""
        try:
            self._sock = socket.create_connection(
                (self.host, self.port), timeout=self.connect_timeout)
        except OSError as exc:
            raise LinuxProtocolError(
                f"连接 {self.host}:{self.port} 失败: {exc}", retryable=True) from exc
        try:
            self._send(build_h4_frame(CMD_VERSION_ASK,
                                      struct.pack("<I", PROTOCOL_VERSION)))
            cmd, payload, _raw = self._read_frame(self._deadline())
            if cmd != CMD_VERSION_ANSWER:
                raise LinuxProtocolError(
                    f"版本协商应答异常: 期望 0x0C，实收 0x{cmd:04x}")
            if len(payload) < 4:
                raise LinuxProtocolError("版本协商应答缺少版本号")
            self.device_version = struct.unpack_from("<I", payload, 0)[0]
            if self.tran_in:
                self._send(build_h4_frame(CMD_TRAN_IN_ASK))
                cmd, payload, _raw = self._read_frame(self._deadline())
                if cmd != CMD_TRAN_IN_ANSWER:
                    raise LinuxProtocolError(
                        f"传输进入应答异常: 期望 0x301，实收 0x{cmd:04x}")
                if len(payload) < 4:
                    raise LinuxProtocolError("传输进入应答缺少 status")
                status = struct.unpack_from("<I", payload, 0)[0]
                if status != 0:
                    raise LinuxProtocolError(f"设备被占用（status={status}）")
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        sock, self._sock = self._sock, None
        self._buf = b""
        if sock is None:
            return
        try:
            sock.close()
        except OSError:
            pass

    def _deadline(self) -> float:
        return time.monotonic() + self.recv_timeout

    def _require_socket(self) -> socket.socket:
        if self._sock is None:
            raise LinuxProtocolError("连接尚未建立")
        return self._sock

    def _send(self, data: bytes) -> None:
        try:
            self._require_socket().sendall(data)
        except OSError as exc:
            raise LinuxProtocolError(
                f"发送失败（{self.host}:{self.port}）: {exc}", retryable=True) from exc

    def _recv_exact(self, size: int, deadline: float) -> bytes:
        while len(self._buf) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LinuxProtocolError("等待设备响应超时", retryable=True)
            sock = self._require_socket()
            try:
                sock.settimeout(remaining)
                chunk = sock.recv(max(4096, size - len(self._buf)))
            except socket.timeout as exc:
                raise LinuxProtocolError("等待设备响应超时", retryable=True) from exc
            except OSError as exc:
                raise LinuxProtocolError(
                    f"读取失败（{self.host}:{self.port}）: {exc}", retryable=True) from exc
            if not chunk:
                raise LinuxProtocolError("设备关闭了连接", retryable=True)
            self._buf += chunk
        data, self._buf = self._buf[:size], self._buf[size:]
        return data

    def _read_frame(self, deadline: float) -> Tuple[int, bytes, bytes]:
        """读取一个完整业务帧；收到设备心跳 0x5F 时自动回 0x60。"""
        while True:
            header = self._recv_exact(HEADER_SIZE, deadline)
            frame_len, cmd = struct.unpack("<HH", header)
            if frame_len < HEADER_SIZE or frame_len > MAX_TCP_PACKET:
                raise LinuxProtocolError(f"非法帧长 len={frame_len}")
            raw = header + self._recv_exact(frame_len - HEADER_SIZE, deadline)
            payload = raw[HEADER_SIZE:]
            if cmd == CMD_HEARTBEAT_ASK:
                self._send(build_h4_frame(CMD_HEARTBEAT_ANSWER))
                continue
            if cmd == CMD_HEARTBEAT_ANSWER:
                continue
            return cmd, payload, raw

    def _read_expected(self, expected: int, *, skip_ready: bool = False,
                       timeout: Optional[float] = None
                       ) -> Tuple[bytes, bytes]:
        deadline = time.monotonic() + (timeout or self.recv_timeout)
        while True:
            cmd, payload, raw = self._read_frame(deadline)
            if cmd == expected:
                return payload, raw
            if skip_ready and cmd == CMD_TRAN_IN_ANSWER:
                continue
            raise LinuxProtocolError(
                f"期望应答 0x{expected:04x}，实收 0x{cmd:04x}")

    def simple_command(self, cmd: int, payload: bytes = b"", *,
                       expected: Optional[int] = None,
                       timeout: Optional[float] = None) -> bytes:
        """发送「4 字节头 + 载荷」命令并等待指定应答，返回应答载荷。"""
        self._send(build_h4_frame(cmd, payload))
        reply_payload, _raw = self._read_expected(
            cmd + 1 if expected is None else int(expected), timeout=timeout)
        return reply_payload

    def request_xml(self, xml_text: str) -> str:
        """经内容通道发送 XML SDK 请求并接收设备反向发起的 XML 响应。"""
        xml_bytes = xml_text.encode("utf-8")
        self._send(struct.pack("<HHHH", 8, CMD_CONTENT_START_ASK,
                               IN_CMD_XML_TASK, 0))
        self._read_expected(CMD_CONTENT_START_ANSWER, skip_ready=True)
        for offset in range(0, len(xml_bytes), CONTENT_CHUNK_MAX):
            chunk = xml_bytes[offset:offset + CONTENT_CHUNK_MAX]
            self._send(build_content_frame(CMD_CONTENT_DATA_ASK,
                                           IN_CMD_XML_TASK, chunk))
            self._read_expected(CMD_CONTENT_DATA_ANSWER, skip_ready=True)
        self._send(build_content_frame(CMD_CONTENT_END_ASK, IN_CMD_XML_TASK))
        self._read_expected(CMD_CONTENT_END_ANSWER, skip_ready=True)
        return self._receive_xml_response()

    def _receive_xml_response(self) -> str:
        deadline = self._deadline()
        out = bytearray()
        while True:
            cmd, payload, _raw = self._read_frame(deadline)
            if cmd == CMD_TRAN_IN_ANSWER:
                continue
            if cmd in (CMD_CONTENT_START_ASK, CMD_CONTENT_DATA_ASK,
                       CMD_CONTENT_END_ASK):
                peer_in = (struct.unpack_from("<H", payload, 0)[0]
                           if len(payload) >= 2 else IN_CMD_XML_TASK)
                if cmd == CMD_CONTENT_START_ASK:
                    self._send(build_content_frame(CMD_CONTENT_START_ANSWER, peer_in))
                    continue
                if cmd == CMD_CONTENT_DATA_ASK:
                    out.extend(payload[2:])
                    self._send(build_content_frame(CMD_CONTENT_DATA_ANSWER, peer_in))
                    continue
                self._send(build_content_frame(CMD_CONTENT_END_ANSWER, peer_in))
                return out.decode("utf-8", errors="replace")
            raise LinuxProtocolError(
                f"等待 XML 响应时收到未知帧 cmd=0x{cmd:04x}")

    def request_protected_xml(self, xml_text: str) -> str:
        """受保护消息：0x2201/0x2202 盐交换 + 0x2105/0x2106 AES 分片。"""
        if self._aes_key is None:
            self._exchange_salt()
        cipher = encrypt_aes(xml_text.encode("utf-8"), self._aes_key)
        for offset in range(0, len(cipher), AES_CHUNK_MAX):
            chunk = cipher[offset:offset + AES_CHUNK_MAX]
            self._send(build_aes_frame(CMD_AES_MSG_ASK, len(cipher), offset, chunk))
        plain = self._receive_aes_response(self._deadline())
        return plain.decode("utf-8", errors="replace")

    def _exchange_salt(self) -> None:
        client_salt = os.urandom(SALT_SIZE)
        self._send(build_h4_frame(CMD_SWAP_SALT_ASK, client_salt))
        payload, _raw = self._read_expected(CMD_SWAP_SALT_ANSWER, skip_ready=True)
        if len(payload) < SALT_SIZE:
            raise LinuxProtocolError("盐值应答不足 16 字节")
        self._aes_key = derive_key(client_salt, payload[:SALT_SIZE])

    def _receive_aes_response(self, deadline: float) -> bytes:
        parts: Dict[int, bytes] = {}
        total: Optional[int] = None
        while True:
            cmd, payload, _raw = self._read_frame(deadline)
            if cmd == CMD_TRAN_IN_ANSWER:
                continue
            if cmd != CMD_AES_MSG_ANSWER:
                raise LinuxProtocolError(
                    f"受保护响应期望 0x2106，实收 0x{cmd:04x}")
            if len(payload) < 8:
                raise LinuxProtocolError("AES 分片头不足 8 字节")
            frame_total, offset = struct.unpack_from("<II", payload, 0)
            chunk = payload[8:]
            if frame_total <= 0 or frame_total > AES_TOTAL_MAX or frame_total % 16:
                raise LinuxProtocolError(f"AES 响应总长非法 total={frame_total}")
            if total is None:
                total = frame_total
            elif total != frame_total:
                raise LinuxProtocolError(
                    f"AES 响应分片 total 不一致: {frame_total} != {total}")
            if offset + len(chunk) > total:
                raise LinuxProtocolError("AES 响应分片越界")
            if offset in parts:
                raise LinuxProtocolError(f"AES 响应分片偏移重复: {offset}")
            parts[offset] = chunk
            if sum(len(value) for value in parts.values()) < total:
                continue
            ordered = sorted(parts)
            position = 0
            joined = bytearray()
            for part_offset in ordered:
                if part_offset != position:
                    raise LinuxProtocolError(
                        f"AES 响应分片不连续（期望偏移 {position}，实收 {part_offset}）")
                joined.extend(parts[part_offset])
                position += len(parts[part_offset])
            if position != total:
                raise LinuxProtocolError("AES 响应密文长度与 total 不一致")
            plain = decrypt_aes(bytes(joined), self._aes_key or b"")
            if plain is None:
                raise LinuxProtocolError("AES 响应解密失败")
            return plain


# ---------------------------------------------------------------- 对外入口

def probe_protocol(host: str, *, port: int = LINUX_PROTOCOL_PORT,
                   connect_timeout: float = PROTOCOL_CONNECT_TIMEOUT,
                   recv_timeout: float = PROTOCOL_RECV_TIMEOUT) -> bool:
    """探测设备 Linux SDK 1.0 协议通道是否可用（只做版本握手，不占用业务状态）。"""
    try:
        with host_lock(host):
            with LinuxSdk1Session(host, port=port, connect_timeout=connect_timeout,
                                  recv_timeout=recv_timeout, tran_in=False) as session:
                return session.device_version > 0
    except Exception:  # pylint: disable=broad-except
        return False


def _run_xml_call(host: str, xml_text: str, *, protected: bool = False,
                  port: int = LINUX_PROTOCOL_PORT,
                  connect_timeout: float = PROTOCOL_CONNECT_TIMEOUT,
                  recv_timeout: float = PROTOCOL_RECV_TIMEOUT,
                  attempts: int = PROTOCOL_ATTEMPTS) -> Tuple[str, str]:
    """在设备串行锁内执行一次 XML 调用；瞬时失败按 ``attempts`` 重试一次。"""
    def _once() -> str:
        with host_lock(host):
            with LinuxSdk1Session(host, port=port,
                                  connect_timeout=connect_timeout,
                                  recv_timeout=recv_timeout) as session:
                if protected:
                    return session.request_protected_xml(xml_text)
                return session.request_xml(xml_text)

    last_error = "协议调用失败"
    for attempt in range(max(1, int(attempts))):
        try:
            return _once(), ""
        except LinuxProtocolError as exc:
            last_error = str(exc)
            logger.info("[Linux协议] %s:%s 第 %s/%s 次失败: %s",
                        host, port, attempt + 1, attempts, last_error)
            if not exc.retryable or attempt >= attempts - 1:
                break
    return "", last_error


def _run_xml_calls(host: str, xml_texts: Sequence[str], *,
                   port: int = LINUX_PROTOCOL_PORT,
                   connect_timeout: float = PROTOCOL_CONNECT_TIMEOUT,
                   recv_timeout: float = PROTOCOL_RECV_TIMEOUT,
                   attempts: int = PROTOCOL_ATTEMPTS) -> Tuple[List[str], str]:
    """同一连接内顺序执行多条 XML 请求；瞬时失败按 ``attempts`` 重试。"""
    texts = list(xml_texts)

    def _once() -> List[str]:
        with host_lock(host):
            with LinuxSdk1Session(host, port=port,
                                  connect_timeout=connect_timeout,
                                  recv_timeout=recv_timeout) as session:
                return [session.request_xml(text) for text in texts]

    last_error = "协议调用失败"
    for attempt in range(max(1, int(attempts))):
        try:
            return _once(), ""
        except LinuxProtocolError as exc:
            last_error = str(exc)
            logger.info("[Linux协议] %s:%s 第 %s/%s 次失败: %s",
                        host, port, attempt + 1, attempts, last_error)
            if not exc.retryable or attempt >= attempts - 1:
                break
    return [], last_error


def query_device_basics(host: str, *, port: int = LINUX_PROTOCOL_PORT,
                        connect_timeout: float = PROTOCOL_CONNECT_TIMEOUT,
                        recv_timeout: float = PROTOCOL_RECV_TIMEOUT,
                        attempts: int = PROTOCOL_ATTEMPTS
                        ) -> Optional[Dict[str, str]]:
    """读取 Linux 设备基础信息（GetDeviceInfo + GetEth0Info + GetDeviceName）。

    - 主版本：``GetDeviceInfo`` 的 ``version.app``；
    - 设备名称：优先 ``GetDeviceName.name``，缺省回退 ``GetDeviceInfo.device.name``；
    - MAC：``GetEth0Info.mac``。
    协议不可达或 GetDeviceInfo 失败返回 None（调用方回落 SSH 兜底）。
    """
    replies, error = _run_xml_calls(host, [
        build_xml_request("GetDeviceInfo"),
        build_xml_request("GetEth0Info"),
        build_xml_request("GetDeviceName"),
    ], port=port, connect_timeout=connect_timeout,
        recv_timeout=recv_timeout, attempts=attempts)
    if error:
        logger.info("[Linux协议] %s 设备基础信息查询失败: %s", host, error)
        return None
    info, info_error = parse_device_info_response(replies[0])
    if info_error or not info:
        logger.info("[Linux协议] %s GetDeviceInfo 解析失败: %s", host, info_error)
        info = {}

    name, name_error = parse_device_name_response(replies[2])
    if name:
        info["device_name"] = name
    elif name_error:
        logger.debug("[Linux协议] %s GetDeviceName 不可用: %s", host, name_error)

    eth0, eth0_error = parse_eth0_info_response(replies[1])
    if eth0.get("mac_address"):
        info["mac_address"] = eth0["mac_address"]
    elif eth0_error:
        logger.debug("[Linux协议] %s GetEth0Info 不可用: %s", host, eth0_error)
    return info or None


def get_time_info(host: str, *, port: int = LINUX_PROTOCOL_PORT,
                  connect_timeout: float = PROTOCOL_CONNECT_TIMEOUT,
                  recv_timeout: float = PROTOCOL_RECV_TIMEOUT,
                  attempts: int = PROTOCOL_ATTEMPTS
                  ) -> Tuple[Dict[str, str], str]:
    """查询设备时间（普通 XML ``GetTimeInfo``）；返回 ``(字段 dict, error)``。"""
    xml_text = build_xml_request("GetTimeInfo")
    reply, error = _run_xml_call(host, xml_text, port=port,
                                 connect_timeout=connect_timeout,
                                 recv_timeout=recv_timeout, attempts=attempts)
    if error:
        return {}, error
    return parse_time_info_response(reply)


def set_time_info(host: str, timezone: str, time_utc: str, *,
                  summer: Any = False, sync: str = "none",
                  server_list: str = "",
                  port: int = LINUX_PROTOCOL_PORT,
                  connect_timeout: float = PROTOCOL_CONNECT_TIMEOUT,
                  recv_timeout: float = PROTOCOL_RECV_TIMEOUT,
                  attempts: int = PROTOCOL_ATTEMPTS) -> Tuple[bool, str]:
    """设置设备时间（普通 XML ``SetTimeInfo``）；成功返回 ``(True, "kSuccess")``。"""
    try:
        params = build_time_set_params(
            timezone, time_utc, summer=summer, sync=sync,
            server_list=server_list)
    except ValueError as exc:
        return False, str(exc)
    xml_text = build_xml_request("SetTimeInfo", params)
    reply, error = _run_xml_call(host, xml_text, port=port,
                                 connect_timeout=connect_timeout,
                                 recv_timeout=recv_timeout, attempts=attempts)
    if error:
        return False, error
    result, parse_error = parse_out_result(reply, "SetTimeInfo")
    if parse_error:
        return False, parse_error
    if result != "kSuccess":
        return False, describe_result(result)
    return True, result


@dataclass
class MediaFilesAddResult:
    """``AddFiles`` / ``add_files_and_wait`` 的结果。"""

    result: str = ""
    failed: List[Dict[str, str]] = field(default_factory=list)
    pending: bool = False
    error: str = ""


def add_files(host: str, files: Sequence[Dict[str, Any]], *,
              port: int = LINUX_PROTOCOL_PORT,
              connect_timeout: float = PROTOCOL_CONNECT_TIMEOUT,
              recv_timeout: float = PROTOCOL_RECV_TIMEOUT,
              attempts: int = PROTOCOL_ATTEMPTS) -> MediaFilesAddResult:
    """下发 ``AddFiles``（媒体文件管理，官方 §25）；不等待延迟下载完成。"""
    try:
        params = build_media_files_params(files)
    except ValueError as exc:
        return MediaFilesAddResult(error=str(exc))
    xml_text = build_xml_request("AddFiles", params, module=MEDIA_FILE_MODULE)
    reply, error = _run_xml_call(host, xml_text, port=port,
                                 connect_timeout=connect_timeout,
                                 recv_timeout=recv_timeout, attempts=attempts)
    if error:
        return MediaFilesAddResult(error=error)
    result, failed, parse_error = parse_add_files_response(reply)
    if parse_error:
        return MediaFilesAddResult(error=parse_error)
    pending = result in MEDIA_PENDING_RESULTS
    error = "" if pending or result == "kSuccess" else describe_result(result)
    return MediaFilesAddResult(result=result, failed=failed,
                               pending=pending, error=error)


def get_files(host: str, *, port: int = LINUX_PROTOCOL_PORT,
              connect_timeout: float = PROTOCOL_CONNECT_TIMEOUT,
              recv_timeout: float = PROTOCOL_RECV_TIMEOUT,
              attempts: int = PROTOCOL_ATTEMPTS
              ) -> Tuple[List[Dict[str, str]], str]:
    """查询设备媒体文件列表（普通 XML ``GetFiles``）；返回 ``(files, error)``。"""
    xml_text = build_xml_request("GetFiles", module=MEDIA_FILE_MODULE)
    reply, error = _run_xml_call(host, xml_text, port=port,
                                 connect_timeout=connect_timeout,
                                 recv_timeout=recv_timeout, attempts=attempts)
    if error:
        return [], error
    return parse_get_files_response(reply)


def delete_files(host: str, names: Sequence[str], *,
                 port: int = LINUX_PROTOCOL_PORT,
                 connect_timeout: float = PROTOCOL_CONNECT_TIMEOUT,
                 recv_timeout: float = PROTOCOL_RECV_TIMEOUT,
                 attempts: int = PROTOCOL_ATTEMPTS
                 ) -> Tuple[bool, List[Dict[str, str]], str]:
    """删除设备媒体文件（普通 XML ``DeleteFiles``）；返回 ``(ok, failed, error)``。"""
    try:
        params = build_delete_files_params(names)
    except ValueError as exc:
        return False, [], str(exc)
    xml_text = build_xml_request("DeleteFiles", params, module=MEDIA_FILE_MODULE)
    reply, error = _run_xml_call(host, xml_text, port=port,
                                 connect_timeout=connect_timeout,
                                 recv_timeout=recv_timeout, attempts=attempts)
    if error:
        return False, [], error
    result, items, parse_error = parse_delete_files_response(reply)
    if parse_error:
        return False, [], parse_error
    failed = [item for item in items
              if item.get("result") and item.get("result") != "kSuccess"]
    if result != "kSuccess":
        return False, failed, describe_result(result)
    return not failed, failed, ""


def _size_to_int(value: Any) -> int:
    try:
        return max(0, int(str(value).strip()))
    except (TypeError, ValueError):
        return 0


def _media_files_ready(files: Sequence[Dict[str, str]],
                       expected: Dict[str, int]) -> bool:
    """目标文件是否全部出现在设备媒体列表且实际大小一致。"""
    by_md5 = {
        (item.get("md5") or "").strip().lower(): item
        for item in files if isinstance(item, dict)
    }
    for md5, size in expected.items():
        item = by_md5.get(str(md5).strip().lower())
        if item is None:
            return False
        want = _size_to_int(size)
        if want <= 0:
            continue
        actual = _size_to_int(item.get("existSize") or item.get("size"))
        if actual != want:
            return False
    return True


def wait_for_media_files(host: str, expected: Dict[str, int], *,
                         timeout: float = 60.0, interval: float = 1.0,
                         port: int = LINUX_PROTOCOL_PORT,
                         connect_timeout: float = PROTOCOL_CONNECT_TIMEOUT,
                         recv_timeout: float = PROTOCOL_RECV_TIMEOUT,
                         attempts: int = PROTOCOL_ATTEMPTS
                         ) -> Tuple[bool, List[Dict[str, str]], str]:
    """轮询 ``GetFiles`` 直到期望媒体文件齐备（延迟下载语义）。"""
    deadline = time.monotonic() + max(0.0, float(timeout))
    last_files: List[Dict[str, str]] = []
    last_error = ""
    while True:
        files, error = get_files(host, port=port,
                                 connect_timeout=connect_timeout,
                                 recv_timeout=recv_timeout,
                                 attempts=attempts)
        if not error:
            last_files, last_error = files, ""
            if _media_files_ready(files, expected):
                return True, files, ""
        else:
            last_error = error
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if interval > 0:
            time.sleep(min(float(interval), remaining))
    return False, last_files, last_error or "等待媒体文件下载完成超时"


def add_files_and_wait(host: str, files: Sequence[Dict[str, Any]], *,
                       timeout: float = 60.0, interval: float = 1.0,
                       port: int = LINUX_PROTOCOL_PORT,
                       connect_timeout: float = PROTOCOL_CONNECT_TIMEOUT,
                       recv_timeout: float = PROTOCOL_RECV_TIMEOUT,
                       attempts: int = PROTOCOL_ATTEMPTS) -> MediaFilesAddResult:
    """下发 ``AddFiles`` 并等待延迟下载完成（首次无最终 result 不判成功）。"""
    outcome = add_files(host, files, port=port,
                        connect_timeout=connect_timeout,
                        recv_timeout=recv_timeout, attempts=attempts)
    if outcome.error or outcome.failed:
        return outcome
    if not outcome.pending:
        return outcome
    expected: Dict[str, int] = {}
    for item in files:
        if isinstance(item, dict) and str(item.get("md5", "")).strip():
            expected[str(item["md5"]).strip().lower()] = _size_to_int(item.get("size"))
    ok, _items, wait_error = wait_for_media_files(
        host, expected, timeout=timeout, interval=interval, port=port,
        connect_timeout=connect_timeout, recv_timeout=recv_timeout,
        attempts=attempts)
    if ok:
        outcome.result = "kSuccess"
        outcome.pending = False
    else:
        outcome.error = wait_error or "等待媒体文件下载完成失败"
    return outcome


def get_ssh_enable(host: str, *, port: int = LINUX_PROTOCOL_PORT,
                   connect_timeout: float = PROTOCOL_CONNECT_TIMEOUT,
                   recv_timeout: float = PROTOCOL_RECV_TIMEOUT,
                   attempts: int = PROTOCOL_ATTEMPTS
                   ) -> Tuple[Optional[bool], Optional[int], str]:
    """查询 SSH 开关（普通 XML ``GetSshEnable``）；返回 ``(enable, timer_ms, error)``。"""
    xml_text = build_xml_request("GetSshEnable")
    reply, error = _run_xml_call(host, xml_text, port=port,
                                 connect_timeout=connect_timeout,
                                 recv_timeout=recv_timeout, attempts=attempts)
    if error:
        return None, None, error
    return parse_ssh_enable_response(reply)


def set_ssh_enable(host: str, enable: bool, timer_ms: int = 0, *,
                   port: int = LINUX_PROTOCOL_PORT,
                   connect_timeout: float = PROTOCOL_CONNECT_TIMEOUT,
                   recv_timeout: float = PROTOCOL_RECV_TIMEOUT,
                   attempts: int = PROTOCOL_ATTEMPTS) -> Tuple[bool, str]:
    """设置 SSH 开关（受保护通道 ``SetSshEnable``）。

    Args:
        enable: ``True`` 开启 / ``False`` 关闭
        timer_ms: 开启时的毫秒数；``0`` 永久开启、``>0`` 临时开启（设备侧倒计时关闭）；
            关闭固定下发 ``sshEnable="false" sshTimer="0"``
    """
    effective_timer = 0
    if enable:
        effective_timer = max(0, int(timer_ms))
        if effective_timer > MAX_SSH_TIMER_MS:
            return False, f"sshTimer 超出 32 位范围: {effective_timer}"
    params = build_ssh_set_params(bool(enable), effective_timer)
    xml_text = build_xml_request("SetSshEnable", params)
    reply, error = _run_xml_call(host, xml_text, protected=True, port=port,
                                 connect_timeout=connect_timeout,
                                 recv_timeout=recv_timeout, attempts=attempts)
    if error:
        return False, error
    result, parse_error = parse_out_result(reply, "SetSshEnable")
    if parse_error:
        return False, parse_error
    if result != "kSuccess":
        return False, describe_result(result)
    return True, result


def format_ssh_state(enable: Optional[bool], timer_ms: Optional[int]) -> str:
    """把查询结果格式化成便于日志/界面展示的一行文本。"""
    if enable is None:
        return "未知"
    if not enable:
        return "关闭（sshEnable=false，sshTimer=0）"
    if timer_ms and timer_ms > 0:
        return f"开启（sshEnable=true，sshTimer={timer_ms}ms，临时）"
    return "开启（sshEnable=true，sshTimer=0，永久）"


__all__ = [
    "AES_CHUNK_MAX", "AES_TOTAL_MAX", "CONTENT_CHUNK_MAX", "CMD_AES_MSG_ANSWER",
    "CMD_AES_MSG_ASK", "CMD_CONTENT_DATA_ASK", "CMD_CONTENT_END_ASK",
    "CMD_CONTENT_START_ASK", "CMD_HEARTBEAT_ASK", "CMD_SWAP_SALT_ANSWER",
    "CMD_SWAP_SALT_ASK", "CMD_TRAN_IN_ASK", "CMD_VERSION_ASK",
    "CMD_VERSION_ANSWER", "LINUX_PROTOCOL_PORT", "LinuxProtocolError",
    "LinuxSdk1Session", "MAX_SSH_TIMER_MS", "MEDIA_FILE_MODULE",
    "MEDIA_PENDING_RESULTS", "MediaFilesAddResult", "PROTOCOL_VERSION",
    "add_files", "add_files_and_wait", "build_aes_frame", "build_content_frame",
    "build_delete_files_params", "build_h4_frame", "build_media_files_params",
    "build_ssh_set_params", "build_time_set_params", "build_xml_request",
    "delete_files", "describe_result", "format_ssh_state", "get_files",
    "get_ssh_enable", "get_time_info", "parse_add_files_response",
    "parse_delete_files_response", "parse_device_info_response",
    "parse_device_name_response", "parse_eth0_info_response",
    "parse_get_files_response", "parse_out_result", "parse_ssh_enable_response",
    "parse_time_info_response", "probe_protocol", "query_device_basics",
    "set_ssh_enable", "set_time_info", "wait_for_media_files",
]

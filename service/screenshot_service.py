#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""Linux 常规系列协议截图（HDPlayer ScreenShotTran / HSDKProtocol 同链路）。

源码依据：
- ``X:\\HDPlayer\\NetIOServices\\ScreenShotTran.cpp:28-47``：``GetScreenshot2`` 请求
  ``<image height="0" width="0" rawFb="false"/>``；
- ``X:\\HDPlayer\\HCatNet\\Protocol\\HSDKProtocol.cpp:436-581``：``0x2001/0x2002``
  版本协商、``0x2003/0x2004`` XML 分片、协商 guid 注入；
- ``X:\\HDPlayer\\NetIOServices\\ScreenShotTran.cpp:111-156``：解析
  ``<out result="..."><image data="<base64>"/></out>``。

链路是 **TCP 10001** 上的 HSDKProtocol（SDK2.0 XML，默认端口来自 HDPlayer
``HAppConfig::GetLcdPort()``）。不是 9527 的 SDK 1.0 内容通道：C08L 实测向 9527
发 ``GetScreenshot2`` 返回 ``kUnsupportMethod``。
"""

import base64
import binascii
import socket
import struct
import time
import xml.etree.ElementTree as ET
from typing import Dict, Optional, Tuple

from config import PROTOCOL_CONNECT_TIMEOUT
from service.logging_service import get_logger
from service.protocol.client import host_lock

logger = get_logger(__name__)

LINUX_SCREENSHOT_PORT = 10001
"""HDPlayer HAppConfig::GetLcdPort() 默认值；Linux 常规系列 HSDKProtocol 端口"""

LINUX_SCREENSHOT_RECV_TIMEOUT = 30.0
"""设备侧成像后经 0x2004 回传 XML（含 base64 图片），预留 30s"""

LOCAL_TCP_VERSION = 0x1000007
"""HSDKProtocol 版本协商值（HSDKProtocol.cpp:17）"""

CMD_ERROR_ANSWER = 0x2000
CMD_SDK_SERVICE_ASK = 0x2001
CMD_SDK_SERVICE_ANSWER = 0x2002
CMD_SDK_CMD_ASK = 0x2003
CMD_SDK_CMD_ANSWER = 0x2004
CMD_HEARTBEAT_ASK = 0x005F
CMD_HEARTBEAT_ANSWER = 0x0060

HEADER_SIZE = 4
SDK_CMD_HEADER_SIZE = 12
XML_CHUNK_MAX = 9200
"""HSDKProtocol.cpp:16 XML_MAX"""
MAX_XML_RESPONSE = 64 * 1024 * 1024
"""响应 XML 上限（整屏图 base64 通常 5~10MB，留余量防异常长度）"""

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"

ERROR_CODE_NAMES = {
    0: "kSuccess",
    2: "kProcessError",
    3: "kVersionTooLow",
    4: "kDeviceOccupa",
    8: "kInvalidParam",
    22: "kParseXmlFailed",
    23: "kInvalidMethod",
    25: "kSystemError",
    40: "kCheckLicenseFailed",
    43: "kRunningError",
    44: "kUnsupportMethod",
    45: "kInvalidGUID",
    48: "kUnsupportDeviceType",
    49: "kPermissionDenied",
}

RESULT_HINTS = {
    "kUnsupportMethod": "设备固件不支持该方法",
    "kInvalidMethod": "设备不识别该方法名",
    "kRunningError": "设备处理失败",
    "kPermissionDenied": "设备拒绝访问（权限不足）",
}


class LinuxScreenshotError(OSError):
    """Linux 常规系列协议截图失败（含阶段与明确原因）。"""


def _recv_exact(sock: socket.socket, size: int, deadline: float) -> bytes:
    """从 socket 读满 ``size`` 字节；超时/断开给出可读原因。"""
    buf = bytearray()
    while len(buf) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LinuxScreenshotError("等待设备响应超时")
        sock.settimeout(remaining)
        try:
            chunk = sock.recv(size - len(buf))
        except socket.timeout as exc:
            raise LinuxScreenshotError("等待设备响应超时") from exc
        except OSError as exc:
            raise LinuxScreenshotError(f"读取设备响应失败: {exc}") from exc
        if not chunk:
            raise LinuxScreenshotError("设备关闭了连接")
        buf.extend(chunk)
    return bytes(buf)


def _send_frame(sock: socket.socket, data: bytes) -> None:
    try:
        sock.sendall(data)
    except OSError as exc:
        raise LinuxScreenshotError(f"发送请求失败: {exc}") from exc


def _read_frame(sock: socket.socket, deadline: float) -> Tuple[int, bytes]:
    """读取一个完整帧；自动应答设备心跳 0x005F。"""
    while True:
        header = _recv_exact(sock, HEADER_SIZE, deadline)
        frame_len, cmd = struct.unpack("<HH", header)
        if frame_len < HEADER_SIZE:
            raise LinuxScreenshotError(f"非法帧长: {frame_len}")
        payload = (_recv_exact(sock, frame_len - HEADER_SIZE, deadline)
                   if frame_len > HEADER_SIZE else b"")
        if cmd == CMD_HEARTBEAT_ASK:
            _send_frame(sock, struct.pack("<HH", 4, CMD_HEARTBEAT_ANSWER))
            continue
        if cmd == CMD_HEARTBEAT_ANSWER:
            continue
        return cmd, payload


def _raise_error_frame(payload: bytes) -> None:
    if len(payload) >= 2:
        status = struct.unpack("<H", payload[:2])[0]
        name = ERROR_CODE_NAMES.get(status, f"status={status}")
        raise LinuxScreenshotError(f"设备返回错误帧: {name}（code={status}）")
    raise LinuxScreenshotError("设备返回错误帧（缺少状态码）")


def _frame_sdk_command(xml_text: str) -> bytes:
    """把 XML 按 9200 字节分片成 0x2003 帧（HSDKCmd + XML）。"""
    raw = xml_text.encode("utf-8")
    frames = bytearray()
    for offset in range(0, len(raw), XML_CHUNK_MAX):
        chunk = raw[offset:offset + XML_CHUNK_MAX]
        frames.extend(struct.pack("<HHII", SDK_CMD_HEADER_SIZE + len(chunk),
                                  CMD_SDK_CMD_ASK, len(raw), offset))
        frames.extend(chunk)
    return bytes(frames)


def _receive_xml_answer(sock: socket.socket, deadline: float) -> str:
    """接收 0x2004 分片并重组完整 XML。"""
    parts: Dict[int, bytes] = {}
    total: Optional[int] = None
    received = 0
    while True:
        cmd, payload = _read_frame(sock, deadline)
        if cmd == CMD_ERROR_ANSWER:
            _raise_error_frame(payload)
        if cmd != CMD_SDK_CMD_ANSWER:
            raise LinuxScreenshotError(
                f"等待 XML 响应时收到未知帧 cmd=0x{cmd:04x}")
        if len(payload) < 8:
            raise LinuxScreenshotError("XML 响应分片头不足 8 字节")
        frame_total, offset = struct.unpack("<II", payload[:8])
        if frame_total <= 0 or frame_total > MAX_XML_RESPONSE:
            raise LinuxScreenshotError(f"XML 响应总长非法: {frame_total}")
        if total is None:
            total = frame_total
        elif frame_total != total:
            raise LinuxScreenshotError(
                f"XML 响应分片 total 不一致: {frame_total} != {total}")
        chunk = payload[8:]
        if offset + len(chunk) > total:
            raise LinuxScreenshotError("XML 响应分片越界")
        if offset in parts:
            raise LinuxScreenshotError(f"XML 响应分片偏移重复: {offset}")
        parts[offset] = chunk
        received += len(chunk)
        if received < total:
            continue
        ordered = sorted(parts)
        position = 0
        joined = bytearray()
        for part_offset in ordered:
            if part_offset != position:
                raise LinuxScreenshotError(
                    f"XML 响应分片不连续（期望偏移 {position}，实收 {part_offset}）")
            joined.extend(parts[part_offset])
            position += len(parts[part_offset])
        if position != total:
            raise LinuxScreenshotError("XML 响应长度与 total 不一致")
        return bytes(joined).decode("utf-8", errors="replace")


def _send_xml_exchange(sock: socket.socket, xml_text: str, deadline: float) -> str:
    _send_frame(sock, _frame_sdk_command(xml_text))
    return _receive_xml_answer(sock, deadline)


def _parse_sdk_root(xml_text: str, context: str) -> ET.Element:
    raw = (xml_text or "").strip()
    if not raw:
        raise LinuxScreenshotError(f"{context}: 设备返回空 XML")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise LinuxScreenshotError(f"{context}: 响应 XML 解析失败: {exc}") from exc
    if root.tag.rsplit("}", 1)[-1] != "sdk":
        raise LinuxScreenshotError(f"{context}: 响应根节点非 sdk: {root.tag}")
    return root


def _negotiate_guid(sock: socket.socket, deadline: float) -> str:
    """完成 0x2001/0x2002 协商 + GetIFVersion 取 guid。"""
    _send_frame(sock, struct.pack("<HHI", 8, CMD_SDK_SERVICE_ASK,
                                  LOCAL_TCP_VERSION))
    cmd, payload = _read_frame(sock, deadline)
    if cmd == CMD_ERROR_ANSWER:
        _raise_error_frame(payload)
    if cmd != CMD_SDK_SERVICE_ANSWER:
        raise LinuxScreenshotError(
            f"版本协商应答异常: 期望 0x2002，实收 0x{cmd:04x}")
    if len(payload) < 4:
        raise LinuxScreenshotError("版本协商应答缺少版本号")

    negotiate_xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<sdk guid="##GUID">'
        '<in method="GetIFVersion"><version value="1000000"/></in>'
        '</sdk>'
    )
    reply_xml = _send_xml_exchange(sock, negotiate_xml, deadline)
    root = _parse_sdk_root(reply_xml, "GetIFVersion")
    guid = (root.get("guid") or "").strip()
    if not guid or guid == "##GUID":
        raise LinuxScreenshotError("GetIFVersion 响应缺少有效 sdk guid，无法发起截图请求")
    return guid


def build_screenshot_request_xml(guid: str, raw_fb: bool = False) -> str:
    """构造 ``GetScreenshot2`` 请求 XML（字段对齐 HDPlayer ScreenShotTran.cpp:30-36）。"""
    flag = "true" if raw_fb else "false"
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<sdk guid="{guid}">\n'
        '    <in method="GetScreenshot2">\n'
        f'        <image height="0" width="0" rawFb="{flag}"/>\n'
        '    </in>\n'
        '</sdk>'
    )


def parse_screenshot_response(xml_text: str) -> bytes:
    """解析 ``GetScreenshot2`` 响应，返回解码后的图片字节（PNG/JPEG）。"""
    root = _parse_sdk_root(xml_text, "GetScreenshot2")
    outs = [node for node in root if node.tag.rsplit("}", 1)[-1] == "out"]
    out = next((node for node in outs
                if node.get("method") == "GetScreenshot2"), None)
    if out is None and len(outs) == 1:
        out = outs[0]
    if out is None:
        raise LinuxScreenshotError("GetScreenshot2 响应缺少 out 节点")

    result = (out.get("result") or "").strip()
    if not result:
        raise LinuxScreenshotError(
            "设备不支持 GetScreenshot2（响应缺少 result，参考上位机按 NotSupportMethod 处理）")
    if result in ("kUnsupportMethod", "kInvalidMethod"):
        raise LinuxScreenshotError(f"设备不支持 GetScreenshot2（result={result}）")
    if result != "kSuccess":
        hint = RESULT_HINTS.get(result, f"设备返回 {result}")
        raise LinuxScreenshotError(f"GetScreenshot2 失败: {hint}")

    image = next((node for node in out
                  if node.tag.rsplit("}", 1)[-1] == "image"), None)
    if image is None:
        raise LinuxScreenshotError("GetScreenshot2 响应缺少 image 节点（设备未回传截图数据）")
    data_text = (image.get("data") or "").strip()
    if not data_text:
        raise LinuxScreenshotError("GetScreenshot2 响应 image 缺少 data（设备未回传截图数据）")
    compact = "".join(data_text.split())
    try:
        blob = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise LinuxScreenshotError(f"GetScreenshot2 截图数据 base64 解码失败: {exc}") from exc
    if blob.startswith(PNG_MAGIC) or blob.startswith(JPEG_MAGIC):
        return blob
    raise LinuxScreenshotError(
        f"GetScreenshot2 返回数据不是 PNG/JPEG 图片（前 8 字节: {blob[:8].hex()}）")


def capture_linux_screenshot(host: str, *, port: int = LINUX_SCREENSHOT_PORT,
                             raw_fb: bool = False,
                             connect_timeout: float = PROTOCOL_CONNECT_TIMEOUT,
                             recv_timeout: float = LINUX_SCREENSHOT_RECV_TIMEOUT
                             ) -> bytes:
    """向 Linux 常规系列设备请求 ``GetScreenshot2``，返回整屏图片字节。

    Raises:
        LinuxScreenshotError: 连接/协商/设备不支持/响应解析等任一阶段失败。
    """
    host = str(host or "").strip()
    if not host:
        raise LinuxScreenshotError("设备 IP 为空")
    with host_lock(host):
        try:
            sock = socket.create_connection((host, port), timeout=connect_timeout)
        except OSError as exc:
            raise LinuxScreenshotError(f"连接 {host}:{port} 失败: {exc}") from exc
        try:
            deadline = time.monotonic() + recv_timeout
            guid = _negotiate_guid(sock, deadline)
            request_xml = build_screenshot_request_xml(guid, raw_fb=raw_fb)
            response_xml = _send_xml_exchange(sock, request_xml, deadline)
            image = parse_screenshot_response(response_xml)
            logger.info("Linux 协议截图成功 host=%s bytes=%d", host, len(image))
            return image
        finally:
            try:
                sock.close()
            except OSError:
                pass


__all__ = [
    "LINUX_SCREENSHOT_PORT",
    "LINUX_SCREENSHOT_RECV_TIMEOUT",
    "LinuxScreenshotError",
    "build_screenshot_request_xml",
    "capture_linux_screenshot",
    "parse_screenshot_response",
]

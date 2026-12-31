"""Linux 常规系列协议截图（HSDKProtocol GetScreenshot2）离线协议单测。

用本机回环假设备覆盖：0x2001/0x2002 协商 → GetIFVersion 取 guid →
0x2003/0x2004 GetScreenshot2 分片重组 → base64 图片解码；并核对不支持/错误帧
的明确报错。
"""

import base64
import socket
import struct
import threading

import pytest

from service.screenshot_service import (
    LinuxScreenshotError,
    build_screenshot_request_xml,
    capture_linux_screenshot,
    parse_screenshot_response,
)

FAKE_JPEG = b"\xff\xd8\xff\xe0FAKE-JPEG-DATA"
GUID = "0123456789abcdef0123456789abcdef"

CMD_ERROR_ANSWER = 0x2000
CMD_SDK_SERVICE_ASK = 0x2001
CMD_SDK_SERVICE_ANSWER = 0x2002
CMD_SDK_CMD_ASK = 0x2003
CMD_SDK_CMD_ANSWER = 0x2004


def _recv_exact(conn, size):
    buf = b""
    while len(buf) < size:
        chunk = conn.recv(size - len(buf))
        if not chunk:
            raise EOFError("closed")
        buf += chunk
    return buf


def _read_frame(conn):
    header = _recv_exact(conn, 4)
    frame_len, cmd = struct.unpack("<HH", header)
    payload = _recv_exact(conn, frame_len - 4) if frame_len > 4 else b""
    return cmd, payload


def _send_frame(conn, cmd, payload=b""):
    conn.sendall(struct.pack("<HH", 4 + len(payload), cmd) + payload)


def _read_sdk_xml(conn):
    parts = {}
    total = None
    while True:
        cmd, payload = _read_frame(conn)
        assert cmd == CMD_SDK_CMD_ASK
        frame_total, offset = struct.unpack("<II", payload[:8])
        total = frame_total
        parts[offset] = payload[8:]
        if sum(len(value) for value in parts.values()) >= total:
            return b"".join(parts[key] for key in sorted(parts))[:total]


class _FakeDeviceServer:
    def __init__(self, handler):
        self.handler = handler
        self.error = None
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(1)
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        try:
            conn, _addr = self._sock.accept()
            conn.settimeout(5)
            with conn:
                self.handler(conn)
        except Exception as exc:  # pylint: disable=broad-except
            self.error = exc
        finally:
            self._sock.close()

    def start(self):
        self._thread.start()

    def join(self):
        self._thread.join(timeout=5)
        assert not self._thread.is_alive(), "假设备线程未结束"
        assert self.error is None, self.error


def _negotiate_handler(conn, on_shot):
    cmd, payload = _read_frame(conn)
    assert cmd == CMD_SDK_SERVICE_ASK
    assert struct.unpack("<I", payload[:4])[0] == 0x1000007
    _send_frame(conn, CMD_SDK_SERVICE_ANSWER, struct.pack("<I", 0x1000006))

    negotiate_xml = _read_sdk_xml(conn)
    assert b"GetIFVersion" in negotiate_xml
    reply = (f'<?xml version="1.0" encoding="utf-8"?><sdk guid="{GUID}">'
             f'<out method="GetIFVersion" result="kSuccess">'
             f'<version value="1000000"/></out></sdk>').encode("utf-8")
    _send_frame(conn, CMD_SDK_CMD_ANSWER, struct.pack("<II", len(reply), 0) + reply)

    shot_xml = _read_sdk_xml(conn)
    assert b"GetScreenshot2" in shot_xml
    assert GUID.encode("utf-8") in shot_xml
    on_shot(conn, shot_xml)


def test_capture_linux_screenshot_hsdk_roundtrip():
    def on_shot(conn, shot_xml):
        assert b'rawFb="false"' in shot_xml
        image_b64 = base64.b64encode(FAKE_JPEG).decode("ascii")
        reply = (f'<?xml version="1.0" encoding="utf-8"?><sdk guid="{GUID}">'
                 f'<out method="GetScreenshot2" result="kSuccess">'
                 f'<image data="{image_b64}"/></out></sdk>').encode("utf-8")
        half = len(reply) // 2
        _send_frame(conn, CMD_SDK_CMD_ANSWER,
                    struct.pack("<II", len(reply), 0) + reply[:half])
        _send_frame(conn, CMD_SDK_CMD_ANSWER,
                    struct.pack("<II", len(reply), half) + reply[half:])

    server = _FakeDeviceServer(lambda conn: _negotiate_handler(conn, on_shot))
    server.start()
    try:
        data = capture_linux_screenshot(
            "127.0.0.1", port=server.port, connect_timeout=1.0, recv_timeout=2.0)
    finally:
        server.join()
    assert data == FAKE_JPEG


def test_capture_linux_screenshot_error_frame_reports_invalid_guid():
    def on_shot(conn, _shot_xml):
        _send_frame(conn, CMD_ERROR_ANSWER, struct.pack("<H", 45))

    server = _FakeDeviceServer(lambda conn: _negotiate_handler(conn, on_shot))
    server.start()
    try:
        with pytest.raises(LinuxScreenshotError, match="kInvalidGUID"):
            capture_linux_screenshot(
                "127.0.0.1", port=server.port,
                connect_timeout=1.0, recv_timeout=2.0)
    finally:
        server.join()


def test_parse_screenshot_response_rejects_unsupported_and_invalid_payloads():
    with pytest.raises(LinuxScreenshotError, match="不支持 GetScreenshot2"):
        parse_screenshot_response(
            '<sdk><out method="GetScreenshot2" result="kUnsupportMethod"/></sdk>')
    with pytest.raises(LinuxScreenshotError, match="缺少 result"):
        parse_screenshot_response('<sdk><out method="GetScreenshot2"/></sdk>')
    with pytest.raises(LinuxScreenshotError, match="缺少 image"):
        parse_screenshot_response(
            '<sdk><out method="GetScreenshot2" result="kSuccess"/></sdk>')
    with pytest.raises(LinuxScreenshotError, match="缺少 data"):
        parse_screenshot_response(
            '<sdk><out method="GetScreenshot2" result="kSuccess"><image/></out></sdk>')
    with pytest.raises(LinuxScreenshotError, match="不是 PNG/JPEG"):
        parse_screenshot_response(
            '<sdk><out method="GetScreenshot2" result="kSuccess">'
            '<image data="%s"/></out></sdk>'
            % base64.b64encode(b"NOTIMAGE").decode("ascii"))


def test_build_screenshot_request_xml_raw_fb_flag():
    xml = build_screenshot_request_xml(GUID, raw_fb=True)
    assert 'method="GetScreenshot2"' in xml
    assert GUID in xml
    assert 'rawFb="true"' in xml
    assert 'height="0" width="0"' in xml

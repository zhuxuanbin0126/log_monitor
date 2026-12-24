"""协议 Set Development（开/关 ADB）与 adb 推送后校验的离线单测。

用回环 TCP 假设备按脚本回复，覆盖：报文形态、成功路径、kPermissionDenied →
KeyEvent 解锁 → 用解锁 key 重发成功；以及 verify_remote_file 的三条分支。
"""

import json
import socket
import struct
import threading

import pytest

from service.adb_service import ADBService
from service.protocol.crypto import decrypt_aes, derive_key, encrypt_aes
from service.protocol.frame import (
    HEADER_SIZE, SALT_SIZE, TYPE_AES_ANSWER, TYPE_AES_ASK, TYPE_ERROR_ANSWER,
    TYPE_REPLY, TYPE_SWAP_SALT_ANSWER, TYPE_SWAP_SALT_ASK, build_frame,
    parse_aes_chunk,
)
from service.protocol.set_query import (
    ADB_MODE_BOTH, ADB_MODE_TCP, ADB_MODE_USB, ADB_TIMER_OFF, ADB_TIMER_ON,
    ADB_TIMER_TEMP_MS, DEVELOPMENT_KEY, DEVELOPMENT_SETTING, KEYEVENT_UNLOCK_KEY,
    SSH_TIMER_TEMP_MS, adb_timer_ms_from_seconds, build_development_message,
    build_keyevent_unlock_message, build_ssh_message, disable_all_adb,
    enable_all_adb, enable_wireless_adb, set_development, set_ssh,
)


def _recv_exact(conn, size):
    buf = b""
    while len(buf) < size:
        chunk = conn.recv(size - len(buf))
        if not chunk:
            break
        buf += chunk
    return buf


class _ScriptedDevice:
    """回环 TCP 假设备（老固件）：拒绝加密盐值交换，按脚本回明文回复。"""

    def __init__(self, replies):
        self._replies = list(replies)
        self.requests = []
        self.swap_salt_attempts = 0
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._sock.settimeout(5.0)
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self):
        while self._replies:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(5.0)
                conn.sendall(struct.pack("<HH", 4, 0x005F))   # 问候（心跳）
                _recv_exact(conn, 4)                          # 0x0060 握手
                head = _recv_exact(conn, 4)
                if len(head) < 4:
                    continue
                frame_len, msg_type = struct.unpack("<HH", head)
                body = _recv_exact(conn, frame_len - 4)
                if msg_type == TYPE_SWAP_SALT_ASK:
                    # 老固件不支持加密：拒绝交换盐值 → 调用方回退明文
                    self.swap_salt_attempts += 1
                    conn.sendall(struct.pack("<HHH", 6, TYPE_ERROR_ANSWER, 8))
                    continue
                self.requests.append(json.loads(body[HEADER_SIZE - 4:].decode("utf-8")))
                conn.sendall(build_frame(self._replies.pop(0), TYPE_REPLY))

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_exc):
        self._thread.join(timeout=6.0)
        self._sock.close()
        return False


class _EncryptedSetDevice:
    """回环 TCP 假设备（新固件）：完整走盐值交换 + AES 加密请求/回复。"""

    _DEVICE_SALT = bytes(range(16, 32))

    def __init__(self, reply_obj):
        self._reply_obj = reply_obj
        self.received_request = None
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(1)
        self._sock.settimeout(5.0)
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self):
        try:
            conn, _ = self._sock.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(5.0)
            conn.sendall(struct.pack("<HH", 4, 0x005F))
            _recv_exact(conn, 4)                              # 0x0060 握手
            head = _recv_exact(conn, 4)
            frame_len, msg_type = struct.unpack("<HH", head)
            body = _recv_exact(conn, frame_len - 4)
            if msg_type != TYPE_SWAP_SALT_ASK:
                return
            pc_salt = body[:SALT_SIZE]
            conn.sendall(struct.pack("<HH", 4 + SALT_SIZE, TYPE_SWAP_SALT_ANSWER)
                         + self._DEVICE_SALT)
            key = derive_key(pc_salt, self._DEVICE_SALT)

            parts = {}
            total = None
            while True:
                head = _recv_exact(conn, 4)
                if len(head) < 4:
                    return
                frame_len, msg_type = struct.unpack("<HH", head)
                body = _recv_exact(conn, frame_len - 4)
                if msg_type != TYPE_AES_ASK:
                    continue
                parsed = parse_aes_chunk(body)
                if parsed is None:
                    return
                total, offset, chunk = parsed
                if chunk:
                    parts[offset] = chunk
                if total and sum(len(v) for v in parts.values()) >= total:
                    break
            cipher = b"".join(parts[k] for k in sorted(parts))[:total]
            plain = decrypt_aes(cipher, key)
            if plain is None:
                return
            self.received_request = json.loads(plain.decode("utf-8"))

            reply_cipher = encrypt_aes(
                json.dumps(self._reply_obj, separators=(",", ":")).encode("utf-8"),
                key)
            conn.sendall(struct.pack("<HHII", HEADER_SIZE + len(reply_cipher),
                                     TYPE_AES_ANSWER, len(reply_cipher), 0)
                         + reply_cipher)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_exc):
        self._thread.join(timeout=6.0)
        self._sock.close()
        return False


def _ok():
    return {"module": "Set", "reply": {"result": "kSuccess"}}


def _dev_body(mode, timer):
    """Development 请求体（omsEnable/omsTimer 一并下发，默认关闭）。"""
    return {"adbMode": mode, "adbTimer": timer, "omsEnable": False, "omsTimer": 0}


# ---------------------------------------------------------------- 报文形态

def test_build_development_message_shape():
    msg = build_development_message(ADB_MODE_TCP, ADB_TIMER_ON)
    assert msg["module"] == "Set"
    assert msg["tag"] == DEVELOPMENT_SETTING
    assert msg["key"] == DEVELOPMENT_KEY
    assert msg["version"] == 5
    assert msg["ask"] == {DEVELOPMENT_SETTING: _dev_body("tcp", 0)}
    assert "log" in msg and "uuid" in msg


def test_build_keyevent_unlock_message_shape():
    msg = build_keyevent_unlock_message()
    assert msg["module"] == "KeyEvent"
    assert msg["ask"] == "Test"
    assert msg["key"] == KEYEVENT_UNLOCK_KEY
    assert msg["version"] == 5


# ---------------------------------------------------------------- 时长换算

def test_adb_seconds_to_timer_ms_conversion():
    assert adb_timer_ms_from_seconds("0") == ADB_TIMER_ON == 0
    assert adb_timer_ms_from_seconds(0) == 0
    assert adb_timer_ms_from_seconds("1") == 1000
    assert adb_timer_ms_from_seconds("30") == 30000
    assert adb_timer_ms_from_seconds(90) == 90000


@pytest.mark.parametrize("bad", [
    "", "  ", "-1", "1.5", "abc", "+5", "１２", "1 0", None, -3, 1.5, True,
])
def test_adb_seconds_to_timer_ms_rejects_invalid(bad):
    with pytest.raises(ValueError):
        adb_timer_ms_from_seconds(bad)


# ---------------------------------------------------------------- 协议开 ADB

def test_set_development_success():
    with _ScriptedDevice([_ok()]) as server:
        ok, msg = set_development("127.0.0.1", ADB_MODE_TCP, ADB_TIMER_ON,
                                  port=server.port, connect_timeout=3.0,
                                  recv_timeout=2.0)
    assert ok is True
    assert "已通过协议开启 ADB" in msg
    assert server.swap_salt_attempts == 1             # 先尝试加密，老固件拒绝后回退明文
    sent = server.requests[0]
    assert sent["ask"] == {DEVELOPMENT_SETTING: _dev_body("tcp", 0)}
    assert sent["key"] == DEVELOPMENT_KEY


def test_set_development_prefers_encrypted_channel():
    """新固件：加密通道直接成功，不再走明文。"""
    with _EncryptedSetDevice(_ok()) as server:
        ok, msg = set_development("127.0.0.1", ADB_MODE_BOTH, ADB_TIMER_TEMP_MS,
                                  port=server.port, connect_timeout=3.0,
                                  recv_timeout=2.0)
    assert ok is True
    assert "临时 1800000ms" in msg
    assert server.received_request["ask"] == {
        DEVELOPMENT_SETTING: _dev_body(ADB_MODE_BOTH, ADB_TIMER_TEMP_MS)}


def test_enable_wireless_adb_passes_mode_and_temp_timer():
    """协议开启 ADB 支持 usb,tcp + 临时时长透传（adbTimer > 0）。"""
    with _ScriptedDevice([_ok()]) as server:
        ok, msg = enable_wireless_adb(
            "127.0.0.1", adb_mode=ADB_MODE_BOTH, timer_ms=ADB_TIMER_TEMP_MS,
            port=server.port, connect_timeout=3.0, recv_timeout=2.0)
    assert ok is True
    assert "usb,tcp" in msg and f"临时 {ADB_TIMER_TEMP_MS}ms" in msg
    assert server.requests[0]["ask"] == {
        DEVELOPMENT_SETTING: _dev_body(ADB_MODE_BOTH, ADB_TIMER_TEMP_MS)}


def test_set_development_disable_uses_timer_off():
    with _ScriptedDevice([_ok()]) as server:
        ok, _ = set_development("127.0.0.1", ADB_MODE_TCP, ADB_TIMER_OFF,
                                port=server.port, connect_timeout=3.0,
                                recv_timeout=2.0)
    assert ok is True
    assert server.requests[0]["ask"] == {
        DEVELOPMENT_SETTING: _dev_body("tcp", ADB_TIMER_OFF)}


def test_disable_all_adb_uses_both_modes_and_timer_off():
    with _ScriptedDevice([_ok()]) as server:
        ok, msg = disable_all_adb("127.0.0.1", port=server.port,
                                  connect_timeout=3.0, recv_timeout=2.0)
    assert ok is True
    assert "关闭" in msg
    assert server.requests[0]["ask"] == {
        DEVELOPMENT_SETTING: _dev_body(ADB_MODE_BOTH, ADB_TIMER_OFF)}


def test_send_encrypted_failure_retries_plaintext_only_once(monkeypatch):
    """加密通道失败（含无响应）只回退明文重试一次，不循环。"""
    import service.protocol.set_query as sq

    calls = []

    def fake_send_request(_host, _frame, **kwargs):
        calls.append(bool(kwargs.get("encrypt", False)))
        return b""      # 加密失败，明文回退同样失败

    monkeypatch.setattr(sq, "send_request", fake_send_request)
    ok, msg = set_development("127.0.0.1", ADB_MODE_BOTH, ADB_TIMER_ON)
    assert ok is False
    assert "无响应" in msg
    assert calls == [True, False]


def test_send_encrypted_non_success_result_retries_plaintext_once(monkeypatch):
    """加密回复非 kSuccess → 明文重试一次并采用明文结果。"""
    import service.protocol.set_query as sq

    calls = []

    def fake_send_request(_host, _frame, **kwargs):
        encrypt = bool(kwargs.get("encrypt", False))
        calls.append(encrypt)
        reply = ({"module": "Set", "reply": {"result": "kProcessError"}} if encrypt
                 else {"module": "Set", "reply": {"result": "kSuccess"}})
        return build_frame(reply, TYPE_REPLY)

    monkeypatch.setattr(sq, "send_request", fake_send_request)
    ok, _ = set_development("127.0.0.1", ADB_MODE_BOTH, ADB_TIMER_ON)
    assert ok is True
    assert calls == [True, False]


def test_set_development_permission_denied_triggers_keyevent_retry():
    denied = {"module": "Set", "reply": {"result": "kPermissionDenied"}}
    with _ScriptedDevice([denied, _ok(), _ok()]) as server:
        ok, msg = set_development("127.0.0.1", ADB_MODE_TCP, ADB_TIMER_ON,
                                  port=server.port, connect_timeout=3.0,
                                  recv_timeout=2.0)

    assert ok is True
    assert "开启" in msg
    assert len(server.requests) == 3
    # 1) 首次 Set 用开发者 key
    assert server.requests[0]["key"] == DEVELOPMENT_KEY
    # 2) 解锁用 KeyEvent
    assert server.requests[1]["module"] == "KeyEvent"
    assert server.requests[1]["key"] == KEYEVENT_UNLOCK_KEY
    # 3) 重发 Set 改用解锁 key
    assert server.requests[2]["module"] == "Set"
    assert server.requests[2]["key"] == KEYEVENT_UNLOCK_KEY


def test_set_development_permission_denied_and_unlock_fails():
    denied = {"module": "Set", "reply": {"result": "kPermissionDenied"}}
    failed_unlock = {"module": "KeyEvent", "reply": {"result": "kProcessError"}}
    with _ScriptedDevice([denied, failed_unlock]) as server:
        ok, msg = set_development("127.0.0.1", ADB_MODE_TCP, ADB_TIMER_ON,
                                  port=server.port, connect_timeout=3.0,
                                  recv_timeout=2.0)
    assert ok is False
    assert "kPermissionDenied" in msg


def test_set_development_non_success_result():
    with _ScriptedDevice([{"module": "Set", "reply": {"result": "kProcessError"}}]) as server:
        ok, msg = set_development("127.0.0.1", ADB_MODE_TCP, ADB_TIMER_ON,
                                  port=server.port, connect_timeout=3.0,
                                  recv_timeout=2.0)
    assert ok is False
    assert "kProcessError" in msg


def test_set_development_invalid_mode_raises():
    with pytest.raises(ValueError):
        set_development("127.0.0.1", "serial", ADB_TIMER_ON)


def test_set_development_unreachable_returns_false():
    ok, msg = set_development("127.0.0.1", ADB_MODE_TCP, ADB_TIMER_ON, port=1,
                              connect_timeout=0.3, recv_timeout=0.3)
    assert ok is False
    assert "无响应" in msg


def test_enable_all_adb_uses_both_modes():
    with _ScriptedDevice([_ok()]) as server:
        ok, _ = enable_all_adb("127.0.0.1", port=server.port,
                               connect_timeout=3.0, recv_timeout=2.0)
    assert ok is True
    assert server.requests[0]["ask"] == {
        DEVELOPMENT_SETTING: _dev_body("usb,tcp", 0)}


# ---------------------------------------------------------------- 协议开/关 SSH

def test_build_development_message_ssh_fields_are_optional():
    """不传 ssh 参数时 body 与旧版逐键相等；传入时才并入 sshEnable/sshTimer。"""
    plain = build_development_message(ADB_MODE_TCP, ADB_TIMER_ON)
    assert plain["ask"] == {DEVELOPMENT_SETTING: _dev_body("tcp", 0)}
    assert "sshEnable" not in plain["ask"][DEVELOPMENT_SETTING]
    assert "sshTimer" not in plain["ask"][DEVELOPMENT_SETTING]

    combined = build_development_message(ADB_MODE_TCP, ADB_TIMER_ON,
                                         ssh_enable=True, ssh_timer=60000)
    assert combined["ask"] == {DEVELOPMENT_SETTING: {
        **_dev_body("tcp", 0), "sshEnable": True, "sshTimer": 60000}}


def test_build_ssh_message_shape():
    msg = build_ssh_message(True, SSH_TIMER_TEMP_MS)
    assert msg["module"] == "Set"
    assert msg["tag"] == DEVELOPMENT_SETTING
    assert msg["key"] == DEVELOPMENT_KEY
    assert msg["version"] == 5
    assert msg["ask"] == {DEVELOPMENT_SETTING: {
        "sshEnable": True, "sshTimer": SSH_TIMER_TEMP_MS}}
    # 只带 SSH 字段，避免顺带改动 ADB/运维服务
    assert "adbMode" not in msg["ask"][DEVELOPMENT_SETTING]
    assert "adbTimer" not in msg["ask"][DEVELOPMENT_SETTING]
    assert "log" in msg and "uuid" in msg

    assert build_ssh_message(False)["ask"] == {
        DEVELOPMENT_SETTING: {"sshEnable": False}}


def test_set_ssh_success_prefers_encrypted_and_passes_temp_timer():
    with _EncryptedSetDevice(_ok()) as server:
        ok, msg = set_ssh("127.0.0.1", True, timer_ms=600000,
                          port=server.port, connect_timeout=3.0,
                          recv_timeout=2.0)
    assert ok is True
    assert "临时 600000ms" in msg
    assert server.received_request["ask"] == {DEVELOPMENT_SETTING: {
        "sshEnable": True, "sshTimer": 600000}}
    assert server.received_request["key"] == DEVELOPMENT_KEY


def test_set_ssh_falls_back_to_plaintext_and_unlocks():
    denied = {"module": "Set", "reply": {"result": "kPermissionDenied"}}
    with _ScriptedDevice([denied, _ok(), _ok()]) as server:
        ok, msg = set_ssh("127.0.0.1", True, timer_ms=SSH_TIMER_TEMP_MS,
                          port=server.port, connect_timeout=3.0,
                          recv_timeout=2.0)
    assert ok is True
    assert "临时 1800000ms" in msg
    assert server.swap_salt_attempts == 2             # 两次 Set 均先试加密，老固件拒绝后回退明文
    assert len(server.requests) == 3
    assert server.requests[0]["ask"] == {DEVELOPMENT_SETTING: {
        "sshEnable": True, "sshTimer": SSH_TIMER_TEMP_MS}}
    assert server.requests[0]["key"] == DEVELOPMENT_KEY
    assert server.requests[1]["module"] == "KeyEvent"
    assert server.requests[2]["key"] == KEYEVENT_UNLOCK_KEY
    assert server.requests[2]["ask"] == server.requests[0]["ask"]


def test_set_ssh_disable_sends_false_without_timer():
    with _ScriptedDevice([_ok()]) as server:
        ok, msg = set_ssh("127.0.0.1", False, timer_ms=600000,
                          port=server.port, connect_timeout=3.0,
                          recv_timeout=2.0)
    assert ok is True
    assert "关闭 SSH" in msg
    assert server.requests[0]["ask"] == {
        DEVELOPMENT_SETTING: {"sshEnable": False}}


def test_set_ssh_unreachable_returns_false():
    ok, msg = set_ssh("127.0.0.1", True, port=1,
                      connect_timeout=0.3, recv_timeout=0.3)
    assert ok is False
    assert "无响应" in msg


# ---------------------------------------------------------------- 推送后校验

def test_verify_remote_file_missing(monkeypatch):
    monkeypatch.setattr(ADBService, 'check_file_exists', staticmethod(lambda *a, **k: False))
    ok, msg = ADBService.verify_remote_file("192.168.1.5", "/data/x", "abc")
    assert ok is False
    assert "不存在" in msg


def test_verify_remote_file_md5_matches(monkeypatch):
    monkeypatch.setattr(ADBService, 'check_file_exists', staticmethod(lambda *a, **k: True))
    monkeypatch.setattr(ADBService, 'calc_file_md5', staticmethod(lambda *a, **k: 'abc'))
    ok, msg = ADBService.verify_remote_file("192.168.1.5", "/data/x", "abc")
    assert ok is True
    assert "MD5 一致" in msg


def test_verify_remote_file_md5_mismatch(monkeypatch):
    monkeypatch.setattr(ADBService, 'check_file_exists', staticmethod(lambda *a, **k: True))
    monkeypatch.setattr(ADBService, 'calc_file_md5', staticmethod(lambda *a, **k: 'zzz'))
    ok, msg = ADBService.verify_remote_file("192.168.1.5", "/data/x", "abc")
    assert ok is False
    assert "不一致" in msg


def test_verify_remote_file_degrades_when_md5_unavailable(monkeypatch):
    monkeypatch.setattr(ADBService, 'check_file_exists', staticmethod(lambda *a, **k: True))
    monkeypatch.setattr(ADBService, 'calc_file_md5', staticmethod(lambda *a, **k: None))
    ok, msg = ADBService.verify_remote_file("192.168.1.5", "/data/x", "abc")
    assert ok is True
    assert "降级" in msg

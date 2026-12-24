"""Linux SDK 1.0 消息协议离线单测（TCP 9527 / 内容通道 / AES 保护 / SSH 开关）。"""

import socket
import struct
import threading
import xml.etree.ElementTree as ET

import pytest

from service.protocol import linux_sdk1
from service.protocol.crypto import decrypt_aes, derive_key, encrypt_aes


def _ok_get_xml(enable="true", timer="0"):
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<sdk guid="##GUID">\n'
        '    <out method="GetSshEnable" result="kSuccess">\n'
        f'        <item sshEnable="{enable}" sshTimer="{timer}"/>\n'
        '    </out>\n</sdk>'
    )


def _set_reply_xml(result="kSuccess"):
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<sdk guid="##GUID">\n'
        f'    <out method="SetSshEnable" result="{result}"/>\n'
        '</sdk>'
    )


class FakeLinuxSdk1Device:
    """回环假设备：实现 0x0B/0x0C + 0x300/0x301、内容通道与 AES 受保护通道。"""

    def __init__(self, *, get_reply_xml=None, set_reply_xml=None,
                 tran_status=0, drop_first=False, reply_resolver=None):
        self.get_reply_xml = get_reply_xml or _ok_get_xml()
        self.set_reply_xml = set_reply_xml or _set_reply_xml()
        self.tran_status = int(tran_status)
        self.drop_first = drop_first
        self.reply_resolver = reply_resolver
        self._current_request = ""
        self.requests = []
        self.protected_requests = []
        self.raw_frames = []
        self.connections = 0
        self.device_salt = b"device-salt-1234"
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(5)
        self.port = self._sock.getsockname()[1]
        self._stop = False
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self):
        self._stop = True
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2)

    def _serve(self):
        self._sock.settimeout(0.2)
        while not self._stop:
            try:
                conn, _addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.connections += 1
            try:
                conn.settimeout(2.0)
                if self.drop_first and self.connections == 1:
                    self._read_frame(conn)
                    self._send(conn, linux_sdk1.build_h4_frame(
                        linux_sdk1.CMD_VERSION_ANSWER,
                        struct.pack("<I", linux_sdk1.PROTOCOL_VERSION)))
                    self._read_frame(conn)
                    conn.close()
                    continue
                self._handle(conn)
            except (OSError, EOFError):
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    @staticmethod
    def _read_exact(conn, size):
        buf = b""
        while len(buf) < size:
            chunk = conn.recv(size - len(buf))
            if not chunk:
                raise EOFError
            buf += chunk
        return buf

    def _read_frame(self, conn):
        head = self._read_exact(conn, 4)
        length, cmd = struct.unpack("<HH", head)
        payload = self._read_exact(conn, length - 4)
        raw = head + payload
        self.raw_frames.append(raw)
        return cmd, payload, raw

    def _send(self, conn, data):
        conn.sendall(data)

    def _handle(self, conn):
        while True:
            try:
                cmd, payload, _raw = self._read_frame(conn)
            except EOFError:
                return
            if cmd == linux_sdk1.CMD_VERSION_ASK:
                self._send(conn, linux_sdk1.build_h4_frame(
                    linux_sdk1.CMD_VERSION_ANSWER,
                    struct.pack("<I", linux_sdk1.PROTOCOL_VERSION)))
            elif cmd == linux_sdk1.CMD_TRAN_IN_ASK:
                self._send(conn, linux_sdk1.build_h4_frame(
                    linux_sdk1.CMD_TRAN_IN_ANSWER,
                    struct.pack("<I", self.tran_status)))
            elif cmd == linux_sdk1.CMD_CONTENT_START_ASK:
                in_cmd = struct.unpack_from("<H", payload, 0)[0]
                self._current_request = ""
                self._send(conn, linux_sdk1.build_content_frame(
                    linux_sdk1.CMD_CONTENT_START_ANSWER, in_cmd))
            elif cmd == linux_sdk1.CMD_CONTENT_DATA_ASK:
                in_cmd = struct.unpack_from("<H", payload, 0)[0]
                text = payload[2:].decode("utf-8")
                self.requests.append(text)
                self._current_request += text
                self._send(conn, linux_sdk1.build_content_frame(
                    linux_sdk1.CMD_CONTENT_DATA_ANSWER, in_cmd))
            elif cmd == linux_sdk1.CMD_CONTENT_END_ASK:
                in_cmd = struct.unpack_from("<H", payload, 0)[0]
                self._send(conn, linux_sdk1.build_content_frame(
                    linux_sdk1.CMD_CONTENT_END_ANSWER, in_cmd))
                reply = self.get_reply_xml
                if self.reply_resolver is not None:
                    reply = self.reply_resolver(self._current_request)
                self._send_reverse_xml(conn, reply)
            elif cmd == linux_sdk1.CMD_SWAP_SALT_ASK:
                client_salt = payload[:16]
                self._send(conn, linux_sdk1.build_h4_frame(
                    linux_sdk1.CMD_SWAP_SALT_ANSWER, self.device_salt))
                self._serve_protected(conn, client_salt)
            else:
                return

    def _send_reverse_xml(self, conn, xml_text):
        xml_bytes = xml_text.encode("utf-8")
        self._send(conn, struct.pack("<HHHH", 8,
                                     linux_sdk1.CMD_CONTENT_START_ASK, 1, 0))
        cmd, payload, _ = self._read_frame(conn)
        assert cmd == linux_sdk1.CMD_CONTENT_START_ANSWER
        assert struct.unpack_from("<H", payload, 0)[0] == 1
        self._send(conn, linux_sdk1.build_content_frame(
            linux_sdk1.CMD_CONTENT_DATA_ASK, 1, xml_bytes))
        cmd, payload, _ = self._read_frame(conn)
        assert cmd == linux_sdk1.CMD_CONTENT_DATA_ANSWER
        assert struct.unpack_from("<H", payload, 0)[0] == 1
        self._send(conn, linux_sdk1.build_content_frame(
            linux_sdk1.CMD_CONTENT_END_ASK, 1))
        cmd, payload, _ = self._read_frame(conn)
        assert cmd == linux_sdk1.CMD_CONTENT_END_ANSWER
        assert struct.unpack_from("<H", payload, 0)[0] == 1

    def _serve_protected(self, conn, client_salt):
        key = derive_key(client_salt, self.device_salt)
        parts = {}
        total = None
        while total is None or sum(len(v) for v in parts.values()) < total:
            cmd, payload, _ = self._read_frame(conn)
            if cmd != linux_sdk1.CMD_AES_MSG_ASK:
                return
            total, offset = struct.unpack_from("<II", payload, 0)
            parts[offset] = payload[8:]
        cipher = b"".join(parts[k] for k in sorted(parts))[:total]
        plain = decrypt_aes(cipher, key)
        if plain is None:
            return
        self.protected_requests.append(plain.decode("utf-8"))
        response = encrypt_aes(self.set_reply_xml.encode("utf-8"), key)
        self._send(conn, linux_sdk1.build_aes_frame(
            linux_sdk1.CMD_AES_MSG_ANSWER, len(response), 0, response))


def test_frame_layout_matches_official_examples():
    version = linux_sdk1.build_h4_frame(
        linux_sdk1.CMD_VERSION_ASK, struct.pack("<I", linux_sdk1.PROTOCOL_VERSION))
    assert version.hex(" ") == "08 00 0b 00 09 00 00 01"
    assert linux_sdk1.build_h4_frame(
        linux_sdk1.CMD_TRAN_IN_ASK).hex(" ") == "04 00 00 03"
    assert linux_sdk1.build_h4_frame(
        linux_sdk1.CMD_HEARTBEAT_ANSWER).hex(" ") == "04 00 60 00"
    assert struct.pack("<HHHH", 8, 0x200, 0, 0).hex(" ") == "08 00 00 02 00 00 00 00"
    data = linux_sdk1.build_content_frame(0x202, 0, b"<sdk/>")
    assert struct.unpack_from("<HHH", data, 0) == (12, 0x202, 0)
    aes = linux_sdk1.build_aes_frame(0x2105, 32, 0, b"a" * 16)
    assert struct.unpack_from("<HHII", aes, 0) == (28, 0x2105, 32, 0)
    assert '<in method="GetSshEnable"/>' in linux_sdk1.build_xml_request("GetSshEnable")


def test_parse_ssh_enable_response_variants():
    assert linux_sdk1.parse_ssh_enable_response(_ok_get_xml("false", "0")) == (False, 0, "")
    assert linux_sdk1.parse_ssh_enable_response(_ok_get_xml("true", "0")) == (True, 0, "")
    assert linux_sdk1.parse_ssh_enable_response(_ok_get_xml("true", "60000")) == (True, 60000, "")

    unsupported = _ok_get_xml().replace("kSuccess", "kUnsupportMethod")
    enable, timer, error = linux_sdk1.parse_ssh_enable_response(unsupported)
    assert enable is None and timer is None and "kUnsupportMethod" in error

    bad_item = _ok_get_xml().replace('sshEnable="true" sshTimer="0"', 'sshEnable="maybe" sshTimer="0"')
    assert linux_sdk1.parse_ssh_enable_response(bad_item)[0] is None
    assert linux_sdk1.parse_ssh_enable_response("not xml")[0] is None
    assert linux_sdk1.parse_ssh_enable_response("")[0] is None
    assert "缺少 item" in linux_sdk1.parse_ssh_enable_response(
        '<sdk><out method="GetSshEnable" result="kSuccess"/></sdk>')[2]


def test_get_ssh_enable_full_roundtrip():
    with FakeLinuxSdk1Device(get_reply_xml=_ok_get_xml("true", "0")) as server:
        enable, timer, error = linux_sdk1.get_ssh_enable(
            "127.0.0.1", port=server.port, connect_timeout=2.0,
            recv_timeout=2.0, attempts=1)
    assert (enable, timer, error) == (True, 0, "")
    assert server.raw_frames[0].hex(" ") == "08 00 0b 00 09 00 00 01"
    assert server.raw_frames[1].hex(" ") == "04 00 00 03"
    assert server.raw_frames[2].hex(" ") == "08 00 00 02 00 00 00 00"
    assert any("GetSshEnable" in req for req in server.requests)


def test_get_ssh_enable_reports_busy_unsupported_and_unreachable():
    with FakeLinuxSdk1Device(tran_status=1) as server:
        _, _, error = linux_sdk1.get_ssh_enable(
            "127.0.0.1", port=server.port, connect_timeout=2.0,
            recv_timeout=2.0, attempts=1)
    assert "设备被占用" in error and "status=1" in error

    with FakeLinuxSdk1Device(
            get_reply_xml=_ok_get_xml().replace("kSuccess", "kUnsupportMethod")) as server:
        _, _, error = linux_sdk1.get_ssh_enable(
            "127.0.0.1", port=server.port, connect_timeout=2.0,
            recv_timeout=2.0, attempts=1)
    assert "kUnsupportMethod" in error

    _enable, _timer, error = linux_sdk1.get_ssh_enable(
        "127.0.0.1", port=1, connect_timeout=0.2, recv_timeout=0.2, attempts=1)
    assert "连接" in error and "失败" in error


def test_set_ssh_enable_protected_roundtrip_modes():
    with FakeLinuxSdk1Device() as server:
        ok, msg = linux_sdk1.set_ssh_enable(
            "127.0.0.1", True, 60000, port=server.port,
            connect_timeout=2.0, recv_timeout=2.0, attempts=1)
        assert ok is True and "kSuccess" in msg
        ok, _ = linux_sdk1.set_ssh_enable(
            "127.0.0.1", True, 0, port=server.port,
            connect_timeout=2.0, recv_timeout=2.0, attempts=1)
        assert ok is True
        ok, _ = linux_sdk1.set_ssh_enable(
            "127.0.0.1", False, 600000, port=server.port,
            connect_timeout=2.0, recv_timeout=2.0, attempts=1)
        assert ok is True
        assert server.connections == 3
        assert len(server.protected_requests) == 3
        assert 'method="SetSshEnable"' in server.protected_requests[0]
        assert 'sshEnable="true" sshTimer="60000"' in server.protected_requests[0]
        assert 'sshEnable="true" sshTimer="0"' in server.protected_requests[1]
        assert 'sshEnable="false" sshTimer="0"' in server.protected_requests[2]


def test_set_ssh_enable_reports_protocol_rejection_and_retry():
    with FakeLinuxSdk1Device(set_reply_xml=_set_reply_xml("kPermissionDenied")) as server:
        ok, error = linux_sdk1.set_ssh_enable(
            "127.0.0.1", True, 0, port=server.port,
            connect_timeout=2.0, recv_timeout=2.0, attempts=1)
    assert ok is False and "kPermissionDenied" in error

    with FakeLinuxSdk1Device(drop_first=True) as server:
        enable, _timer, error = linux_sdk1.get_ssh_enable(
            "127.0.0.1", port=server.port, connect_timeout=2.0,
            recv_timeout=2.0, attempts=2)
    assert (enable, error) == (True, "")
    assert server.connections == 2


def test_set_ssh_enable_rejects_oversized_timer():
    ok, msg = linux_sdk1.set_ssh_enable(
        "127.0.0.1", True, linux_sdk1.MAX_SSH_TIMER_MS + 1, attempts=1,
        connect_timeout=0.2, recv_timeout=0.2)
    assert ok is False and "32 位" in msg


def test_format_ssh_state_and_result_hints():
    assert "关闭" in linux_sdk1.format_ssh_state(False, 0)
    assert "永久" in linux_sdk1.format_ssh_state(True, 0)
    assert "临时" in linux_sdk1.format_ssh_state(True, 60000)
    assert "kUnsupportMethod" in linux_sdk1.describe_result("kUnsupportMethod")
    assert "未知码" in linux_sdk1.describe_result("未知码")


# ---------------------------------------------------------------- 设备信息/时间/媒体文件

DEVICE_INFO_XML = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<sdk guid="##GUID"><out method="GetDeviceInfo" result="kSuccess">'
    '<device cpu="RK.px30" id="C08L-00-A0920" name="BoxPlayer" model="C08L"/>'
    '<version app="7.11.65.1" hardware="HD-C08L-V1.X" fpga="8.18.70.0" kernel=""/>'
    '<screen width="1024" height="192" rotation="0"/>'
    '</out></sdk>'
)
DEVICE_NAME_XML = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<sdk guid="##GUID"><out method="GetDeviceName" result="kSuccess">'
    '<name value="BoxPlayer"/></out></sdk>'
)
ETH0_XML = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<sdk guid="##GUID"><out method="GetEth0Info" result="kSuccess">'
    '<mac addr="48:FC:7C:10:00:D5"/></out></sdk>'
)
TIME_XML = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<sdk guid="##GUID"><out method="GetTimeInfo" result="kSuccess">'
    '<timezone value="(UTC+08:00)Beijing,Chongqing,HongKong,Urumchi"/>'
    '<summer enable="false"/><sync value="none"/>'
    '<time value="2026-12-24 14:13:08"/><server list=""/></out></sdk>'
)


def _out_xml(method, result="kSuccess", body=""):
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<sdk guid="##GUID"><out method="{method}" result="{result}">'
        f'{body}</out></sdk>'
    )


def test_parse_device_info_name_eth0_and_time_responses():
    info, error = linux_sdk1.parse_device_info_response(DEVICE_INFO_XML)
    assert error == ""
    assert info["device_id"] == "C08L-00-A0920"
    assert info["device_name"] == "BoxPlayer"
    assert info["model"] == "C08L"
    assert info["main_version"] == "7.11.65.1"
    assert info["screen_width"] == "1024" and info["screen_height"] == "192"

    assert linux_sdk1.parse_device_name_response(DEVICE_NAME_XML) == ("BoxPlayer", "")
    assert linux_sdk1.parse_eth0_info_response(ETH0_XML) == (
        {"mac_address": "48:FC:7C:10:00:D5"}, "")
    time_info, error = linux_sdk1.parse_time_info_response(TIME_XML)
    assert error == ""
    assert time_info["time"] == "2026-12-24 14:13:08"
    assert time_info["timezone"].startswith("(UTC+08:00)")
    assert time_info["sync"] == "none"

    unsupported = _out_xml("GetDeviceInfo", "kUnsupportMethod")
    assert linux_sdk1.parse_device_info_response(unsupported)[1].find("kUnsupportMethod") >= 0
    assert linux_sdk1.parse_device_name_response("not xml")[0] == ""
    assert linux_sdk1.parse_eth0_info_response(_out_xml("GetEth0Info"))[1] != ""
    assert linux_sdk1.parse_time_info_response(_out_xml("GetTimeInfo"))[1] != ""


def test_query_device_basics_reads_all_fields_in_one_connection():
    def resolver(request):
        if 'method="GetDeviceInfo"' in request:
            return DEVICE_INFO_XML
        if 'method="GetEth0Info"' in request:
            return ETH0_XML
        if 'method="GetDeviceName"' in request:
            return DEVICE_NAME_XML
        return _out_xml("Unknown")

    with FakeLinuxSdk1Device(reply_resolver=resolver) as server:
        info = linux_sdk1.query_device_basics(
            "127.0.0.1", port=server.port, connect_timeout=2.0,
            recv_timeout=2.0, attempts=1)
    assert server.connections == 1
    assert len(server.requests) == 3
    assert info["device_name"] == "BoxPlayer"
    assert info["main_version"] == "7.11.65.1"
    assert info["mac_address"] == "48:FC:7C:10:00:D5"


def test_query_device_basics_tolerates_partial_method_failures_and_returns_none():
    def resolver(request):
        if 'method="GetDeviceInfo"' in request:
            return DEVICE_INFO_XML
        if 'method="GetEth0Info"' in request:
            return _out_xml("GetEth0Info", "kUnsupportMethod")
        return _out_xml("GetDeviceName", "kUnsupportMethod")

    with FakeLinuxSdk1Device(reply_resolver=resolver) as server:
        info = linux_sdk1.query_device_basics(
            "127.0.0.1", port=server.port, connect_timeout=2.0,
            recv_timeout=2.0, attempts=1)
    assert info["device_name"] == "BoxPlayer"      # 回退 GetDeviceInfo 的 device.name
    assert info["main_version"] == "7.11.65.1"
    assert "mac_address" not in info

    with FakeLinuxSdk1Device(reply_resolver=lambda _r: _out_xml(
            "GetDeviceInfo", "kUnsupportMethod")) as server:
        info = linux_sdk1.query_device_basics(
            "127.0.0.1", port=server.port, connect_timeout=2.0,
            recv_timeout=2.0, attempts=1)
    assert info is None

    def name_only(request):
        if 'method="GetDeviceInfo"' in request:
            return _out_xml("GetDeviceInfo", "kUnsupportMethod")
        if 'method="GetDeviceName"' in request:
            return DEVICE_NAME_XML
        return ETH0_XML

    with FakeLinuxSdk1Device(reply_resolver=name_only) as server:
        info = linux_sdk1.query_device_basics(
            "127.0.0.1", port=server.port, connect_timeout=2.0,
            recv_timeout=2.0, attempts=1)
    assert info == {"device_name": "BoxPlayer",
                    "mac_address": "48:FC:7C:10:00:D5"}


def test_build_time_set_params_escapes_and_validates():
    params = linux_sdk1.build_time_set_params(
        "(UTC+08:00)Beijing & Chongqing", "2026-12-24 14:13:08",
        summer=False, sync="none", server_list="ntp.huidu.cn")
    assert "&amp;" in params and "Beijing & Chongqing" not in params
    root = ET.fromstring(f"<in>{params}</in>")
    assert root.find("timezone").get("value") == "(UTC+08:00)Beijing & Chongqing"
    assert root.find("sync").get("value") == "none"
    assert root.find("summer").get("enable") == "false"
    with pytest.raises(ValueError):
        linux_sdk1.build_time_set_params("", "2026-12-24 14:13:08")


def test_get_and_set_time_info_roundtrip():
    seen = []

    def resolver(request):
        seen.append(request)
        if 'method="GetTimeInfo"' in request:
            return TIME_XML
        if 'method="SetTimeInfo"' in request:
            return _out_xml("SetTimeInfo")
        return _out_xml("Unknown")

    with FakeLinuxSdk1Device(reply_resolver=resolver) as server:
        info, error = linux_sdk1.get_time_info(
            "127.0.0.1", port=server.port, connect_timeout=2.0,
            recv_timeout=2.0, attempts=1)
        ok, message = linux_sdk1.set_time_info(
            "127.0.0.1", info["timezone"], "2026-12-24 14:20:00",
            port=server.port, connect_timeout=2.0, recv_timeout=2.0, attempts=1)
    assert error == "" and info["time"] == "2026-12-24 14:13:08"
    assert ok is True and message == "kSuccess"
    assert any('value="2026-12-24 14:20:00"' in req for req in seen)


def test_media_file_params_escape_and_validate():
    params = linux_sdk1.build_media_files_params([{
        "remote": "http://192.168.1.10/a.png?x=1&y=2",
        "name": "a.png", "md5": "0" * 32, "size": 123, "type": "image",
    }])
    assert "&amp;y=2" in params
    root = ET.fromstring(params)
    file_node = root.find("file")
    assert file_node.get("name") == "a.png"
    assert file_node.get("remote") == "http://192.168.1.10/a.png?x=1&y=2"
    with pytest.raises(ValueError):
        linux_sdk1.build_media_files_params([{"name": "a.png"}])
    with pytest.raises(ValueError):
        linux_sdk1.build_delete_files_params([])


def test_parse_media_responses_including_delayed_and_failure():
    result, failed, error = linux_sdk1.parse_add_files_response(
        _out_xml("AddFiles", "kSuccess", "<files/>"))
    assert (result, failed, error) == ("kSuccess", [], "")

    result, failed, error = linux_sdk1.parse_add_files_response(
        _out_xml("AddFiles", "kDownloadFileFailed",
                 f'<files><file md5="{"a" * 32}" code="kDownloadFileFailed"/></files>'))
    assert result == "kDownloadFileFailed"
    assert failed == [{"md5": "a" * 32, "code": "kDownloadFileFailed"}]

    delayed = ('<sdk guid="##GUID"><out method="AddFiles">'
               '<files/></out></sdk>')
    result, failed, error = linux_sdk1.parse_add_files_response(delayed)
    assert (result, failed, error) == ("", [], "")

    files, error = linux_sdk1.parse_get_files_response(
        _out_xml("GetFiles", "kSuccess",
                 '<files><file name="a.png" md5="abc" size="10" existSize="8" type="image"/></files>'))
    assert error == ""
    assert files == [{"name": "a.png", "md5": "abc", "size": "10",
                      "existSize": "8", "type": "image"}]
    assert "kUnsupportMethod" in linux_sdk1.parse_get_files_response(
        _out_xml("GetFiles", "kUnsupportMethod"))[1]

    result, items, error = linux_sdk1.parse_delete_files_response(
        _out_xml("DeleteFiles", "kSuccess",
                 '<files><file name="a.png" result="kSuccess"/>'
                 '<file name="b.png" result="kFileNotFound"/></files>'))
    assert error == "" and result == "kSuccess"
    assert len(items) == 2 and items[1]["result"] == "kFileNotFound"


def test_add_files_and_wait_roundtrip_and_unsupported():
    def resolver(request):
        if 'method="AddFiles"' in request:
            return _out_xml("AddFiles", "kSuccess", "<files/>")
        return _out_xml("Unknown")

    with FakeLinuxSdk1Device(reply_resolver=resolver) as server:
        outcome = linux_sdk1.add_files(
            "127.0.0.1",
            [{"remote": "http://192.168.1.10/a.png", "name": "a.png",
              "md5": "0" * 32, "size": 10, "type": "image"}],
            port=server.port, connect_timeout=2.0, recv_timeout=2.0, attempts=1)
    assert outcome.result == "kSuccess" and outcome.pending is False
    assert outcome.error == ""
    assert any('module="Media File"' in req for req in server.requests)

    with FakeLinuxSdk1Device(reply_resolver=lambda _r: _out_xml(
            "AddFiles", "kUnsupportMethod")) as server:
        outcome = linux_sdk1.add_files_and_wait(
            "127.0.0.1",
            [{"remote": "http://192.168.1.10/a.png", "md5": "0" * 32,
              "size": 10, "type": "image"}],
            port=server.port, connect_timeout=2.0, recv_timeout=2.0, attempts=1)
    assert outcome.result == "kUnsupportMethod"
    assert outcome.pending is False
    assert "kUnsupportMethod" in outcome.error


def test_delete_files_roundtrip_reports_item_failure():
    def resolver(request):
        if 'method="DeleteFiles"' in request:
            return _out_xml(
                "DeleteFiles", "kSuccess",
                '<files><file name="a.png" result="kFileNotFound"/></files>')
        return _out_xml("Unknown")

    with FakeLinuxSdk1Device(reply_resolver=resolver) as server:
        ok, failed, error = linux_sdk1.delete_files(
            "127.0.0.1", ["a.png"], port=server.port,
            connect_timeout=2.0, recv_timeout=2.0, attempts=1)
    assert ok is False
    assert failed == [{"name": "a.png", "result": "kFileNotFound"}]
    assert error == ""


def test_add_files_and_wait_polls_get_files_for_delayed_response(monkeypatch):
    calls = {"n": 0}
    expected = "b" * 32

    def fake_get_files(_host, **_kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return [], ""
        return [{"name": "b.png", "md5": expected, "size": "12",
                 "existSize": "12", "type": "image"}], ""

    monkeypatch.setattr(linux_sdk1, "get_files", fake_get_files)
    monkeypatch.setattr(linux_sdk1, "add_files", lambda *_a, **_k:
                        linux_sdk1.MediaFilesAddResult(result="", pending=True))
    outcome = linux_sdk1.add_files_and_wait(
        "127.0.0.1",
        [{"remote": "http://x/b.png", "md5": expected, "size": 12, "type": "image"}],
        timeout=1.0, interval=0)
    assert outcome.result == "kSuccess" and outcome.pending is False
    assert calls["n"] == 2

    # 一直未完成 → 超时报错，不误判成功
    monkeypatch.setattr(linux_sdk1, "get_files", lambda _h, **_k: ([], ""))
    outcome = linux_sdk1.add_files_and_wait(
        "127.0.0.1",
        [{"remote": "http://x/b.png", "md5": expected, "size": 12, "type": "image"}],
        timeout=0.0, interval=0)
    assert outcome.result != "kSuccess"
    assert outcome.error


def test_media_files_ready_requires_exact_size():
    assert linux_sdk1._media_files_ready(  # pylint: disable=protected-access
        [{"md5": "ABC", "size": "5", "existSize": "5"}], {"abc": 5}) is True
    assert linux_sdk1._media_files_ready(  # pylint: disable=protected-access
        [{"md5": "abc", "size": "5", "existSize": "4"}], {"abc": 5}) is False
    assert linux_sdk1._media_files_ready(  # pylint: disable=protected-access
        [], {"abc": 5}) is False

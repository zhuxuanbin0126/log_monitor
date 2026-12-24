"""Linux SDK 1.0 节目工程二进制更新协议离线单测（TCP 9527 假设备）。"""

import hashlib
import socket
import struct
import threading

import pytest

from service.protocol import linux_sdk1
from service.protocol import linux_sdk1_program as program


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _read_exact(conn, size):
    buf = b""
    while len(buf) < size:
        chunk = conn.recv(size - len(buf))
        if not chunk:
            raise EOFError
        buf += chunk
    return buf


class FakeProgramDevice:
    """回环假设备：实现节目更新全流程命令与状态应答。"""

    def __init__(self, *, files=None, incomplete=("", 0),
                 version=program.PROTOCOL_V1_9, admin_status=0,
                 accept_status=0, space_status=1, heartbeat_on=""):
        self.files = list(files or [])
        self.incomplete = incomplete
        self.version = int(version)
        self.admin_status = int(admin_status)
        self.accept_status = int(accept_status)
        self.space_status = int(space_status)
        self.heartbeat_on = heartbeat_on
        self._heartbeat_sent = False
        self.requests = []
        self.removed = []
        self.uploads = {}
        self.admin_values = []
        self.client_info = b""
        self.space_asked = None
        self.opened = []
        self.trans_end = False
        self.quit = False
        self.heartbeat_replies = 0
        self.errors = []
        self._current = None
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
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                conn.settimeout(2.0)
                self._handle_connection(conn)
            except EOFError:
                pass
            except Exception as exc:  # pylint: disable=broad-except
                self.errors.append(exc)
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def _send(self, conn, data):
        conn.sendall(data)

    def _maybe_heartbeat(self, conn, tag):
        if self.heartbeat_on == tag and not self._heartbeat_sent:
            self._heartbeat_sent = True
            self._send(conn, linux_sdk1.build_h4_frame(linux_sdk1.CMD_HEARTBEAT_ASK))

    def _handle_connection(self, conn):
        batches = None
        if self.files:
            joined = b"".join(name.encode("utf-8") + b"\x00" for name in self.files)
            batches = [joined]
        file_list_done = False
        while not self._stop:
            head = _read_exact(conn, 4)
            length, cmd = struct.unpack("<HH", head)
            payload = _read_exact(conn, length - 4) if length > 4 else b""
            self.requests.append(cmd)
            if cmd == linux_sdk1.CMD_VERSION_ASK:
                self._send(conn, linux_sdk1.build_h4_frame(
                    linux_sdk1.CMD_VERSION_ANSWER, struct.pack("<I", self.version)))
            elif cmd == program.CMD_TEST_ADMIN_MODE_ASK:
                self.admin_values.append(struct.unpack_from("<Q", payload, 0)[0])
                self._send(conn, linux_sdk1.build_h4_frame(
                    program.CMD_TEST_ADMIN_MODE_ANSWER,
                    struct.pack("<H", self.admin_status)))
            elif cmd == program.CMD_CLIENT_INFO_ASK:
                self.client_info = payload
                self._send(conn, linux_sdk1.build_h4_frame(
                    program.CMD_CLIENT_INFO_ANSWER, b"\x00\x00"))
            elif cmd == program.CMD_UPDATE_PROJECT_ASK:
                self._send(conn, linux_sdk1.build_h4_frame(
                    program.CMD_UPDATE_PROJECT_ANSWER,
                    struct.pack("<I", self.accept_status)))
            elif cmd == program.CMD_FREE_SPACE_ASK:
                self.space_asked = struct.unpack_from("<Q", payload, 0)[0]
                self._send(conn, linux_sdk1.build_h4_frame(
                    program.CMD_FREE_SPACE_ANSWER,
                    struct.pack("<I", self.space_status)))
            elif cmd == program.CMD_FILE_LIST_ASK:
                if not file_list_done and batches:
                    self._maybe_heartbeat(conn, "file_list")
                    self._send(conn, linux_sdk1.build_h4_frame(
                        program.CMD_FILE_LIST_ANSWER, batches.pop(0)))
                    if not batches:
                        file_list_done = True
                else:
                    self._send(conn, linux_sdk1.build_h4_frame(
                        program.CMD_FILE_LIST_ANSWER, b"\x00"))
            elif cmd == program.CMD_INCOMPLETE_FILE_ASK:
                name, seek = self.incomplete
                body = struct.pack("<Q", int(seek))
                body += (name.encode("utf-8") + b"\x00") if name else b"\x00"
                self._send(conn, linux_sdk1.build_h4_frame(
                    program.CMD_INCOMPLETE_FILE_ANSWER, body))
            elif cmd == program.CMD_REMOVE_FILE_LIST_ASK:
                count = len(payload) // 4
                nos = list(struct.unpack(f"<{count}I", payload[:count * 4]))
                self.removed.extend(nos)
                self._send(conn, linux_sdk1.build_h4_frame(
                    program.CMD_REMOVE_FILE_LIST_ANSWER, struct.pack("<I", 0)))
            elif cmd == program.CMD_OPEN_FILE_ASK:
                name = payload.split(b"\x00", 1)[0].decode("utf-8")
                self.opened.append(name)
                md5_part = name.split(".", 1)[0]
                seek = self.incomplete[1] if md5_part == self.incomplete[0] else 0
                self.uploads[name] = {"seek": seek, "data": bytearray()}
                self._current = name
                self._send(conn, linux_sdk1.build_h4_frame(
                    program.CMD_OPEN_FILE_ANSWER, struct.pack("<I", 0)))
            elif cmd == program.CMD_FILE_CONTENT_ASK:
                self.uploads[self._current]["data"].extend(payload)
                self._maybe_heartbeat(conn, "content")
                self._send(conn, linux_sdk1.build_h4_frame(
                    program.CMD_FILE_CONTENT_ANSWER, struct.pack("<I", 0)))
            elif cmd == program.CMD_CLOSE_FILE_ASK:
                self._send(conn, linux_sdk1.build_h4_frame(
                    program.CMD_CLOSE_FILE_ANSWER, struct.pack("<I", 0)))
            elif cmd == program.CMD_TRANS_END_ASK:
                self.trans_end = True
                self._send(conn, linux_sdk1.build_h4_frame(
                    program.CMD_RECV_END_ANSWER))
            elif cmd == program.CMD_UPDATE_PROJECT_QUIT:
                self.quit = True
                self._send(conn, linux_sdk1.build_h4_frame(
                    program.CMD_PROJECT_QUIT_ANSWER))
            elif cmd == linux_sdk1.CMD_HEARTBEAT_ANSWER:
                self.heartbeat_replies += 1
            else:
                raise AssertionError(f"unexpected cmd 0x{cmd:04x}")


def _tmp_file(tmp_path, name, data):
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def test_session_full_update_handshake_and_file_transfer(tmp_path):
    asset_data = b"png-asset-data" * 100
    asset_md5 = _md5(asset_data)
    boo_data = b"<Node/>"
    boo_md5 = _md5(boo_data)
    files = [
        program.ProgramFile(f"{asset_md5}.png", _tmp_file(tmp_path, "asset.bin", asset_data),
                            asset_md5, len(asset_data)),
        program.ProgramFile(f"{boo_md5}.boo", _tmp_file(tmp_path, "boo.bin", boo_data),
                            boo_md5, len(boo_data)),
    ]
    old_md5 = "a" * 32
    with FakeProgramDevice(files=[old_md5, "Box"], heartbeat_on="content") as server:
        with program.LinuxProgramSession(
                "127.0.0.1", port=server.port, connect_timeout=2.0,
                recv_timeout=2.0) as session:
            session.connect()
            summary = session.update_project(files)
    assert not server.errors
    assert server.admin_values == [program.ADMIN_MODE_UPDATE_PROGRAM]
    assert b"0,0," in server.client_info
    assert server.space_asked == len(asset_data) + len(boo_data)
    assert server.removed == [0]                      # 只删旧节目 md5，不删 Box
    assert server.opened == [f"{asset_md5}.png", f"{boo_md5}.boo"]
    assert bytes(server.uploads[f"{asset_md5}.png"]["data"]) == asset_data
    assert bytes(server.uploads[f"{boo_md5}.boo"]["data"]) == boo_data
    assert server.trans_end and server.quit
    assert server.heartbeat_replies >= 1
    assert summary["removed"] == 1
    assert summary["uploaded"] == [f"{asset_md5}.png", f"{boo_md5}.boo"]
    assert summary["uploaded_bytes"] == len(asset_data) + len(boo_data)


def test_session_resumes_incomplete_file_first(tmp_path):
    asset_data = b"0123456789" * 20
    asset_md5 = _md5(asset_data)
    boo_data = b"boo"
    boo_md5 = _md5(boo_data)
    files = [
        program.ProgramFile(f"{boo_md5}.boo", _tmp_file(tmp_path, "boo.bin", boo_data),
                            boo_md5, len(boo_data)),
        program.ProgramFile(f"{asset_md5}.png", _tmp_file(tmp_path, "a.bin", asset_data),
                            asset_md5, len(asset_data)),
    ]
    with FakeProgramDevice(files=[asset_md5], incomplete=(asset_md5, 7)) as server:
        with program.LinuxProgramSession(
                "127.0.0.1", port=server.port, connect_timeout=2.0,
                recv_timeout=2.0) as session:
            session.connect()
            summary = session.update_project(files)
    assert not server.errors
    assert server.removed == []                       # 未完成文件不能进删除列表
    assert server.opened[0] == f"{asset_md5}.png"     # 未完成文件优先续传
    assert server.uploads[f"{asset_md5}.png"]["seek"] == 7
    assert bytes(server.uploads[f"{asset_md5}.png"]["data"]) == asset_data[7:]
    assert bytes(server.uploads[f"{boo_md5}.boo"]["data"]) == boo_data
    assert summary["resumed"] == asset_md5


def test_session_reports_busy_and_no_space(tmp_path):
    data = b"x"
    md5 = _md5(data)
    files = [program.ProgramFile(f"{md5}.bin", _tmp_file(tmp_path, "x.bin", data),
                                 md5, len(data))]
    with FakeProgramDevice(accept_status=1) as server:
        with pytest.raises(program.LinuxProgramError) as err:
            with program.LinuxProgramSession(
                    "127.0.0.1", port=server.port, connect_timeout=2.0,
                    recv_timeout=2.0) as session:
                session.connect()
                session.update_project(files)
        assert err.value.stage == "进入节目更新"
        assert "status=1" in err.value.message

    with FakeProgramDevice(space_status=0) as server:
        with pytest.raises(program.LinuxProgramError) as err:
            with program.LinuxProgramSession(
                    "127.0.0.1", port=server.port, connect_timeout=2.0,
                    recv_timeout=2.0) as session:
                session.connect()
                session.update_project(files)
        assert err.value.stage == "空间检查"


def test_session_rejects_admin_mode_denied(tmp_path):
    data = b"x"
    md5 = _md5(data)
    files = [program.ProgramFile(f"{md5}.bin", _tmp_file(tmp_path, "x.bin", data),
                                 md5, len(data))]
    with FakeProgramDevice(admin_status=3) as server:
        with pytest.raises(program.LinuxProgramError) as err:
            with program.LinuxProgramSession(
                    "127.0.0.1", port=server.port, connect_timeout=2.0,
                    recv_timeout=2.0) as session:
                session.connect()
        assert err.value.stage == "管理员模式"


def test_probe_protocol_roundtrip_and_unreachable():
    with FakeProgramDevice() as server:
        assert linux_sdk1.probe_protocol(
            "127.0.0.1", port=server.port, connect_timeout=2.0,
            recv_timeout=2.0) is True
    assert linux_sdk1.probe_protocol(
        "127.0.0.1", port=1, connect_timeout=0.2, recv_timeout=0.2) is False

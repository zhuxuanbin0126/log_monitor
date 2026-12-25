"""PlayTask 协议会话（service/protocol/playtask.py）离线回环测试。

用本机回环「脚本化假设备」严格按抓包帧序应答（握手 → ask → 上传会话 → 最终回复），
不触网、不依赖真机。
"""

import hashlib
import json
import socket
import struct
import threading
import time

from service.protocol import playtask as pt


# ---------------------------------------------------------------- 假设备

def _frame(mtype, body=b""):
    return struct.pack("<HH", 4 + len(body), mtype) + body


def _json_frame(obj):
    body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return struct.pack("<HHHHHH", 12 + len(body), pt.FT_JSON_RESP, len(body), 0, 0, 0) + body


def _recv_exact(conn, size):
    buf = b""
    while len(buf) < size:
        chunk = conn.recv(size - len(buf))
        if not chunk:
            return buf
        buf += chunk
    return buf


class FakeDevice:
    """脚本化假设备：记录收到的帧与文件内容，按配置回复。"""

    def __init__(self, *, accepted="kTaskAccepted", ack_offset=0, head_status=0,
                 send_files=None, send_heartbeat=True, final_result="kSuccess"):
        self.accepted = accepted
        self.ack_offset = ack_offset
        self.head_status = head_status
        self.send_files = send_files
        self.send_heartbeat = send_heartbeat
        self.final_result = final_result
        self.received_json = []
        self.files = {}
        self.upload_begins = []
        self.json_frame_counts = []
        self.heartbeat_replies = 0
        self.error = None
        self.port = 0
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(1)
        self._thread.start()
        self._ready.set()
        return self

    def join(self):
        self._thread.join(5.0)
        self._sock.close()

    def _read_frame(self, conn):
        head = _recv_exact(conn, 4)
        if len(head) < 4:
            return None, b"", b""
        frame_len, mtype = struct.unpack("<HH", head)
        rest = _recv_exact(conn, frame_len - 4)
        if len(rest) < frame_len - 4:
            return None, b"", b""
        header_size = 12 if mtype in (pt.FT_JSON_REQ, pt.FT_JSON_RESP) else 4
        header = head + rest[:header_size - 4]
        body = rest[header_size - 4:]
        return mtype, header, body

    def _read_json_message(self, conn):
        parts = {}
        total = 0
        count = 0
        while True:
            mtype, header, body = self._read_frame(conn)
            if mtype != pt.FT_JSON_REQ:
                raise AssertionError(f"期望 JSON 请求帧，实际 0x{mtype:04X}")
            total = struct.unpack_from("<H", header, 4)[0]
            offset = struct.unpack_from("<H", header, 8)[0]
            parts[offset] = body
            count += 1
            if sum(len(v) for v in parts.values()) >= total:
                break
        self.json_frame_counts.append(count)
        raw = b"".join(parts[k] for k in sorted(parts))[:total]
        obj = json.loads(raw.decode("utf-8"))
        self.received_json.append(obj)
        return obj

    def _run(self):
        try:
            conn, _ = self._sock.accept()
            conn.settimeout(5.0)
            mtype, _header, _body = self._read_frame(conn)
            assert mtype == pt.FT_HELLO_REQ, f"期望握手 0x2101，实际 0x{mtype:04X}"
            conn.sendall(struct.pack("<HHHH", 8, pt.FT_HELLO_RESP, 5, 1))

            ask = self._read_json_message(conn)
            assert ask.get("module") == "PlayTask", ask
            conn.sendall(_json_frame({"module": "PlayTask",
                                      "reply": {"result": self.accepted},
                                      "uuid": ask.get("uuid", ""), "version": 7}))
            if self.accepted != "kTaskAccepted":
                return

            files = self.send_files or []
            if files:
                mtype, _h, body = self._read_frame(conn)
                assert mtype == pt.FT_UPLOAD_BEGIN, f"期望 0x80fc，实际 0x{mtype:04X}"
                file_count, total_size = struct.unpack_from("<HQ", body, 0)
                self.upload_begins.append((file_count, total_size))
                conn.sendall(_frame(pt.FT_UPLOAD_BEGIN_ACK, struct.pack("<H", 0)))
                for _ in range(file_count):
                    self._handle_one_file(conn)
                # 心跳应答是异步的，可能晚于文件 EOF 才到达，跳过后再等 0x80fe
                mtype, _h, _body = self._read_frame(conn)
                while mtype == pt.FT_HEARTBEAT_REPLY:
                    self.heartbeat_replies += 1
                    mtype, _h, _body = self._read_frame(conn)
                assert mtype == pt.FT_UPLOAD_END, f"期望 0x80fe，实际 0x{mtype:04X}"
                conn.sendall(_frame(pt.FT_SESSION_END, struct.pack("<H", 0)))
            # 进度上报与最终业务回复共用 0x2104：先发一条 Task report 验证客户端能跳过
            conn.sendall(_json_frame({"module": "Task",
                                      "report": {"state": 200, "progress": 100,
                                                 "taskType": "UpdatePlayTask"},
                                      "uuid": ask.get("uuid", "")}))
            conn.sendall(_json_frame({"module": "PlayTask",
                                      "reply": {"result": self.final_result},
                                      "uuid": ask.get("uuid", ""), "version": 7}))
        except Exception as exc:  # pylint: disable=broad-except
            self.error = exc
        finally:
            try:
                conn.close()
            except Exception:  # pylint: disable=broad-except
                pass

    def _handle_one_file(self, conn):
        mtype, _h, body = self._read_frame(conn)
        assert mtype == pt.FT_FILE_HEAD, f"期望 0x8001，实际 0x{mtype:04X}"
        md5_raw, rest = body.split(b"\x00", 1)
        size, _ftype = struct.unpack_from("<QH", rest, 0)
        name = rest[10:].split(b"\x00", 1)[0].decode("utf-8")
        conn.sendall(_frame(pt.FT_FILE_HEAD_ACK,
                            struct.pack("<HQ", self.head_status, self.ack_offset)))
        if self.head_status:
            return
        data = bytearray()
        offset = self.ack_offset
        sent_heartbeat = False
        while True:
            mtype, _h, body = self._read_frame(conn)
            if mtype == pt.FT_HEARTBEAT_REPLY:
                self.heartbeat_replies += 1
                continue
            if mtype == pt.FT_FILE_DATA:
                data += body
                if self.send_heartbeat and not sent_heartbeat and offset < size:
                    conn.sendall(_frame(pt.FT_HEARTBEAT))
                    sent_heartbeat = True
                continue
            if mtype == pt.FT_FILE_EOF:
                break
        conn.sendall(_frame(pt.FT_FILE_DONE))
        payload = bytes(data)
        self.files[name] = {
            "name": name, "md5": md5_raw.decode(), "size": size,
            "data_md5": hashlib.md5(payload).hexdigest() if payload else "",
            "length": len(payload),
        }


def _play_task(pad=0):
    task = {
        "clearOld": True, "name": "测试任务", "uuid": "{task-uuid}",
        "version": "1", "screenSize": {"width": 100, "height": 100},
        "displayOptions": {"rotation": 0, "enableStretch": False},
        "timestamp": 0, "programs": [], "files": [],
    }
    if pad:
        task["extraData"] = {"pad": "x" * pad}
    return task


def _file_payload(size=20000):
    blob = bytes((i * 31 + 7) % 256 for i in range(size))
    return blob, hashlib.md5(blob).hexdigest()


def _make_file(tmp_path, size=20000):
    blob, md5 = _file_payload(size)
    path = tmp_path / "demo.bin"
    path.write_bytes(blob)
    return pt.PlayTaskFile(local_path=str(path), name="demo.bin", md5=md5,
                           size=len(blob), file_type="Other"), blob, md5


# ---------------------------------------------------------------- 用例

def test_send_play_task_fragments_and_uploads_file(tmp_path):
    upload, blob, md5 = _make_file(tmp_path)
    device = FakeDevice(send_files=[upload]).start()

    result = pt.send_play_task("127.0.0.1", _play_task(pad=9000), [upload],
                               port=device.port, timeout=5.0, final_timeout=5.0)
    device.join()

    assert device.error is None, device.error
    assert result.ok is True
    assert result.accepted is True
    assert result.final_result == "kSuccess"
    assert result.uploaded_bytes == len(blob)
    assert result.progress_reports and result.progress_reports[-1]["state"] == 200
    # >8184 字节必须分片
    assert device.json_frame_counts[0] >= 2
    assert device.received_json[0]["ask"]["fileSource"] == 2
    assert device.upload_begins == [(1, len(blob))]
    got = device.files["demo.bin"]
    assert got["md5"] == md5
    assert got["data_md5"] == md5
    assert got["length"] == len(blob)
    # 传输期间收到心跳并回复 0x0060
    assert device.heartbeat_replies >= 1


def test_send_play_task_without_files_skips_upload_session():
    device = FakeDevice(send_files=[]).start()
    result = pt.send_play_task("127.0.0.1", _play_task(), [],
                               port=device.port, timeout=5.0, final_timeout=5.0)
    device.join()

    assert device.error is None, device.error
    assert result.ok is True
    assert device.upload_begins == []


def test_send_play_task_rejected_reports_stage():
    device = FakeDevice(accepted="kInvalidParams", send_files=[]).start()
    result = pt.send_play_task("127.0.0.1", _play_task(), [],
                               port=device.port, timeout=5.0, final_timeout=5.0)
    device.join()

    assert result.ok is False
    assert result.accepted is False
    assert result.stage == "下发节目结构"
    assert "kInvalidParams" in result.error


def test_send_play_task_skips_existing_file_and_still_waits_done(tmp_path):
    upload, _blob, _md5 = _make_file(tmp_path)
    device = FakeDevice(send_files=[upload], ack_offset=upload.size).start()
    result = pt.send_play_task("127.0.0.1", _play_task(), [upload],
                               port=device.port, timeout=5.0, final_timeout=5.0)
    device.join()

    assert device.error is None, device.error
    assert result.ok is True
    assert result.uploaded_bytes == 0
    assert device.files["demo.bin"]["length"] == 0


def test_send_play_task_file_head_error_keeps_code(tmp_path):
    upload, _blob, _md5 = _make_file(tmp_path)
    device = FakeDevice(send_files=[upload], head_status=9).start()
    result = pt.send_play_task("127.0.0.1", _play_task(), [upload],
                               port=device.port, timeout=5.0, final_timeout=5.0)
    device.join()

    assert result.ok is False
    assert result.stage == "传输文件头"
    assert result.error_code == 9
    assert "存储空间不足" in result.error


def test_connect_failure_reports_stage():
    try:
        pt.send_play_task("127.0.0.1", _play_task(), [], port=1, timeout=0.5,
                          connect_timeout=0.3, final_timeout=0.5)
    except pt.PlayTaskError as exc:
        assert exc.stage == "连接设备"
    else:
        raise AssertionError("连接失败应抛 PlayTaskError")

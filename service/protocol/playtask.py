#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""MagicPlayer PlayTask 节目下发会话（Socket 双向帧协议）。

流程与抓包/参考实现一致::

    0x2101 握手(version=0, flags=1)        → 0x2102 握手应答(协商版本)
    0x2103 PlayTask ask                    → 0x2104 {"result":"kTaskAccepted"}
    [有素材] 0x80fc 上传开始(count,total,UUID) → 0x80fd
      每个文件严格串行：
        0x8001 文件头(md5,size,fileType,name) → 0x8002(结果码, u64 已收偏移)
        0x8003 数据块(8192B/帧) ×N
        0x8005 本文件发完                     → 0x8006 文件接收完成
    0x80fe 上传会话结束（独占 TCP 段）       → 0x80ff → 0x2104 最终业务回复
    [无素材] 不发 0x80fc（file_count=0 会被设备直接 FIN），直接等最终回复。

设备在传输期间可能随时发 0x005F 心跳，必须逐条回 0x0060；否则设备判定失联
并断连。JSON 帧（0x2103/0x2104）单帧载荷上限 8184 字节，超过必须分片。
"""

from __future__ import annotations

import json
import os
import select
import socket
import struct
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Deque, Dict, List, Optional, Tuple

from config import (
    PROTOCOL_CONNECT_TIMEOUT, PROTOCOL_PLAYTASK_FINAL_TIMEOUT,
    PROTOCOL_PLAYTASK_HELLO_TIMEOUT, PROTOCOL_PLAYTASK_TIMEOUT, PROTOCOL_PORT,
)
from service.logging_service import get_logger

from .client import host_lock
from .envelope import DEFAULT_VERSION, build_envelope
from .frame import ERROR_CODES

logger = get_logger(__name__)

# ── 帧类型 ──
FT_HELLO_REQ = 0x2101
FT_HELLO_RESP = 0x2102
FT_JSON_REQ = 0x2103
FT_JSON_RESP = 0x2104
FT_ERROR_ANSWER = 0x2000
FT_HEARTBEAT = 0x005F
FT_HEARTBEAT_REPLY = 0x0060
FT_UPLOAD_BEGIN = 0x80FC
FT_UPLOAD_BEGIN_ACK = 0x80FD
FT_FILE_HEAD = 0x8001
FT_FILE_HEAD_ACK = 0x8002
FT_FILE_DATA = 0x8003
FT_FILE_EOF = 0x8005
FT_FILE_DONE = 0x8006
FT_UPLOAD_END = 0x80FE
FT_SESSION_END = 0x80FF

_HEADER_SIZES: Dict[int, int] = {
    FT_HELLO_REQ: 4,
    FT_HELLO_RESP: 4,
    FT_JSON_REQ: 12,
    FT_JSON_RESP: 12,
    FT_ERROR_ANSWER: 4,
    FT_HEARTBEAT: 4,
    FT_HEARTBEAT_REPLY: 4,
    FT_UPLOAD_BEGIN: 4,
    FT_UPLOAD_BEGIN_ACK: 4,
    FT_FILE_HEAD: 4,
    FT_FILE_HEAD_ACK: 4,
    FT_FILE_DATA: 4,
    FT_FILE_EOF: 4,
    FT_FILE_DONE: 4,
    FT_UPLOAD_END: 4,
    FT_SESSION_END: 4,
}

MAX_JSON_BODY = 8184
"""JSON 单帧载荷上限（设备 MAX_TCP_PACKET 8196 − 12 字节帧头）"""

UPLOAD_CHUNK = 8192
"""文件数据块单帧大小（末帧取余）"""

BEGIN_TRANSFER_GUARD_SECONDS = 0.15
"""kTaskAccepted 后到 0x80fc 之间的短等待（秒）。

设备在受理后会立刻下发一条 Task 进度上报（state=100，0x2104 JSON），与
紧随其后的 0x80fd 共用 socket 写缓冲；A6L 实测两者几乎同时写会触发设备侧
``IllegalArgumentException: Bad position 170/6`` 并断开连接。留出极短窗口
让上报帧写完即可，不影响协议语义。
"""

FILE_SOURCE_SOCKET = 2
"""PlayTaskAsk.fileSource：2 = 通过 socket 传输素材"""

FILE_TYPE_CODE: Dict[str, int] = {
    "Image": 1,
    "Video": 2,
    "Music": 3,
    "Other": 4,
    "Font": 5,
}
"""节目资源文件类型（写入 0x8001 文件头的 u16 编码）"""

# 0x2000 / 0x8002 / 0x80fd / 0x80ff 设备错误码释义（来自设备端 C2026f 等源码）
_FILE_ERROR_HINTS: Dict[int, str] = {
    2: "会话或文件状态错误（会话未开始、文件未打开或重复开始）",
    7: "帧长度或参数不足",
    8: "开始传输参数非法（文件数≤0 或会话标识为空）",
    9: "设备存储空间不足",
    10: "设备落盘准备失败",
    11: "设备写文件 IO 错误",
    15: "设备落盘异常",
    19: "会话结束时文件数不齐（缺失文件）",
}


def describe_error_code(code: int) -> str:
    """设备数值错误码 → 可读文案（保留原始码值）。"""
    hint = _FILE_ERROR_HINTS.get(int(code))
    if hint:
        return f"设备错误码 {int(code)}（{hint}）"
    name = ERROR_CODES.get(int(code))
    if name:
        return f"设备错误码 {int(code)}（{name}）"
    return f"设备错误码 {int(code)}（未收录，按设备原始码展示）"


class PlayTaskError(RuntimeError):
    """PlayTask 会话失败（带失败阶段，便于按阶段报错）。"""

    def __init__(self, stage: str, message: str, code: int = 0):
        super().__init__(f"{stage}失败: {message}")
        self.stage = stage
        self.message = message
        self.code = int(code)


class PlayTaskCancelled(Exception):
    """协作式取消：在文件/数据块边界检查并抛出，不强杀线程。"""


@dataclass
class PlayTaskFile:
    """待上传的节目素材文件。"""

    local_path: str
    name: str
    md5: str
    size: int
    file_type: str = "Other"

    @property
    def file_type_code(self) -> int:
        return FILE_TYPE_CODE.get(self.file_type, FILE_TYPE_CODE["Other"])


@dataclass
class PlayTaskResult:
    """一次 PlayTask 下发的结果。"""

    ok: bool = False
    accepted: bool = False
    final_result: str = ""
    error: str = ""
    stage: str = ""
    error_code: int = 0
    uploaded_bytes: int = 0
    progress_reports: List[dict] = field(default_factory=list)


ProgressCb = Callable[[str], None]


# ---------------------------------------------------------------- 帧构造

def _frame(mtype: int, body: bytes = b"") -> bytes:
    return struct.pack("<HH", 4 + len(body), mtype) + body


def build_hello(version: int = 0, flags: int = 1) -> bytes:
    """PC → 设备握手请求；设备回 0x2102（携带协商后的协议版本）。"""
    return _frame(FT_HELLO_REQ, struct.pack("<HH", version, flags))


def build_heartbeat_reply() -> bytes:
    """心跳应答 0x0060（收到 0x005F 必须立即回）。"""
    return _frame(FT_HEARTBEAT_REPLY)


def build_json_frames(message: dict, msg_type: int = FT_JSON_REQ,
                      max_body: int = MAX_JSON_BODY) -> List[bytes]:
    """一条 JSON 消息 → 1..N 个 0x2103 帧（超过 8184 自动分片）。"""
    body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body) <= max_body:
        chunks = [(0, body)]
    else:
        chunks = [(off, body[off:off + max_body]) for off in range(0, len(body), max_body)]
    return [
        struct.pack("<HHHHHH", 12 + len(chunk), msg_type, len(body), 0, offset, 0) + chunk
        for offset, chunk in chunks
    ]


def build_upload_begin(file_count: int, total_size: int,
                       session_id: Optional[str] = None) -> bytes:
    """0x80fc：文件数 + 总字节数 + 会话 UUID（花括号，NUL 结尾）。"""
    sid = session_id or "{" + str(uuid.uuid4()) + "}"
    return _frame(FT_UPLOAD_BEGIN,
                  struct.pack("<HQ", file_count, total_size) + sid.encode() + b"\x00")


def build_file_head(md5: str, size: int, file_type: str, name: str) -> bytes:
    """0x8001：md5\\0 + u64 size + u16 fileType + 文件名\\0。"""
    if file_type not in FILE_TYPE_CODE:
        raise ValueError(f"未知 fileType: {file_type!r}")
    body = (md5.encode() + b"\x00" + struct.pack("<QH", int(size), FILE_TYPE_CODE[file_type])
            + name.encode("utf-8") + b"\x00")
    return _frame(FT_FILE_HEAD, body)


def build_file_chunk(chunk: bytes) -> bytes:
    """0x8003：文件数据块（≤8192 字节）。"""
    return _frame(FT_FILE_DATA, chunk)


def build_file_eof() -> bytes:
    """0x8005：本文件数据发完（不发设备不收尾）。"""
    return _frame(FT_FILE_EOF)


def build_upload_end() -> bytes:
    """0x80fe：上传会话结束（与 0x80fc 配对，单独占一个 TCP 段）。"""
    return _frame(FT_UPLOAD_END)


def build_play_task_message(play_task: dict, *, version: int = DEFAULT_VERSION,
                            file_source: int = FILE_SOURCE_SOCKET,
                            report_progress: bool = True) -> dict:
    """构造 PlayTask 请求消息（信封与官方一致）。"""
    ask = {
        "playTask": play_task,
        "fileSource": int(file_source),
        "reportProgress": bool(report_progress),
    }
    return build_envelope("PlayTask", ask, tag="PlayTask", version=version)


# ---------------------------------------------------------------- 流式解析

class _StreamParser:
    """按帧类型取不同帧头长度切帧（0x2104 为 12 字节头，其余上传帧为 4 字节）。"""

    def __init__(self):
        self._buf = bytearray()

    def feed(self, data: bytes) -> None:
        self._buf += data

    def pop_frame(self) -> Optional[Tuple[int, bytes, bytes]]:
        """取出一个完整帧；缓存不足返回 None。"""
        buf = self._buf
        if len(buf) < 4:
            return None
        frame_len, mtype = struct.unpack_from("<HH", buf, 0)
        if frame_len < 4 or frame_len > 65535:
            raise PlayTaskError("解析设备回复", f"非法帧长度 {frame_len}（type=0x{mtype:04X}）")
        header_size = _HEADER_SIZES.get(mtype)
        if header_size is None:
            raise PlayTaskError("解析设备回复", f"未知帧类型 0x{mtype:04X}")
        if frame_len < header_size:
            raise PlayTaskError("解析设备回复", f"帧长 {frame_len} 小于帧头 {header_size}")
        if len(buf) < frame_len:
            return None
        header = bytes(buf[:header_size])
        body = bytes(buf[header_size:frame_len])
        del buf[:frame_len]
        return mtype, header, body


def _parse_status(body: bytes) -> Optional[int]:
    """0x80fd / 0x80ff 的 u16 状态码；帧体不足 2 字节返回 None。"""
    if len(body) < 2:
        return None
    return struct.unpack_from("<H", body, 0)[0]


def _parse_file_head_ack(body: bytes) -> Tuple[int, int]:
    """0x8002：u16 结果码 + u64 已接收偏移。"""
    if len(body) < 10:
        raise PlayTaskError("传输文件头",
                            f"设备 0x8002 帧长度不足（{len(body)} 字节 < 10）")
    status, offset = struct.unpack_from("<HQ", body, 0)
    return int(status), int(offset)


# ---------------------------------------------------------------- 会话

class PlayTaskSession:
    """到设备的长连接会话：握手 → 发请求 → 传文件 → 收最终业务结果。

    必须在 ``with`` 中使用：进入时获取该 host 的协议收发锁（与 Get/Set/ReadBack
    互斥，避免同一设备的并发协议请求互相打断），退出时关连接并释放锁。
    """

    def __init__(self, host: str, port: int = PROTOCOL_PORT,
                 timeout: float = PROTOCOL_PLAYTASK_TIMEOUT,
                 connect_timeout: float = PROTOCOL_CONNECT_TIMEOUT,
                 final_timeout: float = PROTOCOL_PLAYTASK_FINAL_TIMEOUT):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.connect_timeout = connect_timeout
        self.final_timeout = final_timeout
        self._sock: Optional[socket.socket] = None
        self._parser = _StreamParser()
        self._pending: Deque[Tuple[int, object]] = deque()
        self._json_parts: Dict[int, bytes] = {}
        self._version = DEFAULT_VERSION
        self._lock = None
        self.progress_reports: List[dict] = []
        self.report_sink: Optional[Callable[[dict], None]] = None
        self._emit: Optional[ProgressCb] = None

    # ── 上下文管理（host 串行锁） ──
    def __enter__(self) -> "PlayTaskSession":
        self._lock = host_lock(self.host)
        self._lock.acquire()
        return self

    def __exit__(self, *_exc) -> None:
        self.close()
        if self._lock is not None:
            self._lock.release()
            self._lock = None

    def close(self) -> None:
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    # ── 连接与握手 ──
    def connect(self, on_progress: Optional[ProgressCb] = None) -> None:
        if self._sock is not None:
            return
        self._emit = on_progress
        self._emit_text(f"连接 {self.host}:{self.port} ...")
        try:
            sock = socket.create_connection((self.host, self.port), timeout=self.connect_timeout)
        except OSError as exc:
            raise PlayTaskError("连接设备", f"无法连接 {self.host}:{self.port}（{exc}）") from exc
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.settimeout(self.timeout)
        self._sock = sock
        self._emit_text("握手 ...")
        try:
            sock.sendall(build_hello())
            mtype, body = self._wait(FT_HELLO_RESP, timeout=PROTOCOL_PLAYTASK_HELLO_TIMEOUT)
        except PlayTaskError:
            self.close()
            raise
        except OSError as exc:
            self.close()
            raise PlayTaskError("握手", f"发送握手失败（{exc}）") from exc
        if mtype == FT_HELLO_RESP and isinstance(body, bytes) and len(body) >= 2:
            self._version = int.from_bytes(body[:2], "little")
            self._emit_text(f"握手完成，协议版本 v{self._version}")
        else:
            # 兼容不回应 0x2102 的老设备：沿用默认版本继续
            logger.info("设备 %s 未回应 0x2101 握手，按默认版本 v%s 继续",
                        self.host, self._version)
            self._emit_text("设备未回应握手，按默认版本继续")

    # ── 收发核心 ──
    def _emit_text(self, text: str) -> None:
        if self._emit is not None:
            try:
                self._emit(text)
            except Exception:  # pylint: disable=broad-except
                pass

    def _note_report(self, report: dict) -> None:
        self.progress_reports.append(report)
        sink = self.report_sink
        if sink is not None:
            try:
                sink(report)
            except Exception:  # pylint: disable=broad-except
                pass
        state = report.get("state")
        progress = report.get("progress")
        if state is not None:
            self._emit_text(f"设备任务进度：state={state} progress={progress}")

    def _consume_json(self, header: bytes, body: bytes) -> Optional[dict]:
        """重组 0x2104 的 JSON 回复（12 字节头：总长 @4、分片偏移 @8）。"""
        total = struct.unpack_from("<H", header, 4)[0]
        offset = struct.unpack_from("<H", header, 8)[0]
        if offset == 0 and (total == 0 or total <= len(body)):
            payload = body[:total] if total else body
        else:
            self._json_parts[offset] = body
            received = sum(len(part) for part in self._json_parts.values())
            if total and received < total:
                return None
            payload = b"".join(self._json_parts[k] for k in sorted(self._json_parts))[:total or None]
            self._json_parts.clear()
        try:
            obj = json.loads(payload.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise PlayTaskError("解析设备回复", f"回复不是合法 JSON（{exc}）") from exc
        return obj if isinstance(obj, dict) else {"value": obj}

    def _handle_frame(self, mtype: int, header: bytes, body: bytes) -> None:
        if mtype == FT_HEARTBEAT:
            self._send_raw(build_heartbeat_reply())
            return
        if mtype == FT_ERROR_ANSWER:
            code = struct.unpack_from("<H", body, 0)[0] if len(body) >= 2 else 0
            raise PlayTaskError("设备返回协议错误", describe_error_code(code), code=code)
        if mtype == FT_JSON_RESP:
            obj = self._consume_json(header, body)
            if obj is None:
                return
            if "report" in obj and "reply" not in obj:
                report = obj.get("report")
                if isinstance(report, dict):
                    self._note_report(report)
                return
            self._pending.append((FT_JSON_RESP, obj))
            return
        self._pending.append((mtype, body))

    def _send_raw(self, data: bytes) -> None:
        sock = self._sock
        if sock is None:
            raise PlayTaskError("发送请求", "会话未连接")
        try:
            sock.sendall(data)
        except OSError as exc:
            raise PlayTaskError("发送请求", f"发送失败（{exc}）") from exc

    def _wait(self, *expect: int, timeout: Optional[float] = None,
              stage: str = "等待设备回复") -> Tuple[Optional[int], object]:
        """等待期望类型的帧；返回 ``(类型, 载荷)``，超时返回 ``(None, None)``。

        ``FT_JSON_RESP`` 的载荷是已解析的 dict，其余类型是 bytes。
        """
        sock = self._sock
        if sock is None:
            raise PlayTaskError(stage, "会话未连接")
        deadline = time.monotonic() + (timeout if timeout is not None else self.timeout)
        while True:
            for index, (mtype, payload) in enumerate(self._pending):
                if mtype in expect:
                    del self._pending[index]
                    return mtype, payload
            frame = self._parser.pop_frame()
            if frame is not None:
                self._handle_frame(*frame)
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, None
            sock.settimeout(remaining)
            try:
                data = sock.recv(65536)
            except socket.timeout:
                return None, None
            except OSError as exc:
                raise PlayTaskError(stage, f"读取设备回复失败（{exc}）") from exc
            if not data:
                raise PlayTaskError(stage, "设备关闭了连接")
            self._parser.feed(data)

    def _pump_nonblocking(self, stage: str = "上传素材") -> None:
        """发送数据块期间非阻塞收帧并立即应答心跳/错误帧。"""
        sock = self._sock
        if sock is None:
            raise PlayTaskError(stage, "会话未连接")
        while True:
            frame = self._parser.pop_frame()
            if frame is not None:
                self._handle_frame(*frame)
                continue
            try:
                ready, _, _ = select.select([sock], [], [], 0)
            except (OSError, ValueError) as exc:
                raise PlayTaskError(stage, f"检测设备连接失败（{exc}）") from exc
            if not ready:
                return
            try:
                data = sock.recv(65536)
            except OSError as exc:
                raise PlayTaskError(stage, f"读取设备数据失败（{exc}）") from exc
            if not data:
                raise PlayTaskError(stage, "设备关闭了连接")
            self._parser.feed(data)

    def _recv_reply(self, timeout: Optional[float] = None,
                    stage: str = "等待节目更新结果") -> dict:
        """读取一条业务回复（跳过并记录 Task 进度上报）。"""
        mtype, payload = self._wait(FT_JSON_RESP, timeout=timeout, stage=stage)
        if mtype is None:
            raise PlayTaskError(stage, f"等待 JSON 回复超时（{timeout or self.timeout:.0f}s）")
        reply = payload.get("reply", payload) if isinstance(payload, dict) else {}
        return reply if isinstance(reply, dict) else {}

    def send_json_request(self, message: dict) -> dict:
        """发送一条 JSON 请求并返回设备 reply。"""
        body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(body) > 0xFFFF:
            raise PlayTaskError("下发节目结构",
                                f"请求过长（载荷 {len(body)} 字节 > 65535），设备无法重组")
        frames = build_json_frames(message)
        if len(frames) > 1:
            self._emit_text(f"请求载荷 {len(body)} 字节，分 {len(frames)} 帧发送")
        self._send_raw(b"".join(frames))
        return self._recv_reply(timeout=self.timeout, stage="下发节目结构")

    # ── 节目下发主流程 ──
    def send_play_task(self, play_task: dict, files: List[PlayTaskFile],
                       on_progress: Optional[ProgressCb] = None,
                       cancel_event: Optional[threading.Event] = None,
                       chunk: int = UPLOAD_CHUNK) -> PlayTaskResult:
        """下发节目：PlayTask ask → 传素材 → 取最终回复。"""
        self._emit = on_progress or self._emit
        if self._sock is None:
            raise PlayTaskError("下发节目结构", "会话未连接")
        result = PlayTaskResult()
        try:
            self._send_play_task_inner(play_task, files, cancel_event, chunk, result)
        except PlayTaskError as exc:
            result.ok = False
            result.stage = exc.stage
            result.error = exc.message
            result.error_code = exc.code
        result.progress_reports = list(self.progress_reports)
        return result

    def _send_play_task_inner(self, play_task: dict, files: List[PlayTaskFile],
                              cancel_event: Optional[threading.Event],
                              chunk: int, result: PlayTaskResult) -> PlayTaskResult:
        message = build_play_task_message(play_task, version=self._version)
        message["version"] = self._version
        self._emit_text("发送更新节目请求 ...")
        reply = self.send_json_request(message)
        accepted = reply.get("result", "")
        if accepted != "kTaskAccepted":
            raise PlayTaskError("下发节目结构",
                                f"设备未受理任务：{accepted or '空'} {reply.get('errorMsg', '')}".strip())
        result.accepted = True
        self._emit_text("任务已受理（kTaskAccepted）")

        if not files:
            # 无素材：不发起上传会话（0x80fc(0,0) 会被设备直接 FIN）
            self._emit_text("无素材文件，等待任务完成 ...")
            final_reply = self._recv_reply(timeout=max(self.timeout, self.final_timeout),
                                           stage="等待节目更新结果")
            result.final_result = final_reply.get("result", "")
            result.ok = result.final_result == "kSuccess"
            if not result.ok:
                result.stage = "等待节目更新结果"
                result.error = (f"任务未成功：{result.final_result or '空'} "
                                f"{final_reply.get('errorMsg', '')}").strip()
            return result

        self._transfer_files(files, result, cancel_event, chunk)
        return result


    def _transfer_files(self, files: List[PlayTaskFile], result: PlayTaskResult,
                        cancel_event: Optional[threading.Event], chunk: int) -> None:
        total_size = sum(f.size for f in files)
        result.uploaded_bytes = 0
        # 等设备把 kTaskAccepted 后的 Task 进度上报写完（见 BEGIN_TRANSFER_GUARD_SECONDS）
        time.sleep(BEGIN_TRANSFER_GUARD_SECONDS)
        self._emit_text(f"开始传输 {len(files)} 个文件 / {total_size} 字节")
        self._send_raw(build_upload_begin(len(files), total_size))
        ack, body = self._wait(FT_UPLOAD_BEGIN_ACK, timeout=self.timeout, stage="开始传输")
        if ack is None:
            raise PlayTaskError("开始传输", "设备未确认传输开始（未收到 0x80fd）")
        status = _parse_status(body) if isinstance(body, bytes) else None
        if status:
            raise PlayTaskError("开始传输",
                                f"设备拒绝开始传输：{describe_error_code(status)}", code=status)

        for index, upload in enumerate(files, 1):
            self._check_cancel(cancel_event)
            self._upload_one(upload, index, len(files), result, cancel_event, chunk)

        self._send_raw(build_upload_end())
        self._emit_text("已通知设备传输结束，等待处理结果 ...")
        end_ack, end_body = self._wait(FT_SESSION_END, timeout=self.final_timeout, stage="结束传输")
        if end_ack is None:
            raise PlayTaskError("结束传输", "设备未给出传输会话结束（未收到 0x80ff）")
        end_status = _parse_status(end_body) if isinstance(end_body, bytes) else None
        if end_status:
            raise PlayTaskError("结束传输",
                                f"设备结束传输会话时报错：{describe_error_code(end_status)}",
                                code=end_status)
        final_reply = self._recv_reply(timeout=self.final_timeout, stage="等待节目更新结果")
        result.final_result = final_reply.get("result", "")
        result.ok = result.final_result == "kSuccess"
        if not result.ok:
            result.stage = "等待节目更新结果"
            result.error = (f"任务未成功：{result.final_result or '空'} "
                            f"{final_reply.get('errorMsg', '')}").strip()

    @staticmethod
    def _check_cancel(cancel_event: Optional[threading.Event]) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise PlayTaskCancelled("协议发送已取消")

    def _upload_one(self, upload: PlayTaskFile, index: int, total: int,
                    result: PlayTaskResult, cancel_event: Optional[threading.Event],
                    chunk: int) -> None:
        self._check_cancel(cancel_event)
        try:
            actual_size = os.path.getsize(upload.local_path)
        except OSError as exc:
            raise PlayTaskError("校验素材", f"读取本地素材失败：{exc}") from exc
        if actual_size != upload.size:
            raise PlayTaskError("校验素材",
                                f"{upload.name} 大小不一致：声明 {upload.size} 字节，实际 {actual_size} 字节")
        label = f"[{index}/{total}] {upload.name} ({upload.size} 字节)"
        self._emit_text(label)
        self._send_raw(build_file_head(upload.md5.lower(), upload.size, upload.file_type, upload.name))
        ack, body = self._wait(FT_FILE_HEAD_ACK, timeout=self.timeout, stage="传输文件头")
        if ack is None:
            raise PlayTaskError("传输文件头", f"设备未确认文件头（未收到 0x8002）：{upload.name}")
        status, offset = _parse_file_head_ack(body if isinstance(body, bytes) else b"")
        if status:
            raise PlayTaskError("传输文件头",
                                f"设备拒绝文件头：{describe_error_code(status)}", code=status)
        if offset >= upload.size:
            self._emit_text(f"[{index}/{total}] 设备已存在同名资源（md5 相同），跳过传输")
        else:
            if offset:
                self._emit_text(f"[{index}/{total}] 断点续传：从第 {offset} 字节开始")
            sent = self._send_file_body(upload, offset, chunk, cancel_event)
            result.uploaded_bytes += sent
            self._emit_text(f"[{index}/{total}] 已发送 {sent} 字节")
        self._send_raw(build_file_eof())
        done, _done_body = self._wait(FT_FILE_DONE, timeout=self.final_timeout,
                                      stage="上传素材")
        if done is None:
            raise PlayTaskError("上传素材", f"设备未确认文件接收完成（未收到 0x8006）：{upload.name}")

    def _send_file_body(self, upload: PlayTaskFile, offset: int, chunk: int,
                        cancel_event: Optional[threading.Event]) -> int:
        sock = self._sock
        if sock is None:
            raise PlayTaskError("上传素材", "会话未连接")
        sent = 0
        remaining = max(0, upload.size - offset)
        chunk_index = 0
        try:
            with open(upload.local_path, "rb") as handle:
                handle.seek(offset)
                while remaining > 0:
                    self._check_cancel(cancel_event)
                    data = handle.read(min(chunk, remaining))
                    if not data:
                        break
                    sock.sendall(build_file_chunk(data))
                    sent += len(data)
                    remaining -= len(data)
                    chunk_index += 1
                    # 每 16 块（128KB）非阻塞收一次帧，及时应答心跳/错误帧
                    if chunk_index % 16 == 0:
                        self._pump_nonblocking("上传素材")
            self._pump_nonblocking("上传素材")
        except PlayTaskCancelled:
            raise
        except OSError as exc:
            raise PlayTaskError("上传素材", f"发送素材数据失败（{exc}）") from exc
        if remaining > 0:
            raise PlayTaskError("上传素材",
                                f"{upload.name} 读取不足：还差 {remaining} 字节")
        return sent


def send_play_task(host: str, play_task: dict, files: List[PlayTaskFile], *,
                   port: int = PROTOCOL_PORT,
                   timeout: float = PROTOCOL_PLAYTASK_TIMEOUT,
                   connect_timeout: float = PROTOCOL_CONNECT_TIMEOUT,
                   final_timeout: float = PROTOCOL_PLAYTASK_FINAL_TIMEOUT,
                   on_progress: Optional[ProgressCb] = None,
                   cancel_event: Optional[threading.Event] = None) -> PlayTaskResult:
    """便利入口：建会话 → 握手 → 下发 PlayTask（含素材传输）→ 关闭会话。

    连接/握手失败抛 :class:`PlayTaskError`；业务失败返回 ``PlayTaskResult(ok=False)``。
    """
    with PlayTaskSession(host, port=port, timeout=timeout,
                         connect_timeout=connect_timeout,
                         final_timeout=final_timeout) as session:
        session.connect(on_progress=on_progress)
        return session.send_play_task(play_task, files, on_progress=on_progress,
                                      cancel_event=cancel_event)

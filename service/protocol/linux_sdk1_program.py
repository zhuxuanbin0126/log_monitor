#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""Linux SDK 1.0 节目工程二进制更新会话（TCP 9527）。

协议依据：
- ``HDPlayer_TransportProtocol_V1.md`` §四（文件传输 0x0D~0x20）；
- ``HDPlayer_ApplicationProtocol_V1.md`` §二（节目工程二进制更新协议）；
- 客户端参考实现 ``X:/HDPlayer/NetIOServices/UpdateProject.cpp``；
- 设备端状态机 ``X:/HDPlayer/sdk/BoxIOServices/Servcies/HUpdateProject.cpp``。

流程::

    0x0B/0x0C 版本协商
    (>=V1_9) 0x730/0x731 管理员模式检测
    (>=V1_7) 0x410/0x411 客户端信息
    0x0D/0x0E 进入节目更新（status=0 受理）
    0x0F/0x10 空间检查（status 非 0 表示空间足够）
    0x11/0x12 读取设备已有文件列表（NUL 分隔 MD5 名；首字节 0 结束）
    0x13/0x14 断点续传信息（seek + 未完成 MD5 名）
    0x15/0x16 删除旧文件（按文件列表序号）
    0x17/0x18 打开文件 -> 0x19/0x1A 文件内容分片 -> 0x1B/0x1C 关闭文件（逐文件循环）
    0x1D/0x1E 传输结束（设备重建节目并刷新播放）
    0x1F/0x20 退出节目更新

注意：本会话与 XML SDK 的 0x300/0x301 握手互斥（设备按首个服务请求切换会话类型），
所以版本协商后直接发节目更新命令，不发送 ``0x300``。
"""

from __future__ import annotations

import os
import struct
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from config import PROTOCOL_CONNECT_TIMEOUT, PROTOCOL_RECV_TIMEOUT
from service.logging_service import get_logger

from .linux_sdk1 import (
    LINUX_PROTOCOL_PORT, MAX_TCP_PACKET, LinuxProtocolError, LinuxSdk1Session,
)

logger = get_logger(__name__)

# ── 命令号（AppProtocol §二 / sdk/BoxIOServices/protocol.h）──
CMD_UPDATE_PROJECT_ASK = 0x0D
CMD_UPDATE_PROJECT_ANSWER = 0x0E
CMD_FREE_SPACE_ASK = 0x0F
CMD_FREE_SPACE_ANSWER = 0x10
CMD_FILE_LIST_ASK = 0x11
CMD_FILE_LIST_ANSWER = 0x12
CMD_INCOMPLETE_FILE_ASK = 0x13
CMD_INCOMPLETE_FILE_ANSWER = 0x14
CMD_REMOVE_FILE_LIST_ASK = 0x15
CMD_REMOVE_FILE_LIST_ANSWER = 0x16
CMD_OPEN_FILE_ASK = 0x17
CMD_OPEN_FILE_ANSWER = 0x18
CMD_FILE_CONTENT_ASK = 0x19
CMD_FILE_CONTENT_ANSWER = 0x1A
CMD_CLOSE_FILE_ASK = 0x1B
CMD_CLOSE_FILE_ANSWER = 0x1C
CMD_TRANS_END_ASK = 0x1D
CMD_RECV_END_ANSWER = 0x1E
CMD_UPDATE_PROJECT_QUIT = 0x1F
CMD_PROJECT_QUIT_ANSWER = 0x20

CMD_TEST_ADMIN_MODE_ASK = 0x730
CMD_TEST_ADMIN_MODE_ANSWER = 0x731
CMD_CLIENT_INFO_ASK = 0x410
CMD_CLIENT_INFO_ANSWER = 0x411

PROTOCOL_V1_7 = 0x1000007
PROTOCOL_V1_9 = 0x1000009
ADMIN_MODE_UPDATE_PROGRAM = 0x0002
"""``HnAdminModeInfo::kUpdataProgram``（源码拼写如此，值 2）"""

MAX_CONTENT_CHUNK = MAX_TCP_PACKET - 4
"""单帧文件内容上限（9KiB 最大包 − 4 字节头 = 9212）"""

MAX_REMOVE_PER_PACKET = 1000
"""单帧删除序号上限（留足 9KiB 包余量）"""

MAX_FILE_LIST_ROUNDS = 4096
"""文件列表轮询保护上限（每轮设备至少返回一个 MD5）"""

IO_TIMEOUT = 10.0
"""打开/内容/关闭等单步应答超时（秒）"""

FINAL_TIMEOUT = 60.0
"""传输结束后等待设备重建工程（0x1E）的超时（秒）"""

_OPEN_STATUS_HINTS: Dict[int, str] = {
    0: "成功",
    1: "打开失败",
    2: "空间不足",
    3: "权限不足",
}


class LinuxProgramError(LinuxProtocolError):
    """节目更新失败（带失败阶段，供界面直接告知卡在哪一步）。"""

    def __init__(self, stage: str, message: str, *, retryable: bool = False):
        super().__init__(f"{stage}失败: {message}", retryable=retryable)
        self.stage = stage
        self.message = message


class LinuxProgramCancelled(Exception):
    """协作式取消：在文件/数据块边界检查并抛出，不强杀线程。"""


@dataclass
class ProgramFile:
    """待上传的设备端节目工程文件（文件名必须是 ``<md5>.<ext>``）。"""

    name: str
    local_path: str
    md5: str
    size: int


ProgressCb = Callable[[str], None]


def _emit(progress: Optional[ProgressCb], text: str) -> None:
    if progress is not None:
        try:
            progress(text)
        except Exception:  # pylint: disable=broad-except
            pass


def _status_u32(payload: bytes, stage: str) -> int:
    if len(payload) < 4:
        raise LinuxProgramError(stage, f"设备应答缺少 status（{len(payload)} 字节）")
    return struct.unpack_from("<I", payload, 0)[0]


class LinuxProgramSession:
    """一次 Linux 节目工程更新会话（版本协商 + 二进制文件更新状态机）。"""

    def __init__(self, host: str, *, port: int = LINUX_PROTOCOL_PORT,
                 connect_timeout: float = PROTOCOL_CONNECT_TIMEOUT,
                 recv_timeout: float = PROTOCOL_RECV_TIMEOUT):
        self.host = host
        self._session = LinuxSdk1Session(
            host, port=port, connect_timeout=connect_timeout,
            recv_timeout=recv_timeout, tran_in=False)
        self.device_version = 0

    def __enter__(self) -> "LinuxProgramSession":
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def close(self) -> None:
        self._session.close()

    def _command(self, cmd: int, payload: bytes = b"",
                 timeout: Optional[float] = None) -> bytes:
        return self._session.simple_command(cmd, payload, timeout=timeout)

    def connect(self, progress: Optional[ProgressCb] = None) -> None:
        """版本协商 + （按版本）管理员模式检测与客户端信息登记。"""
        self._session.connect()
        self.device_version = self._session.device_version
        _emit(progress, f"Linux 协议版本协商完成（device_version=0x{self.device_version:08x}）")
        if self.device_version >= PROTOCOL_V1_9:
            payload = self._command(
                CMD_TEST_ADMIN_MODE_ASK,
                struct.pack("<Q", ADMIN_MODE_UPDATE_PROGRAM))
            if len(payload) < 2:
                raise LinuxProgramError(
                    "管理员模式", f"应答缺少 status（{len(payload)} 字节）")
            status = struct.unpack_from("<H", payload, 0)[0]
            if status != 0:
                raise LinuxProgramError(
                    "管理员模式", f"设备拒绝节目更新（管理员模式限制，status={status}）")
            _emit(progress, "管理员模式检测通过")
        if self.device_version >= PROTOCOL_V1_7:
            info = f"0,0,{time.strftime('%Y/%m/%d %H:%M:%S', time.gmtime())}".encode(
                "utf-8") + b"\x00"
            self._command(CMD_CLIENT_INFO_ASK, info)
            _emit(progress, "客户端信息已登记")

    def query_device_files(self) -> List[str]:
        """读取设备当前节目目录文件列表（设备返回的是 MD5 基名列表）。"""
        files: List[str] = []
        for _round in range(MAX_FILE_LIST_ROUNDS):
            payload = self._command(CMD_FILE_LIST_ASK)
            if not payload or payload[0] == 0:
                return files
            for part in payload.split(b"\x00"):
                if part:
                    files.append(part.decode("utf-8", errors="replace"))
        raise LinuxProgramError("读取设备文件列表", "设备文件列表响应过多，已中止")

    def query_incomplete_file(self) -> Tuple[str, int]:
        """读取断点续传信息，返回 ``(未完成 MD5 名, seek 偏移)``。"""
        payload = self._command(CMD_INCOMPLETE_FILE_ASK)
        if len(payload) < 9:
            raise LinuxProgramError(
                "读取断点续传", f"设备应答长度非法（{len(payload)} 字节）")
        seek = struct.unpack_from("<Q", payload, 0)[0]
        name = payload[8:].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
        return name, int(seek)

    def remove_files(self, nos: List[int]) -> None:
        """按设备文件列表序号删除旧文件（按包上限分批发送）。"""
        for start in range(0, len(nos), MAX_REMOVE_PER_PACKET):
            chunk = nos[start:start + MAX_REMOVE_PER_PACKET]
            payload = struct.pack(f"<{len(chunk)}I", *chunk)
            reply = self._command(CMD_REMOVE_FILE_LIST_ASK, payload)
            status = _status_u32(reply, "删除旧素材")
            if status != 0:
                raise LinuxProgramError("删除旧素材", f"设备删除旧文件失败（status={status}）")

    def upload_file(self, file: ProgramFile, *, seek: int = 0,
                    on_bytes: Optional[Callable[[str, int, int], None]] = None,
                    cancel_event=None) -> int:
        """上传单个文件（可从未完成偏移续传），返回本次实际发送字节数。"""
        if seek < 0:
            seek = 0
        if seek > file.size:
            raise LinuxProgramError(
                "上传素材", f"{file.name} 续传偏移 {seek} 超过文件大小 {file.size}")
        name_bytes = file.name.encode("utf-8")
        reply = self._command(CMD_OPEN_FILE_ASK, name_bytes + b"\x00",
                              timeout=IO_TIMEOUT)
        status = _status_u32(reply, "上传素材")
        if status != 0:
            hint = _OPEN_STATUS_HINTS.get(status, "未知错误")
            raise LinuxProgramError(
                "上传素材", f"设备打开 {file.name} 失败（status={status}，{hint}）")
        sent = seek
        with open(file.local_path, "rb") as handle:
            if seek:
                handle.seek(seek)
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise LinuxProgramCancelled()
                chunk = handle.read(MAX_CONTENT_CHUNK)
                if not chunk:
                    break
                reply = self._command(CMD_FILE_CONTENT_ASK, chunk,
                                      timeout=IO_TIMEOUT)
                status = _status_u32(reply, "上传素材")
                if status != 0:
                    raise LinuxProgramError(
                        "上传素材", f"{file.name} 写入失败（status={status}）")
                sent += len(chunk)
                if on_bytes is not None:
                    on_bytes(file.name, sent, file.size)
        # 失败/取消时不发关闭请求：让设备保留 .huidu_bak 并在断连时 UnFinish，
        # 避免把半截文件提交为正式节目素材。
        reply = self._command(CMD_CLOSE_FILE_ASK, timeout=IO_TIMEOUT)
        status = _status_u32(reply, "上传素材")
        if status != 0:
            raise LinuxProgramError(
                "上传素材", f"{file.name} 关闭文件失败（status={status}）")
        return sent - seek

    def update_project(self, files: List[ProgramFile], *,
                       progress: Optional[ProgressCb] = None,
                       cancel_event=None) -> Dict[str, object]:
        """执行完整节目更新状态机，返回汇总信息。"""
        if not files:
            raise LinuxProgramError("进入节目更新", "节目文件清单为空")
        total_size = sum(max(0, int(f.size)) for f in files)
        _emit(progress, f"进入节目更新会话（{len(files)} 个文件 / {total_size} 字节）")
        reply = self._command(CMD_UPDATE_PROJECT_ASK, timeout=IO_TIMEOUT)
        status = _status_u32(reply, "进入节目更新")
        if status != 0:
            raise LinuxProgramError(
                "进入节目更新", f"设备忙或服务拒绝（status={status}）")

        reply = self._command(CMD_FREE_SPACE_ASK, struct.pack("<Q", total_size),
                              timeout=IO_TIMEOUT)
        status = _status_u32(reply, "空间检查")
        if status == 0:
            raise LinuxProgramError(
                "空间检查", f"设备存储空间不足（需要 {total_size} 字节）")

        device_files = self.query_device_files()
        incomplete_md5, incomplete_seek = self.query_incomplete_file()
        device_set = set(device_files)
        project_set = {f.md5 for f in files}

        # 只清理形如 32 位 MD5 的旧节目文件：设备项目目录里可能混有
        # Box.tar.gz 等非节目系统文件（GetProjectFileList 不分后缀一并上报）。
        remove_nos = [
            index for index, md5 in enumerate(device_files)
            if md5 not in project_set and _is_md5_name(md5)
        ]
        if remove_nos:
            self.remove_files(remove_nos)
            _emit(progress, f"已清理设备旧节目文件 {len(remove_nos)} 个")

        upload_list = [f for f in files if f.md5 not in device_set]
        resumed = ""
        if incomplete_md5:
            target = next((f for f in files if f.md5 == incomplete_md5), None)
            if target is not None:
                upload_list = [f for f in upload_list if f.md5 != target.md5]
                upload_list.insert(0, target)
                resumed = incomplete_md5
                _emit(progress, f"检测到未完成文件 {target.name}，从偏移 {incomplete_seek} 续传")

        uploaded_bytes = 0
        for index, item in enumerate(upload_list, start=1):
            if cancel_event is not None and cancel_event.is_set():
                raise LinuxProgramCancelled()
            seek = incomplete_seek if item.md5 == incomplete_md5 else 0
            _emit(progress, f"上传素材 {index}/{len(upload_list)}: {item.name}"
                            f" md5={item.md5} 大小={item.size}"
                            + (f"（从 {seek} 续传）" if seek else ""))
            uploaded_bytes += self.upload_file(
                item, seek=seek, cancel_event=cancel_event)
        if not upload_list:
            _emit(progress, "设备已存在全部节目文件，无需上传素材")

        reply = self._command(CMD_TRANS_END_ASK, timeout=FINAL_TIMEOUT)
        del reply  # 0x1E 仅表示接收阶段完成（len=4），是否重建成功由设备回读确认
        self._command(CMD_UPDATE_PROJECT_QUIT, timeout=IO_TIMEOUT)
        _emit(progress, "设备已返回接收完成并退出更新会话")
        return {
            "device_files": device_files,
            "removed": len(remove_nos),
            "uploaded": [f.name for f in upload_list],
            "uploaded_bytes": uploaded_bytes,
            "resumed": resumed,
        }


def _is_md5_name(value: str) -> bool:
    """基名是否为 32 位十六进制 MD5（用于区分节目素材与目录内系统文件）。"""
    text = (value or "").strip().lower()
    return len(text) == 32 and all(ch in "0123456789abcdef" for ch in text)


__all__ = [
    "ADMIN_MODE_UPDATE_PROGRAM", "CMD_CLOSE_FILE_ASK", "CMD_FILE_CONTENT_ASK",
    "CMD_FILE_LIST_ASK", "CMD_FREE_SPACE_ASK", "CMD_INCOMPLETE_FILE_ASK",
    "CMD_OPEN_FILE_ASK", "CMD_PROJECT_QUIT_ANSWER", "CMD_RECV_END_ANSWER",
    "CMD_REMOVE_FILE_LIST_ASK", "CMD_TRANS_END_ASK", "CMD_UPDATE_PROJECT_ASK",
    "CMD_UPDATE_PROJECT_QUIT", "LinuxProgramCancelled", "LinuxProgramError",
    "LinuxProgramSession", "ProgramFile", "MAX_CONTENT_CHUNK",
]

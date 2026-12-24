#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""Linux 设备的 SSH 直连通道（**唯一目标：一次连上就发命令**）。

Linux 机型（C08L / C16L / D16 / D36 / Q910）**不支持 MagicPlayer 协议，也没有 adb**，
取数、设置、跑脚本走 SSH；SSH 服务自身的远程开关改走 Linux SDK 1.0 消息协议（TCP 9527）。
本模块把 SSH 直连这条路收敛成一条最短路径：

1. **paramiko 优先**（``requirements.txt`` 已固定依赖）：``AutoAddPolicy`` 自动接受
   主机密钥，**不需要**先跑一次 plink ``echo y`` 去「初始化连接」；
2. **短时连接复用**：同一设备在 ``IDLE_TTL`` 秒内的连续命令共用一个已认证连接，
   省掉每次重复的 TCP + SSH 握手（单次约 0.1~0.3s，一条「查询全部」省 2 次）；
3. **失败即换 plink，不重试**：paramiko 抛异常（连接被拒/超时/认证失败）时，
   立刻用 plink 走一次；plink 若报「主机密钥未缓存」，**就地**接受一次密钥再补一次。
   全程最多两次尝试、零 ``sleep`` —— 不走「重试 3 次、每次等 1 秒」的老路。

无法用 paramiko（未安装）时直接走 plink 通道。
"""

import html
import os
import re
import socket
import threading
import time
import xml.etree.ElementTree as ET
from typing import Dict, Optional, Tuple

from config import USE_PROTOCOL_QUERY
from service.device_utils import (
    LINUX_DEV_TYPES, get_tool_path, is_android_device, run_command,
)
from service.logging_service import get_logger
from service.protocol import linux_sdk1
from service.protocol.set_query import SSH_TIMER_TEMP_MS, set_ssh

logger = get_logger(__name__)

CONNECT_TIMEOUT = 5.0
"""SSH 建连超时（秒）：局域网内 5s 连不上就是连不上，不必久等"""

BANNER_TIMEOUT = 5.0
"""SSH 握手 banner 超时（秒）"""

AUTH_TIMEOUT = 5.0
"""SSH 认证超时（秒）"""

EXEC_TIMEOUT = 30.0
"""单条命令执行超时（秒）"""

IDLE_TTL = 10.0
"""连接复用空闲上限（秒）：超过则关闭重建，避免用到设备重启后的死连接"""

PLINK_TIMEOUT = 30.0
"""plink 回退通道的命令超时（秒）"""

HOST_KEY_MARKS = ("host key", "hostkey", "not cached", "store key",
                  "man-in-the-middle", "putty")
"""plink 输出里「主机密钥未缓存」类错误的特征（小写匹配）"""

SSH_PORT = 22
"""SSH 端口（探测与连通判定统一使用 22）"""

SSH_PROBE_TIMEOUT = 0.8
"""SSH 端口 TCP 探测超时（秒）"""

SSH_ENABLE_RETRY_ATTEMPTS = 4
"""协议开启 SSH 后复探次数（设备侧 sshd 随属性启停，需留启动时间）"""

SSH_ENABLE_RETRY_INTERVAL = 0.5
"""协议开启 SSH 后复探间隔（秒）"""

LINUX_MAC_FILE = "/root/Box/data/rand_eth_mac"
"""Linux 机型设备 MAC 真值文件"""

LINUX_DEV_INFO_FILE = "/root/Box/config/dev_info.xml"
"""Linux 机型设备信息 XML（设备名取 <name> 标签文本）"""

LINUX_MAC_COMMAND = f"cat {LINUX_MAC_FILE} 2>/dev/null"
LINUX_DEV_INFO_COMMAND = f"cat {LINUX_DEV_INFO_FILE} 2>/dev/null"

FIRMWARE_TOO_OLD = "固件版本过低"
"""文件缺失/为空/内容无法解析时的提示原文（旧固件不具备该能力）"""

LINUX_INFO_TIMEOUT = 10.0
"""读取 Linux 设备 MAC/设备名的单条命令超时（秒）"""

MAX_SSH_TIMER_MS = linux_sdk1.MAX_SSH_TIMER_MS
"""SSH 临时开启时长上限（毫秒，协议字段为 32 位无符号）"""

LINUX_START_COUNT_SCRIPT = "/root/Box/BoxPlayer/runBoxPlayer.sh"
"""Linux 播放器启动次数脚本（直接带 ``--start_count`` 执行）"""

LINUX_START_COUNT_ARGS = "--start_count"
LINUX_START_COUNT_MISSING_MARK = "__LM_START_COUNT_MISSING__"
LINUX_START_COUNT_TIMEOUT = 15.0
"""执行启动次数脚本的超时（秒）"""


def is_linux_device(device_id) -> bool:
    """是否 Linux 常规系列设备（C08L / C16L / D16 / D36 / Q910）。"""
    if not device_id:
        return False
    dev_type = str(device_id).split("-")[0]
    return dev_type in LINUX_DEV_TYPES and not is_android_device(str(device_id))


def supports_linux_protocol(device_id) -> bool:
    """是否可用 Linux SDK 1.0 消息协议（TCP 9527）；Q910 仅 SSH，不探 9527。"""
    if not is_linux_device(device_id):
        return False
    dev_type = str(device_id).split("-")[0]
    return dev_type != "Q910"


def build_linux_start_count_command() -> str:
    """构造启动次数读取命令：直接执行 ``runBoxPlayer.sh --start_count``。"""
    script = LINUX_START_COUNT_SCRIPT
    return (
        f"if [ ! -f {script} ]; then "
        f"echo {LINUX_START_COUNT_MISSING_MARK}; exit 3; "
        f"fi; {script} {LINUX_START_COUNT_ARGS}"
    )


def parse_linux_start_count(text: str):
    """从脚本输出解析启动次数（最后一个非空行须为纯数字）；失败返回 None。"""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return None
    value = lines[-1]
    return int(value) if value.isdigit() else None


def read_linux_start_count(host: str, password: str, device_id: str = "", *,
                           timeout: float = LINUX_START_COUNT_TIMEOUT
                           ) -> Tuple[str, str]:
    """读取 Linux 播放器启动次数；返回 ``(次数文本, 分阶段错误)``。

    1. 先用 :func:`ensure_ssh_available` 确保 SSH 可用（必要时经协议 ``SetSshEnable``
       临时开启）；
    2. 直接执行设备端 ``runBoxPlayer.sh --start_count``；
    3. 解析纯数字输出；SSH 准备/SSH 执行/脚本执行/结果解析 四个阶段分别报错。
    """
    ok, ssh_msg = ensure_ssh_available(host, device_id)
    if not ok:
        return "", f"SSH 准备阶段失败: {ssh_msg}"

    try:
        stdout, stderr, returncode = execute(
            host, password, build_linux_start_count_command(), timeout=timeout)
    except Exception as exc:  # pylint: disable=broad-except
        return "", f"SSH 执行阶段失败: {exc}"

    out = (stdout or "").strip()
    err = (stderr or "").strip()
    if returncode == -1:
        return "", f"SSH 执行阶段失败: {err or 'SSH 通道不可用'}"
    if LINUX_START_COUNT_MISSING_MARK in out or returncode == 3:
        return "", ("脚本执行阶段失败: 固件版本过低或脚本缺失"
                    f"（未找到 {LINUX_START_COUNT_SCRIPT}）")
    if returncode != 0:
        return "", (f"脚本执行阶段失败: {err or out or f'返回码 {returncode}'}")
    if not out:
        return "", (f"结果解析阶段失败: 启动次数脚本无输出"
                    f"{f'（{err}）' if err else ''}")
    count = parse_linux_start_count(out)
    if count is None:
        last_line = out.splitlines()[-1].strip()
        return "", f"结果解析阶段失败: 启动次数脚本输出非整数（{last_line!r}）"
    return str(count), ""


def check_ssh_toggle_eligibility(device_infos):
    """判断选中设备能否批量开关 SSH：必须全部为 Linux 常规系列且 IP 已就绪。

    Returns:
        ``(eligible, reason)``；不可用时 ``reason`` 说明原因（如包含 Android 设备）。
    """
    devices = list(device_infos or [])
    if not devices:
        return False, "请先勾选 Linux 设备"
    non_linux = [
        str(info.get('id', '')) for info in devices
        if not is_linux_device(str(info.get('id', '')))
    ]
    if non_linux:
        return False, ("仅 Linux（常规系列）设备支持开关 SSH；当前包含非 Linux 设备: "
                       + ", ".join(non_linux))
    missing_ip = [
        str(info.get('id', '')) for info in devices if not info.get('ip')
    ]
    if missing_ip:
        return False, "设备 IP 未就绪: " + ", ".join(missing_ip)
    if not USE_PROTOCOL_QUERY:
        return False, "协议通道未启用（USE_PROTOCOL_QUERY=False），无法远程开关 SSH"
    return True, ""


def ssh_timer_ms_from_seconds(value) -> int:
    """SSH 开启时长换算：非负整数秒 → 协议 ``sshTimer`` 毫秒。

    ``0`` 秒 → ``0``（协议 ``sshTimer=0`` 表示永久开启）；``N > 0`` → ``N * 1000``
    （设备侧倒计时自动关闭）。接受整数或纯 ASCII 数字字符串；非法输入抛 ``ValueError``。
    """
    if isinstance(value, bool):
        raise ValueError("SSH 时长必须为非负整数秒")
    if isinstance(value, str):
        text = value.strip()
        if not text or not text.isascii() or not text.isdigit():
            raise ValueError(f"SSH 时长必须为非负整数秒: {value!r}")
        seconds = int(text)
    elif isinstance(value, int):
        seconds = value
    else:
        raise ValueError(f"SSH 时长必须为非负整数秒: {value!r}")
    if seconds < 0:
        raise ValueError(f"SSH 时长不能为负数: {seconds}")
    timer_ms = seconds * 1000
    if timer_ms > MAX_SSH_TIMER_MS:
        raise ValueError(f"SSH 时长过长（最大 {MAX_SSH_TIMER_MS // 1000} 秒）: {seconds}")
    return timer_ms


def set_linux_ssh(host: str, enable: bool, timer_ms: int = 0, *,
                  device_id: str = "",
                  port: int = linux_sdk1.LINUX_PROTOCOL_PORT) -> Tuple[bool, str]:
    """经 Linux SDK 1.0 消息协议（TCP 9527，受保护通道）开/关 SSH。

    Args:
        host: 设备 IP
        enable: ``True`` 开启 / ``False`` 关闭
        timer_ms: 开启时的毫秒数（``0`` 永久、``>0`` 临时；关闭时忽略）
        device_id: 可选设备 ID（用于拦截非 Linux 与 Q910）
        port: 协议端口（默认 9527）
    """
    host = (host or "").strip()
    if not host:
        return False, "设备 IP 未就绪"
    if device_id and not is_linux_device(device_id):
        return False, (f"设备 {device_id} 不是 Linux（常规系列）设备，"
                       f"不能使用 9527 消息协议开关 SSH")
    dev_type = str(device_id).split("-")[0] if device_id else ""
    if dev_type == "Q910":
        return False, (f"设备 {device_id} 为 Q910（仅支持 SSH，未声明 9527 消息协议能力），"
                       f"无法远程开关 SSH，请人工操作")
    verb = "开启" if enable else "关闭"
    try:
        ok, msg = linux_sdk1.set_ssh_enable(host, bool(enable), int(timer_ms), port=port)
    except Exception as exc:  # pylint: disable=broad-except
        ok, msg = False, f"协议异常: {exc}"
    if not ok:
        return False, f"Linux 消息协议（TCP {port}）{verb} SSH 失败：{msg}"
    if enable:
        ms = max(0, int(timer_ms))
        timer_desc = ("永久开启（sshTimer=0）" if ms <= 0
                      else f"临时 {ms}ms（{ms // 1000} 秒）")
        return True, f"已通过 Linux 消息协议（TCP {port}）开启 SSH（{timer_desc}）"
    return True, f"已通过 Linux 消息协议（TCP {port}）关闭 SSH（sshEnable=false, sshTimer=0）"


class _Entry:
    """一条被复用的 SSH 连接。"""

    __slots__ = ("client", "last_used", "password")

    def __init__(self, client, password: str):
        self.client = client
        self.password = password
        self.last_used = time.monotonic()

    def alive(self) -> bool:
        transport = self.client.get_transport()
        return bool(transport and transport.is_active())

    def expired(self) -> bool:
        return time.monotonic() - self.last_used > IDLE_TTL


_POOL: Dict[Tuple[str, str], _Entry] = {}
_POOL_LOCK = threading.RLock()
_ACCEPTED_HOSTS = set()
"""已接受过主机密钥的设备（plink 缓存生效后不再重复 ``echo y``）"""


def paramiko_available() -> bool:
    """paramiko 是否可用（不可用时全部命令走 plink）。"""
    try:
        import paramiko  # noqa: F401  # pylint: disable=import-outside-toplevel,unused-import
        return True
    except ImportError:
        return False


def _close_entry(entry: _Entry) -> None:
    try:
        entry.client.close()
    except Exception:  # pylint: disable=broad-except
        pass


def _drop(host: str, password: str) -> None:
    key = (host, password)
    with _POOL_LOCK:
        entry = _POOL.pop(key, None)
    if entry is not None:
        _close_entry(entry)


def close_all() -> None:
    """关闭并清空连接池（程序退出时调用）。"""
    with _POOL_LOCK:
        entries = list(_POOL.values())
        _POOL.clear()
    for entry in entries:
        _close_entry(entry)


def _connect(host: str, password: str):
    """新建一条已认证的 paramiko 连接；失败抛异常。"""
    import paramiko  # pylint: disable=import-outside-toplevel

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            host, username='root', password=password,
            timeout=CONNECT_TIMEOUT, banner_timeout=BANNER_TIMEOUT,
            auth_timeout=AUTH_TIMEOUT,
            look_for_keys=False, allow_agent=False,
        )
    except Exception:
        try:
            client.close()
        except Exception:  # pylint: disable=broad-except
            pass
        raise
    return client


def _acquire(host: str, password: str):
    """取一条可用连接：优先复用未过期的存活连接，否则新建。"""
    key = (host, password)
    with _POOL_LOCK:
        entry = _POOL.get(key)
        if entry is not None:
            if entry.alive() and not entry.expired():
                entry.last_used = time.monotonic()
                return entry.client
            _POOL.pop(key, None)
            _close_entry(entry)

    client = _connect(host, password)
    with _POOL_LOCK:
        _POOL[key] = _Entry(client, password)
    logger.debug("[SSH] 新建连接 %s（后续 %.0fs 内复用）", host, IDLE_TTL)
    return client


def _try_paramiko(host: str, password: str, command: str,
                  timeout: float) -> Optional[Tuple[str, str, int]]:
    """paramiko 执行一次；通道级失败返回 None（交由 plink 回退）。"""
    if not paramiko_available():
        return None
    try:
        client = _acquire(host, password)
        _, stdout, stderr = client.exec_command(command, timeout=timeout)
        out = stdout.read().decode('utf-8', errors='ignore').strip()
        err = stderr.read().decode('utf-8', errors='ignore').strip()
        rc = stdout.channel.recv_exit_status()
        with _POOL_LOCK:
            entry = _POOL.get((host, password))
            if entry is not None:
                entry.last_used = time.monotonic()
        return out, err, rc
    except Exception as exc:  # pylint: disable=broad-except
        # 连接可能已失效（设备重启/网络抖动）→ 丢弃，避免下次继续踩
        _drop(host, password)
        logger.info("[SSH] paramiko 通道 %s 不可用（%s），改用 plink 单次尝试", host, exc)
        return None


def is_host_key_error(text: str) -> bool:
    """判断命令输出是否为「主机密钥未缓存」类错误（供 pscp 等外部工具复用）。"""
    lowered = (text or "").lower()
    return any(mark in lowered for mark in HOST_KEY_MARKS)


def accept_host_key(host: str, password: str) -> None:
    """plink 接受主机密钥（等价于原来的 ``initialize_connection``，按需触发）。"""
    if host in _ACCEPTED_HOSTS:
        return
    plink_exe = get_tool_path('plink.exe')
    cmd = f'echo y | "{plink_exe}" -l root -pw "{password}" "{host}" "exit"'
    try:
        run_command(cmd, timeout=10)
        _ACCEPTED_HOSTS.add(host)
        logger.info("[SSH] 已接受 %s 的主机密钥（plink 回退通道）", host)
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("[SSH] 接受 %s 的主机密钥失败: %s", host, exc)


def _try_plink(host: str, password: str, command: str,
               base_dir: str, timeout: float) -> Tuple[str, str, int]:
    """plink 执行一次；仅「主机密钥未缓存」时就地接受再补一次。"""
    os.makedirs(base_dir, exist_ok=True)
    script_path = os.path.join(base_dir, f"{host}temp_script.txt")
    with open(script_path, 'w', encoding='utf-8') as handle:
        handle.write(command)
        handle.write('\nexit\n')

    plink_exe = get_tool_path('plink.exe')

    def _run() -> Tuple[str, str, int]:
        cmd = (f'"{plink_exe}" -batch -no-antispoof -l root -pw "{password}" '
               f'"{host}" -m {script_path}')
        stdout, stderr, returncode = run_command(cmd, timeout=timeout)
        return stdout.strip(), stderr.strip(), returncode

    try:
        result = _run()
        if result[2] != 0 and is_host_key_error(result[1]):
            accept_host_key(host, password)
            result = _run()          # 只补一次，不做多轮重试
        return result
    finally:
        if os.path.exists(script_path):
            os.remove(script_path)


def execute(host: str, password: str, command: str, base_dir: str = ".",
            timeout: float = EXEC_TIMEOUT) -> Tuple[str, str, int]:
    """在 Linux 设备上执行一条命令：paramiko（复用连接）→ plink（单次补发）。

    Returns:
        ``(stdout, stderr, returncode)``；两条通道都不可用时 returncode 为 -1，
        且 ``stderr`` 为两条通道的失败原因（便于现场定位）。
    """
    result = _try_paramiko(host, password, command, timeout)
    if result is not None:
        return result
    return _try_plink(host, password, command, base_dir, timeout)


# ---------------------------------------------------------------- SSH 可用性前置

def probe_ssh(host: str, *, port: int = SSH_PORT,
              timeout: float = SSH_PROBE_TIMEOUT) -> bool:
    """TCP 探测设备 SSH 端口是否可达。"""
    if not host:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def ensure_ssh_available(host: str, device_id: str, *,
                         timer_ms: int = SSH_TIMER_TEMP_MS,
                         probe_timeout: float = SSH_PROBE_TIMEOUT,
                         retry_attempts: int = SSH_ENABLE_RETRY_ATTEMPTS,
                         retry_interval: float = SSH_ENABLE_RETRY_INTERVAL
                         ) -> Tuple[bool, str]:
    """确保 SSH 可用：探测 →（协议可用的机型）协议临时开启 → 再探测。

    失败信息按阶段区分并带设备 ID/IP：
    1. Linux 常规系列：走 SDK 1.0 消息协议（TCP 9527，受保护 SetSshEnable）临时开启；
    2. Android：走 MagicPlayer 协议（TCP 10001，Set Development）；
    3. 协议阶段失败/协议未启用按阶段说明；协议成功但 TCP 22 仍不可达单独提示。
    """
    host = (host or "").strip()
    if probe_ssh(host, timeout=probe_timeout):
        return True, f"SSH 可用（{host}）"

    identity = f"设备 {device_id or '未知设备'} ({host or '无IP'})"
    if not is_android_device(device_id):
        if not USE_PROTOCOL_QUERY:
            return False, (
                f"{identity} SSH 不可用（TCP {SSH_PORT} 不可达）：协议通道未启用，"
                f"无法通过 Linux 消息协议开启 SSH，请人工开启 SSH 后重试")
        try:
            ok, msg = set_linux_ssh(host, True, timer_ms, device_id=device_id)
        except Exception as exc:  # pylint: disable=broad-except
            ok, msg = False, f"协议异常: {exc}"
        if not ok:
            logger.warning("[SSH] %s Linux 协议开启 SSH 失败: %s", identity, msg)
            return False, (f"{identity} SSH 不可用（TCP {SSH_PORT} 不可达），"
                           f"Linux 消息协议开启 SSH 失败：{msg}")
        attempts = max(1, int(retry_attempts))
        for attempt in range(attempts):
            if probe_ssh(host, timeout=probe_timeout):
                logger.info("[SSH] %s 已通过 Linux 消息协议开启 SSH（%sms）并重新连通",
                            identity, timer_ms)
                return True, (f"{identity} SSH 原不可用，已通过 Linux 消息协议开启 SSH"
                              f"（临时 {timer_ms}ms）并重新连通")
            if attempt < attempts - 1:
                time.sleep(retry_interval)
        logger.warning("[SSH] %s Linux 消息协议已下发开启 SSH，但重新探测仍不可达", identity)
        return False, (f"{identity} SSH 仍不可用（TCP {SSH_PORT} 不可达）："
                       f"Linux 消息协议已下发临时开启 SSH（{timer_ms}ms）但重新探测失败，"
                       f"请人工检查设备 sshd 状态")
    if not USE_PROTOCOL_QUERY:
        return False, (
            f"{identity} SSH 不可用（TCP {SSH_PORT} 不可达）：协议通道未启用，"
            f"无法远程开启 SSH，请人工开启 SSH 后重试")

    try:
        ok, msg = set_ssh(host, True, timer_ms)
    except Exception as exc:  # pylint: disable=broad-except
        ok, msg = False, f"协议异常: {exc}"
    if not ok:
        logger.warning("[SSH] %s 协议开启 SSH 失败: %s", identity, msg)
        return False, (f"{identity} SSH 不可用（TCP {SSH_PORT} 不可达），"
                       f"协议开启 SSH 失败：{msg}")

    attempts = max(1, int(retry_attempts))
    for attempt in range(attempts):
        if probe_ssh(host, timeout=probe_timeout):
            logger.info("[SSH] %s 已通过协议开启 SSH（%sms）并重新连通", identity, timer_ms)
            return True, (f"{identity} SSH 原不可用，已通过协议开启 SSH"
                          f"（临时 {timer_ms}ms）并重新连通")
        if attempt < attempts - 1:
            time.sleep(retry_interval)

    logger.warning("[SSH] %s 协议已下发开启 SSH，但重新探测仍不可达", identity)
    return False, (f"{identity} SSH 仍不可用（TCP {SSH_PORT} 不可达）："
                   f"协议已下发临时开启 SSH（{timer_ms}ms）但重新探测失败，"
                   f"请人工检查设备 sshd 状态")


def file_exists(host: str, password: str, remote_file: str) -> bool:
    """检查远端文件是否存在（一次命令、单次尝试）。"""
    stdout, _stderr, returncode = execute(
        host, password, f"test -f {remote_file} && echo YES", timeout=10.0)
    if returncode != 0:
        return False
    return "YES" in (stdout or "")


# ---------------------------------------------------------------- Linux 设备 MAC / 名称

def parse_linux_mac(text: str) -> str:
    """从 ``rand_eth_mac`` 内容取首行首个 token；空返回空串。"""
    for line in (text or "").replace("\r", "").splitlines():
        value = line.strip()
        if value:
            return value.split()[0]
    return ""


def parse_linux_device_name(xml_text: str) -> str:
    """解析 ``dev_info.xml`` 的 ``<name>`` 标签文本（``len`` 属性只是长度，忽略）。

    示例：``<name len="6">HAHA11</name>`` → ``HAHA11``。
    """
    raw = (xml_text or "").strip()
    if not raw:
        return ""
    root = None
    try:
        root = ET.fromstring(raw)
    except (ET.ParseError, ValueError):
        root = None
    if root is not None:
        candidates = [root] if root.tag.rsplit("}", 1)[-1] == "name" else []
        candidates.extend(
            element for element in root.iter()
            if element is not root and element.tag.rsplit("}", 1)[-1] == "name")
        for element in candidates:
            text = (element.text or "").strip()
            if text:
                return text
    # XML 不完整/带非法头时按标签提取文本兜底
    match = re.search(r"<name\b[^>]*>(.*?)</name>", raw, re.S)
    if match:
        return html.unescape(match.group(1)).strip()
    return ""


def _run_linux_cat(host: str, password: str, command: str,
                   timeout: float) -> Tuple[str, str]:
    """执行只读 ``cat`` 命令；返回 ``(stdout, error)``，错误按阶段区分。"""
    try:
        stdout, stderr, returncode = execute(host, password, command, timeout=timeout)
    except Exception as exc:  # pylint: disable=broad-except
        return "", f"SSH 连接失败: {exc}"
    out = (stdout or "").strip()
    err = (stderr or "").strip()
    if out:
        return out, ""
    if returncode == 0 and not err:
        return "", FIRMWARE_TOO_OLD
    if returncode == -1 or err:
        return "", f"SSH 执行失败: {err or f'返回码 {returncode}'}"
    return "", FIRMWARE_TOO_OLD


def read_linux_mac(host: str, password: str, *,
                   timeout: float = LINUX_INFO_TIMEOUT) -> Tuple[str, str]:
    """经 SSH 读取 Linux 设备 MAC；返回 ``(mac, error_message)``。

    文件缺失/为空 → ``固件版本过低``；SSH 连接/执行失败按阶段报错。
    """
    stdout, error = _run_linux_cat(host, password, LINUX_MAC_COMMAND, timeout)
    if error:
        return "", error
    mac = parse_linux_mac(stdout)
    if not mac:
        return "", FIRMWARE_TOO_OLD
    return mac, ""


def read_linux_device_name(host: str, password: str, *,
                           timeout: float = LINUX_INFO_TIMEOUT) -> Tuple[str, str]:
    """经 SSH 读取 Linux 设备名（dev_info.xml 的 ``<name>``）；返回 ``(name, error)``。"""
    stdout, error = _run_linux_cat(host, password, LINUX_DEV_INFO_COMMAND, timeout)
    if error:
        return "", error
    name = parse_linux_device_name(stdout)
    if not name:
        return "", FIRMWARE_TOO_OLD
    return name, ""


# ---------------------------------------------------------------- 文件传输（SFTP / pscp）

def _sftp_put(client, local_file: str, remote_file: str) -> None:
    sftp = client.open_sftp()
    try:
        sftp.put(local_file, remote_file)
    finally:
        sftp.close()


def _sftp_get(client, remote_file: str, local_file: str) -> None:
    sftp = client.open_sftp()
    try:
        sftp.get(remote_file, local_file)
    finally:
        sftp.close()


def _pscp_command(action: str, password: str, first: str, second: str) -> str:
    pscp_exe = get_tool_path('pscp.exe')
    if action == "put":
        return f'"{pscp_exe}" -batch -pw "{password}" "{first}" root@{second}'
    return f'"{pscp_exe}" -batch -pw "{password}" root@{first} "{second}"'


def _pscp_put(host: str, password: str, local_file: str, remote_file: str):
    """pscp 上传（回退通道）：主机密钥未缓存时就地接受一次再补发。"""
    cmd = _pscp_command("put", password, local_file, f"{host}:{remote_file}")
    stdout, stderr, returncode = run_command(cmd)
    if returncode != 0 and is_host_key_error(stderr):
        accept_host_key(host, password)
        return run_command(cmd)
    return stdout, stderr, returncode


def _pscp_get(host: str, password: str, remote_file: str, local_file: str):
    """pscp 下载（回退通道）：同上，主机密钥未缓存时就地接受一次再补发。"""
    cmd = _pscp_command("get", password, f"{host}:{remote_file}", local_file)
    stdout, stderr, returncode = run_command(cmd)
    if returncode != 0 and is_host_key_error(stderr):
        accept_host_key(host, password)
        return run_command(cmd)
    return stdout, stderr, returncode


def put_file(host: str, password: str, local_file: str, remote_file: str):
    """把本地文件传到设备：**paramiko SFTP（复用连接）** → pscp 单次回退。

    与「每条命令都新起一个 pscp 进程」相比，SFTP 复用已认证的 SSH 连接，
    单文件省 0.3~1s；批量推 rc/脚本/节目包时收益叠加。

    Returns:
        ``(stdout, stderr, returncode)``，与 pscp 口径一致（成功为 ``("", "", 0)``）。
    """
    if paramiko_available():
        try:
            client = _acquire(host, password)
            _sftp_put(client, local_file, remote_file)
            with _POOL_LOCK:
                entry = _POOL.get((host, password))
                if entry is not None:
                    entry.last_used = time.monotonic()
            logger.debug("[SSH] SFTP 已上传 %s -> %s:%s", local_file, host, remote_file)
            return "", "", 0
        except Exception as exc:  # pylint: disable=broad-except
            _drop(host, password)
            logger.info("[SSH] SFTP 上传 %s 失败（%s），改用 pscp 单次尝试", host, exc)
    return _pscp_put(host, password, local_file, remote_file)


def get_file(host: str, password: str, remote_file: str, local_file: str):
    """从设备取文件：**paramiko SFTP（复用连接）** → pscp 单次回退。"""
    folder = os.path.dirname(local_file)
    if folder:
        os.makedirs(folder, exist_ok=True)
    if paramiko_available():
        try:
            client = _acquire(host, password)
            _sftp_get(client, remote_file, local_file)
            with _POOL_LOCK:
                entry = _POOL.get((host, password))
                if entry is not None:
                    entry.last_used = time.monotonic()
            logger.debug("[SSH] SFTP 已下载 %s:%s -> %s", host, remote_file, local_file)
            return "", "", 0
        except Exception as exc:  # pylint: disable=broad-except
            _drop(host, password)
            logger.info("[SSH] SFTP 下载 %s 失败（%s），改用 pscp 单次尝试", host, exc)
    return _pscp_get(host, password, remote_file, local_file)

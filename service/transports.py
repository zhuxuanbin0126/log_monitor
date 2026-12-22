"""设备命令传输层抽象：协议 exec / ADB / SSH 可替换实现。"""

from abc import ABC, abstractmethod

from service import ssh_service
from service.adb_device_manager import ADBDeviceManager
from service.device_utils import is_android_device
from service.logging_service import get_logger
from service.protocol.command_query import exec_command_triple

logger = get_logger(__name__)


class IDeviceTransport(ABC):
    """远程命令执行接口。"""

    @abstractmethod
    def execute(self, ip: str, password: str, command_script: str,
                base_dir: str = ".", prefer_root: bool = False) -> tuple:
        """执行远程命令，返回 (stdout, stderr, returncode)。"""


class SshTransport(IDeviceTransport):
    """SSH 传输（Linux 设备的唯一通道）：paramiko 复用连接 → plink 单次回退。

    具体策略见 :mod:`service.ssh_service`：不再有「重试 3 次、每次等 1 秒」的老路，
    也不再要求调用方先跑一次 plink ``echo y`` 去初始化主机密钥。
    """

    def execute(self, ip: str, password: str, command_script: str,
                base_dir: str = ".", prefer_root: bool = False) -> tuple:
        # SSH 通道本身就是 root（Linux 设备），prefer_root 不改变行为
        return ssh_service.execute(ip, password, command_script, base_dir)


class AndroidTransport(IDeviceTransport):
    """Android 传输：**协议加密 exec 优先** → adb → SSH。

    Android 设备不再以 SSH 为首选通道：能通协议时一律走加密 ``Command.exec``
    （既不依赖 SSH，也不依赖先把网络 ADB 连起来，最快且最稳）。
    命令本身返回非 0 退出码时不做通道重试（避免副作用命令被重复执行）。

    **通道能力不足才回落**（2026-12-22 现场修复）：协议 exec 由设备侧另起进程执行，
    在部分机型上根本没跑起来 —— 实测 A6L 无 ``su``（``Cannot run program "su"``），
    且以非 root 身份访问 ``/data/media/0/MagicPlayer``（0700 属主应用）必然
    ``Permission denied``。这类失败命令体没有执行过，重跑无副作用，必须回落
    adb（``adb root`` 后可读写该目录）→ SSH；否则「发送节目」的 tar 解包与
    ``am start`` 全部静默失败，表现为「下发后画面仍是旧内容」。
    """

    #: 协议 exec「没能力执行」的失败特征（区别于命令自身的业务失败）
    _INCAPABLE_MARKERS = (
        "cannot run program",
        "no such file or directory",
        "permission denied",
        "operation not permitted",
        "su: not found",
        "inaccessible or not found",
    )

    def __init__(self, device_id: str):
        self._device_id = device_id
        self._ssh = SshTransport()

    @classmethod
    def _protocol_incapable(cls, triple) -> bool:
        """协议 exec 的非 0 结果是否属于「通道没能力执行」而非命令本身失败。"""
        if triple is None:
            return False
        _stdout, stderr, returncode = triple
        if returncode == 0:
            return False
        detail = (stderr or "").lower()
        return any(marker in detail for marker in cls._INCAPABLE_MARKERS)

    def execute(self, ip: str, password: str, command_script: str,
                base_dir: str = ".", prefer_root: bool = False) -> tuple:
        # 0) 需要 root 的命令（写 /data/media/0/MagicPlayer 等应用私有目录）：
        #    协议 exec 是设备侧另起的非 root 进程 + 本机无 su，必然失败，adb 优先。
        if prefer_root:
            success, serial = ADBDeviceManager.ensure_adb_connected(
                ip, password, self._device_id
            )
            if success and serial:
                logger.debug("设备 %s prefer_root=True → adb(root)", self._device_id)
                return ADBDeviceManager.execute_adb_command(ip, serial, command_script)
            logger.info("设备 %s 需要 root 执行但 adb 不可用，回退协议 exec/SSH", self._device_id)

        # 1) 协议加密 exec（首选）
        triple = exec_command_triple(ip, command_script)
        if triple is not None and not self._protocol_incapable(triple):
            return triple
        if triple is not None:
            logger.info("设备 %s 协议 exec 无法执行该命令（%s），回落 adb/SSH",
                        self._device_id, (triple[1] or "")[:120])

        # 2) 设备已开启网络 ADB（或协议通道本身可用，值得一试）→ adb
        if ADBDeviceManager.should_use_adb(self._device_id) or triple is not None:
            success, serial = ADBDeviceManager.ensure_adb_connected(
                ip, password, self._device_id
            )
            if success and serial:
                return ADBDeviceManager.execute_adb_command(ip, serial, command_script)

        # 3) SSH 兜底
        return self._ssh.execute(ip, password, command_script, base_dir)


def get_transport(device_id: str) -> IDeviceTransport:
    """按设备类型选择传输实现。"""
    if is_android_device(device_id):
        return AndroidTransport(device_id)
    return SshTransport()

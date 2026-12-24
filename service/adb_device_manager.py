#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
ADB 设备管理器
==============
负责 Android 设备的网络 ADB 状态检测、开启、以及按设备状态路由命令。
"""

import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from service.adb_service import ADBService
from service.device_utils import (
    ADB_CMD, run_command, get_tool_path, is_android_device,
)
from service.logging_service import get_logger
from service.protocol.set_query import (
    ADB_MODE_TCP, enable_wireless_adb as protocol_enable_wireless_adb,
)
from config import USE_PROTOCOL_QUERY

logger = get_logger(__name__)


def _log(level, message):
    """统一日志输出（ERROR/WARN/INFO）。"""
    log_method = {'ERROR': logger.error, 'WARN': logger.warning}.get(level, logger.info)
    log_method(message)


class ADBDeviceManager:
    """管理 Android 设备的网络 ADB 开启状态，并提供命令路由"""

    # 全局状态表: device_id -> '开启' | '未开启' | '不支持' | '未知'
    _adb_status_cache = {}
    _cache_lock = threading.Lock()

    # 连接池缓存: ip -> (serial, timestamp_ms)，避免频繁重复 connect/root
    _connection_pool = {}
    _pool_lock = threading.Lock()
    _pool_ttl_ms = 30000  # 连接缓存有效期 30 秒

    @classmethod
    def classify_device(cls, device_id):
        """判断设备分类：'android' 或 'linux' 或 'unknown'"""
        if is_android_device(device_id):
            return "android"
        dev_type = device_id.split('-')[0] if '-' in device_id else device_id
        if dev_type in ['C08L', 'C16L', 'D16', 'D36', 'Q910']:
            return "linux"
        return "unknown"

    @classmethod
    def check_adb_toggle_eligibility(cls, device_infos):
        """判断选中设备能否批量开/关 ADB：必须全部为 Android 且 IP 已就绪。

        Returns:
            ``(eligible, reason)``；不可用时 ``reason`` 说明原因（如包含 Linux 设备）。
        """
        devices = list(device_infos or [])
        if not devices:
            return False, "请先勾选 Android 设备"
        non_android = [
            str(info.get('id', '')) for info in devices
            if not is_android_device(str(info.get('id', '')))
        ]
        if non_android:
            return False, ("仅 Android 设备支持开关 ADB；当前包含非 Android 设备: "
                           + ", ".join(non_android))
        missing_ip = [
            str(info.get('id', '')) for info in devices if not info.get('ip')
        ]
        if missing_ip:
            return False, "设备 IP 未就绪: " + ", ".join(missing_ip)
        return True, ""

    @classmethod
    def get_cached_status(cls, device_id):
        """获取缓存的 ADB 状态"""
        with cls._cache_lock:
            return cls._adb_status_cache.get(device_id, '未开启')

    @classmethod
    def set_cached_status(cls, device_id, status):
        """设置缓存的 ADB 状态"""
        with cls._cache_lock:
            cls._adb_status_cache[device_id] = status

    @classmethod
    def check_internet_adb_enabled(cls, ip, password, device_id, timeout=5):
        """
        检测 Android 设备是否已开启网络 ADB (persist.internet_adb_enable=1)
        通过 plink SSH 执行 getprop，避免 ADB 未连接时无法检测。

        返回: (enabled: bool, current_value: str)
        """
        try:
            plink_exe = get_tool_path('plink.exe')
            cmd = f'echo y | "{plink_exe}" -batch -l root -pw "{password}" "{ip}" "getprop persist.internet_adb_enable"'
            stdout, stderr, returncode = run_command(cmd, timeout=timeout)
            value = stdout.strip() if stdout else ""
            _log("INFO", f"getprop persist.internet_adb_enable for {device_id}({ip}): {value!r}")
            return value == "1", value
        except Exception as e:
            _log("ERROR", f"检测 persist.internet_adb_enable 失败: {e}")
            return False, str(e)

    @classmethod
    def enable_internet_adb(cls, ip, password, device_id,
                            timer_ms=None, adb_mode=ADB_MODE_TCP):
        """
        对 Android 设备开启网络 ADB：
        1. 优先走 MagicPlayer 协议 Set Development（默认 adbMode=tcp, adbTimer=0）
        2. 协议未启用/未生效时回落 plink：setprop 开网络 ADB + 重启 adbd
        3. 统一用 adb connect 实际验证连通性（而非仅 getprop）

        Args:
            timer_ms: 可选临时时长（ms，>0 时设备侧倒计时自动关闭）；None 保持永久
            adb_mode: 可选开启模式（默认 ``tcp``；发节目前置用 ``usb,tcp``）

        返回: (success: bool, message: str)
        """
        try:
            protocol_ok, protocol_msg = cls._try_protocol_enable_wireless_adb(
                ip, device_id, timer_ms=timer_ms, adb_mode=adb_mode)
            if not protocol_ok:
                _log("INFO", f"{device_id} 协议通道不可用（{protocol_msg}），走 plink 兜底")
                cls._enable_internet_adb_via_plink(ip, password, timer_ms=timer_ms)

            _log("INFO", f"正在验证 {device_id} ADB 连通性...")
            ok, serial, detail = cls._verify_adb_connect(ip, device_id)
            if ok:
                source = "协议" if protocol_ok else "plink"
                _log("INFO", f"{device_id} 网络 ADB 已开启（{source}），serial={serial}")
                return True, f"网络 ADB 已开启（{source}），serial={serial}"

            # 协议下发成功但端口未通 → 再用 plink 重启 adbd 后重试一次
            if protocol_ok:
                _log("WARN", f"协议开启后 adb connect 未连通（{detail}），回落 plink 重试")
                cls._enable_internet_adb_via_plink(ip, password, timer_ms=timer_ms)
                ok, serial, detail = cls._verify_adb_connect(ip, device_id)
                if ok:
                    _log("INFO", f"{device_id} 网络 ADB 已开启（plink 兜底），serial={serial}")
                    return True, f"网络 ADB 已开启（plink 兜底），serial={serial}"

            # adb devices 状态 + getprop 仅作为辅助诊断（不再作为成败判据）
            state = ADBService.list_devices().get(f"{ip}:5555", "未列出")
            _, prop_value = cls.check_internet_adb_enabled(ip, password, device_id, timeout=3)
            _log("ERROR", f"{device_id} adb connect 验证失败: adb状态={state}, "
                          f"persist.internet_adb_enable={prop_value!r}, {detail}")
            return False, (f"adb connect 验证失败（adb状态={state}, "
                           f"persist.internet_adb_enable={prop_value!r}）")

        except Exception as e:
            _log("ERROR", f"开启网络 ADB 失败: {e}")
            return False, str(e)

    @classmethod
    def _enable_internet_adb_via_plink(cls, ip, password, timer_ms=None):
        """plink 兜底：setprop 持久化开启网络 ADB + 重启 adbd 服务。

        shortcut: plink 通道无法设置设备侧 ``adbTimer``（只能持久化开启），
        传了临时时长时仅记录告警，需临时 ADB 应走协议通道。
        """
        if timer_ms is not None and int(timer_ms) > 0:
            _log("WARN", f"{ip} plink 兜底只能永久开启网络 ADB，临时时长 {timer_ms}ms 未生效")
        plink_exe = get_tool_path('plink.exe')
        base_cmd = f'echo y | "{plink_exe}" -batch -l root -pw "{password}" "{ip}"'

        # 1. 设置持久化属性开启网络 ADB
        run_command(f'{base_cmd} "setprop persist.internet_adb_enable 1"', timeout=5)
        time.sleep(0.3)

        # 2. 设置 ADB TCP 端口
        run_command(f'{base_cmd} "setprop service.adb.tcp.port 5555"', timeout=5)
        time.sleep(0.3)

        # 3. 重启 adbd 服务
        run_command(f'{base_cmd} "stop adbd"', timeout=5)
        time.sleep(0.5)
        run_command(f'{base_cmd} "start adbd"', timeout=5)
        time.sleep(2)

    @classmethod
    def _try_protocol_enable_wireless_adb(cls, ip, device_id, timer_ms=None,
                                          adb_mode=ADB_MODE_TCP):
        """协议 Set Development 开启 ADB；返回 ``(是否成功, 说明)``。"""
        if not USE_PROTOCOL_QUERY:
            return False, "协议通道未启用"
        kwargs = {}
        if timer_ms is not None:
            kwargs["timer_ms"] = timer_ms
        if adb_mode != ADB_MODE_TCP:
            kwargs["adb_mode"] = adb_mode
        try:
            ok, msg = protocol_enable_wireless_adb(ip, **kwargs)
        except Exception as e:
            _log("WARN", f"{device_id} 协议开启 ADB 异常: {e}")
            return False, f"协议异常: {e}"
        if ok:
            _log("INFO", f"{device_id} 已通过协议下发开启 ADB: {msg}")
        else:
            _log("WARN", f"{device_id} 协议开启 ADB 失败: {msg}")
        return ok, msg

    @classmethod
    def _verify_adb_connect(cls, ip, device_id, attempts=5):
        """adb connect 实际验证连通性；返回 ``(是否连通, serial, 末次诊断)``。

        判据：``adb devices`` 中该 serial 的**状态列必须为 ``device``**。
        ``connected to ...`` 只说明 TCP 已连通，设备仍可能处于 ``offline`` /
        ``unauthorized``；而网络 ADB 的 serial 恒为 ``ip:5555``，因此**不能用**
        「serial 是否以 ``ip:`` 开头」来判断可用性（旧实现的判定 bug）。
        """
        detail = ""
        for _ in range(attempts):
            ADBService.disconnect_device(ip)
            time.sleep(0.2)
            stdout, stderr, rc = ADBService.connect(ip)
            detail = f"rc={rc} stdout={stdout!r} stderr={stderr!r}"
            _log("INFO", f"验证 connect {ip}: {detail}")
            if rc == 0 and "connected" in stdout.lower():
                serial = ADBService.get_online_serial(ip)
                if serial:
                    cls._put_pooled_connection(ip, serial)
                    cls.set_cached_status(device_id, '开启')
                    return True, serial, detail
            time.sleep(1.5)
        return False, "", detail

    @classmethod
    def _get_pooled_connection(cls, ip):
        """检查连接池缓存，返回未过期的 serial 或 None"""
        now = int(time.time() * 1000)
        with cls._pool_lock:
            cached = cls._connection_pool.get(ip)
            if cached and (now - cached[1]) < cls._pool_ttl_ms:
                return cached[0]
        return None

    @classmethod
    def _put_pooled_connection(cls, ip, serial):
        """将连接放入缓存"""
        with cls._pool_lock:
            cls._connection_pool[ip] = (serial, int(time.time() * 1000))

    @classmethod
    def _invalidate_pool(cls, ip):
        """失效指定 IP 的连接缓存"""
        with cls._pool_lock:
            cls._connection_pool.pop(ip, None)

    @classmethod
    def ensure_adb_connected(cls, ip, password, device_id, max_attempts=2,
                             timer_ms=None, adb_mode=ADB_MODE_TCP):
        """
        确保 Android 设备 ADB 已连接。优先使用连接池缓存，减少重复 connect/root。
        流程：
        1. 检查连接池是否已有有效 serial
        2. 直接 adb connect 验证/建立连接
        3. 若失败则通过协议/plink 开启网络 ADB（enable_internet_adb 内部会验证连通性）

        ``timer_ms`` / ``adb_mode`` 仅在需要开启时透传给 :meth:`enable_internet_adb`。

        返回: (success: bool, serial: str)
        """
        # 1. 优先使用缓存
        cached_serial = cls._get_pooled_connection(ip)
        if cached_serial:
            stdout, stderr, rc = run_command(f"{ADB_CMD} -s {cached_serial} shell echo ok", timeout=3)
            if rc == 0:
                cls.set_cached_status(device_id, '开启')
                return True, cached_serial
            cls._invalidate_pool(ip)

        for attempt in range(max_attempts):
            # 2. 直接连接（只断开本设备，避免并行刷新时误伤其它设备）
            ADBService.disconnect_device(ip)
            time.sleep(0.2)
            stdout, stderr, rc = ADBService.connect(ip)
            _log("INFO", f"attempt {attempt + 1} connect {ip}: rc={rc} stdout={stdout!r} stderr={stderr!r}")
            if rc == 0 and "connected" in stdout.lower():
                # 判据同 _verify_adb_connect：状态列必须为 device
                serial = ADBService.get_online_serial(ip)
                if serial:
                    _log("INFO", f"已连接, serial={serial}")
                    cls._put_pooled_connection(ip, serial)
                    cls.set_cached_status(device_id, '开启')
                    return True, serial

            # 3. 直接连接失败，通过 plink 开启网络 ADB（仅最后一次尝试）
            if attempt == max_attempts - 1:
                _log("WARN", f"ADB 直接连接失败，尝试开启网络 ADB: {device_id}")
                ok, msg = cls.enable_internet_adb(
                    ip, password, device_id, timer_ms=timer_ms, adb_mode=adb_mode)
                if ok:
                    # enable_internet_adb 已把成功连接放入连接池
                    cached_serial = cls._get_pooled_connection(ip)
                    if cached_serial:
                        return True, cached_serial
                _log("ERROR", f"开启失败: {msg}")

        cls.set_cached_status(device_id, '未开启')
        return False, ""

    @classmethod
    def should_use_adb(cls, device_id):
        """判断当前设备是否应该优先使用 ADB 执行命令"""
        if cls.classify_device(device_id) != "android":
            return False
        return cls.get_cached_status(device_id) == '开启'

    @classmethod
    def _root_and_reconnect(cls, ip, serial):
        """``adb root`` 后重连，返回新的可用 serial（失败返回空串）。

        与 :meth:`ADBService.pull_file` 的提权流程一致：``adb root`` 会重启 adbd，
        等其起来后重新 ``adb connect`` 才能继续下发命令。
        """
        try:
            run_command(f"{ADB_CMD} -s {serial} root", timeout=10)
        except Exception as exc:  # pylint: disable=broad-except
            _log("WARN", f"adb root 失败 {ip}: {exc}")
            return ""
        time.sleep(3)                      # adbd 重启
        ADBService.connect(ip)
        time.sleep(1)
        new_serial = ADBService.get_online_serial(ip)
        if new_serial:
            cls._put_pooled_connection(ip, new_serial)
        return new_serial or ""

    @classmethod
    def execute_adb_command(cls, ip, serial, command_script, timeout=15):
        """使用 adb -s [serial] shell 执行命令，返回 (stdout, stderr, returncode)。

        ``adb shell`` 默认以 ``uid=2000(shell)`` 运行，而 ``/data`` 下的计数文件由 root
        创建且为 ``0600`` → 读取会被 ``Permission denied``（导出能成功是因为
        ``pull_file`` 内部先 ``adb root``）。因此**遇权限拒绝自动提权一次并重跑**，
        这是所有 adb 命令的公共出口，改这里即可覆盖计数/启动次数等全部读取。
        """

        def _run(ser):
            return run_command(f'{ADB_CMD} -s {ser} shell "{command_script}"', timeout=timeout)

        try:
            stdout, stderr, rc = _run(serial)
            if rc != 0 and "permission denied" in (stderr or "").lower():
                new_serial = cls._root_and_reconnect(ip, serial)
                if new_serial:
                    _log("INFO", f"{ip} 命令被权限拒绝，已 adb root 后重试")
                    stdout, stderr, rc = _run(new_serial)
                    serial = new_serial
                else:
                    _log("WARN", f"{ip} 命令被权限拒绝，且 adb root 不可用")
            # 如果命令因连接断开失败，失效该 IP 缓存，下次重连
            if rc != 0 and stderr and (
                "not found" in stderr.lower() or
                "offline" in stderr.lower() or
                "unauthorized" in stderr.lower() or
                "error" in stderr.lower()
            ):
                _log("WARN", f"ADB 命令执行异常，失效 {ip} 连接池: {stderr}")
                cls._invalidate_pool(ip)
            return stdout, stderr, rc
        except Exception as e:
            _log("ERROR", f"execute_adb_command 异常: {e}")
            cls._invalidate_pool(ip)
            return "", str(e), -1

    @classmethod
    def batch_enable_adb(cls, device_infos, max_workers=4, progress_callback=None):
        """
        批量为 Android 设备开启网络 ADB。

        Args:
            device_infos: [(device_id, ip, password), ...]
            max_workers: 并发线程数
            progress_callback: callable(device_id, status, serial_or_msg)

        Returns:
            dict: {device_id: {'success': bool, 'serial': str, 'msg': str}}
        """
        results = {}

        def _task(item):
            device_id, ip, password = item
            try:
                success, serial = cls.ensure_adb_connected(ip, password, device_id)
                result = {
                    'success': success,
                    'serial': serial if success else "",
                    'msg': '开启成功' if success else '开启失败'
                }
                if progress_callback:
                    progress_callback(device_id, '开启' if success else '未开启', serial)
                return device_id, result
            except Exception as e:
                _log("ERROR", f"batch_enable_adb {device_id} 异常: {e}")
                if progress_callback:
                    progress_callback(device_id, '未开启', str(e))
                return device_id, {'success': False, 'serial': '', 'msg': str(e)}

        android_items = [
            (d_id, ip, pwd) for d_id, ip, pwd in device_infos
            if cls.classify_device(d_id) == 'android'
        ]

        if not android_items:
            return results

        with ThreadPoolExecutor(max_workers=min(len(android_items), max_workers)) as executor:
            futures = {executor.submit(_task, item): item[0] for item in android_items}
            for future in as_completed(futures):
                device_id, result = future.result()
                results[device_id] = result

        return results

#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""节目导出服务：「发送节目」的逆操作。

发送 = 把 ``{model}_project.tar.gz`` 推到设备 ``remote_dir`` 再 ``tar -zxf`` 展开；
导出 = 把这个目录重新打成 ``project.tar.gz`` 拉回本地。

包名与格式沿用手册既有做法（参考项目「文件工具箱 → 节目导出」）：固定
``project.tar.gz``，本地落盘 ``<导出目录>/<设备ID>/project.tar.gz``（按设备ID建子目录，
避免多台同名覆盖；与截图 ``screenshot/<设备ID>/`` 同一惯例）。

设备端打包口径按机型分两种：
- 安卓（``/data/media/0/MagicPlayer``）：只打 ``PlayTask Resource``（与参考实现一致，
  不含 ``State/input_source``）；
- Linux（``/root/Box/project``）：打包该目录全部内容（发送流程就是把这个包解在这里）。

导出完成后清理设备端临时包，不留残留。
"""

import os

from business.program_package import PROGRAM_ARCHIVE, format_size
from data_models import OperationResult
from device_config import get_upgrade_config
from service.logging_service import get_logger
from service.tool_service import ToolService

logger = get_logger(__name__)


class ProgramExportService:
    """节目导出（设备端打包 → 拉取 → 清理）。"""

    @staticmethod
    def local_path(export_base: str, device_id: str) -> str:
        """导出落盘路径：``<导出目录>/<设备ID>/project.tar.gz``。"""
        return os.path.join(export_base, device_id, PROGRAM_ARCHIVE)

    @staticmethod
    def build_pack_command(remote_dir: str, is_android: bool, archive: str = PROGRAM_ARCHIVE) -> str:
        """设备端打包命令（导出核心口径）。"""
        if is_android:
            return f"cd {remote_dir} && rm -f {archive} && tar -zcf {archive} PlayTask Resource"
        # Linux：--exclude 排除自身，避免 tar 边写边读同一个文件
        return f"cd {remote_dir} && rm -f {archive} && tar -zcf {archive} --exclude={archive} ."

    @staticmethod
    def export_program(device_id: str, ip: str, password: str,
                       export_base: str) -> OperationResult:
        """导出一台设备的当前节目；成功时 ``data`` 为本地包路径。"""
        dev_type = device_id.split("-")[0] if "-" in device_id else device_id
        config = get_upgrade_config(dev_type)
        if not config:
            return OperationResult(
                False, error=f"{device_id} 未在 device_info.json 中找到 {dev_type} 的发送节目配置")

        remote_dir = config["remote_dir"]
        remote_archive = f"{remote_dir}/{PROGRAM_ARCHIVE}"
        try:
            command = ProgramExportService.build_pack_command(
                remote_dir, ToolService.is_android_device(device_id))
            # 节目目录是 0700 属主应用的私有目录 → 必须 root 执行（Android 走 adb(root)）
            stdout, stderr, returncode = ToolService.execute_command(
                device_id, ip, password, command, ".", prefer_root=True)
            if returncode != 0:
                return OperationResult(
                    False, error=f"{device_id} 设备端打包节目失败 - {stderr.strip() or f'返回码 {returncode}'}")

            stdout, stderr, returncode = ToolService.execute_command(
                device_id, ip, password, f"ls -l {remote_archive}", ".", prefer_root=True)
            if returncode != 0 or not (stdout or "").strip():
                return OperationResult(False, error=f"{device_id} 设备端未生成节目包: {remote_archive}")

            local_file = ProgramExportService.local_path(export_base, device_id)
            os.makedirs(os.path.dirname(local_file), exist_ok=True)
            stdout, stderr, returncode = ToolService.pull_file(
                device_id, ip, password, remote_archive, local_file)
            if returncode != 0 or not os.path.isfile(local_file):
                return OperationResult(
                    False, error=f"{device_id} 拉取节目包失败 - {stderr.strip() or f'返回码 {returncode}'}")
            size = os.path.getsize(local_file)
            if size == 0:
                return OperationResult(False, error=f"{device_id} 拉取的节目包为空: {local_file}")

            logger.info("%s 节目导出成功: %s（%s）", device_id, local_file, format_size(size))
            return OperationResult(True, data=local_file)
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning("%s 导出节目异常: %s", device_id, exc)
            return OperationResult(False, error=f"{device_id} 导出节目失败 - {exc}")
        finally:
            # 设备端临时包必须清掉：留着会随下次发送/导出的节目目录混入无关文件
            try:
                ToolService.execute_command(
                    device_id, ip, password, f"rm -f {remote_archive}", ".", prefer_root=True)
            except Exception:  # pylint: disable=broad-except
                logger.warning("%s 清理设备端临时包失败: %s", device_id, remote_archive)

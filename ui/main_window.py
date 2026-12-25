import time
from PySide6.QtCore import QTimer, QThread, Signal
from PySide6.QtWidgets import (QApplication, QMessageBox, QDialog, QWidget,
                              QVBoxLayout, QHBoxLayout, QLabel, QLineEdit,
                              QPushButton, QGroupBox, QGridLayout, QFileDialog,
                              QScrollArea)
from datetime import datetime
import os
import re

from .base_window import BaseWindow
from .control_panel import (
    CAP_CLEAR_HISTORY, CAP_COUNT_INIT, CAP_EXPORT_PROGRAM, CAP_SCREENSHOT,
    CAP_SEND_PROGRAM, CAP_START_COUNT, ControlPanel, is_screenshot_supported,
)
from .device_list_view import DeviceListView
from .device_refresh_controller import DeviceRefreshController
from .error_log_manager import ErrorLogManager
from .excel_exporter import ExcelExporter, build_query_result_filename
from .format_utils import format_duration
from .query_result_presenter import QueryResultPresenter
from .result_display_view import ResultDisplayView
from .monitor_thread import MonitorThread
from .serial_query_manager import SerialQueryManager
from .workers.adb_enable_worker import AdbControlWorker
from .workers.background_discovery_worker import BackgroundDiscovery
from .workers.clear_history_worker import ClearHistoryWorker
from .workers.monitor_first_check_worker import MonitorFirstCheckWorker
from .workers.program_export_worker import ProgramExportWorker
from .workers.protocol_program_worker import ProtocolProbeWorker, ProtocolProgramWorker
from .workers.ssh_status_worker import SshStatusWorker
from .workers.update_check_worker import UpdateCheckWorker

from business.device_monitor_service import build_monitor_summary
from device_config import get_init_config, get_upgrade_config
from service.tool_service import ToolService
from service.device_utils import (
    device_filter_reason, is_android_device, is_supported_device,
)
from service.file_service import FileService
from service.logging_service import get_logger
from service.protocol import get_protocol_query_service
from service.task_control import GLOBAL_TASK
from config import (
    get_base_dir, tool_path, program_path,
    BACKGROUND_DISCOVERY_ENABLED, PROGRAM_EXPORT_DIR, DEFAULT_SCREENSHOT_PATH,
    EXCEL_DIR, QUERY_MAX_WORKERS,
)
from .dialogs import (
    ClearHistoryDialog, CommManagerDialog, CountInitConfirmDialog, ProgramParseDialog,
    ScreenshotPreviewDialog, UpgradeConfirmDialog,
)
from service.comm_settings import (
    CommSettings, apply_runtime_flags, current_settings, is_channel_enabled,
    load_comm_settings, save_comm_settings, set_current_settings,
)

logger = get_logger(__name__)


class SshControlWorker(QThread):
    """逐台批量开/关 SSH：按设备类型分流到各自协议。

    - Android：MagicPlayer ``Set Development{sshEnable,sshTimer}``（TCP 10001），
      加密优先、失败明文重试一次（由 :func:`service.protocol.set_query.set_ssh` 实现）；
    - Linux 常规系列：SDK 1.0 ``SetSshEnable``（TCP 9527，AES 受保护通道）。
    """

    progress_signal = Signal(str)
    device_done = Signal(str, bool, str)   # device_id, 是否成功, 说明
    finished_signal = Signal(int, int)     # 成功数, 总数
    progress_count = Signal(int, int)      # 已处理台数（成功+失败）, 总台数
    device_elapsed = Signal(str, float)    # device_id, 单台耗时（秒）

    def __init__(self, devices, action="enable", timer_ms=0, parent=None):
        super().__init__(parent)
        if action not in ("enable", "disable"):
            raise ValueError(f"非法 action: {action!r}")
        self._devices = list(devices)
        self.action = action
        self._timer_ms = int(timer_ms)
        self._should_stop = False

    def stop(self) -> None:
        """请求停止（协作式，当前设备处理完即退出）。"""
        self._should_stop = True

    @property
    def was_stopped(self) -> bool:
        """是否因「中断任务」提前退出。"""
        return self._should_stop

    def run(self) -> None:
        from service import ssh_service
        from service.device_utils import is_android_device

        ok_count = 0
        total = len(self._devices)
        done = 0
        verb = "开启" if self.action == "enable" else "关闭"
        for device_id, ip in self._devices:
            if self._should_stop:
                break
            self.progress_signal.emit(f"正在{verb} {device_id} ({ip}) 的 SSH ...")
            started = time.monotonic()
            try:
                if is_android_device(device_id):
                    from service.protocol.set_query import set_ssh
                    if self.action == "enable":
                        ok, message = set_ssh(ip, True, self._timer_ms)
                    else:
                        ok, message = set_ssh(ip, False, None)
                    message = f"{message}（Android MagicPlayer TCP 10001）"
                elif self.action == "enable":
                    ok, message = ssh_service.set_linux_ssh(
                        ip, True, self._timer_ms, device_id=device_id)
                else:
                    ok, message = ssh_service.set_linux_ssh(
                        ip, False, 0, device_id=device_id)
            except Exception as exc:  # pylint: disable=broad-except
                logger.warning("设备 %s 协议%s SSH 异常: %s", device_id, verb, exc)
                ok, message = False, f"协议异常: {exc}"
            elapsed = time.monotonic() - started
            logger.info("设备 %s %s SSH %s，耗时 %s",
                        device_id, verb, "成功" if ok else "失败",
                        format_duration(elapsed))
            if ok:
                ok_count += 1
            done += 1
            self.device_elapsed.emit(device_id, elapsed)
            self.device_done.emit(device_id, ok, message)
            self.progress_count.emit(done, total)
        self.finished_signal.emit(ok_count, total)


def check_ssh_toggle_eligibility(device_infos, settings=None):
    """选中设备能否批量开关 SSH（按设备类型分别判断；支持 Android+Linux 混合）。

    - Android：10001 MagicPlayer ``Set Development{sshEnable,sshTimer}``；
    - Linux 常规系列（含 Q910）：9527 SDK1.0 ``SetSshEnable``；
    - 对应协议通道在「通信管理」中关闭 / IP 未就绪 / 未知型号 → 禁用并给出原因。
    """
    devices = list(device_infos or [])
    if not devices:
        return False, "请先勾选 Android 或 Linux 常规系列设备"
    import config as app_config
    if not getattr(app_config, "USE_PROTOCOL_QUERY", True):
        return False, "协议通道未启用（USE_PROTOCOL_QUERY=False），无法远程开关 SSH"
    from service import ssh_service
    from service.device_utils import is_android_device

    comm = settings or current_settings()
    unsupported = []
    missing_ip = []
    for info in devices:
        device_id = str(info.get('id', '') or '')
        if is_android_device(device_id):
            if not is_channel_enabled(device_id, comm):
                unsupported.append(
                    f"{device_id}（通信管理中已关闭 10001（Android 设备）监听）")
                continue
        elif ssh_service.is_linux_device(device_id):
            if not is_channel_enabled(device_id, comm):
                unsupported.append(
                    f"{device_id}（通信管理中已关闭 9527（Linux 设备）监听）")
                continue
        else:
            unsupported.append(f"{device_id}（未知设备类型，无法远程开关 SSH）")
            continue
        if not info.get('ip'):
            missing_ip.append(device_id)
    if unsupported:
        return False, "以下设备不支持远程开关 SSH：" + "；".join(unsupported)
    if missing_ip:
        return False, "设备 IP 未就绪: " + ", ".join(missing_ip)
    return True, ""


class MainWindow(BaseWindow):
    """主窗口类，作为控制器协调各个组件的工作"""
    
    def __init__(self):
        super().__init__()
        
        # 初始化变量
        self.devices = None
        self.monitor_thread = None
        self.monitor_check_worker = None
        self._monitor_check_params = None
        self._monitor_check_started_at = None
        self._monitor_check_failures = {}
        self._closing = False
        self.serial_manager = None
        self.switch_log_file = None
        self.query_count = [0]
        self.dev_type = ControlPanel().dev_type
        self.error_log_manager = ErrorLogManager(self.log)
        self.excel_exporter = ExcelExporter(self.log)
        self.query_presenter = QueryResultPresenter(self.log, self.format_time_to_minute)
        self.refresh_controller = DeviceRefreshController(self)
        self.enable_adb_worker = None
        self.enable_ssh_worker = None
        # 通信管理设置：启动即加载并应用（持久化在 output/comm_settings.json）
        self.comm_settings = load_comm_settings()
        set_current_settings(self.comm_settings)
        apply_runtime_flags(self.comm_settings)
        self._manual_find_enabled = self.comm_settings.manual_find_enabled
        self._manual_targets = self.comm_settings.manual_targets
        self.background_discovery = BackgroundDiscovery(
            self, interval_ms=int(self.comm_settings.heartbeat_interval_seconds * 1000))
        # 设备类型输入框（可编辑）连续变更时先作废旧代次，再合并为一次新扫描
        self._dev_type_debounce = QTimer(self)
        self._dev_type_debounce.setSingleShot(True)
        self._dev_type_debounce.setInterval(300)
        self._dev_type_debounce.timeout.connect(self.refresh_device_list)
        self._ssh_status_worker = None
        self._ssh_status_pending = False
        self._ssh_status_token = 0
        self._ssh_status_timer = QTimer(self)
        self._ssh_status_timer.setSingleShot(True)
        self._ssh_status_timer.timeout.connect(self._start_ssh_status_readback)
        self.clear_history_worker = None
        self.program_export_worker = None
        self.protocol_program_worker = None
        self._protocol_probe_workers = set()
        self._protocol_probe_token = 0
        self._linux_protocol_cache = {}
        self._protocol_send_total = 0
        self._protocol_send_done = 0
        self._protocol_send_ok = 0
        self._protocol_send_running = False
        self._protocol_send_started_at = None
        self._protocol_send_failures = {}
        self._protocol_send_device_elapsed = {}
        self._program_export_started_at = None
        self._program_export_done = 0
        self._program_export_total = 0
        self._program_export_failures = {}
        self._program_export_device_elapsed = {}
        self._adb_started_at = None
        self._adb_done = 0
        self._adb_total = 0
        self._adb_action = "enable"
        self._adb_failures = {}
        self._adb_device_elapsed = {}
        self._ssh_started_at = None
        self._ssh_done = 0
        self._ssh_total = 0
        self._ssh_action = "enable"
        self._ssh_failures = {}
        self._ssh_device_elapsed = {}
        self._query_device_elapsed = {}
        self._query_failed_reasons = {}
        self._last_query_progress = (0, 0)
        self._device_info_started = {}
        self._device_info_logged = set()
        self._refresh_started_at = None
        self._update_worker = None
        
        # 启动时最大化窗口
        self.showMaximized()
        
        # 查询相关的变量
        self.successful_devices = []
        self.failed_devices = []
        self.not_applicable_devices = []
        self.current_query_type = None
        self._query_results = {}
        """最近一次「查询全部信息」的逐台结构化结果缓存：device_id -> 条目"""
        self._query_meta = {}
        """本轮查询设备的 IP / 系统类型，用于给结果条目补齐展示字段"""
        self.getdevice_num = 0
        self._discovered_count = 0
        self._filtered_devices = []
        self._task_started_at = None
        self._task_started_wall = None
        self._monitor_started_at = None
        
        # 初始化日志文件
        base_dir = get_base_dir(self.dev_type)
        FileService.init_log_files(base_dir)
        
        # 创建并初始化各个组件
        self.init_components()
        
        # 连接信号和槽
        self.connect_signals_slots()
        
        # 完成布局
        self.finalize_layout()

        # 上次未完成的任务（含程序被关闭/意外退出）：启动即点亮「继续未完成」
        self._restore_pending_task()

        # 设备重启后（程序启动）自动检测更新：按配置延迟触发；失败静默、不阻塞主流程；
        # 已下载的更新由 main.py 在下次启动最早处自动应用。
        self._start_startup_update_check()

        # self.refresh_device_list()

    def init_components(self):
        """初始化各个组件"""
        # 创建控制面板
        self.control_panel = ControlPanel()
        
        # 创建设备列表视图
        self.device_list_view = DeviceListView()
        
        # 创建结果显示视图
        self.result_display_view = ResultDisplayView()
        
        # 添加控制面板到主布局（高度随内容，剩余纵向空间由分割器/设备列表占用）
        self.main_layout.addWidget(self.control_panel, 0)
        
        # 添加设备列表和结果显示到分割器
        self.add_widget_to_splitter(self.device_list_view)
        self.add_widget_to_splitter(self.result_display_view)
        
    def connect_signals_slots(self):
        """连接信号与槽"""
        # 控制面板信号连接
        self.control_panel.refresh_button.clicked.connect(self.refresh_device_list)
        self.control_panel.enable_adb_clicked.connect(self.enable_adb_for_selected)
        self.control_panel.disable_adb_clicked.connect(self.disable_adb_for_selected)
        self.control_panel.enable_ssh_clicked.connect(self.enable_ssh_for_selected)
        self.control_panel.disable_ssh_clicked.connect(self.disable_ssh_for_selected)
        self.control_panel.clear_history_clicked.connect(self.clear_history_data)
        self.control_panel.stop_task_clicked.connect(self.interrupt_tasks)
        self.control_panel.resume_task_clicked.connect(self.resume_last_task)
        self.control_panel.dev_type_combo.currentTextChanged.connect(self.on_dev_type_changed)
        # 修复：连接到正确的start_monitor_clicked信号，而不是按钮的clicked信号
        self.control_panel.start_monitor_clicked.connect(self.start_monitor)
        self.control_panel.stop_monitor_button.clicked.connect(self.stop_monitor)
        # 添加查询信号连接
        self.control_panel.query_selected_clicked.connect(self.query_selected)
        self.control_panel.export_query_results_clicked.connect(self.export_query_results)
        self.control_panel.export_program_clicked.connect(self.export_program)
        self.control_panel.preview_screenshot_clicked.connect(self.preview_screenshot)
        self.control_panel.protocol_program_clicked.connect(self.protocol_send_program)
        self.control_panel.comm_manage_clicked.connect(self.open_comm_manager)
        self.control_panel.status_message.connect(self.on_control_status_message)
        
        # 设备列表信号连接
        self.device_list_view.device_selected.connect(self.on_device_selected)
        self.device_list_view.device_list_updated.connect(self.on_device_list_updated)
        ssh_column_check = self.device_list_view.column_checkboxes.get(11)
        if ssh_column_check is not None:
            ssh_column_check.checkStateChanged.connect(self._on_ssh_column_toggled)
        
        # 结果显示信号连接
        self.result_display_view.clear_log_clicked.connect(self.on_clear_log)

        # 设备刷新控制器信号连接
        self.refresh_controller.progress.connect(self.control_panel.update_refresh_status)
        self.refresh_controller.devices_ready.connect(self.on_devices_ready)
        self.refresh_controller.discovery_completed.connect(self.on_discovery_completed)
        self.refresh_controller.device_found.connect(self.on_device_found)
        self.refresh_controller.device_row_updated.connect(self.on_device_row_updated)
        self.refresh_controller.failed.connect(self.on_refresh_failed)
        self.refresh_controller.finished.connect(self.on_refresh_finished)

        # 后台心跳找卡：仅在设备上下线时通知（监控未运行时才跑）
        self.background_discovery.changed.connect(self.on_background_devices_changed)

    def refresh_android_device_info_after_adb(self, device_id, ip, password):
        """
        Android 设备 ADB 开启后，重新获取并刷新设备列表中的 MAC、设备名、系统类型、版本等信息。
        使用 ADB 方式获取，避免再次走 SSH 造成延迟。
        """
        try:
            from service.adb_device_manager import ADBDeviceManager
            from service.adb_service import ADBService
            from service.tool_service import ToolService
            from service.device_utils import ADB_CMD

            if not ADBDeviceManager.should_use_adb(device_id):
                return

            success, serial = ADBDeviceManager.ensure_adb_connected(ip, password, device_id)
            if not success:
                return

            # 使用 adb -s serial shell 批量获取信息
            mac_cmd = f'{ADB_CMD} -s {serial} shell cat /sys/class/net/eth0/address'
            name_cmd = f'{ADB_CMD} -s {serial} shell getprop ro.product.model'
            version_cmd = f'{ADB_CMD} -s {serial} shell getprop ro.build.version'

            mac_stdout, _, _ = ToolService.run_command(mac_cmd, timeout=5)
            name_stdout, _, _ = ToolService.run_command(name_cmd, timeout=5)
            version_stdout, _, _ = ToolService.run_command(version_cmd, timeout=5)

            mac_address = mac_stdout.strip() if mac_stdout else 'N/A'
            device_name = name_stdout.strip() if name_stdout else 'N/A'
            ota_version = version_stdout.strip() if version_stdout else 'N/A'
            system_type = 'Android'

            # 主版本通过 dumpsys package 获取（播放器版本）
            main_version = 'N/A'
            dumpsys_cmd = f'{ADB_CMD} -s {serial} shell dumpsys package cn.huidu.lcd.player'
            dumpsys_out, _, _ = ToolService.run_command(dumpsys_cmd, timeout=10)
            if dumpsys_out:
                for line in dumpsys_out.strip().split('\n'):
                    if 'versionName' in line:
                        parts = line.split('=', 1)
                        if len(parts) > 1:
                            main_version = parts[1].strip()
                            break

            # 刷新 UI 表格
            self.device_list_view.update_device_info_field(device_id, 'mac_address', mac_address)
            self.device_list_view.update_device_info_field(device_id, 'device_name', device_name)
            self.device_list_view.update_device_info_field(device_id, 'system_type', system_type)
            self.device_list_view.update_device_info_field(device_id, 'ota_version', ota_version)
            self.device_list_view.update_device_info_field(device_id, 'main_version', main_version)
            self.device_list_view.update_device_info_field(device_id, 'adb_status', '开启')

            # 同步刷新 self.devices 中的数据
            for info in (self.devices or []):
                if info.get('id') == device_id:
                    info['mac_address'] = mac_address
                    info['device_name'] = device_name
                    info['system_type'] = system_type
                    info['ota_version'] = ota_version
                    info['main_version'] = main_version
                    info['adb_status'] = '开启'
                    break
        except Exception as e:
            logger.warning("[MainWindow] ADB 开启后刷新设备信息失败 %s: %s", device_id, e)

    def handle_error(self, error_msg, device_id, ip):
        """处理监控线程发送的错误信号"""
        self.error_log_manager.handle(error_msg, device_id, ip)

    def on_dev_type_changed(self, text):
        """设备类型/筛选条件改变：立即作废旧代次，并合并连续输入为一次新扫描。"""
        self.dev_type = text
        # 重新初始化日志文件
        base_dir = get_base_dir(self.dev_type)
        FileService.init_log_files(base_dir)
        if getattr(self, '_closing', False):
            return
        # 作废旧代次：在途扫描/补全的结果一律丢弃，不再回写新筛选的表格
        self.control_panel.set_scan_running(True)
        timer = getattr(self, '_dev_type_debounce', None)
        if timer is not None:
            timer.start()
        self.refresh_controller.cancel()
        if timer is None:
            self.refresh_device_list()
    
    def on_monitor_check_progress(self, done, total):
        """首次检查进度：状态栏 + 控制面板刷新状态同步更新（主线程槽）。"""
        if self._closing:
            return
        worker = self.monitor_check_worker
        if worker is not None and worker.was_stopped:
            self._set_task_status(
                f"任务：首次检查 {done}/{total}（正在中断…）", is_warning=True)
        else:
            self._set_task_status(f"任务：首次检查 {done}/{total}")
        self.control_panel.update_refresh_status(f"首次检查 {done}/{total}")

    def _finish_first_check_ui(self, checked, total, interrupted=False, elapsed_text="未知"):
        """首次检查未进入正式监控时恢复按钮与任务状态（保留完成/中断汇总）。"""
        self.control_panel.set_first_check_running(False)
        state = "已中断" if interrupted else "完成"
        self.control_panel.update_refresh_status(f"首次检查 {state} {checked}/{total}")
        self.control_panel.set_task_running(self._other_tasks_running())
        if interrupted:
            self._set_task_status(
                f"任务：首次检查 已中断 {checked}/{total}（耗时 {elapsed_text}）",
                is_warning=True)
        elif not self._any_task_running():
            self._set_task_status(
                f"任务：首次检查 完成 {checked}/{total}（耗时 {elapsed_text}）")

    def _format_elapsed_since(self, started_at):
        """距 ``started_at`` 的总耗时文本；未开始返回「未知」。"""
        if started_at is None:
            return "未知"
        return format_duration(max(0.0, time.monotonic() - started_at))

    def _record_first_check_log(self, message):
        """首次检查逐台日志：统一时间戳，并收集失败设备 ID/原因供结束汇总。"""
        self.log(message)
        match = re.match(
            r"^设备\s+(\S+)\s*\([^)]*\)\s*"
            r"(离线或无法连接|存在错误|设备时间获取失败|启动时间获取失败|"
            r"启动次数获取失败|截图失败|截图时出错)(?:[:：]\s*)?(.*)$",
            message or "")
        if not match:
            return
        device_id = match.group(1)
        kind = match.group(2)
        detail = re.sub(r"（耗时 [^）]*）$", "", (match.group(3) or "").strip()).strip()
        reason = f"{kind}: {detail}" if detail else kind
        if not hasattr(self, '_monitor_check_failures'):
            self._monitor_check_failures = {}
        self._monitor_check_failures.setdefault(device_id, []).append(reason)

    def on_monitor_check_finished(self, result):
        """首次检查结束（或中断）：按已完成设备出原摘要，确认后启动正式监控。"""
        worker, self.monitor_check_worker = self.monitor_check_worker, None
        params, self._monitor_check_params = self._monitor_check_params, None
        if self._closing:
            return
        result = result if isinstance(result, dict) else {}
        total = int(result.get('total') or 0)
        processed_devices = list(result.get('devices') or [])
        checked = len(processed_devices)
        stopped = bool(result.get('stopped', bool(worker is not None and worker.was_stopped)))
        elapsed_text = self._format_elapsed_since(
            getattr(self, '_monitor_check_started_at', None))
        self._monitor_check_started_at = None

        if stopped:
            self.log(f"首次检查已中断：已处理 {checked}/{total} 台，总耗时 {elapsed_text}，"
                     f"已完成设备的检查结果保留", is_warning=True, stamp=True)
        else:
            self.log(f"首次检查完成：已处理 {checked}/{total} 台，总耗时 {elapsed_text}",
                     stamp=True)
        for device_id, reasons in getattr(self, '_monitor_check_failures', {}).items():
            unique = list(dict.fromkeys(reasons))
            self.log(f"首次检查失败设备：{device_id} - {'；'.join(unique)}", is_error=True)

        if not processed_devices or not params:
            self.log("首次检查没有可用的检查结果，已结束", is_warning=True)
            self._finish_first_check_ui(
                checked, total, interrupted=stopped, elapsed_text=elapsed_text)
            return

        summary = build_monitor_summary(
            processed_devices,
            result.get('online_count', 0),
            result.get('offline_count', 0),
            result.get('error_count', 0),
            result.get('first_time_data', {}),
            self.dev_type,
            params['delay_time'],
            params['monitor_time'],
            params['monitor_boot'],
            params['monitor_start_count'],
            params['capture_screenshot'],
            result.get('time_failed_devices', []),
            result.get('boot_failed_devices', []),
            result.get('start_count_failed_devices', []),
            result.get('screenshot_failed_devices', []),
        )
        self.log(summary)

        # 弹窗确认（与改造前同一文案/默认按钮）
        reply = QMessageBox.question(
            self, "监控确认",
            f"{summary}\n\n是否开始正式监控？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No
        )
        if reply == QMessageBox.StandardButton.No:
            self.log("监控已取消")
            self._finish_first_check_ui(
                checked, total, interrupted=stopped, elapsed_text=elapsed_text)
            return

        # 开始正式监控
        self.log("开始正式监控任务...")
        # 监控运行期间不需要后台心跳（避免与监控取数竞争）
        self.background_discovery.stop()
        self._launch_monitor(
            params['delay_time'], params['monitor_time'], params['monitor_boot'],
            params['monitor_start_count'], params['capture_screenshot'],
            params['screenshot_path'], processed_devices,
            result.get('first_time_data', {}),
            result.get('screenshot_failed_devices', []),
            result.get('time_failed_devices', []),
            result.get('boot_failed_devices', []),
            result.get('start_count_failed_devices', []))

    def start_monitor(self, delay_time, monitor_time, monitor_boot, monitor_start_count,
                       capture_screenshot=False, screenshot_path="./screenshot"):
        """开始监控：校验后在后台线程并发做首次检查，立即返回不阻塞 GUI。"""
        if len(self.device_list_view.get_devices()) == 0:
            self.log("请先刷新设备列表")
            return

        selected_devices = [dict(info) for info in
                            self.device_list_view.get_selected_devices_info()]
        if not selected_devices:
            self.log("请先选择要监控的设备")
            return

        if self.monitor_thread and self.monitor_thread.isRunning():
            self.log("监控已经在运行中")
            return
        if self.monitor_check_worker and self.monitor_check_worker.isRunning():
            self.log("首次检查正在进行中，请等待或点击「中断任务」")
            return

        total = len(selected_devices)
        self._monitor_check_params = {
            'delay_time': delay_time,
            'monitor_time': monitor_time,
            'monitor_boot': monitor_boot,
            'monitor_start_count': monitor_start_count,
            'capture_screenshot': capture_screenshot,
            'screenshot_path': screenshot_path,
        }
        # 第一次获取设备信息，检测设备在线情况和可执行性
        self._monitor_check_started_at = time.monotonic()
        self._monitor_check_failures = {}
        self.log("开始第一次获取设备信息，检测设备在线情况...")
        self.log(f"首次检查 {total} 台设备（并发上限 {min(total, QUERY_MAX_WORKERS)}）...")
        self.control_panel.set_first_check_running(True)
        self.control_panel.set_task_running(True)
        self._set_task_status(f"任务：首次检查 0/{total}")
        self.control_panel.update_refresh_status(f"首次检查 0/{total}")

        self.monitor_check_worker = MonitorFirstCheckWorker(
            selected_devices, self.dev_type, monitor_time, monitor_boot,
            monitor_start_count, capture_screenshot, screenshot_path, self)
        self.monitor_check_worker.progress_signal.connect(self.on_monitor_check_progress)
        self.monitor_check_worker.log_signal.connect(self._record_first_check_log)
        self.monitor_check_worker.finished_signal.connect(self.on_monitor_check_finished)
        self.monitor_check_worker.finished.connect(self.monitor_check_worker.deleteLater)
        self.monitor_check_worker.start()

    def _launch_monitor(self, delay_time, monitor_time, monitor_boot,
                         monitor_start_count, capture_screenshot,
                         screenshot_path, selected_devices,
                         first_time_data, screenshot_failed_devices,
                         time_failed_devices, boot_failed_devices,
                         start_count_failed_devices):
        """创建 MonitorConfig 并启动监控线程"""
        from data_models import MonitorConfig
        monitor_config = MonitorConfig(
            dev_type=self.dev_type,
            delay_time=delay_time,
            monitor_time=monitor_time,
            monitor_boot=monitor_boot,
            monitor_start_count=monitor_start_count,
            capture_screenshot=capture_screenshot,
            screenshot_path=screenshot_path,
            selected_devices=selected_devices,
            first_time_data=first_time_data,
            screenshot_failed_devices=screenshot_failed_devices,
            time_failed_devices=time_failed_devices,
            boot_failed_devices=boot_failed_devices,
            start_count_failed_devices=start_count_failed_devices,
        )
        self.monitor_thread = MonitorThread(monitor_config)

        self.monitor_thread.update_signal.connect(self.log)
        self.monitor_thread.device_list_signal.connect(self.on_device_list_updated)
        self.monitor_thread.status_signal.connect(self.update_status_bar)
        self.monitor_thread.error_signal.connect(self.handle_error)
        self.monitor_thread.monitor_result_signal.connect(self.on_monitor_result)
        self.monitor_thread.progress_signal.connect(self.on_monitor_round_progress)

        self.monitor_thread.start()
        self.control_panel.set_monitor_status(True)
        self.control_panel.set_task_running(True)
        self._set_task_status(f"任务：监控中（{len(selected_devices)} 台）")

        suffix = "，同时获取运行画面" if capture_screenshot else ""
        type_name = "所有类型的设备" if self.dev_type == 'A-B-C-D-H' else f"{self.dev_type} 类型设备"
        self._monitor_started_at = time.monotonic()
        self.log(f"开始监控{type_name}，查询间隔为 {delay_time} 秒{suffix}", stamp=True)

    def on_monitor_round_progress(self, round_no, done, total):
        """监控每轮设备级进度（主线程槽）：状态栏显示 ``监控第N轮 x/y``。"""
        if self._closing:
            return
        self._set_task_status(f"任务：监控第{round_no}轮 {done}/{total}")
    
    def stop_monitor(self):
        """停止监控"""
        try:
            if self.monitor_thread:
                if self.monitor_thread.isRunning():
                    self.monitor_thread.stop()
                # 断开信号连接，防止重复连接
                try:
                    self.monitor_thread.update_signal.disconnect(self.log)
                except TypeError:
                    pass
                try:
                    self.monitor_thread.device_list_signal.disconnect(self.on_device_list_updated)
                except TypeError:
                    pass
                try:
                    self.monitor_thread.status_signal.disconnect(self.update_status_bar)
                except TypeError:
                    pass
                try:
                    self.monitor_thread.error_signal.disconnect(self.handle_error)
                except TypeError:
                    pass
                try:
                    self.monitor_thread.monitor_result_signal.disconnect(self.on_monitor_result)
                except TypeError:
                    pass
                try:
                    self.monitor_thread.progress_signal.disconnect(self.on_monitor_round_progress)
                except TypeError:
                    pass
                self.monitor_thread = None
                
                # 更新控制面板状态
                self.control_panel.set_monitor_status(False)
                
                elapsed = (self._format_duration(time.monotonic() - self._monitor_started_at)
                           if self._monitor_started_at else "未知")
                self._monitor_started_at = None
                self.log(f"监控已停止（本次已运行 {elapsed}）", stamp=True)
                self.control_panel.set_task_running(self._any_task_running())
                if not self._any_task_running():
                    self._set_task_status("任务：空闲")
        except Exception as e:
            self.log(f"停止监控时出错: {str(e)}", is_error=True)
            # 无论如何都要确保按钮状态正确
            self.control_panel.set_monitor_status(False)
            self.monitor_thread = None
            self.control_panel.set_task_running(self._any_task_running())

        # 监控停止后恢复后台心跳找卡（监控未运行期间保持设备上下线感知）
        self._sync_background_discovery()
    
    def on_device_list_updated(self, devices):
        """设备列表更新时的处理"""
        # 检查设备数量是否有变化
        if len(devices) != len(self.device_list_view.get_devices()) and self.monitor_thread and self.monitor_thread.isRunning():
            difference_count = abs(len(devices) - len(self.device_list_view.get_devices()))
            if len(devices) < len(self.device_list_view.get_devices()):
                # 使用警告级别而不是错误级别
                self.log(f"警告: 设备离线，设备数量从 {len(self.device_list_view.get_devices())} 台减少到 {len(devices)} 台", is_warning=True)
                
                # 更新刷新状态标签
                self.control_panel.update_refresh_status(
                    f"当前设备数: {len(devices)} (减少{difference_count}台)",
                    is_error=True
                )
                
                # 写入错误日志
                offline_devices = []
                current_device_ids = {device_info['id'] for device_info in self.device_list_view.get_devices()}
                # 检查devices的格式并相应处理
                if devices and isinstance(devices[0], dict):
                    new_device_ids = {device_info['id'] for device_info in devices}
                else:
                    new_device_ids = {device_id for device_id, _ in devices}
                for device_id in current_device_ids:
                    if device_id not in new_device_ids:
                        offline_devices.append(device_id)
                if offline_devices:
                    # 单独记录每个离线设备的错误日志
                    for device_id in offline_devices:
                        # 查找设备的IP和密码信息
                        device_info = next((d for d in self.device_list_view.get_devices() if d['id'] == device_id), None)
                        ip = device_info.get('ip', 'N/A') if device_info else 'N/A'
                        password = device_info.get('password', 'N/A') if device_info else 'N/A'
                        
                        # 优化错误格式，使其与file_service.py中的格式匹配
                        errors = [{
                            'type': '设备离线',
                            'process': f'设备ID: {device_id}, IP: {ip}',
                            'difference': '设备从监控列表中消失'
                        }]
                        # 构建正确的错误信息字典格式
                        error_info = {
                            "时间": datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                            "设备ID": device_id,
                            "IP地址": ip,
                            "错误类型": "设备离线",
                            "错误详情": errors
                        }
                        FileService.write_error_log(error_info)
            else:
                self.log(f"设备数量增加，从 {len(self.device_list_view.get_devices())} 台增加到 {len(devices)} 台")
                
                # 更新刷新状态标签
                self.control_panel.update_refresh_status(
                    f"当前设备数: {len(devices)} (增加{difference_count}台)"
                )
                
        # 保持已选设备的选择状态
        current_selected = self.device_list_view.get_selected_devices().copy()
        
        # 更新设备列表
        self.device_list_view.update_device_table(devices)
        
        # 恢复选择状态
        try:
            # 尝试新格式（字典列表）
            new_selected = set()
            for device_info in devices:
                if isinstance(device_info, dict) and 'id' in device_info:
                    if device_info['id'] in current_selected:
                        new_selected.add(device_info['id'])
                else:
                    # 尝试旧格式（元组列表）
                    device_id = device_info[0]
                    if device_id in current_selected:
                        new_selected.add(device_id)
            self.device_list_view.set_selected_devices(new_selected)
        except Exception:
            # 出现异常时尝试旧格式处理
            new_selected = set()
            for device_id, _ in devices:
                if device_id in current_selected:
                    new_selected.add(device_id)
            self.device_list_view.set_selected_devices(new_selected)

    def update_device_list(self, devices:list):
        """更新设备列表"""
        # 保持已选设备的选择状态
        current_selected = self.device_list_view.get_selected_devices().copy()
        devices = sorted(devices, key=lambda x: x['id'])
        # 更新设备列表
        self.device_list_view.update_device_table(devices)
        
        # 恢复选择状态
        try:
            # 尝试新格式（字典列表）
            new_selected = set()
            for device_info in devices:
                if isinstance(device_info, dict) and 'id' in device_info:
                    if device_info['id'] in current_selected:
                        new_selected.add(device_info['id'])
                else:
                    # 尝试旧格式（元组列表）
                    device_id = device_info[0]
                    if device_id in current_selected:
                        new_selected.add(device_id)
            self.device_list_view.set_selected_devices(new_selected)
        except Exception:
            # 出现异常时尝试旧格式处理
            new_selected = set()
            for device_id, _ in devices:
                if device_id in current_selected:
                    new_selected.add(device_id)
            self.device_list_view.set_selected_devices(new_selected)
        self._refresh_device_capabilities()

    def query_selected(self, query_type, devices_override=None):
        """查询选中的设备。

        Args:
            devices_override: 指定设备清单（``[(id, ip, password, system_type), ...]``）。
                仅用于「继续未完成」续跑，此时忽略界面勾选。
        """
        if devices_override:
            devices_to_process = list(devices_override)
        else:
            selected_devices = self.device_list_view.get_selected_devices()
            if not selected_devices:
                self.log("请先选择要查询的设备")
                return
            devices_to_process = []
            for device_info in self.device_list_view.get_devices():
                device_id = device_info['id']
                if device_id in selected_devices:
                    devices_to_process.append((
                        device_id, device_info['ip'],
                        device_info.get('password', ''),
                        device_info.get('system_type', '')))
        
        if query_type == "clean_switch" and devices_override is None:
            reply = QMessageBox.question(
                self, "清空开关机次数确认",
                f"确定要清空选中 {len(devices_to_process)} 台设备的开关机次数吗？\n"
                "此操作不可恢复。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if reply != QMessageBox.StandardButton.Yes:
                self.log("清空开关机次数操作已取消")
                return

        # 如果存在任务管理器，停止它
        if self.serial_manager and self.serial_manager.isRunning():
            self.serial_manager.stop()
            self.serial_manager.wait()

        # 查询/批量任务期间暂停后台心跳，避免心跳补全与任务并发抢设备通道
        self.background_discovery.stop()

        # 注意：这里**不**清空任务状态。真正的登记在下面 GLOBAL_TASK.begin()，
        # 它本身就会清掉上一轮的中断标志与剩余清单；若中途取消（如关掉了确认框），
        # 上一次未完成的检查点仍然保留，用户还能「继续执行上一个任务」。

        # 初始化成功和失败设备列表
        self.successful_devices = []
        self.failed_devices = []
        self.not_applicable_devices = []
        self._query_failed_reasons = {}
        self._query_device_elapsed = {}
        self._last_query_progress = (0, len(devices_to_process))
        
        # 开始新的查询 变量作为数组传入线程 数据才会改变
        self.query_count = [0]

        #保存日志结果到CSV文件中
        self.switch_log_file = None
        if query_type == "sum_switch":
            if not os.path.exists("./switch_log"):
                os.mkdir("./switch_log")
            self.switch_log_file = open(f"./switch_log/{time.strftime('%Y%m%d%H%M%S',time.localtime())}_switch_log.csv", "w", encoding="utf-8")
            self.switch_log_file.write("设备ID,累计开机次数,累计网络开机次数\n")
        
        # 保存任务类型用于汇总
        self.current_query_type = query_type

        self.getdevice_num = len(devices_to_process)
        
        # 开关机初始化操作前，弹出确认对话框，让用户确认设备分组和文件路径
        custom_file_paths = None
        if query_type == "count_init":
            # 获取选中的设备完整信息
            selected_devices_info = self.device_list_view.get_selected_devices_info()
            
            # 弹出确认对话框
            dialog = CountInitConfirmDialog(selected_devices_info, tool_path, parent=self)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                self.log("开关机初始化操作已取消")
                return
            
            # 获取用户自定义的文件路径
            custom_file_paths = dialog.get_file_paths()
            self.log(f"开关机初始化确认完成，使用自定义文件路径: {custom_file_paths}")
        
        if query_type == "upgrade_program":
            non_android = [item[0] for item in devices_to_process
                           if not is_android_device(item[0])]
            if non_android:
                self.log("旧「发送节目」仅支持 Android 设备（ADB 推包+解压+重启播放器）；"
                         "Linux 设备请使用「协议发送节目」: " + ", ".join(non_android),
                         is_error=True)
                return
            selected_devices_info = self.device_list_view.get_selected_devices_info()
            # 第三个参数是「节目导出」根目录：对话框优先取其中已导出的节目包
            dialog = UpgradeConfirmDialog(
                selected_devices_info, program_path, PROGRAM_EXPORT_DIR, parent=self)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                self.log("发送节目操作已取消")
                return
            custom_file_paths = dialog.get_file_paths()
            self.log(f"发送节目确认完成，使用自定义文件路径: {custom_file_paths}")
        
        if query_type == "all":
            # 新的查询全部清空上一轮缓存；续跑（devices_override）保留已完成设备
            if devices_override is None:
                self._query_results = {}
            self._query_meta = {
                item[0]: {
                    'ip': item[1] if len(item) > 1 else '',
                    'system_type': item[3] if len(item) > 3 else '',
                }
                for item in devices_to_process
            }

        # 使用任务管理器执行
        self.serial_manager = SerialQueryManager(
            devices_to_process, 
            query_type, 
            self.control_panel, 
            self.switch_log_file,
            custom_file_paths  # 传递自定义文件路径
        )
        self.serial_manager.result_signal.connect(self.on_query_result)
        self.serial_manager.error_signal.connect(self.on_query_error)
        self.serial_manager.finished_signal.connect(self.close_csv_file)
        self.serial_manager.state_signal.connect(self.on_query_state)
        self.serial_manager.progress_signal.connect(self.on_task_progress)
        self.serial_manager.device_elapsed.connect(self._on_query_device_elapsed)

        # 在这里登记任务（而不是等线程跑起来）：保证「中断任务」从第一秒就可用
        GLOBAL_TASK.begin(query_type, self.getdevice_num, list(devices_to_process))
        self.control_panel.set_resume_available(False)
        self._set_task_status(
            f"任务：{self._batch_label(query_type)} 0/{self.getdevice_num}")
        self._task_started_at = time.monotonic()
        self._task_started_wall = datetime.now()
        self.serial_manager.start()
        self.control_panel.set_task_running(True)
        
        # 判断是查询还是操作
        op_text = self.query_presenter.query_type_text(query_type)
        self.log("\n" + "-" * 71)
        if QueryResultPresenter.is_query_operation(query_type):
            self.log(f"开始查询 {self.getdevice_num} 台设备的{op_text}信息", stamp=True)
        else:
            self.log(f"开始执行 {self.getdevice_num} 台设备的{op_text}操作", stamp=True)
    
    def on_query_state(self, device_id, state):
        """接收 SerialQueryManager 的状态信号，更新 ADB 列或刷新设备信息"""
        if not device_id:
            return
        if state.startswith("SSH:"):
            message = state.split(":", 1)[1]
            self.log(message, is_warning="已通过协议" not in message)
            return
        if state == SerialQueryManager.STATE_OFFLINE:
            elapsed = getattr(self, '_query_device_elapsed', {}).pop(device_id, None)
            suffix = (f"（耗时 {self._format_duration(elapsed)}）"
                      if elapsed is not None else "")
            self.log(f"设备 {device_id} 当前离线/不可达，本轮已跳过{suffix}"
                     f"（任务结束后会自动再试一次）", is_warning=True)
            return
        if state.startswith("ADB:"):
            status = state.split(":", 1)[1]
            self.device_list_view.update_device_info_field(device_id, 'adb_status', status)
            for info in (self.devices or []):
                if info.get('id') == device_id:
                    info['adb_status'] = status
                    break
        elif state.startswith("INFO_REFRESH:"):
            try:
                import ast
                info_str = state.split(":", 1)[1]
                info = ast.literal_eval(info_str)
                if isinstance(info, dict):
                    for field, value in info.items():
                        self.device_list_view.update_device_info_field(device_id, field, value)
                    for info_item in (self.devices or []):
                        if info_item.get('id') == device_id:
                            info_item.update(info)
                            break
            except Exception as e:
                logger.warning("[MainWindow] 解析 INFO_REFRESH 失败: %s", e)

    def close_csv_file(self, query_count):
        """关闭csv文件并显示汇总（进度停在已处理台数，失败设备列 ID 与原因）。"""
        if query_count == self.getdevice_num:
            if self.switch_log_file:
                self.switch_log_file.close()
            if self.current_query_type == "all":
                # 正常完成/中断/含离线跳过都在此处收尾：已完成设备（含续跑合并）落盘
                self._export_cached_query_results()
            snapshot = GLOBAL_TASK.snapshot()
            remaining = snapshot.get('remaining') or []
            offline = list(getattr(self.serial_manager, 'offline_devices', []) or [])
            elapsed = self._task_elapsed()
            duration_text = self._task_duration_text(elapsed)
            progress_done, progress_total = getattr(
                self, '_last_query_progress', (0, self.getdevice_num))
            done = max(int(snapshot.get('done') or 0), int(progress_done or 0))
            total = int(progress_total or snapshot.get('total') or self.getdevice_num)
            label = self._batch_label(self.current_query_type or snapshot.get('label') or '')
            if remaining and snapshot.get('stopped'):
                # 被中断：明确告知完成了多少、还剩多少、怎么续跑
                self.log(
                    f"任务已中断：已处理 {done}/{total} 台，"
                    f"剩余 {len(remaining)} 台未执行，总耗时 {duration_text} "
                    f"—— 可点击「继续执行上一个任务」从断点继续",
                    is_warning=True, stamp=True)
            elif offline:
                names = ", ".join(f"{item[0]}({item[1]})" for item in offline)
                self.log(
                    f"有 {len(offline)} 台设备离线未完成：{names}"
                    f"（已自动补跑一次仍不可达）—— 设备恢复后可点击"
                    f"「继续执行上一个任务」只补这些设备", is_warning=True, stamp=True)
            # 显示汇总信息（监控任务的查询和截图不显示汇总）
            if not (self.monitor_thread and self.monitor_thread.isRunning()):
                self.query_presenter.show_summary(
                    self.current_query_type,
                    self.getdevice_num,
                    self.successful_devices,
                    self.failed_devices,
                    self.not_applicable_devices,
                    elapsed=duration_text,
                    offline=offline,
                )
            # 失败设备明细：结束汇总里明确列出 ID 与原因
            failed_reasons = getattr(self, '_query_failed_reasons', {})
            for device_id in dict.fromkeys(self.failed_devices):
                reason = failed_reasons.get(device_id, "未知原因")
                self.log(f"失败设备：{device_id} - {reason}", is_error=True)
            self.control_panel.set_resume_available(bool(remaining), len(remaining))
            success_count = len(self.successful_devices)
            fail_count = len(self.failed_devices)
            if snapshot.get('stopped'):
                status_text = (f"任务：{label} 已中断 {done}/{total}"
                               f"（剩余 {len(remaining)} 台，耗时 {elapsed}）")
            elif offline:
                status_text = (f"任务：{label} 完成 {done}/{total}"
                               f"（{len(offline)} 台离线未完成，耗时 {elapsed}）")
            else:
                status_text = (f"任务：{label} 完成 {done}/{total}"
                               f"（成功 {success_count}，失败 {fail_count}，耗时 {elapsed}）")
            self._set_task_status(status_text, is_warning=bool(remaining))
            self._task_started_at = None
            self._task_started_wall = None
            getattr(self, '_query_device_elapsed', {}).clear()
            self.control_panel.set_task_running(self._other_tasks_running())
            self._sync_background_discovery()

    def _task_elapsed(self):
        """当前任务已耗时；没记录开始时间时返回「未知」。"""
        if self._task_started_at is None:
            return "未知"
        return self._format_duration(time.monotonic() - self._task_started_at)

    def _task_duration_text(self, elapsed):
        """耗时文案：``25.3s（17:09:37 → 17:10:02）``，便于直接核对起止时刻。"""
        if not self._task_started_wall:
            return elapsed
        started = self._task_started_wall.strftime('%H:%M:%S')
        finished = datetime.now().strftime('%H:%M:%S')
        return f"{elapsed}（{started} → {finished}）"

    @staticmethod
    def _format_duration(seconds):
        """保留类内入口，实际格式化逻辑在 ui.format_utils（无 Qt 依赖，便于测试）。"""
        return format_duration(seconds)

    # ---------------------------------------------------------------- 任务状态 / 中断 / 续跑

    def _set_task_status(self, text, is_warning=False):
        """任务状态统一显示在**左下角状态栏**（与系统运行状态合并，不再单独占一行）。"""
        self.statusBar().setStyleSheet("color: #e67e22;" if is_warning else "")
        self.update_status_bar(text)

    @staticmethod
    def _batch_label(query_type):
        """批量任务在状态栏/日志里的统一名称（如 all → 查询全部）。"""
        if query_type == "all":
            return "查询全部"
        return QueryResultPresenter.query_type_text(query_type)

    def _other_tasks_running(self):
        """除串行查询外，其它耗时任务是否还在跑。"""
        return bool(
            (self.enable_adb_worker and self.enable_adb_worker.isRunning())
            or (self.enable_ssh_worker and self.enable_ssh_worker.isRunning())
            or (self.clear_history_worker and self.clear_history_worker.isRunning())
            or (self.program_export_worker and self.program_export_worker.isRunning())
            or (self.protocol_program_worker and self.protocol_program_worker.isRunning())
            or (self.monitor_check_worker and self.monitor_check_worker.isRunning())
            or (self.monitor_thread and self.monitor_thread.isRunning()))

    def _any_task_running(self):
        """是否有任意耗时任务在跑（决定「中断任务」是否可用）。"""
        return bool(GLOBAL_TASK.is_active or self._other_tasks_running())

    def _restore_pending_task(self):
        """启动时恢复上次未完成的任务（检查点由 ``GLOBAL_TASK`` 落盘）。"""
        snapshot = GLOBAL_TASK.snapshot()
        remaining = snapshot.get('remaining') or []
        if not remaining:
            return
        label = self.query_presenter.query_type_text(snapshot.get('label') or '')
        self.control_panel.set_resume_available(True, len(remaining))
        self._set_task_status(
            f"任务：有未完成的{label}（剩余 {len(remaining)}/{snapshot.get('total')} 台），"
            f"可点击「继续执行上一个任务」", is_warning=True)
        self.log(
            f"发现上次未完成的{label}：已完成 {snapshot.get('done')}/{snapshot.get('total')} 台，"
            f"剩余 {len(remaining)} 台，可点击「继续执行上一个任务」从断点继续", stamp=True)

    def on_task_progress(self, done, total):
        """任务管理器每完成一台就回报：状态栏显示统一进度 ``名称 x/y``。"""
        self._last_query_progress = (int(done), int(total))
        snapshot = GLOBAL_TASK.snapshot()
        label = self._batch_label(
            snapshot.get('label') or self.current_query_type or '')
        current = snapshot.get('current') or ''
        suffix = f"（当前：{current}）" if current else ""
        if snapshot.get('stopped'):
            self._set_task_status(
                f"任务：{label} {done}/{total}（正在中断…）{suffix}", is_warning=True)
        else:
            self._set_task_status(f"任务：{label} {done}/{total}{suffix}")

    def _on_query_device_elapsed(self, device_id, elapsed):
        """记录单台查询耗时（主线程槽），供结果日志/异常日志并入同一行。"""
        self._query_device_elapsed[device_id] = elapsed

    def interrupt_tasks(self):
        """中断**所有**正在执行的耗时任务（不关闭应用、不强杀线程）。

        覆盖：查询/截图/文件推送（任务管理器，走 ``GLOBAL_TASK``）、批量开启 ADB、
        清理历史数据、监控首次检查、监控。每个任务都在**安全边界**退出（两台设备之间 /
        两个条目之间），正在处理的当台当条正常收尾，因此各自的结果仍能正常汇总。
        """
        acted = []
        summary = GLOBAL_TASK.snapshot()
        if GLOBAL_TASK.is_active:
            GLOBAL_TASK.stop()
            acted.append("查询/控制任务")
        if self.enable_adb_worker and self.enable_adb_worker.isRunning():
            self.enable_adb_worker.stop()
            acted.append("批量开关ADB")
        if self.enable_ssh_worker and self.enable_ssh_worker.isRunning():
            self.enable_ssh_worker.stop()
            acted.append("批量开关SSH")
        if self.clear_history_worker and self.clear_history_worker.isRunning():
            self.clear_history_worker.stop()
            acted.append("清理历史数据")
        if self.program_export_worker and self.program_export_worker.isRunning():
            self.program_export_worker.stop()
            acted.append("节目导出")
        if self.protocol_program_worker and self.protocol_program_worker.isRunning():
            self.protocol_program_worker.stop()
            acted.append("协议发送节目")
        if self.monitor_check_worker and self.monitor_check_worker.isRunning():
            self.monitor_check_worker.stop()
            acted.append("首次检查")
        monitoring = bool(self.monitor_thread and self.monitor_thread.isRunning())
        if monitoring:
            acted.append("监控")

        if not acted:
            self.log("当前没有正在执行的任务")
            return

        self.log("已请求中断：" + "、".join(acted)
                 + " —— 不再派发新任务，正在处理的当台/当条正常收尾（不强制杀线程）",
                 is_warning=True, stamp=True)
        if monitoring:
            self.stop_monitor()
        if "查询/控制任务" in acted:
            done, total = getattr(self, '_last_query_progress', (0, summary.get('total', 0)))
            done = max(done, int(summary.get('done') or 0))
            label = self._batch_label(summary.get('label') or '')
            self._set_task_status(
                f"任务：{label} {done}/{total}（正在中断…）", is_warning=True)
        else:
            self._set_task_status(
                f"任务：正在中断（{'、'.join(acted)}）", is_warning=True)

    def resume_last_task(self):
        """从断点继续上次被中断的任务（只跑未完成的设备）。"""
        if GLOBAL_TASK.is_active or (self.serial_manager and self.serial_manager.isRunning()):
            self.log("已有任务在执行，请先等待或中断后再续跑")
            return
        if self.monitor_thread and self.monitor_thread.isRunning():
            self.log("监控正在运行，请先停止监控再续跑未完成任务", is_warning=True)
            return
        snapshot = GLOBAL_TASK.snapshot()
        remaining = snapshot.get('remaining') or []
        query_type = snapshot.get('label')
        if not remaining:
            self.log("没有可继续的未完成任务")
            self.control_panel.set_resume_available(False)
            return
        if query_type in ('count_init', 'upgrade_program'):
            self.log("该任务带有自定义文件路径，暂不支持断点续跑，请重新发起", is_warning=True)
            return
        self.log(f"继续执行上一个任务：{self.query_presenter.query_type_text(query_type)}，"
                 f"剩余 {len(remaining)} 台", stamp=True)
        devices = [tuple(item) for item in remaining if isinstance(item, (list, tuple))]
        if not devices:
            self.log("未完成清单格式异常，请重新发起任务", is_error=True)
            return
        self.query_selected(query_type, devices_override=devices)

    def on_query_result(self, device_id, results):
        """处理查询结果（单设备耗时并入标题行，失败记录原因）"""
        elapsed = getattr(self, '_query_device_elapsed', {}).pop(device_id, None)
        elapsed_text = self._format_duration(elapsed) if elapsed is not None else None
        success = self.query_presenter.present(device_id, results, elapsed=elapsed_text)
        if success:
            self.successful_devices.append(device_id)
        else:
            self.failed_devices.append(device_id)
            if not hasattr(self, '_query_failed_reasons'):
                self._query_failed_reasons = {}
            self._query_failed_reasons[device_id] = self.query_presenter.failure_reason(results)
        # 「不适用」（如 Linux 设备无播放器概念 → 启动次数无法获取）单独记录，不计入失败
        fields = QueryResultPresenter.not_applicable_fields(results)
        if fields:
            self.not_applicable_devices.append((device_id, fields))
        if self.current_query_type == "all":
            self._cache_query_result(device_id, results)

    def _cache_query_result(self, device_id, results):
        """缓存单台「查询全部」结构化结果；同一设备重复查询直接覆盖。"""
        meta = self._query_meta.get(device_id, {})
        device_info = next(
            (info for info in (self.device_list_view.get_devices() or [])
             if isinstance(info, dict) and info.get('id') == device_id), {})
        snapshot = {
            key: dict(value) if isinstance(value, dict) else value
            for key, value in (results or {}).items()
        }
        self._query_results[device_id] = {
            'device_id': device_id,
            'model': device_id.split('-')[0] if '-' in device_id else device_id,
            'ip': meta.get('ip') or device_info.get('ip', ''),
            'system_type': meta.get('system_type') or device_info.get('system_type', ''),
            'results': snapshot,
        }

    def _export_cached_query_results(self, output_path=None):
        """把缓存的「查询全部」结果落盘，返回文件路径（无结果/失败为空串）。"""
        if not self._query_results:
            self.log("没有可导出的查询结果", is_warning=True)
            return ""
        return self.excel_exporter.export_query_results(
            "all", self.dev_type, self._query_results,
            self.device_list_view.get_devices(),
            self.format_time_to_minute, output_path=output_path)

    def export_query_results(self):
        """「导出查询结果」按钮：选择保存位置并导出缓存的「查询全部」结果。"""
        if not self._query_results:
            self.log("暂无可导出的查询结果（请先执行「查询全部信息」）", is_warning=True)
            return
        try:
            os.makedirs(EXCEL_DIR, exist_ok=True)
        except OSError:
            pass
        default_path = os.path.join(EXCEL_DIR, build_query_result_filename(self.dev_type))
        target, _ = QFileDialog.getSaveFileName(
            self, "导出查询结果", default_path, "Excel 文件 (*.xlsx)")
        if not target:
            return
        self._export_cached_query_results(target)
    
    def on_query_error(self, device_id, error_msg):
        """处理查询错误（记录失败原因并带耗时）"""
        elapsed = getattr(self, '_query_device_elapsed', {}).pop(device_id, None)
        suffix = (f"（耗时 {self._format_duration(elapsed)}）"
                  if elapsed is not None else "")
        self.failed_devices.append(device_id)
        if not hasattr(self, '_query_failed_reasons'):
            self._query_failed_reasons = {}
        self._query_failed_reasons[device_id] = error_msg
        self.log(f"{error_msg}{suffix}", is_error=True)


    def on_monitor_result(self, device_data):
        """处理监控结果并自动导出到Excel"""
        options = {
            'monitor_time': self.control_panel.monitor_time_check.isChecked(),
            'monitor_boot': self.control_panel.monitor_boot_check.isChecked(),
            'monitor_start_count': self.control_panel.monitor_start_count_check.isChecked(),
        }
        try:
            self.excel_exporter.export(
                device_data,
                self.dev_type,
                self.device_list_view.get_devices(),
                options,
                self.format_time_to_minute,
            )
        except Exception as e:
            self.log(f"自动导出Excel失败: {str(e)}", is_error=True)

    def log(self, message, is_error=False, is_warning=False, stamp=True):
        """记录日志，支持错误(红色)、警告(橙色)和正常(黑色)消息。

        统一走 ``stamp`` 机制：默认行首带系统时间（所有关键步骤/批量任务日志一致）。
        """
        self.result_display_view.log(message, is_error, is_warning, stamp)
        
    def format_time_to_minute(self, time_str):
        """将时间字符串格式化为精确到分钟"""
        if time_str == 'N/A' or not time_str:
            return time_str
        try:
            # 尝试不同的时间格式解析
            if 'T' in time_str:  # ISO格式
                dt = datetime.fromisoformat(time_str)
            else:
                # 尝试其他常见格式
                formats = ['%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%dT%H:%M:%S.%f']
                for fmt in formats:
                    try:
                        dt = datetime.strptime(time_str, fmt)
                        break
                    except ValueError:
                        continue
                else:
                    return time_str
            # 返回精确到分钟的格式
            return dt.strftime('%Y-%m-%d %H:%M')
        except Exception:
            return time_str
            
    def on_control_status_message(self, message):
        """能力禁用原因/可用提示同步到状态栏（任务进行中不覆盖任务状态）。"""
        if self._closing or self._any_task_running():
            return
        self.statusBar().setStyleSheet("")
        if message:
            self.update_status_bar(message)
        else:
            self.update_status_bar("就绪")

    @staticmethod
    def _device_model(device_id):
        """设备ID → 型号前缀。"""
        return device_id.split('-')[0] if '-' in device_id else device_id

    def _refresh_device_capabilities(self):
        """按当前勾选设备统一刷新「能力→按钮」使能，并把禁用原因交给控制面板。"""
        selected = self.device_list_view.get_selected_devices_info()
        ids = [str(info.get('id', '')) for info in selected if info.get('id')]
        if not ids:
            for capability in (CAP_START_COUNT, CAP_SCREENSHOT, CAP_SEND_PROGRAM,
                               CAP_EXPORT_PROGRAM, CAP_COUNT_INIT):
                self.control_panel.set_capability_enabled(
                    capability, False, "请先勾选设备")
        else:
            from service.ssh_service import is_linux_device
            unsupported_start = []
            for device_id in ids:
                if is_android_device(device_id):
                    continue
                if is_linux_device(device_id):
                    continue
                unsupported_start.append(f"{device_id}（未知设备类型）")
            if unsupported_start:
                self.control_panel.set_capability_enabled(
                    CAP_START_COUNT, False,
                    "播放器启动次数仅支持 Android 与 Linux 常规系列设备；当前不支持: "
                    + "、".join(unsupported_start))
            else:
                self.control_panel.set_capability_enabled(CAP_START_COUNT, True)
            non_android = [device_id for device_id in ids
                           if not is_android_device(device_id)]

            unsupported_shot = [device_id for device_id in ids
                                if not is_screenshot_supported(device_id)]
            if unsupported_shot:
                self.control_panel.set_capability_enabled(
                    CAP_SCREENSHOT, False,
                    "仅部分 Android 机型支持截图（当前设备不支持: "
                    + ", ".join(unsupported_shot) + "）")
            elif not (getattr(self, 'comm_settings', None)
                      or current_settings()).listen_android_10001:
                self.control_panel.set_capability_enabled(
                    CAP_SCREENSHOT, False,
                    "通信管理中已关闭 10001（Android 设备）监听，无法协议截图")
            else:
                self.control_panel.set_capability_enabled(CAP_SCREENSHOT, True)

            missing_upgrade = [
                device_id for device_id in ids
                if get_upgrade_config(self._device_model(device_id)) is None]
            # 旧「发送节目」仅 Android 可用（ADB 推包+解压+重启播放器）；
            # Linux 设备走「协议发送节目」（SDK1 协议），不再启用旧链路。
            if non_android:
                reason = ("旧「发送节目」仅支持 Android 设备（ADB 推包+解压+重启播放器）；"
                          "Linux 设备请用「协议发送节目」: " + ", ".join(non_android))
                if missing_upgrade:
                    reason += "；其中无文件配置: " + ", ".join(missing_upgrade)
                self.control_panel.set_capability_enabled(
                    CAP_SEND_PROGRAM, False, reason)
            elif missing_upgrade:
                self.control_panel.set_capability_enabled(
                    CAP_SEND_PROGRAM, False,
                    "当前机型无发送节目能力（无文件配置）: "
                    + ", ".join(missing_upgrade))
            else:
                self.control_panel.set_capability_enabled(CAP_SEND_PROGRAM, True)

            if missing_upgrade:
                self.control_panel.set_capability_enabled(
                    CAP_EXPORT_PROGRAM, False,
                    "当前机型无节目导出能力（无文件配置）: "
                    + ", ".join(missing_upgrade))
            else:
                self.control_panel.set_capability_enabled(CAP_EXPORT_PROGRAM, True)

            missing_init = [
                device_id for device_id in ids
                if get_init_config(self._device_model(device_id)) is None]
            if missing_init:
                self.control_panel.set_capability_enabled(
                    CAP_COUNT_INIT, False,
                    "当前机型未配置开关机初始化（无文件配置）: "
                    + ", ".join(missing_init))
            else:
                self.control_panel.set_capability_enabled(CAP_COUNT_INIT, True)
        self._refresh_protocol_send_enabled()
        self._refresh_adb_controls_enabled()
        self._refresh_ssh_controls_enabled()

    def on_device_selected(self, selected_devices):
        """设备选择变化时的处理：统一刷新各能力对应按钮的可用性。"""
        self._refresh_device_capabilities()
        
    def on_clear_log(self):
        """清空日志时的处理"""
        # 这里可以添加清空日志时的额外处理逻辑
        pass
        
    def export_program(self):
        """节目导出：把选中设备的当前节目打包拉回本地（发送节目的逆向）。

        落盘 ``<导出目录>/<设备ID>/project.tar.gz``；导出成功的包就地解析，
        全部完成后再弹解析结果窗口（多台时窗口内可切换）。
        """
        if self.program_export_worker and self.program_export_worker.isRunning():
            self.log("节目导出任务正在进行中，请稍候")
            return

        selected = self.device_list_view.get_selected_devices_info()
        if not selected:
            self.log("请先选择要导出节目的设备")
            return

        os.makedirs(PROGRAM_EXPORT_DIR, exist_ok=True)
        folder = QFileDialog.getExistingDirectory(
            self, "选择节目导出目录（每台设备落在 <目录>/<设备ID>/project.tar.gz）",
            PROGRAM_EXPORT_DIR)
        if not folder:
            self.log("节目导出已取消")
            return

        devices = [(info['id'], info.get('ip', ''), info.get('password', '')) for info in selected]
        self._program_export_started_at = time.monotonic()
        self._program_export_done = 0
        self._program_export_total = len(devices)
        self._program_export_failures = {}
        self._program_export_device_elapsed = {}
        self.log(f"开始导出 {len(devices)} 台设备的节目 → {folder}（每台设备一个子目录）", stamp=True)
        self.program_export_worker = ProgramExportWorker(devices, folder, self)
        self.program_export_worker.progress_count.connect(self.on_program_export_progress)
        self.program_export_worker.device_elapsed.connect(self._on_program_export_elapsed)
        self.program_export_worker.item_done.connect(self.on_program_export_item)
        self.program_export_worker.finished_all.connect(self.on_program_export_finished)
        self.program_export_worker.finished.connect(self.program_export_worker.deleteLater)
        self.program_export_worker.start()
        self.control_panel.set_task_running(True)
        self._set_task_status(f"任务：导出节目 0/{len(devices)}")

    def on_program_export_progress(self, done, total):
        """节目导出进度（主线程槽）：状态栏 ``导出节目 x/y``。"""
        self._program_export_done = int(done)
        self._program_export_total = int(total)
        if self._closing:
            return
        self._set_task_status(f"任务：导出节目 {done}/{total}")

    def _on_program_export_elapsed(self, device_id, elapsed):
        self._program_export_device_elapsed[device_id] = elapsed

    def on_program_export_item(self, device_id, success, message):
        """单台导出结果（成功为本地路径 + 大小，失败为具体阶段原因）；耗时并入同一行。"""
        elapsed = getattr(self, '_program_export_device_elapsed', {}).get(device_id)
        suffix = (f"（耗时 {self._format_duration(elapsed)}）"
                  if elapsed is not None else "")
        if not success:
            if not hasattr(self, '_program_export_failures'):
                self._program_export_failures = {}
            self._program_export_failures[device_id] = message
        self.log(f"{'✅' if success else '❌'} {message}{suffix}", is_error=not success)

    def on_program_export_finished(self, packages):
        """导出结束：汇总进度/耗时/失败设备，有解析结果再开窗口。"""
        worker, self.program_export_worker = self.program_export_worker, None
        interrupted = bool(worker is not None and getattr(worker, "was_stopped", False))
        done = int(getattr(self, "_program_export_done", 0) or 0)
        total = int(getattr(self, "_program_export_total", 0) or 0)
        failures = dict(getattr(self, "_program_export_failures", {}) or {})
        ok_count = max(0, done - len(failures))
        elapsed = self._format_elapsed_since(self._program_export_started_at)
        self._program_export_started_at = None
        parsed = [pkg for pkg in (packages or []) if pkg is not None]
        state = "已中断" if interrupted else "完成"
        self.log(
            f"节目导出{state}：已处理 {done}/{total} 台，成功 {ok_count}，"
            f"失败 {len(failures)}，总耗时 {elapsed}",
            is_warning=interrupted or bool(failures), stamp=True)
        for device_id, reason in failures.items():
            self.log(f"导出失败设备：{device_id} - {reason}", is_error=True)
        if parsed:
            self.log(f"节目导出解析成功：{len(parsed)} 个节目包", stamp=True)
        else:
            self.log("节目导出结束：没有可展示的解析结果（见上方失败原因）", is_warning=True)
        self._set_task_status(
            f"任务：导出节目 {state} {done}/{total}"
            f"（成功 {ok_count}，失败 {len(failures)}，耗时 {elapsed}）",
            is_warning=interrupted or bool(failures))
        self.control_panel.set_task_running(self._any_task_running())
        if parsed:
            ProgramParseDialog(parsed, parent=self).exec()

    def preview_screenshot(self):
        """截图预览（单台）：有存档直接显示，没有存档则协议抓一张。

        只走协议截图，不回落 adb；存档目录同时看「监控截图目录」与「截图任务目录」。
        """
        selected = self.device_list_view.get_selected_devices_info()
        if not selected:
            self.log("请先选择要预览截图的设备")
            return
        if len(selected) > 1:
            self.log(f"预览截图一次只显示 1 台设备（当前选中 {len(selected)} 台），请只勾选一台",
                     is_warning=True)
            return

        device = selected[0]
        if not is_channel_enabled(device['id'], self.comm_settings):
            self.log(f"设备 {device['id']} 已在通信管理中关闭对应协议监听，无法协议截图",
                     is_warning=True)
            return
        save_dir = self.control_panel.screenshot_path
        self.log(f"预览截图: {device['id']}（{device.get('ip', '')}）", stamp=True)
        dialog = ScreenshotPreviewDialog(
            device['id'], device.get('ip', ''), save_dir,
            search_dirs=[save_dir, DEFAULT_SCREENSHOT_PATH], parent=self)
        dialog.exec()

    # ---------------------------------------------------------------- 协议发送节目

    @staticmethod
    def _protocol_target_problem(selected, settings=None):
        """协议发送设备选择校验：可发送返回空串，否则返回带拆分指引的原因。"""
        from service.ssh_service import is_linux_device
        if not selected:
            return "请先勾选 Android 或 Linux 常规系列设备"
        comm = settings or current_settings()
        android, linux, unsupported = [], [], []
        for info in selected:
            device_id = str(info.get('id', ''))
            if is_android_device(device_id):
                if not is_channel_enabled(device_id, comm):
                    unsupported.append(
                        f"{device_id}（通信管理中已关闭 10001（Android 设备）监听）")
                    continue
                android.append(device_id)
            elif is_linux_device(device_id):
                if not is_channel_enabled(device_id, comm):
                    unsupported.append(
                        f"{device_id}（通信管理中已关闭 9527（Linux 设备）监听）")
                    continue
                linux.append(device_id)
            else:
                unsupported.append(device_id)
        if unsupported:
            return ("协议发送仅支持 Android（MagicPlayer）与 Linux 常规系列（Linux SDK1）设备；"
                    "以下设备不支持: " + ", ".join(unsupported))
        if android and linux:
            return ("当前同时选中 Android 与 Linux 设备，请拆分后分别发送："
                    f"Android 走 MagicPlayer 协议（{', '.join(android)}），"
                    f"Linux 走 Linux SDK1 协议（{', '.join(linux)}）")
        missing_ip = [str(info.get('id', '')) for info in selected if not info.get('ip')]
        if missing_ip:
            return "设备 IP 未就绪: " + ", ".join(missing_ip)
        return ""

    def _refresh_protocol_send_enabled(self):
        """按选中设备刷新「协议发送节目」：按设备类型自动适配协议通道。"""
        if self._protocol_send_running or (
                self.protocol_program_worker is not None
                and self.protocol_program_worker.isRunning()):
            self.control_panel.set_protocol_send_enabled(False, "协议发送任务进行中…")
            return
        selected = self.device_list_view.get_selected_devices_info()
        problem = self._protocol_target_problem(selected, self.comm_settings)
        if problem:
            self.control_panel.set_protocol_send_enabled(False, problem)
            return
        service = get_protocol_query_service()
        cached = {}
        for info in selected:
            device_id = str(info.get('id', ''))
            ip = info.get('ip', '')
            if is_android_device(device_id):
                cached[device_id] = service.cached_supported(ip)
            else:
                cached[device_id] = self._linux_protocol_cache.get(ip)
        if all(value is True for value in cached.values()):
            self.control_panel.set_protocol_send_enabled(True)
            return
        if any(value is False for value in cached.values()):
            self._apply_protocol_availability(selected, cached)
            return
        # 缓存未命中：后台探测，不阻塞 GUI（探测完成后回调刷新按钮）
        self.control_panel.set_protocol_send_enabled(False, "正在检测协议通道 ...")
        self._probe_protocol_devices(selected)

    def _apply_protocol_availability(self, selected, cached):
        """按协议探测结果刷新「协议发送节目」：Linux 协议不可用时回落 SSH 导入。"""
        from service.ssh_service import is_linux_device
        android_bad = []
        linux_unavailable = []
        for info in selected:
            device_id = str(info.get('id', ''))
            if cached.get(device_id) is True:
                continue
            if is_android_device(device_id):
                android_bad.append(device_id)
            else:
                linux_unavailable.append(info)
        if android_bad:
            self.control_panel.set_protocol_send_enabled(
                False, "协议通道不可用: " + ", ".join(android_bad))
            return
        if not linux_unavailable:
            self.control_panel.set_protocol_send_enabled(True)
            return
        no_fallback = []
        for info in linux_unavailable:
            device_id = str(info.get('id', ''))
            if not is_linux_device(device_id):
                no_fallback.append(f"{device_id}（无 SSH 能力）")
            elif not str(info.get('password') or '').strip():
                no_fallback.append(f"{device_id}（设备密码为空，无法回落 SSH 导入）")
        if no_fallback:
            self.control_panel.set_protocol_send_enabled(
                False, "协议通道不可用且无法回落 SSH 导入: " + "、".join(no_fallback))
            return
        self.control_panel.set_protocol_send_enabled(
            True, "协议不可用，将回落 SSH 导入（需要设备密码）")

    def _probe_protocol_devices(self, selected):
        """后台探测选中设备的协议支持面（带 token 防过期结果覆盖新选择）。"""
        self._protocol_probe_token += 1
        token = self._protocol_probe_token
        devices = [(info.get('id', ''), info.get('ip', '')) for info in selected]
        worker = ProtocolProbeWorker(token, devices, self)
        worker.done.connect(self._on_protocol_probe_done)
        worker.finished.connect(self._on_protocol_probe_finished)
        self._protocol_probe_workers.add(worker)
        worker.start()

    def _on_protocol_probe_done(self, token, results):
        """后台探测完成：按当前选择套用结果直接启用/置灰（不再重复探测）。"""
        if self._closing or token != self._protocol_probe_token:
            return
        if self._protocol_send_running or (
                self.protocol_program_worker is not None
                and self.protocol_program_worker.isRunning()):
            self.control_panel.set_protocol_send_enabled(False, "协议发送任务进行中…")
            return
        selected = self.device_list_view.get_selected_devices_info()
        problem = self._protocol_target_problem(selected, self.comm_settings)
        if problem:
            self.control_panel.set_protocol_send_enabled(False, problem)
            return
        results = results if isinstance(results, dict) else {}
        service = get_protocol_query_service()
        values = {}
        for info in selected:
            device_id = info.get('id', '')
            ip = info.get('ip', '')
            value = results.get(device_id)
            if is_android_device(device_id):
                if value is None:
                    value = service.cached_supported(ip)
            else:
                if value is not None:
                    self._linux_protocol_cache[ip] = bool(value)
                else:
                    value = self._linux_protocol_cache.get(ip)
            values[device_id] = value
        self._apply_protocol_availability(selected, values)

    def _on_protocol_probe_finished(self):
        """探测线程真正退出后（built-in finished 队列回调）在主线程回收。"""
        worker = self.sender()
        if worker is not None:
            self._release_protocol_probe(worker)

    def _release_protocol_probe(self, worker):
        for existing in list(self._protocol_probe_workers):
            if existing is worker or existing == worker:
                self._protocol_probe_workers.discard(existing)
        worker.deleteLater()

    def protocol_send_program(self):
        """协议发送节目：按设备类型自动选择 Android PlayTask / Linux SDK1 链路。"""
        if self._protocol_send_running or (
                self.protocol_program_worker and self.protocol_program_worker.isRunning()):
            self.log("协议发送节目任务正在进行中，请稍候")
            return
        selected = self.device_list_view.get_selected_devices_info()
        problem = self._protocol_target_problem(selected, self.comm_settings)
        if problem:
            self.log(problem, is_error=True)
            return

        dialog = UpgradeConfirmDialog(selected, program_path, PROGRAM_EXPORT_DIR, parent=self,
                                      allow_boo=True)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            self.log("协议发送节目操作已取消")
            return
        file_paths = dialog.get_file_paths()
        devices = []
        for info in selected:
            device_id = info['id']
            dev_type = device_id.split('-')[0] if '-' in device_id else device_id
            devices.append((device_id, info.get('ip', ''), info.get('password', ''),
                            file_paths.get(dev_type, '')))
        self.log(f"开始协议发送节目：{len(devices)} 台（按设备类型自动选择协议："
                 "Android 走 MagicPlayer PlayTask，Linux 走 SDK1 文件更新）", stamp=True)
        self._protocol_send_total = len(devices)
        self._protocol_send_done = 0
        self._protocol_send_ok = 0
        self._protocol_send_running = True
        self._protocol_send_started_at = time.monotonic()
        self._protocol_send_failures = {}
        self._protocol_send_device_elapsed = {}
        self.protocol_program_worker = ProtocolProgramWorker(devices, self)
        self.protocol_program_worker.progress_count.connect(self.on_protocol_program_progress)
        self.protocol_program_worker.device_elapsed.connect(self._on_protocol_program_elapsed)
        self.protocol_program_worker.item_done.connect(self.on_protocol_program_item)
        self.protocol_program_worker.finished_all.connect(self.on_protocol_program_finished)
        self.protocol_program_worker.finished.connect(self.protocol_program_worker.deleteLater)
        self.protocol_program_worker.start()
        self._refresh_protocol_send_enabled()
        self.control_panel.set_task_running(True)
        self._set_task_status(f"任务：协议发送节目 0/{len(devices)}")

    def on_protocol_program_progress(self, done, total):
        """协议发送进度（主线程槽）：状态栏 ``协议发送节目 x/y``。"""
        self._protocol_send_done = int(done)
        self._protocol_send_total = int(total)
        if self._closing:
            return
        self._set_task_status(f"任务：协议发送节目 {done}/{total}")

    def _on_protocol_program_elapsed(self, device_id, elapsed):
        self._protocol_send_device_elapsed[device_id] = elapsed

    def on_protocol_program_item(self, device_id, success, message):
        """单台协议发送结果（耗时并入同一行，失败记录原因）。"""
        elapsed = getattr(self, '_protocol_send_device_elapsed', {}).get(device_id)
        suffix = (f"（耗时 {self._format_duration(elapsed)}）"
                  if elapsed is not None else "")
        if not success:
            if not hasattr(self, '_protocol_send_failures'):
                self._protocol_send_failures = {}
            self._protocol_send_failures[device_id] = message
        self.log(f"{'✅' if success else '❌'} {message}{suffix}", is_error=not success)

    def on_protocol_program_finished(self, ok_count, total):
        """协议发送任务结束：总耗时/失败设备汇总，恢复按钮。"""
        self._protocol_send_running = False
        worker, self.protocol_program_worker = self.protocol_program_worker, None
        interrupted = bool(worker is not None and worker.was_stopped)
        done = int(getattr(self, "_protocol_send_done", 0) or 0)
        total = int(getattr(self, "_protocol_send_total", 0) or total or 0)
        failures = dict(getattr(self, "_protocol_send_failures", {}) or {})
        elapsed = self._format_elapsed_since(self._protocol_send_started_at)
        self._protocol_send_started_at = None
        state = "已中断" if interrupted else "完成"
        self.log(
            f"协议发送节目{state}：已处理 {done}/{total} 台，成功 {ok_count}，"
            f"失败 {len(failures)}，总耗时 {elapsed}",
            is_warning=interrupted or bool(failures), stamp=True)
        for device_id, reason in failures.items():
            self.log(f"协议发送失败设备：{device_id} - {reason}", is_error=True)
        self._set_task_status(
            f"任务：协议发送节目 {state} {done}/{total}"
            f"（成功 {ok_count}，失败 {len(failures)}，耗时 {elapsed}）",
            is_warning=bool(interrupted or failures or ok_count < total))
        self.control_panel.set_task_running(self._any_task_running())
        self._refresh_protocol_send_enabled()

    def clear_history_data(self):
        """清理历史数据（控制类操作）：选范围 → 预览确切路径与文件数 → 后台执行并逐项回报。"""
        if self.clear_history_worker and self.clear_history_worker.isRunning():
            self.log("清理历史数据任务正在进行中，请稍候")
            return

        dialog = ClearHistoryDialog(self.dev_type, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            self.log("清理历史数据已取消")
            return

        plan = dialog.plan()
        if not plan:
            self.log("当前选择没有匹配到可清理的历史数据")
            return

        from service.history_cleaner import plan_summary
        summary = plan_summary(plan)
        self.log(f"开始清理历史数据：{summary['items']} 个条目、{summary['files']} 个文件",
                 stamp=True)
        for item in plan:
            self.log(f"  待清理: {item.label}（{item.file_count} 个文件）-> {item.path}")

        self.control_panel.set_capability_enabled(
            CAP_CLEAR_HISTORY, False, "清理历史数据任务进行中…")
        self.clear_history_worker = ClearHistoryWorker(plan, self)
        self.clear_history_worker.item_done.connect(self.on_clear_history_item)
        self.clear_history_worker.finished_signal.connect(self.on_clear_history_finished)
        self.clear_history_worker.finished.connect(self._on_clear_history_worker_finished)
        self.clear_history_worker.start()
        self.control_panel.set_task_running(True)
        self._set_task_status(f"任务：清理历史数据中（{summary['items']} 个条目）")

    def on_clear_history_item(self, result):
        """单条目清理完成：逐项回报（可审计）。"""
        scope_text = {"monitor_data": "监控基准数据", "logs": "运行日志",
                      "screenshot": "截图", "switch_log": "开关机日志",
                      "excel": "Excel 报表"}.get(result.scope, result.scope)
        if result.ok:
            self.log(f"[清理] {scope_text}·{result.label} 已删除 {result.removed} 个文件（{result.path}）")
        else:
            self.log(f"[清理] {scope_text}·{result.label} 删除失败（{result.path}）: "
                     f"{result.error or '部分文件失败'}", is_error=True)

    def on_clear_history_finished(self, removed, failed, summary):
        """清理结束：汇总 + 恢复按钮 + 重置 Excel 句柄。"""
        self.log(summary, is_error=failed > 0, stamp=True)
        self.excel_exporter.reset()
        # 基准数据可能已被删除 → 重新加载内存中的历史数据
        try:
            from service.file_service import FileService
            if self.monitor_thread and self.monitor_thread.monitor_service:
                self.monitor_thread.monitor_service.device_data = FileService.load_device_data()
        except Exception as e:
            logger.debug("[清理] 重新加载监控数据失败: %s", e)
        self.control_panel.set_capability_enabled(CAP_CLEAR_HISTORY, True)
        # 本任务刚结束，故只按「其它任务」判定按钮状态
        self.control_panel.set_task_running(
            bool(GLOBAL_TASK.is_active
                 or (self.enable_adb_worker and self.enable_adb_worker.isRunning())
                 or (self.monitor_thread and self.monitor_thread.isRunning())))
        if not self._any_task_running():
            self._set_task_status("任务：空闲")

    def _on_clear_history_worker_finished(self):
        """清理线程退出后先清空引用再 deleteLater，避免关窗访问已析构对象。"""
        worker = self.sender() or self.clear_history_worker
        if self.clear_history_worker is worker:
            self.clear_history_worker = None
        if worker is not None:
            worker.deleteLater()

    def closeEvent(self, event):
        """
        窗口关闭时的处理
        """
        # 检查监控是否正在运行
        if hasattr(self, 'monitor_thread') and self.monitor_thread and self.monitor_thread.isRunning():
            reply = QMessageBox.question(
                self, 
                "关闭确认", 
                "监控正在运行中，确定要关闭应用程序吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No
            )
            
            if reply == QMessageBox.StandardButton.No:
                event.ignore()
                return
        
        self._closing = True
        debounce = getattr(self, '_dev_type_debounce', None)
        if debounce is not None:
            debounce.stop()
        self.stop_monitor()
        self.refresh_controller.stop()
        self.background_discovery.stop()
        # 首次检查线程：先断开信号避免关窗后回调弹框，再协作式停止并等它收尾
        if self.monitor_check_worker is not None:
            worker, self.monitor_check_worker = self.monitor_check_worker, None
            for signal, slot in (
                    (worker.progress_signal, self.on_monitor_check_progress),
                    (worker.log_signal, self._record_first_check_log),
                    (worker.finished_signal, self.on_monitor_check_finished)):
                try:
                    signal.disconnect(slot)
                except (TypeError, RuntimeError):
                    pass
            if worker.isRunning():
                worker.stop()
                worker.wait()
        # 查询线程若不在此停下，窗口销毁时它还在跑 → QThread 被析构 → 进程崩溃
        if self.serial_manager and self.serial_manager.isRunning():
            self.serial_manager.stop()
            self.serial_manager.wait()
        # 查询期间异步拉起的设备信息刷新线程同样要等它收尾
        try:
            SerialQueryManager.stop_refreshers(None)
        except Exception:  # pylint: disable=broad-except
            pass
        if self.enable_adb_worker and self.enable_adb_worker.isRunning():
            self.enable_adb_worker.stop()
            self.enable_adb_worker.wait()
        if self.enable_ssh_worker and self.enable_ssh_worker.isRunning():
            self.enable_ssh_worker.stop()
            self.enable_ssh_worker.wait()
        if self.clear_history_worker and self.clear_history_worker.isRunning():
            self.clear_history_worker.stop()
            self.clear_history_worker.wait()
        if self.program_export_worker and self.program_export_worker.isRunning():
            self.program_export_worker.stop()
            self.program_export_worker.wait()
        if self.protocol_program_worker and self.protocol_program_worker.isRunning():
            self.protocol_program_worker.stop()
            self.protocol_program_worker.wait()
        for worker in list(self._protocol_probe_workers):
            try:
                if worker.isRunning():
                    worker.stop()
                    worker.wait()
            except Exception:  # pylint: disable=broad-except
                pass
        self._ssh_status_timer.stop()
        if self._ssh_status_worker is not None:
            worker, self._ssh_status_worker = self._ssh_status_worker, None
            try:
                if worker.isRunning():
                    worker.stop()
                    worker.wait()
            except Exception:  # pylint: disable=broad-except
                pass
        worker, self._update_worker = self._update_worker, None
        if worker is not None:
            try:
                if worker.isRunning():
                    worker.wait()
            except RuntimeError:
                pass  # 线程对象已析构：无可等待
        # 所有可能占用 SSH 连接池的 worker 都退出后再关闭共享连接池
        try:
            from service import ssh_service
            ssh_service.close_all()
        except Exception:  # pylint: disable=broad-except
            pass
        event.accept()
    
    def open_comm_manager(self):
        """打开「通信管理」弹窗：保存后立即生效并持久化（无需重启）。"""
        dialog = CommManagerDialog(self.comm_settings, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self._apply_comm_settings(dialog.settings())
        if dialog.refresh_requested():
            self.refresh_device_list()

    def _apply_comm_settings(self, settings):
        """保存并立即应用通信管理设置（监听开关/心跳周期/手动找卡偏好）。"""
        settings = (settings or CommSettings()).normalized()
        saved = save_comm_settings(settings)
        self.comm_settings = set_current_settings(settings)
        apply_runtime_flags(self.comm_settings)
        self.background_discovery.set_heartbeat_interval(
            self.comm_settings.heartbeat_interval_seconds)
        self._manual_find_enabled = self.comm_settings.manual_find_enabled
        self._manual_targets = self.comm_settings.manual_targets
        self._refresh_device_capabilities()

        # 通道关闭的设备 SSH 状态置为「未知」，并在 SSH 列可见时按新设置重新回读
        self._ssh_status_token += 1
        for info in list(self.device_list_view.get_devices() or []):
            if not isinstance(info, dict) or not info.get('id'):
                continue
            if not is_channel_enabled(info['id'], self.comm_settings):
                self.device_list_view.update_device_info_field(
                    info['id'], 'ssh_status', '未知')
                for device in (self.devices or []):
                    if device.get('id') == info['id']:
                        device['ssh_status'] = '未知'
                        break
        if self._ssh_status_worker is not None and self._ssh_status_worker.isRunning():
            self._ssh_status_pending = True
        else:
            self._schedule_ssh_status_readback()

        self.log(
            "通信管理已保存并立即生效："
            f"监听 9527（Linux）={'开' if self.comm_settings.listen_linux_9527 else '关'}；"
            f"监听 10001（Android）={'开' if self.comm_settings.listen_android_10001 else '关'}；"
            f"心跳周期 {self.comm_settings.heartbeat_interval_seconds} 秒"
            + ("" if saved else "（写入配置文件失败，仅本次运行生效）"),
            is_warning=not saved, stamp=True)

    def refresh_device_list(self):
        """刷新设备列表（统一入口）。

        - 未勾选「手动找卡」：广播全网找卡（原行为）；
        - 勾选但目标为空：等价于未勾选（仍走广播找卡），仅提示一行；
        - 勾选且目标非空：按 IP / 区间 / CIDR / 组合定向扫描（广播兜底）。
        手动找卡设置在「通信管理」弹窗内维护并持久化。
        """
        if getattr(self, '_closing', False):
            return
        timer = getattr(self, '_dev_type_debounce', None)
        if timer is not None:
            timer.stop()
        if self._any_task_running():
            self.log("任务进行中，暂不能刷新设备列表（请等待任务结束或先中断任务）",
                     is_warning=True)
            if not self.refresh_controller.is_busy():
                self.control_panel.set_scan_running(False)
            return
        manual_on = bool(self._manual_find_enabled)
        targets = self._manual_targets if manual_on else ""
        if manual_on and not targets:
            self.log("已勾选「手动找卡」但目标为空 → 本次按普通刷新（广播找卡）执行",
                     is_warning=True)
            manual_on = False
        if manual_on:
            # 目标格式在**启动扫描前**先校验：格式不对就把四种写法回显到日志面板
            from service.discovery.manual_finder import parse_ip_spec, format_target_spec_hint
            try:
                parse_ip_spec(targets)
            except ValueError as exc:
                self.log(f"手动找卡目标格式错误：{exc}\n{format_target_spec_hint()}",
                         is_error=True)
                self.control_panel.update_refresh_status(
                    f"目标格式错误：{exc}（填写范例见日志面板）", is_error=True)
                if not self.refresh_controller.is_busy():
                    self.control_panel.set_scan_running(False)
                return
            self.log(f"手动找卡（定向扫描）：{targets}")

        try:
            self.control_panel.set_scan_running(True)
            # 暂停后台心跳：避免与本次扫描的探测包相互干扰
            self.background_discovery.stop()
            self.devices = []
            self._discovered_count = 0
            self._filtered_devices = []
            self._device_info_started = {}
            self._device_info_logged = set()
            self._refresh_started_at = time.monotonic()
            self.log(f"开始扫描设备列表（设备类型: {self.control_panel.dev_type}）...")
            self.refresh_controller.refresh(self.control_panel.dev_type,
                                            targets if manual_on else None)
        except Exception as e:
            self.log(f"刷新设备列表失败: {str(e)}", is_error=True)
            if not self.refresh_controller.is_busy():
                self.control_panel.set_scan_running(False)

    def _refresh_adb_controls_enabled(self):
        """按选中设备刷新「开启/关闭 ADB」按钮：仅全部为 Android 时可用。"""
        from service.adb_device_manager import ADBDeviceManager
        if self.enable_adb_worker and self.enable_adb_worker.isRunning():
            self.control_panel.set_adb_controls_enabled(False, "ADB 任务进行中…")
            return
        selected = self.device_list_view.get_selected_devices_info()
        eligible, reason = ADBDeviceManager.check_adb_toggle_eligibility(selected)
        if eligible and not self.comm_settings.listen_android_10001:
            eligible = False
            reason = "通信管理中已关闭 10001（Android 设备）监听，无法通过协议开关 ADB"
        self.control_panel.set_adb_controls_enabled(eligible, reason)

    def enable_adb_for_selected(self):
        """对勾选的 Android 设备批量下发协议 Set Development 开启 ADB（usb+tcp）。"""
        self._start_adb_control("enable")

    def disable_adb_for_selected(self):
        """对勾选的 Android 设备批量下发协议 Set Development 关闭 ADB（adbTimer=1）。"""
        self._start_adb_control("disable")

    def _start_adb_control(self, action):
        if self.enable_adb_worker and self.enable_adb_worker.isRunning():
            self.log("ADB 任务正在进行中，请稍候")
            return

        from service.adb_device_manager import ADBDeviceManager
        from service.protocol.set_query import adb_timer_ms_from_seconds

        devices = list(self.device_list_view.get_selected_devices_info())
        eligible, reason = ADBDeviceManager.check_adb_toggle_eligibility(devices)
        if eligible and not self.comm_settings.listen_android_10001:
            eligible = False
            reason = "通信管理中已关闭 10001（Android 设备）监听，无法通过协议开关 ADB"
        if not eligible:
            self.log(reason, is_error=True)
            return

        if action == "disable":
            reply = QMessageBox.question(
                self, "关闭 ADB 确认",
                f"确定要关闭选中 {len(devices)} 台 Android 设备的 ADB 吗？\n"
                "关闭后旧「发送节目」将无法使用，需要时可重新开启。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if reply != QMessageBox.StandardButton.Yes:
                self.log("关闭 ADB 操作已取消")
                return

        timer_ms = 0
        if action == "enable":
            try:
                timer_ms = adb_timer_ms_from_seconds(
                    self.control_panel.adb_duration_text())
            except ValueError as exc:
                message = f"ADB 时长输入非法：{exc}"
                self.log(message, is_error=True)
                self.control_panel.update_refresh_status(message, is_error=True)
                return

        targets = [(d['id'], d['ip']) for d in devices]
        verb = "开启" if action == "enable" else "关闭"
        if action == "enable":
            timer_desc = ("长期开启 adbTimer=0" if timer_ms == 0
                          else f"临时 {timer_ms}ms（{timer_ms // 1000} 秒）")
            self.log("提示：只有旧「发送节目」需要开启 ADB；「协议发送节目」不需要开启 ADB")
        else:
            timer_desc = "adbTimer=1"
        self.log(f"开始为 {len(targets)} 台 Android 设备{verb} ADB"
                 f"（协议 Set Development，{timer_desc}）...", stamp=True)

        self._adb_action = action
        self._adb_started_at = time.monotonic()
        self._adb_done = 0
        self._adb_total = len(targets)
        self._adb_failures = {}
        self._adb_device_elapsed = {}
        worker = AdbControlWorker(targets, action=action, timer_ms=timer_ms, parent=self)
        worker.progress_count.connect(self.on_adb_progress)
        worker.device_elapsed.connect(self._on_adb_elapsed)
        worker.device_done.connect(self.on_adb_device_done)
        worker.finished_signal.connect(self.on_adb_finished)
        worker.finished.connect(worker.deleteLater)
        self.enable_adb_worker = worker
        self.control_panel.set_adb_controls_enabled(False, "ADB 任务进行中…")
        worker.start()
        self.control_panel.set_task_running(True)
        self._set_task_status(f"任务：{verb} ADB 0/{len(targets)}")

    def on_adb_progress(self, done, total):
        """ADB 批量任务进度（主线程槽）：状态栏 ``开启/关闭 ADB x/y``。"""
        self._adb_done = int(done)
        self._adb_total = int(total)
        if self._closing:
            return
        verb = "开启" if getattr(self, "_adb_action", "enable") == "enable" else "关闭"
        self._set_task_status(f"任务：{verb} ADB {done}/{total}")

    def _on_adb_elapsed(self, device_id, elapsed):
        self._adb_device_elapsed[device_id] = elapsed

    def on_adb_device_done(self, device_id, ok, message):
        """单台设备开/关 ADB 完成：刷新表格与内存数据，耗时并入同一行。"""
        action = getattr(self.enable_adb_worker, "action",
                         getattr(self, "_adb_action", "enable"))
        verb = "开启" if action == "enable" else "关闭"
        elapsed = getattr(self, '_adb_device_elapsed', {}).get(device_id)
        suffix = (f"（耗时 {self._format_duration(elapsed)}）"
                  if elapsed is not None else "")
        if not ok:
            if not hasattr(self, '_adb_failures'):
                self._adb_failures = {}
            self._adb_failures[device_id] = message
            self.log(f"{device_id} {verb} ADB 失败 - {message}{suffix}", is_error=True)
            return
        status = '开启' if action == "enable" else '未开启'
        self.device_list_view.update_device_info_field(device_id, 'adb_status', status)
        self.device_list_view.update_device_info_field(device_id, 'adb_usb_status', status)
        for info in (self.devices or []):
            if info.get('id') == device_id:
                info['adb_status'] = status
                info['adb_usb_status'] = status
                break
        from service.adb_device_manager import ADBDeviceManager
        ADBDeviceManager.set_cached_status(device_id, status)
        self.log(f"{device_id} {verb} ADB 成功 - {message}{suffix}")

    def on_adb_finished(self, ok_count, total):
        """ADB 开/关任务结束：总耗时/失败设备汇总，恢复按钮。"""
        worker, self.enable_adb_worker = self.enable_adb_worker, None
        action = getattr(worker, "action", getattr(self, "_adb_action", "enable"))
        verb = "开启" if action == "enable" else "关闭"
        interrupted = bool(worker is not None and worker.was_stopped)
        failures = dict(getattr(self, "_adb_failures", {}) or {})
        done = max(int(getattr(self, "_adb_done", 0) or 0),
                   int(ok_count) + len(failures))
        total = int(getattr(self, "_adb_total", 0) or total or 0)
        elapsed = self._format_elapsed_since(getattr(self, "_adb_started_at", None))
        self._adb_started_at = None
        state = "已中断" if interrupted else "完成"
        self.log(
            f"{verb} ADB {state}：已处理 {done}/{total} 台，成功 {ok_count}，"
            f"失败 {len(failures)}，总耗时 {elapsed}",
            is_warning=interrupted or bool(failures), stamp=True)
        for device_id, reason in failures.items():
            self.log(f"{verb} ADB 失败设备：{device_id} - {reason}", is_error=True)
        self._set_task_status(
            f"任务：{verb} ADB {state} {done}/{total}"
            f"（成功 {ok_count}，失败 {len(failures)}，耗时 {elapsed}）",
            is_warning=interrupted or bool(failures))
        self._refresh_adb_controls_enabled()
        # 本任务刚结束，故只按「其它任务」判定按钮状态（不改变能力判断）
        self.control_panel.set_task_running(self._any_task_running())

    def _refresh_ssh_controls_enabled(self):
        """按选中设备刷新「开启/关闭 SSH」按钮：按设备类型分别判断（Android/Linux 混合可用）。"""
        if self.enable_ssh_worker and self.enable_ssh_worker.isRunning():
            self.control_panel.set_ssh_controls_enabled(False, "SSH 任务进行中…")
            return
        selected = self.device_list_view.get_selected_devices_info()
        eligible, reason = check_ssh_toggle_eligibility(selected, self.comm_settings)
        self.control_panel.set_ssh_controls_enabled(eligible, reason)

    def enable_ssh_for_selected(self):
        """对勾选设备批量开启 SSH（Android 走 10001 Set Development，Linux 走 9527 SetSshEnable）。"""
        self._start_ssh_control("enable")

    def disable_ssh_for_selected(self):
        """对勾选设备批量关闭 SSH（Android 走 10001 Set Development，Linux 走 9527 SetSshEnable）。"""
        self._start_ssh_control("disable")

    def _start_ssh_control(self, action):
        if self.enable_ssh_worker and self.enable_ssh_worker.isRunning():
            self.log("SSH 任务正在进行中，请稍候")
            return

        from service import ssh_service
        from service.device_utils import is_android_device

        devices = list(self.device_list_view.get_selected_devices_info())
        eligible, reason = check_ssh_toggle_eligibility(devices, self.comm_settings)
        if not eligible:
            self.log(reason, is_error=True)
            self.control_panel.update_refresh_status(reason, is_error=True)
            return

        android_count = sum(1 for d in devices if is_android_device(d.get('id', '')))
        linux_count = len(devices) - android_count
        if action == "disable":
            reply = QMessageBox.question(
                self, "关闭 SSH 确认",
                f"确定要关闭选中 {len(devices)} 台设备的 SSH 吗？\n"
                f"（Android {android_count} 台走 MagicPlayer TCP 10001；"
                f"Linux {linux_count} 台走 SDK1 TCP 9527）\n"
                "关闭后将无法通过 SSH/SFTP 访问这些设备，需要时可重新开启。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if reply != QMessageBox.StandardButton.Yes:
                self.log("关闭 SSH 操作已取消")
                return

        timer_ms = 0
        if action == "enable":
            try:
                timer_ms = ssh_service.ssh_timer_ms_from_seconds(
                    self.control_panel.ssh_duration_text())
            except ValueError as exc:
                message = f"SSH 时长输入非法：{exc}"
                self.log(message, is_error=True)
                self.control_panel.update_refresh_status(message, is_error=True)
                return

        targets = [(d['id'], d['ip']) for d in devices]
        verb = "开启" if action == "enable" else "关闭"
        routes = []
        if android_count:
            routes.append(f"Android {android_count} 台：Set Development TCP 10001（加密优先、失败明文重试一次）")
        if linux_count:
            routes.append(f"Linux {linux_count} 台：SetSshEnable TCP 9527（AES 受保护通道）")
        if action == "enable":
            timer_desc = ("永久开启 sshTimer=0" if timer_ms == 0
                          else f"临时 {timer_ms}ms（{timer_ms // 1000} 秒）")
        else:
            timer_desc = "关闭（sshEnable=false）"
        self.log(f"开始为 {len(targets)} 台设备{verb} SSH（{'；'.join(routes)}；{timer_desc}）...",
                 stamp=True)

        self._ssh_action = action
        self._ssh_started_at = time.monotonic()
        self._ssh_done = 0
        self._ssh_total = len(targets)
        self._ssh_failures = {}
        self._ssh_device_elapsed = {}
        worker = SshControlWorker(targets, action=action, timer_ms=timer_ms, parent=self)
        worker.progress_count.connect(self.on_ssh_progress)
        worker.device_elapsed.connect(self._on_ssh_elapsed)
        worker.device_done.connect(self.on_ssh_device_done)
        worker.finished_signal.connect(self.on_ssh_finished)
        worker.finished.connect(worker.deleteLater)
        self.enable_ssh_worker = worker
        self.control_panel.set_ssh_controls_enabled(False, "SSH 任务进行中…")
        worker.start()
        self.control_panel.set_task_running(True)
        self._set_task_status(f"任务：{verb} SSH 0/{len(targets)}")

    def on_ssh_progress(self, done, total):
        """SSH 批量任务进度（主线程槽）：状态栏 ``开启/关闭 SSH x/y``。"""
        self._ssh_done = int(done)
        self._ssh_total = int(total)
        if self._closing:
            return
        verb = "开启" if getattr(self, "_ssh_action", "enable") == "enable" else "关闭"
        self._set_task_status(f"任务：{verb} SSH {done}/{total}")

    def _on_ssh_elapsed(self, device_id, elapsed):
        self._ssh_device_elapsed[device_id] = elapsed

    def on_ssh_device_done(self, device_id, ok, message):
        """单台设备开/关 SSH 完成：逐台提示成功/失败原因并刷新 SSH 状态列（耗时同一行）。"""
        action = getattr(self.enable_ssh_worker, "action",
                         getattr(self, "_ssh_action", "enable"))
        verb = "开启" if action == "enable" else "关闭"
        elapsed = getattr(self, '_ssh_device_elapsed', {}).get(device_id)
        suffix = (f"（耗时 {self._format_duration(elapsed)}）"
                  if elapsed is not None else "")
        if not ok:
            if not hasattr(self, '_ssh_failures'):
                self._ssh_failures = {}
            self._ssh_failures[device_id] = message
            self.log(f"{device_id} {verb} SSH 失败 - {message}{suffix}", is_error=True)
            self.control_panel.update_refresh_status(
                f"{device_id} {verb} SSH 失败: {message}", is_error=True)
            return
        status = '开启' if action == "enable" else '未开启'
        self.device_list_view.update_device_info_field(device_id, 'ssh_status', status)
        for info in (self.devices or []):
            if info.get('id') == device_id:
                info['ssh_status'] = status
                break
        self.log(f"{device_id} {verb} SSH 成功 - {message}{suffix}")
        self.control_panel.update_refresh_status(f"{device_id} {verb} SSH 成功")

    def on_ssh_finished(self, ok_count, total):
        """SSH 开/关任务结束：总耗时/失败设备汇总，恢复按钮。"""
        worker, self.enable_ssh_worker = self.enable_ssh_worker, None
        action = getattr(worker, "action", getattr(self, "_ssh_action", "enable"))
        verb = "开启" if action == "enable" else "关闭"
        interrupted = bool(worker is not None and worker.was_stopped)
        failures = dict(getattr(self, "_ssh_failures", {}) or {})
        done = max(int(getattr(self, "_ssh_done", 0) or 0),
                   int(ok_count) + len(failures))
        total = int(getattr(self, "_ssh_total", 0) or total or 0)
        elapsed = self._format_elapsed_since(getattr(self, "_ssh_started_at", None))
        self._ssh_started_at = None
        state = "已中断" if interrupted else "完成"
        self.log(
            f"{verb} SSH {state}：已处理 {done}/{total} 台，成功 {ok_count}，"
            f"失败 {len(failures)}，总耗时 {elapsed}",
            is_warning=interrupted or bool(failures), stamp=True)
        for device_id, reason in failures.items():
            self.log(f"{verb} SSH 失败设备：{device_id} - {reason}", is_error=True)
        self._set_task_status(
            f"任务：{verb} SSH {state} {done}/{total}"
            f"（成功 {ok_count}，失败 {len(failures)}，耗时 {elapsed}）",
            is_warning=interrupted or bool(failures))
        self._refresh_ssh_controls_enabled()
        self.control_panel.set_task_running(self._any_task_running())

    def on_discovery_completed(self, stats):
        """找卡阶段完成：单独输出一条带时间戳的发现阶段统计日志。"""
        stats = stats if isinstance(stats, dict) else {}
        elapsed_text = self._format_elapsed_since(
            getattr(self, '_refresh_started_at', None))
        self.log(
            f"设备发现完成：发现 {stats.get('found', 0)} 台，"
            f"入队 {stats.get('queued', 0)} 台，"
            f"过滤 {stats.get('filtered', 0)} 台，耗时 {elapsed_text}",
            stamp=True)

    def on_device_found(self, device_id, ip):
        """找卡「发现即上报」：**立即**插入占位行（先显示设备ID/IP），详情随后补全。

        这样扫描到设备的那一刻表格就有内容，不必等全部设备信息收集完（原先要等
        十几秒才看到任何一行）。
        """
        self._discovered_count += 1
        self.control_panel.update_refresh_status(
            f"已发现 {self._discovered_count} 台设备（正在补全信息...）")
        logger.debug("发现设备 %s (%s)", device_id, ip)
        if not self._is_supported_device(device_id):
            self._filtered_devices.append(
                (device_id, device_filter_reason(device_id, self.dev_type)))
            return
        if self.devices is None:
            self.devices = []
        self._device_info_started.setdefault(device_id, time.monotonic())
        info = self._placeholder_device(device_id, ip)
        self.devices.append(info)
        self.device_list_view.add_or_update_device(info)

    def _is_supported_device(self, device_id):
        """该设备ID是否既在支持型号内、又匹配当前设备类型筛选（统一走 device_utils）。"""
        return is_supported_device(device_id, self.dev_type)

    @staticmethod
    def _placeholder_device(device_id, ip):
        """扫描刚发现设备时的占位信息：先给出可确定的 ID/IP/密码，其余标注「查询中」。"""
        return {
            'id': device_id,
            'ip': ip,
            'password': ToolService.get_password(device_id),
            'mac_address': '查询中…',
            'device_name': '查询中…',
            'system_type': '查询中…',
            'ota_version': '查询中…',
            'main_version': '查询中…',
            'adb_status': '未知',
            'adb_usb_status': '未知',
            'ssh_status': '未知',
        }

    def on_device_row_updated(self, device_info):
        """单台设备详情补全：**增量**更新表格对应行（无需等全部设备完成）。"""
        if not device_info or not device_info.get('id'):
            return
        self.device_list_view.add_or_update_device(device_info)
        if self.devices is None:
            self.devices = []
        for existing in self.devices:
            if existing.get('id') == device_info['id']:
                existing.update(device_info)
                break
        else:
            self.devices.append(dict(device_info))
        device_id = device_info['id']
        logged = getattr(self, '_device_info_logged', None)
        if logged is not None and device_id not in logged:
            logged.add(device_id)
            started = getattr(self, '_device_info_started', {}).get(
                device_id, getattr(self, '_refresh_started_at', None))
            elapsed_text = self._format_elapsed_since(started)
            self.log(f"设备 {device_id} ({device_info.get('ip', '')}) "
                     f"信息获取完成（耗时 {elapsed_text}）")
        if device_id in self.device_list_view.get_selected_devices():
            self._refresh_device_capabilities()
        if self._ssh_column_visible() and device_info.get('ssh_status') is None:
            self._schedule_ssh_status_readback(800)

    def on_devices_ready(self, devices):
        """设备信息收集完成：更新表格与状态栏。"""
        self.devices = devices
        self.update_device_list(devices)
        self.control_panel.update_refresh_status(f"当前设备数: {len(devices)}")
        stats = self.refresh_controller.last_stats()
        found = stats.get('found', self._discovered_count)
        elapsed = stats.get('elapsed')
        elapsed_text = self._format_duration(elapsed) if elapsed is not None else "未知"
        self.log(f"设备列表信息加载完成：入表 {len(devices)} 台，总耗时 {elapsed_text}",
                 stamp=True)
        if self._filtered_devices:
            detail = "、".join(f"{dev}({reason})"
                               for dev, reason in self._filtered_devices[:10])
            if len(self._filtered_devices) > 10:
                detail += f" 等共 {len(self._filtered_devices)} 台"
            message = f"发现 {found} 台，其中 {len(self._filtered_devices)} 台被过滤：{detail}"
            self.log(message, is_warning=True, stamp=True)
            logger.info("找卡统计：%s", message)
        # 以最新设备集合为基线，避免后台心跳把全部设备误报为「上线」
        self.background_discovery.seed([(d['id'], d['ip']) for d in devices])
        self._sync_background_discovery()
        self._schedule_ssh_status_readback()

    # ---------------------------------------------------------------- SSH 状态列回读

    def _ssh_column_visible(self):
        """设备列表「SSH」列当前是否显示（默认隐藏）。"""
        checkbox = self.device_list_view.column_checkboxes.get(11)
        return bool(checkbox is not None and checkbox.isChecked())

    def _on_ssh_column_toggled(self, *_args):
        """显示 SSH 列时触发一次回读；隐藏时不发任何请求。"""
        if self._closing or not self._ssh_column_visible():
            return
        self._schedule_ssh_status_readback()

    def _schedule_ssh_status_readback(self, delay_ms=0):
        """合并短时间内的多次触发（如刷新时逐台到行），延迟发起一次回读。"""
        if self._closing or not self._ssh_column_visible():
            return
        self._ssh_status_timer.start(max(0, int(delay_ms)))

    def _start_ssh_status_readback(self):
        """后台批量回读设备 SSH 开启状态（仅 SSH 列可见且有设备时执行）。"""
        if self._closing or not self._ssh_column_visible():
            return
        devices = [info for info in (self.device_list_view.get_devices() or [])
                   if isinstance(info, dict) and info.get('id') and info.get('ip')]
        if not devices:
            return
        if self._ssh_status_worker is not None and self._ssh_status_worker.isRunning():
            self._ssh_status_pending = True
            return
        self._ssh_status_token += 1
        token = self._ssh_status_token
        worker = SshStatusWorker(devices, parent=self)
        worker._controller_token = token  # pylint: disable=protected-access
        worker.device_status.connect(self._on_ssh_status_readback)
        worker.finished_all.connect(self._on_ssh_status_readback_finished)
        worker.finished.connect(worker.deleteLater)
        self._ssh_status_worker = worker
        worker.start()

    def _on_ssh_status_readback(self, device_id, status, token=None):
        """回读结果到达：仅当仍属当前轮次时写入设备列表 SSH 列。"""
        if token is None:
            token = getattr(self.sender(), '_controller_token', None)
        if self._closing or token != self._ssh_status_token:
            return
        self.device_list_view.update_device_info_field(device_id, 'ssh_status', status)
        for info in (self.devices or []):
            if info.get('id') == device_id:
                info['ssh_status'] = status
                break

    def _on_ssh_status_readback_finished(self, _token=None):
        worker = self._ssh_status_worker
        sender = self.sender()
        if worker is not None and sender is not None and sender is not worker:
            return
        self._ssh_status_worker = None
        if self._closing:
            return
        if self._ssh_status_pending:
            self._ssh_status_pending = False
            self._schedule_ssh_status_readback()

    def _sync_background_discovery(self):
        """按「监控/扫描是否运行」决定后台心跳的启停（两者运行时都不跑）。"""
        monitoring = bool(self.monitor_thread and self.monitor_thread.isRunning())
        if (BACKGROUND_DISCOVERY_ENABLED and not monitoring and self.devices
                and not self.refresh_controller.is_busy()
                and not getattr(self, '_closing', False)):
            self.background_discovery.set_filter(self._is_supported_device)
            self.background_discovery.start()
        else:
            self.background_discovery.stop()

    def on_background_devices_changed(self, added, removed):
        """后台心跳发现设备上线/下线：**只做增量变更**，不做整表刷新。

        - 新增：逐台后台补全信息，到位后**插入一行**（不重扫、不重建整表）；
        - 下线：**只移除该行**；
        - 无变化时心跳根本不发信号，因此不会有任何多余的表格刷新。

        （旧实现是触发 `refresh_device_list()` 全量重扫 → 11 台重新取一遍，约 8s。）
        """
        if getattr(self, '_closing', False):
            return
        if self.refresh_controller.is_busy():
            # 手动/定时扫描进行中：以本轮扫描的最终清单为准，心跳旧差分不得改表
            logger.info("设备列表扫描进行中，忽略后台心跳变更")
            return
        parts = []
        if added:
            parts.append("上线 " + ", ".join(f"{dev}({ip})" for dev, ip in added))
        if removed:
            parts.append("下线 " + ", ".join(f"{dev}({ip})" for dev, ip in removed))
        self.log("- " + "；".join(parts), stamp=True)

        started_map = getattr(self, '_device_info_started', None)
        if started_map is None:
            started_map = self._device_info_started = {}
        logged_set = getattr(self, '_device_info_logged', None)
        if logged_set is None:
            logged_set = self._device_info_logged = set()
        for device_id, _ip in removed:
            if self.device_list_view.remove_device(device_id):
                self.devices = [d for d in (self.devices or []) if d.get('id') != device_id]
                started_map.pop(device_id, None)
                logged_set.discard(device_id)
                logger.info("设备: %s 下线", device_id)

        if added:
            # 仅对新增设备补全信息（并行、逐台回报 → 插入/更新该行）
            now = time.monotonic()
            for device_id, _ip in added:
                started_map[device_id] = now
                logged_set.discard(device_id)
            self.refresh_controller.fetch_device_info(added)

        self._refresh_device_capabilities()
        count = len(self.devices or [])
        self.control_panel.update_refresh_status(f"当前设备数: {count}")

    def on_refresh_failed(self, error_msg):
        """设备查找失败回调（格式错误时日志面板会带完整填写范例）。"""
        self.log(error_msg, is_error=True)
        # 状态标签只有一行：取首行，避免长文本被截断
        first_line = (error_msg or "设备查找失败").splitlines()[0]
        self.control_panel.update_refresh_status(first_line, is_error=True)
        if not self.refresh_controller.is_busy():
            self.control_panel.set_scan_running(False)
            if not self._any_task_running():
                self.control_panel.refresh_button.setEnabled(True)

    def on_refresh_finished(self):
        """当前代次扫描+补全全部结束：恢复按钮与后台心跳。"""
        if self.refresh_controller.is_busy():
            return
        if getattr(self, '_closing', False):
            return
        timer = getattr(self, '_dev_type_debounce', None)
        if timer is not None and timer.isActive():
            return
        self.control_panel.set_scan_running(False)
        if not self._any_task_running():
            self.control_panel.refresh_button.setEnabled(True)
        self._sync_background_discovery()

    # ---------------------------------------------------------------- 自动更新
    #
    # 触发时机：设备重启后（程序启动完成）按 update-settings.json 的
    #   auto_check_delay_seconds（默认 10 秒）延迟自动执行「检查 → 下载 → 暂存」；
    #   已下载的更新在下次启动最早处由 main.py 的 apply_pending_update() 自动应用。
    # 静默失败：配置读取/网络/验签/下载任何失败都不弹窗、不阻塞主流程，仅写文件日志；
    # 日志提示：发现新版本并下载完成时同时写入界面日志与状态栏，其余结果仅写文件日志。

    def _start_startup_update_check(self):
        """程序启动后安排一次自动更新检查（替代原「帮助 → 检查更新」手动入口）。"""
        try:
            from pathlib import Path
            from business.update.settings import load_settings
            from config import PROJECT_ROOT
            update_settings = load_settings(Path(PROJECT_ROOT))
            if not update_settings.enabled or not update_settings.auto_check_on_start:
                logger.info("自动更新检查已关闭（enabled=%s, auto_check_on_start=%s）",
                            update_settings.enabled, update_settings.auto_check_on_start)
                return
            delay = max(0.0, float(update_settings.auto_check_delay_seconds))
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning("读取自动更新配置失败，使用默认延迟 10 秒: %s", exc)
            delay = 10.0
        logger.info("自动更新检查已安排在程序启动后 %.1f 秒执行（启动触发、失败静默）", delay)
        QTimer.singleShot(int(delay * 1000), self._run_startup_update_check)

    def _run_startup_update_check(self):
        """后台启动自动更新检查线程（不占 UI 线程；防重复启动）。"""
        if self._closing:
            return
        if self._update_worker is not None and self._update_worker.isRunning():
            logger.info("自动更新检查已在进行中，跳过重复触发")
            return
        logger.info("开始自动更新检查（启动后自动触发）")
        worker = UpdateCheckWorker(mode="startup", parent=self)
        self._update_worker = worker
        worker.result_ready.connect(self._on_startup_update_result)
        worker.failed.connect(self._on_startup_update_failed)
        worker.finished.connect(self._on_update_worker_finished)
        worker.start()

    def _on_update_worker_finished(self):
        """更新检查线程退出后先清空引用再 deleteLater，避免关窗访问已析构对象。"""
        worker = self.sender() or self._update_worker
        if self._update_worker is worker:
            self._update_worker = None
        if worker is not None:
            worker.deleteLater()

    def _on_startup_update_failed(self, message):
        """更新检查线程异常：静默处理（不弹窗、不改状态栏），只写运行日志。"""
        logger.warning("自动更新检查失败（已静默忽略，不影响主流程）: %s", message)

    def _on_startup_update_result(self, outcome):
        """自动更新检查结果：发现新版本才写界面日志/状态栏，其余只写文件日志。"""
        if self._closing:
            return
        available = bool(getattr(outcome, "available", False))
        skipped = bool(getattr(outcome, "skipped", False))
        message = getattr(outcome, "message", "") or ""
        current = getattr(outcome, "current", "")
        latest = getattr(outcome, "latest", "")
        if skipped:
            logger.info("自动更新检查未执行/已跳过（静默）: %s", message)
            return
        if not available:
            logger.info("自动更新检查：当前版本 %s 已是最新", current)
            return
        # 菜单入口已移除：替换旧文案里对「菜单」的引用
        message = message.replace("，请在菜单中手动更新", "（更新设置为仅检查不下载）")
        if "下载失败" in message:
            logger.warning("自动更新：%s", message)
            self.log(f"自动更新：{message}", is_warning=True, stamp=True)
            return
        logger.info("自动更新：%s", message)
        self.log(f"自动更新：{message}", stamp=True)
        self.update_status_bar(message)

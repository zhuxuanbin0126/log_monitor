"""设备列表刷新控制器：封装找卡线程与设备信息线程池。

**流水线设计（关键）**：找卡层「发现即上报」的 ``(device_id, ip)`` 到达时，
控制器**立即把该台设备提交给信息补全线程池**，不再等 UDP 扫描跑完 6s 收敛窗口。
因此表格是「发现一台、补全一台、显示一台」，而不是「等 6s 再开始取信息」。
扫描结束（``raw_list_signal``）只做**收尾补齐**（提交遗漏项并声明提交完毕）。

**代次（generation）与单飞**：每次 ``refresh`` / ``fetch_device_info`` / ``cancel`` /
``stop`` 都会递增 ``_generation``。线程与补全管理器在创建时绑定当前代次，
回调只接受当前代次；被新请求取代的旧代次立即断开结果信号并协作式停止，
其对象由控制器强引用到线程真正退出/线程池真正空闲后才释放
（绝不在回调里析构仍在运行的 QThread），因此快速切换筛选条件不会出现
旧结果回写新表或 ``QThread: Destroyed while thread is still running``。
同一时刻最多只有一个「当前代次」；旧代次未退出前，新请求暂存为 ``_pending``，
待旧线程与旧补全池都空闲后再启动，避免扫描线程/补全池重叠。
"""

import time

from PySide6.QtCore import QCoreApplication, QObject, QTimer, Signal

from config import USE_UDP_DISCOVERY
from service.device_utils import device_filter_reason, is_supported_device
from service.logging_service import get_logger
from service.tool_service import TOOLS_DIR
from .reflash_device_threadpool import GetDeviceInfoManager, GetDeviceListThread
from .workers.discovery_worker import DiscoveryThread

INFO_MAX_WORKERS = 8
"""信息补全线程数：协议取数是一个往返的轻量操作，可高于旧的 4"""

INFO_QUEUE_SIZE = 512
"""信息补全任务队列上限：几十台设备也不会丢任务"""

_REAP_INTERVAL_MS = 50
"""回收定时器周期：轮询已退休补全池是否排空并启动挂起请求"""

_RETIRE_GRACE_SECONDS = 0.2
"""退休对象空闲后的静默期：确保已投递到主线程的队列信号都先被丢弃"""


class DeviceRefreshController(QObject):
    """负责“刷新设备列表”全流程，UI 只接收信号。"""

    progress = Signal(str)
    devices_ready = Signal(list)
    device_found = Signal(str, str)
    """找卡过程中「发现即上报」``(device_id, ip)``（仅新 UDP 通道提供）。"""
    discovery_completed = Signal(dict)
    """找卡阶段结束（发现/入队/过滤统计）；信息补全仍可继续。"""
    device_row_updated = Signal(dict)
    """单台设备详情补全完成即上报（用于**增量**更新表格行，不必等全部设备）。"""
    failed = Signal(str)
    finished = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._thread = None
        self._manager = None
        self._devices = []
        self._dev_type = ''
        self._submitted = set()
        self._submit_done = False
        self._incremental = False
        self._stopped = False
        self._found_count = 0
        self._rejected_count = 0
        self._last_stats = {}
        self._started_at = 0.0
        self._logger = get_logger(__name__)

        self._generation = 0
        self._pending = None
        """等待旧代次退出的最新请求：``('refresh'|'incremental', gen, ...)``"""
        self._retired_threads = set()
        self._retired_managers = set()
        self._retired_thread_done_since = {}
        self._retired_manager_idle_since = {}
        self._reap_timer = None
        self._finished_emitted = True

    # ---------------------------------------------------------------- 公开入口

    def refresh(self, dev_type: str, targets=None) -> None:
        """启动一次设备扫描；扫描期间再次调用会作废旧代次并合并为最新一次。

        Args:
            dev_type: 设备类型前缀（如 ``A3L`` / ``A-B-C-D-H``）。
            targets: 手动找卡目标（单 IP / 区间 / CIDR / 混合）。
                ``None`` 或空表示全网找卡（UDP 广播 / DeviceId.exe）。
        """
        self._generation += 1
        gen = self._generation
        self._stopped = False
        self._pending = None
        self._cancel_active()
        self._reset_refresh_state(dev_type)
        if self._resources_busy():
            self._pending = ('refresh', gen, dev_type, targets)
            self._ensure_reap_timer()
            self._logger.info("上一轮扫描/补全尚未退出，已合并为最新一次刷新（代次=%s）", gen)
            return
        self._start_refresh(gen, dev_type, targets)

    def fetch_device_info(self, pairs) -> None:
        """**增量**补全给定设备的信息（心跳发现新设备时用）。

        只逐台上报 ``device_row_updated``，**不**做全表重建、也**不**重新扫描。
        """
        if self.is_busy():
            self._logger.info("已有找卡/补全任务在跑，跳过本次增量补全")
            return
        pairs = list(pairs)
        total_pairs = len(pairs)
        accepted = []
        for device_id, ip in pairs:
            if self._accepts_device(device_id):
                accepted.append((device_id, ip))
            else:
                self._logger.info("忽略设备 %s（%s），跳过增量补全",
                                  device_id, device_filter_reason(device_id, self._dev_type))
        if not accepted:
            self._found_count = total_pairs
            self._rejected_count = total_pairs
            return

        self._generation += 1
        gen = self._generation
        self._stopped = False
        self._pending = None
        self._cancel_active()
        self._devices = []
        self._submitted = set()
        self._submit_done = True          # 无扫描阶段，只有补全
        self._incremental = True
        self._last_stats = {}
        self._found_count = total_pairs
        self._rejected_count = total_pairs - len(accepted)
        self._started_at = time.monotonic()
        self._finished_emitted = False
        if self._resources_busy():
            self._pending = ('incremental', gen, accepted)
            self._ensure_reap_timer()
            self._logger.info("上一轮扫描/补全尚未退出，暂缓本次增量补全（代次=%s）", gen)
            return
        self._start_incremental(gen, accepted)

    def cancel(self) -> None:
        """作废当前代次并停止扫描/补全（筛选条件变更时调用，不阻塞 UI）。"""
        active = (self._thread is not None or self._manager is not None
                  or self._pending is not None)
        self._generation += 1
        self._pending = None
        self._cancel_active()
        self._submit_done = False
        self._incremental = False
        if active and not self._finished_emitted:
            self._finished_emitted = True
            self.finished.emit()

    def stop(self) -> None:
        """停止扫描与线程池（关窗时调用：必须排空后台任务后才能真正释放）。"""
        self._stopped = True
        self._generation += 1
        self._pending = None
        self._finished_emitted = True
        self._stop_reap_timer()

        thread, self._thread = self._thread, None
        if thread is not None:
            self._disconnect_thread_result_signals(thread)
            self._request_thread_stop(thread)
        threads = ([thread] if thread is not None else []) + list(self._retired_threads)
        self._retired_threads.clear()
        self._retired_thread_done_since.clear()
        for worker in threads:
            try:
                if worker.isRunning():
                    self._request_thread_stop(worker)
                    worker.wait()
            except RuntimeError:
                pass

        manager, self._manager = self._manager, None
        if manager is not None:
            self._disconnect_manager_result_signals(manager)
        managers = ([manager] if manager is not None else []) + list(self._retired_managers)
        self._retired_managers.clear()
        self._retired_manager_idle_since.clear()
        for info_manager in managers:
            try:
                info_manager.stop(0)
            except Exception:  # pylint: disable=broad-except
                pass
            pool = getattr(info_manager, 'pool', None)
            if pool is not None:
                try:
                    pool.waitForDone()
                except RuntimeError:
                    pass
        self._submit_done = False

    def is_busy(self) -> bool:
        """当前是否有找卡/补全信息在进行中（用于避免重复触发刷新）。"""
        thread_running = self._thread is not None and self._thread.isRunning()
        return bool(thread_running or self._manager is not None or self._pending is not None)

    def last_stats(self) -> dict:
        """最近一次刷新的统计快照：``found/queued/table/filtered/dev_type``。

        ``found`` 为 UDP 原始发现数，``queued`` 为提交信息补全的入队数，
        ``table`` 为最终上表数，供现场核对三者差异（日志行同口径）。
        """
        return dict(self._last_stats)

    # ---------------------------------------------------------------- 内部启动

    def _reset_refresh_state(self, dev_type: str) -> None:
        self._dev_type = dev_type
        self._devices = []
        self._submitted = set()
        self._submit_done = False
        self._incremental = False
        self._found_count = 0
        self._rejected_count = 0
        self._last_stats = {}
        self._started_at = 0.0
        self._finished_emitted = False

    def _start_refresh(self, generation: int, dev_type: str, targets) -> None:
        self._dev_type = dev_type
        self._started_at = time.monotonic()
        # 信息补全线程池**先建好**：这样扫描过程中「发现一台就能立刻提交一台」
        self._start_manager(generation)
        thread = self._create_thread(dev_type, targets)
        thread._controller_generation = generation  # pylint: disable=protected-access
        self._thread = thread
        thread.progress_signal.connect(self._on_progress)
        thread.raw_list_signal.connect(self._on_raw_list)
        found_signal = getattr(thread, 'device_found', None)
        if found_signal is not None:
            found_signal.connect(self._on_device_found)
        thread.error_signal.connect(self._on_error)
        thread.finished.connect(self._on_thread_finished)
        thread.start()

    def _start_incremental(self, generation: int, pairs) -> None:
        self._started_at = time.monotonic()
        self._start_manager(generation)
        self.progress.emit(f"增量补全 {len(pairs)} 台新设备的信息...")
        for device_id, ip in pairs:
            self._submit_line(f"{device_id} {ip}")

    def _create_thread(self, dev_type: str, targets):
        """按找卡开关选择新（UDP）或旧（DeviceId.exe）通道；手动找卡仅新通道支持。"""
        if USE_UDP_DISCOVERY:
            return DiscoveryThread(dev_type=dev_type, targets=targets or None, timeout=60)

        if targets:
            self._logger.warning(
                "已配置手动找卡目标 %s，但当前使用 DeviceId.exe 通道，目标被忽略", targets)
        return GetDeviceListThread(dev_type=dev_type, tools_dir=TOOLS_DIR, timeout=60)

    def _start_manager(self, generation=None) -> None:
        manager = GetDeviceInfoManager(
            self._dev_type.replace('-', '|'),
            max_workers=INFO_MAX_WORKERS, queue_size=INFO_QUEUE_SIZE)
        manager._controller_generation = generation  # pylint: disable=protected-access
        manager.taskCompleted.connect(self._on_device_info)
        manager.allTasksCompleted.connect(self._on_all_tasks_completed)
        self._manager = manager

    def _stop_manager(self, wait_ms: int = 0) -> None:
        manager, self._manager = self._manager, None
        if not manager:
            return
        self._disconnect_manager_result_signals(manager)
        try:
            manager.stop(wait_ms)
        except Exception:  # pylint: disable=broad-except
            pass
        if self._manager_running(manager):
            self._retired_managers.add(manager)
            self._retired_manager_idle_since.pop(id(manager), None)
            self._ensure_reap_timer()

    # ---------------------------------------------------------------- 安全收尾/回收

    @staticmethod
    def _disconnect_thread_result_signals(thread) -> None:
        """断开找卡线程的全部结果信号（保留 built-in finished 用于生命周期回收）。"""
        for name in ('progress_signal', 'raw_list_signal', 'error_signal',
                     'device_found'):
            signal = getattr(thread, name, None)
            if signal is None:
                continue
            try:
                signal.disconnect()
            except (RuntimeError, TypeError):
                pass

    @staticmethod
    def _disconnect_manager_result_signals(manager) -> None:
        for name in ('taskCompleted', 'allTasksCompleted'):
            signal = getattr(manager, name, None)
            if signal is None:
                continue
            try:
                signal.disconnect()
            except (RuntimeError, TypeError):
                pass

    @staticmethod
    def _request_thread_stop(thread) -> None:
        try:
            thread.stop()
        except Exception:  # pylint: disable=broad-except
            pass

    @staticmethod
    def _manager_running(manager) -> bool:
        pool = getattr(manager, 'pool', None)
        if pool is None:
            return False
        try:
            return pool.activeThreadCount() > 0
        except RuntimeError:
            return False

    @staticmethod
    def _thread_running(thread) -> bool:
        try:
            return thread.isRunning()
        except RuntimeError:
            return False

    def _cancel_active(self) -> None:
        """作废当前代次的活动线程与补全池（异步退休，强引用到真正退出）。"""
        thread, self._thread = self._thread, None
        if thread is not None:
            self._disconnect_thread_result_signals(thread)
            self._request_thread_stop(thread)
            self._retired_threads.add(thread)
            self._retired_thread_done_since.pop(id(thread), None)
            self._ensure_reap_timer()
        self._stop_manager()

    def _resources_busy(self) -> bool:
        if self._retired_threads or self._retired_managers:
            return True
        if self._thread is not None and self._thread_running(self._thread):
            return True
        return self._manager is not None

    def _ensure_reap_timer(self) -> None:
        if self._reap_timer is not None:
            if not self._reap_timer.isActive():
                self._reap_timer.start()
            return
        if QCoreApplication.instance() is None:
            return
        self._reap_timer = QTimer(self)
        self._reap_timer.setInterval(_REAP_INTERVAL_MS)
        self._reap_timer.timeout.connect(self._reap_retired)
        self._reap_timer.start()

    def _stop_reap_timer(self) -> None:
        if self._reap_timer is not None:
            try:
                self._reap_timer.stop()
            except RuntimeError:
                pass

    def _reap_retired(self) -> None:
        """回收已真正退出的旧代次对象，并在资源空闲后启动挂起的最新请求。"""
        now = time.monotonic()
        # 旧线程必须等 built-in finished 队列回调亲自摘除引用：既保证 QThread 不会
        # 在运行中被析构，也保证它此前投递的旧结果事件仍能拿到 sender 并被代次丢弃。
        for manager in list(self._retired_managers):
            if self._manager_running(manager):
                self._retired_manager_idle_since.pop(id(manager), None)
                continue
            since = self._retired_manager_idle_since.setdefault(id(manager), now)
            if now - since >= _RETIRE_GRACE_SECONDS:
                self._retired_managers.discard(manager)
                self._retired_manager_idle_since.pop(id(manager), None)
        self._maybe_start_pending()
        if not self._retired_threads and not self._retired_managers and not self._pending:
            self._stop_reap_timer()

    def _maybe_start_pending(self) -> None:
        if self._pending is None or self._stopped:
            return
        if self._resources_busy():
            return
        pending, self._pending = self._pending, None
        kind, gen, *args = pending
        if gen != self._generation:
            return
        if kind == 'refresh':
            self._start_refresh(gen, *args)
        else:
            self._start_incremental(gen, *args)

    # ---------------------------------------------------------------- 代次校验

    def _resolve_generation(self, generation):
        """显式传入的代次优先；否则从信号发送者（线程/补全池）读取绑定代次。"""
        if generation is not None:
            return generation
        sender = self.sender()
        if sender is not None:
            return getattr(sender, '_controller_generation', None)
        return None

    def _is_current(self, generation) -> bool:
        if self._stopped:
            return False
        if generation is None:
            return True
        return generation == self._generation

    # ---------------------------------------------------------------- 信号回调

    def _on_progress(self, message: str, generation=None) -> None:
        if not self._is_current(self._resolve_generation(generation)):
            return
        self.progress.emit(message)

    def _accepts_device(self, device_id: str) -> bool:
        """与找卡层同口径过滤（统一走 :func:`service.device_utils.is_supported_device`）。"""
        return is_supported_device(device_id, self._dev_type)

    def _submit_line(self, line: str) -> None:
        """提交单台设备的信息补全（按设备ID去重，避免与扫描结果重复提交）。"""
        parts = line.split()
        if not parts:
            return
        device_id = parts[0]
        if device_id in self._submitted or self._manager is None:
            return
        self._submitted.add(device_id)
        self._manager.submit_task(line)

    def _on_device_found(self, device_id: str, ip: str, generation=None) -> None:
        """扫描中发现一台设备：**立即提交信息补全**，并转发给 UI 做占位行。"""
        gen = self._resolve_generation(generation)
        if not self._is_current(gen):
            return
        self._found_count += 1
        self.device_found.emit(device_id, ip)
        if self._accepts_device(device_id):
            self._submit_line(f"{device_id} {ip}")
        else:
            self._rejected_count += 1
            self._logger.info("忽略设备 %s（%s），不加入补全队列",
                              device_id, device_filter_reason(device_id, self._dev_type))

    def _on_raw_list(self, raw_lines, generation=None) -> None:
        """扫描结束：补齐遗漏项并声明「提交完毕」。"""
        gen = self._resolve_generation(generation)
        if not self._is_current(gen):
            return
        raw_lines = raw_lines or []
        if not self._found_count:
            # 旧 DeviceId.exe 通道没有 device_found 回调，用原始清单数量兜底
            self._found_count = len(raw_lines)
        self.progress.emit(f"扫描结束，正在补齐 {len(raw_lines)} 台设备的信息...")
        for line in raw_lines:
            self._submit_line(line)
        self._submit_done = True
        discovery_stats = {
            'found': self._found_count,
            'queued': len(self._submitted),
            'filtered': self._rejected_count,
            'dev_type': self._dev_type,
        }
        self._logger.info(
            "设备发现完成：发现=%s 入队=%s 过滤=%s（设备类型=%s）",
            discovery_stats['found'], discovery_stats['queued'],
            discovery_stats['filtered'], self._dev_type)
        self.discovery_completed.emit(discovery_stats)
        # 设备在扫描途中就已完成补全（或本轮一台都没发现）时，不会再有一次
        # 「忙 → 闲」跳变，这里立即收尾，避免一直等不到 devices_ready。
        if not self._incremental and (self._manager is None or not self._manager.has_pending()):
            self._on_all_tasks_completed(gen)

    def _on_device_info(self, device_info, generation=None) -> None:
        gen = self._resolve_generation(generation)
        if not self._is_current(gen):
            return
        if device_info:
            # 同 id 覆盖：缓存先出一次、真实查询再出一次，属同一台设备
            device_id = device_info.get('id')
            for index, existing in enumerate(self._devices):
                if existing.get('id') == device_id:
                    self._devices[index] = device_info
                    break
            else:
                self._devices.append(device_info)
            # 增量更新：每台设备详情到位就立即上报，不必等 allTasksCompleted
            self.device_row_updated.emit(device_info)

    def _on_all_tasks_completed(self, generation=None) -> None:
        gen = self._resolve_generation(generation)
        if not self._is_current(gen):
            return
        # 扫描未结束时的瞬时空闲不算收尾（否则会拿到不完整的设备列表）
        if not self._submit_done or self._manager is None:
            return
        self._stop_manager()
        devices = list(self._devices)
        elapsed = (max(0.0, time.monotonic() - self._started_at)
                   if self._started_at else 0.0)
        self._last_stats = {
            'found': self._found_count,
            'queued': len(self._submitted),
            'table': len(devices),
            'filtered': self._rejected_count,
            'dev_type': self._dev_type,
            'elapsed': round(elapsed, 3),
        }
        self._logger.info(
            "设备信息加载完成：入表=%s 总耗时=%.1fs（发现=%s 入队=%s 过滤=%s 设备类型=%s）",
            self._last_stats['table'], elapsed, self._last_stats['found'],
            self._last_stats['queued'], self._last_stats['filtered'],
            self._dev_type)
        if self._incremental:
            self._incremental = False
            self._maybe_finish(gen)
            return
        self.devices_ready.emit(devices)
        self._maybe_finish(gen)

    def _on_error(self, error_msg, generation=None) -> None:
        gen = self._resolve_generation(generation)
        if not self._is_current(gen):
            return
        self._logger.error("设备查找失败: %s", error_msg)
        self.failed.emit(error_msg)

    def _on_thread_finished(self, generation=None) -> None:
        sender = self.sender()
        if sender is not None and sender in self._retired_threads:
            # 旧代次线程真正退出：释放强引用并尝试启动挂起请求
            self._retired_threads.discard(sender)
            self._retired_thread_done_since.pop(id(sender), None)
            self._reap_retired()
            return
        gen = generation if generation is not None else self._resolve_generation(None)
        if gen is not None and gen != self._generation:
            return
        if self._stopped:
            return
        if sender is None or sender is self._thread:
            self._thread = None
        if not self._submit_done and self._manager is not None:
            # 扫描线程异常/提前结束（未发 raw_list）：停止补全并收尾
            self._stop_manager()
        self._maybe_finish(gen)

    def _maybe_finish(self, generation=None) -> None:
        """当前代次的扫描线程退出且补全池关闭后，才对外宣告 finished。"""
        gen = self._generation if generation is None else generation
        if gen != self._generation or self._stopped or self._finished_emitted:
            return
        if self._pending is not None or self._manager is not None:
            return
        if self._thread is not None and self._thread_running(self._thread):
            return
        self._finished_emitted = True
        self.finished.emit()

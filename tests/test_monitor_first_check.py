"""首次监控检查（并行 + 可中断）测试（纯逻辑，不触网、不依赖 Qt）。"""

import threading
import time

from business.device_monitor_service import (
    build_monitor_summary, check_devices_first_time,
)
from config import QUERY_MAX_WORKERS


class _ShotResult:
    def __init__(self, success=True, data=None, error=None):
        self.success = success
        self.data = data
        self.error = error


_DEFAULT_BEHAVIOR = {
    'data': {
        'initial_card_time': '2026-10-19 10:00:00',
        'initial_boot_time': '2026-10-19 09:00',
        'initial_start_count': 1,
        'initial_time_diff': 0,
    },
    'errors': [],
}


class FakeMonitorService:
    """替代 DeviceMonitorService：记录并发峰值/调用顺序，按设备返回预设结果。"""

    def __init__(self, behaviors=None, capture_behaviors=None, delay=0.0):
        self.device_data = {}
        self._behaviors = behaviors or {}
        self._capture_behaviors = capture_behaviors or {}
        self._delay = delay
        self._lock = threading.Lock()
        self.checked = []
        self.captured = []
        self.active = 0
        self.peak = 0

    def check_device_status(self, device_id, ip, password, monitor_time=True,
                            monitor_boot=True, monitor_start_count=True):
        with self._lock:
            self.checked.append(device_id)
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            if self._delay:
                time.sleep(self._delay)
            behavior = self._behaviors.get(device_id, _DEFAULT_BEHAVIOR)
            if behavior.get('raise'):
                raise RuntimeError(behavior['raise'])
            self.device_data[device_id] = dict(behavior.get('data', {}))
            return list(behavior.get('errors', []))
        finally:
            with self._lock:
                self.active -= 1

    def capture_screenshot(self, device_id, ip, password, system_type, screenshot_path):
        with self._lock:
            self.captured.append(device_id)
        behavior = self._capture_behaviors.get(device_id, {})
        if behavior.get('raise'):
            raise RuntimeError(behavior['raise'])
        if behavior.get('success', True):
            return _ShotResult(True, data=f"{screenshot_path}/{device_id}.jpg")
        return _ShotResult(False, error=behavior.get('error', '截图失败'))


def _device(index):
    return {'id': f'A3L-000{index:03d}', 'ip': f'10.0.0.{index}', 'password': 'p'}


def test_first_check_aggregates_like_sequential():
    devices = [_device(index) for index in range(1, 5)]
    behaviors = {
        'A3L-000001': {
            'data': {
                'initial_card_time': '2026-10-19 10:00:00',
                'initial_boot_time': '2026-10-19 09:00',
                'initial_start_count': 3,
                'initial_time_diff': 1,
            },
            'errors': [],
        },
        'A3L-000002': {
            'data': {
                'initial_card_time': '2026-10-19 10:00:00',
                'initial_boot_time': '2026-10-19 09:00',
                'initial_start_count': 2,
                'initial_time_diff': 2,
            },
            'errors': [{'type': '启动时间误差'}],
        },
        'A3L-000003': {'raise': 'timed out'},
        'A3L-000004': {
            'data': {
                'initial_card_time': 'N/A',
                'initial_start_count': 'N/A',
                'initial_time_diff': 5,
            },
            'errors': [],
        },
    }
    capture_behaviors = {
        'A3L-000002': {'success': False, 'error': 'cam'},
        'A3L-000004': {'raise': 'shot boom'},
    }
    service = FakeMonitorService(behaviors, capture_behaviors)
    logs = []
    progress = []

    result = check_devices_first_time(
        devices, service, True, True, True, True, './shots',
        on_progress=lambda done, total: progress.append((done, total)),
        on_log=logs.append,
    )

    assert result['total'] == 4 and result['checked'] == 4
    assert result['stopped'] is False
    assert {item['id'] for item in result['devices']} == {d['id'] for d in devices}
    assert result['online_count'] == 2          # dev1 正常 + dev4 时间异常但可达
    assert result['error_count'] == 1           # dev2 有错误
    assert result['offline_count'] == 1         # dev3 抛异常
    assert sorted(result['first_time_data']) == ['A3L-000001', 'A3L-000002', 'A3L-000004']
    assert result['first_time_data']['A3L-000001']['initial_start_count'] == 3
    assert result['time_failed_devices'] == ['A3L-000004']
    assert result['boot_failed_devices'] == ['A3L-000004']
    assert result['start_count_failed_devices'] == ['A3L-000004']
    assert sorted(result['screenshot_failed_devices']) == ['A3L-000002', 'A3L-000004']
    assert 'A3L-000003' not in service.captured
    assert progress[-1] == (4, 4)

    joined = '\n'.join(logs)
    assert '设备 A3L-000001 (10.0.0.1) 在线，状态正常' in joined
    assert '设备 A3L-000002 (10.0.0.2) 存在错误: 1 个' in joined
    assert '设备 A3L-000003 (10.0.0.3) 离线或无法连接: timed out' in joined
    assert '设备 A3L-000004 (10.0.0.4) 设备时间获取失败' in joined
    assert '设备 A3L-000004 (10.0.0.4) 启动时间获取失败' in joined
    assert '设备 A3L-000004 (10.0.0.4) 启动次数获取失败' in joined
    assert '设备 A3L-000004 (10.0.0.4) 在线，但存在时间异常，时间差: 5s' in joined
    assert '设备 A3L-000001 (10.0.0.1) 截图成功: ./shots/A3L-000001.jpg' in joined
    assert '设备 A3L-000002 (10.0.0.2) 截图失败: cam' in joined
    assert '设备 A3L-000004 (10.0.0.4) 截图时出错: shot boom' in joined


def test_build_monitor_summary_unchanged():
    devices = [_device(index) for index in range(1, 5)]
    summary = build_monitor_summary(
        devices, 2, 1, 1,
        {'A3L-000004': {'initial_time_diff': 5}},
        'A3L', 60, True, True, True, True,
        ['A3L-000004'], ['A3L-000004'], ['A3L-000004'],
        ['A3L-000002', 'A3L-000004'],
    )
    assert summary == (
        "监控摘要:\n"
        "总设备数: 4\n"
        "在线设备数: 2\n"
        "离线设备数: 1\n"
        "存在错误的设备数: 1\n"
        "存在时间异常的设备数: 1\n"
        "监控类型: A3L\n"
        "查询间隔: 60秒\n"
        "监控项目: 设备时间、启动时间、启动次数、截图\n"
        "时间异常设备: A3L-000004 (5秒)\n"
        "时间异常处理: 以当前时间差为基准，后续监控只关注日均偏差是否大于±3s\n"
        "设备时间获取失败设备: A3L-000004\n"
        "设备时间获取失败处理: 后续监控将不对这些设备进行设备时间检测\n"
        "启动时间获取失败设备: A3L-000004\n"
        "启动时间获取失败处理: 后续监控将不对这些设备进行启动时间检测\n"
        "启动次数获取失败设备: A3L-000004\n"
        "启动次数获取失败处理: 后续监控将不对这些设备进行启动次数检测\n"
        "截图失败设备: A3L-000002, A3L-000004\n"
        "截图失败处理: 后续监控将不对这些设备进行截图操作\n"
    )


def test_first_check_runs_in_parallel_bounded():
    devices = [_device(index) for index in range(1, 41)]
    service = FakeMonitorService(delay=0.05)

    result = check_devices_first_time(
        devices, service, True, True, True, False, './shots',
    )

    assert result['checked'] == 40
    assert 1 < service.peak <= QUERY_MAX_WORKERS
    assert service.peak <= len(devices)
    assert len(service.checked) == 40 and len(set(service.checked)) == 40


def test_first_check_progress_is_monotonic():
    devices = [_device(index) for index in range(1, 9)]
    service = FakeMonitorService(delay=0.01)
    progress = []
    main_thread = threading.current_thread()
    callback_threads = []
    logs = []

    def on_progress(done, total):
        callback_threads.append(threading.current_thread())
        progress.append((done, total))

    def on_log(message):
        callback_threads.append(threading.current_thread())
        logs.append(message)

    result = check_devices_first_time(
        devices, service, True, True, True, False, './shots',
        on_progress=on_progress, on_log=on_log,
    )

    assert result['checked'] == 8
    assert progress == [(index, 8) for index in range(1, 9)]
    assert callback_threads and all(thread is main_thread for thread in callback_threads)
    assert len(logs) == 8


def test_first_check_interrupt_stops_dispatch_and_keeps_results():
    devices = [_device(index) for index in range(1, 21)]
    service = FakeMonitorService(delay=0.03)
    state = {'stop': False}
    progress = []

    def on_progress(done, total):
        progress.append((done, total))
        if done >= 1:
            state['stop'] = True

    result = check_devices_first_time(
        devices, service, True, True, True, False, './shots',
        should_stop=lambda: state['stop'],
        on_progress=on_progress,
        max_workers=3,
    )

    assert result['stopped'] is True
    assert 1 <= len(service.checked) <= 3
    assert len(service.checked) == len(set(service.checked))    # 每台最多启动一次
    assert result['checked'] == len(result['devices']) == len(service.checked)
    assert len(service.checked) < len(devices)                  # 剩余设备未派发
    assert progress[-1] == (result['checked'], 20)
    assert (result['online_count'] + result['error_count'] + result['offline_count']
            == result['checked'])


def test_first_check_restart_after_interrupt_runs_all_once():
    devices = [_device(index) for index in range(1, 7)]
    service = FakeMonitorService()
    first = check_devices_first_time(
        devices, service, True, True, True, False, './shots',
        should_stop=lambda: True,
    )
    assert first['checked'] == 0 and first['stopped'] is True
    assert service.checked == []

    service.checked.clear()
    second = check_devices_first_time(
        devices, service, True, True, True, False, './shots',
        should_stop=lambda: False,
    )
    assert second['stopped'] is False
    assert second['checked'] == 6
    assert sorted(service.checked) == sorted(d['id'] for d in devices)


def test_first_check_empty_selection():
    service = FakeMonitorService()
    progress, logs = [], []
    result = check_devices_first_time(
        [], service, True, True, True, False, './shots',
        on_progress=lambda done, total: progress.append((done, total)),
        on_log=logs.append,
    )
    assert result['total'] == 0 and result['checked'] == 0
    assert result['devices'] == []
    assert result['first_time_data'] == {}
    assert result['online_count'] == result['offline_count'] == result['error_count'] == 0
    assert result['time_failed_devices'] == []
    assert result['boot_failed_devices'] == []
    assert result['start_count_failed_devices'] == []
    assert result['screenshot_failed_devices'] == []
    assert result['stopped'] is False
    assert service.checked == [] and service.captured == []
    assert progress == [] and logs == []

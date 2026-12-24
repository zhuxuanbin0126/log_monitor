"""「查询全部信息」结果导出测试：字段、空结果、部分结果、文件名与落盘位置。"""

import csv
import os
import re
import sys

from openpyxl import load_workbook

import ui.excel_exporter as excel_module
from ui.excel_exporter import (
    ExcelExporter, QUERY_RESULT_HEADERS, build_query_result_filename,
)


def _results():
    return {
        'device_time': {'formatted_remote_time': '2026-10-19 10:00:00', 'time_diff': 5},
        'boot_time': {'formatted_uptime': '1天2时', 'boot_time': '2026-10-19T08:00:00'},
        'start_count': '42',
        'sum_switch': 'A3L-00-A0121 当前开关机次数为：10 网络开关机次数为：4',
        'switch_count': 10,
        'network_count': 4,
    }


def _entry(device_id='A3L-00-A0121', ip='192.168.80.216',
           system_type='Android', results=None):
    return {
        'device_id': device_id,
        'model': device_id.split('-')[0],
        'ip': ip,
        'system_type': system_type,
        'results': _results() if results is None else results,
    }


def _devices():
    return [{
        'id': 'A3L-00-A0121', 'ip': '192.168.80.216',
        'mac_address': 'AA:BB:CC:DD:EE:FF', 'device_name': 'LED-1',
        'system_type': 'Android',
    }]


def _rows(path):
    sheet = load_workbook(path).active
    headers = [cell.value for cell in sheet[1]]
    records = []
    for row in sheet.iter_rows(min_row=2, values_only=True):
        records.append(dict(zip(headers, row)))
    return headers, records


def test_export_fields_and_numeric_counts(monkeypatch, tmp_path):
    monkeypatch.setattr(excel_module, 'EXCEL_DIR', str(tmp_path))
    logs = []
    exporter = ExcelExporter(lambda message, **kwargs: logs.append(message))

    path = exporter.export_query_results(
        'all', 'A3L', {'A3L-00-A0121': _entry()}, _devices(),
        lambda value: value or 'N/A')

    assert path and os.path.exists(path)
    headers, records = _rows(path)
    assert headers == QUERY_RESULT_HEADERS
    assert len(headers) == 14
    assert len(records) == 1
    row = records[0]
    assert row['设备ID'] == 'A3L-00-A0121'
    assert row['IP'] == '192.168.80.216'
    assert row['MAC'] == 'AA:BB:CC:DD:EE:FF'
    assert row['设备名称'] == 'LED-1'
    assert row['系统类型'] == 'Android'
    assert row['设备时间'] == '2026-10-19 10:00:00'
    assert row['时间差(秒)'] == 5
    assert row['运行时长'] == '1天2时'
    assert row['启动时间'] == '2026-10-19T08:00:00'
    assert row['播放器启动次数'] == '42'
    assert row['开关机次数'] == 10 and isinstance(row['开关机次数'], int)
    assert row['网络开关机次数'] == 4 and isinstance(row['网络开关机次数'], int)
    assert row['结果状态'] == '成功'
    assert any('查询结果已成功导出到' in message for message in logs)


def test_default_filename_and_location(monkeypatch, tmp_path):
    monkeypatch.setattr(excel_module, 'EXCEL_DIR', str(tmp_path))
    exporter = ExcelExporter()

    path = exporter.export_query_results(
        'all', 'A3L', {'A3L-00-A0121': _entry()}, _devices(), lambda value: value)

    assert os.path.dirname(os.path.abspath(path)) == str(tmp_path)
    assert re.match(
        r'^A3L_查询全部_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}\.xlsx$',
        os.path.basename(path))


def test_aggregate_dev_type_uses_all_prefix(monkeypatch, tmp_path):
    monkeypatch.setattr(excel_module, 'EXCEL_DIR', str(tmp_path))
    exporter = ExcelExporter()

    path = exporter.export_query_results(
        'all', 'A-B-C-D-H', {'A3L-00-A0121': _entry()}, _devices(),
        lambda value: value)

    assert os.path.basename(path).startswith('all_查询全部_')
    assert build_query_result_filename('A3L').startswith('A3L_查询全部_')
    assert build_query_result_filename('').startswith('all_查询全部_')


def test_output_path_override_creates_parent(monkeypatch, tmp_path):
    monkeypatch.setattr(excel_module, 'EXCEL_DIR', str(tmp_path / 'unused'))
    exporter = ExcelExporter()
    custom = tmp_path / 'chosen' / 'my_result.xlsx'

    path = exporter.export_query_results(
        'all', 'A3L', {'A3L-00-A0121': _entry()}, _devices(), lambda value: value,
        output_path=str(custom))

    assert path == str(custom)
    assert custom.exists()
    assert not (tmp_path / 'unused').exists()


def test_empty_results_returns_empty_and_creates_no_file(monkeypatch, tmp_path):
    monkeypatch.setattr(excel_module, 'EXCEL_DIR', str(tmp_path))
    logs = []
    exporter = ExcelExporter(lambda message, **kwargs: logs.append(message))

    path = exporter.export_query_results('all', 'A3L', {}, _devices(), lambda value: value)

    assert path == ''
    assert list(tmp_path.iterdir()) == []
    assert logs


def test_partial_results_exports_only_cached_devices(monkeypatch, tmp_path):
    monkeypatch.setattr(excel_module, 'EXCEL_DIR', str(tmp_path))
    exporter = ExcelExporter()
    devices = [
        {'id': 'A3L-00-A0121', 'ip': '192.168.80.216', 'mac_address': 'AA',
         'device_name': 'LED-1', 'system_type': 'Android'},
        {'id': 'A3L-00-A0122', 'ip': '192.168.80.217', 'mac_address': 'BB',
         'device_name': 'LED-2', 'system_type': 'Android'},
        {'id': 'A3L-00-A0123', 'ip': '192.168.80.218', 'mac_address': 'CC',
         'device_name': 'LED-3', 'system_type': 'Android'},
    ]
    failed = _entry('A3L-00-A0122', ip='192.168.80.217',
                    results={'sum_switch': '获取失败'})

    path = exporter.export_query_results(
        'all', 'A3L',
        {'A3L-00-A0121': _entry(), 'A3L-00-A0122': failed},
        devices, lambda value: value)

    _, records = _rows(path)
    assert [record['设备ID'] for record in records] == ['A3L-00-A0121', 'A3L-00-A0122']
    assert [record['结果状态'] for record in records] == ['成功', '失败']
    assert 'A3L-00-A0123' not in [record['设备ID'] for record in records]


def test_not_applicable_marked_without_failing(monkeypatch, tmp_path):
    monkeypatch.setattr(excel_module, 'EXCEL_DIR', str(tmp_path))
    exporter = ExcelExporter()
    linux_results = {
        'device_time': {'formatted_remote_time': '2026-10-19 10:00:00', 'time_diff': 1},
        'boot_time': {'formatted_uptime': '2天', 'boot_time': '2026-10-17T08:00:00'},
        'start_count': '功能不支持',
        'sum_switch': '10 4',
        'switch_count': 10,
        'network_count': 4,
    }

    path = exporter.export_query_results(
        'all', 'C16L',
        {'C16L-00-0001': _entry('C16L-00-0001', '192.168.80.219', 'Linux',
                                linux_results)},
        [{'id': 'C16L-00-0001', 'ip': '192.168.80.219', 'system_type': 'Linux'}],
        lambda value: value)

    _, records = _rows(path)
    assert records[0]['播放器启动次数'] == '功能不支持'
    assert records[0]['结果状态'] == '成功（部分项不适用）'


def test_csv_fallback_when_openpyxl_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(excel_module, 'EXCEL_DIR', str(tmp_path))
    monkeypatch.setitem(sys.modules, 'openpyxl', None)
    logs = []
    exporter = ExcelExporter(lambda message, **kwargs: logs.append(message))

    path = exporter.export_query_results(
        'all', 'A3L', {'A3L-00-A0121': _entry()}, _devices(), lambda value: value)

    assert path.endswith('.csv') and os.path.exists(path)
    with open(path, encoding='utf-8-sig', newline='') as handle:
        rows = list(csv.reader(handle))
    assert rows[0] == QUERY_RESULT_HEADERS
    assert rows[1][1] == 'A3L-00-A0121'
    assert any('CSV' in message for message in logs)

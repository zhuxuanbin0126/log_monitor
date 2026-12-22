"""传输层选择与回退测试（不触网）。"""

import sys
import types

import pytest

import service.transports as transports
from service.transports import AndroidTransport, SshTransport, get_transport


def test_get_transport_routing():
    assert isinstance(get_transport('H16-00-0001'), AndroidTransport)
    assert isinstance(get_transport('D16-00-0001'), SshTransport)


def test_android_transport_falls_back_to_ssh_when_adb_disabled(monkeypatch):
    monkeypatch.setattr(transports, 'exec_command_triple', lambda *a, **k: None)
    monkeypatch.setattr(transports.ADBDeviceManager, 'should_use_adb', lambda _id: False)
    monkeypatch.setattr(
        transports.SshTransport, 'execute',
        lambda self, ip, password, command, base_dir='.': ('out', '', 0),
    )
    result = AndroidTransport('H16-00-0001').execute('192.168.1.10', 'pwd', 'uptime')
    assert result == ('out', '', 0)


def test_android_transport_uses_adb_when_available(monkeypatch):
    monkeypatch.setattr(transports, 'exec_command_triple', lambda *a, **k: None)
    monkeypatch.setattr(transports.ADBDeviceManager, 'should_use_adb', lambda _id: True)
    monkeypatch.setattr(
        transports.ADBDeviceManager, 'ensure_adb_connected',
        lambda ip, password, device_id: (True, 'serial-1'),
    )
    monkeypatch.setattr(
        transports.ADBDeviceManager, 'execute_adb_command',
        lambda ip, serial, command: ('adb-out', '', 0),
    )
    result = AndroidTransport('H16-00-0001').execute('192.168.1.10', 'pwd', 'uptime')
    assert result == ('adb-out', '', 0)


def test_android_transport_prefers_protocol_exec(monkeypatch):
    """能通协议时，Android 命令一律走加密 exec（不碰 adb/SSH）。"""
    monkeypatch.setattr(transports, 'exec_command_triple',
                        lambda *a, **k: ('proto-out', '', 0))
    monkeypatch.setattr(
        transports.ADBDeviceManager, 'should_use_adb',
        lambda _id: pytest.fail('协议可用时不应走 adb'))
    monkeypatch.setattr(
        transports.SshTransport, 'execute',
        lambda *a, **k: pytest.fail('协议可用时不应走 SSH'))

    result = AndroidTransport('H16-00-0001').execute('192.168.1.10', 'pwd', 'uptime')
    assert result == ('proto-out', '', 0)


def test_android_transport_does_not_rerun_failed_command_on_other_channels(monkeypatch):
    """协议可用但命令自身失败（非 0）：直接返回，不要再换通道重跑。"""
    monkeypatch.setattr(transports, 'exec_command_triple',
                        lambda *a, **k: ('partial', 'boom', 3))
    monkeypatch.setattr(
        transports.ADBDeviceManager, 'should_use_adb',
        lambda _id: pytest.fail('不应回落到 adb 重跑'))
    result = AndroidTransport('H16-00-0001').execute('192.168.1.10', 'pwd', 'rm -rf /x')
    assert result == ('partial', 'boom', 3)


def test_android_transport_falls_back_to_adb_when_protocol_cannot_exec(monkeypatch):
    """协议 exec 跑不起来（无 su / 权限不足）→ 回落 adb，而不是直接认输。

    现场 A6L：`Cannot run program "su"`，且非 root 访问 0700 的 MagicPlayer 目录
    `Permission denied` —— 这类失败命令体没执行过，必须换 adb(root) 重跑。
    """
    monkeypatch.setattr(
        transports, 'exec_command_triple',
        lambda *a, **k: ('', 'Cannot run program "su": error=2', -1))
    monkeypatch.setattr(transports.ADBDeviceManager, 'should_use_adb', lambda _id: False)
    monkeypatch.setattr(
        transports.ADBDeviceManager, 'ensure_adb_connected',
        lambda ip, password, device_id: (True, 'serial-1'),
    )
    monkeypatch.setattr(
        transports.ADBDeviceManager, 'execute_adb_command',
        lambda ip, serial, command: ('adb-out', '', 0),
    )

    result = AndroidTransport('H16-00-0001').execute('192.168.1.10', 'pwd', 'am start -S x')
    assert result == ('adb-out', '', 0)


def test_android_transport_falls_back_to_ssh_when_protocol_cannot_exec_and_adb_unavailable(monkeypatch):
    """协议跑不动且 adb 也连不上 → 落到 SSH 兜底。"""
    monkeypatch.setattr(
        transports, 'exec_command_triple',
        lambda *a, **k: ('', 'ls: /data/media/0/MagicPlayer: Permission denied', 1))
    monkeypatch.setattr(transports.ADBDeviceManager, 'should_use_adb', lambda _id: False)
    monkeypatch.setattr(
        transports.ADBDeviceManager, 'ensure_adb_connected',
        lambda ip, password, device_id: (False, ''),
    )
    monkeypatch.setattr(
        transports.SshTransport, 'execute',
        lambda self, ip, password, command, base_dir='.': ('ssh-out', '', 0),
    )

    result = AndroidTransport('H16-00-0001').execute('192.168.1.10', 'pwd', 'ls /x')
    assert result == ('ssh-out', '', 0)


def test_android_transport_prefer_root_goes_straight_to_adb(monkeypatch):
    """prefer_root=True：写应用私有节目目录的命令必须先用 adb(root)，不试协议。"""
    protocol_calls = []
    monkeypatch.setattr(
        transports, 'exec_command_triple',
        lambda *a, **k: protocol_calls.append(a) or ('should-not-happen', '', 0))
    monkeypatch.setattr(
        transports.ADBDeviceManager, 'ensure_adb_connected',
        lambda ip, password, device_id: (True, 'serial-1'),
    )
    monkeypatch.setattr(
        transports.ADBDeviceManager, 'execute_adb_command',
        lambda ip, serial, command: ('adb-root-out', '', 0),
    )

    result = AndroidTransport('A6L-00-A0001').execute(
        '192.168.1.10', 'pwd', 'tar -zxf x -C y', '.', prefer_root=True)
    assert result == ('adb-root-out', '', 0)
    assert protocol_calls == []


def test_ssh_transport_uses_paramiko_when_available(monkeypatch):
    class FakeChannel:
        @staticmethod
        def recv_exit_status():
            return 0

    class FakeStream:
        def __init__(self, text):
            self._text = text
            self.channel = FakeChannel()

        def read(self):
            return self._text.encode('utf-8')

    class FakeClient:
        def set_missing_host_key_policy(self, policy):
            pass

        def connect(self, *args, **kwargs):
            pass

        def exec_command(self, command, timeout=30):
            return None, FakeStream('ok'), FakeStream('')

        def close(self):
            pass

    fake = types.SimpleNamespace(
        SSHClient=FakeClient,
        AutoAddPolicy=lambda: object(),
    )
    monkeypatch.setitem(sys.modules, 'paramiko', fake)

    out, err, rc = SshTransport().execute('192.168.1.10', 'pwd', 'uptime')
    assert (out, err, rc) == ('ok', '', 0)


def test_ssh_transport_delegates_to_ssh_service(monkeypatch):
    """SSH 通道统一由 ssh_service 承担（paramiko 复用 → plink 单次回退）。"""
    seen = {}

    def _fake_execute(ip, password, command_script, base_dir="."):
        seen.update({'ip': ip, 'cmd': command_script, 'base_dir': base_dir})
        return 'ok', '', 0

    monkeypatch.setattr(transports.ssh_service, 'execute', _fake_execute)

    out, err, rc = SshTransport().execute('192.168.1.10', 'pwd', 'uptime', 'tmpdir')

    assert (out, err, rc) == ('ok', '', 0)
    assert seen == {'ip': '192.168.1.10', 'cmd': 'uptime', 'base_dir': 'tmpdir'}

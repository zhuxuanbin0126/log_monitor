"""Linux SSH 直连通道：连接复用、失败单次回退、按需接受主机密钥（不触网）。"""

import service.ssh_service as ssh


class _FakeChannel:
    def __init__(self, rc=0):
        self._rc = rc

    def recv_exit_status(self):
        return self._rc


class _FakeStream:
    def __init__(self, data, rc=0):
        self._data = data
        self.channel = _FakeChannel(rc)

    def read(self):
        return self._data


class _FakeClient:
    """伪造 paramiko 客户端：记录 exec 次数，可模拟连接失效。"""

    instances = []

    def __init__(self, fail_connect=False):
        self.commands = []
        self.closed = False
        self.active = True
        self.fail_connect = fail_connect
        _FakeClient.instances.append(self)

    def set_missing_host_key_policy(self, _policy):
        return None

    def connect(self, host, **_kwargs):
        if self.fail_connect:
            raise OSError(f"connect to {host} failed")

    def get_transport(self):
        return self if self.active else None

    def is_active(self):
        return self.active

    def exec_command(self, command, timeout=None):
        # pylint: disable=unused-argument
        self.commands.append(command)
        return None, _FakeStream(b"out"), _FakeStream(b"")

    def close(self):
        self.closed = True


def _patch_paramiko(monkeypatch, client):
    monkeypatch.setattr(ssh, "paramiko_available", lambda: True)
    monkeypatch.setattr(ssh, "_connect", lambda host, password: client)


def _reset():
    ssh.close_all()
    ssh._ACCEPTED_HOSTS.clear()      # pylint: disable=protected-access


def test_execute_reuses_connection_within_ttl(monkeypatch):
    _reset()
    client = _FakeClient()
    _patch_paramiko(monkeypatch, client)

    for _ in range(3):
        assert ssh.execute("10.0.0.1", "pwd", "uptime")[2] == 0

    assert len(_FakeClient.instances) == 1        # 只建连一次
    assert len(client.commands) == 3


def test_execute_reconnects_after_connection_dies(monkeypatch):
    _reset()
    first, second = _FakeClient(), _FakeClient()
    clients = iter([first, second])
    monkeypatch.setattr(ssh, "paramiko_available", lambda: True)
    monkeypatch.setattr(ssh, "_connect", lambda host, password: next(clients))

    ssh.execute("10.0.0.2", "pwd", "date +%s")
    first.active = False                          # 设备重启 → 连接失效
    assert ssh.execute("10.0.0.2", "pwd", "uptime")[2] == 0

    assert len(second.commands) == 1


def test_falls_back_to_plink_once_when_paramiko_unavailable(monkeypatch):
    _reset()
    calls = []

    def _fake_run(cmd, timeout=None):  # pylint: disable=unused-argument
        calls.append(cmd)
        return "plink-out", "", 0

    monkeypatch.setattr(ssh, "paramiko_available", lambda: False)
    monkeypatch.setattr(ssh, "run_command", _fake_run)

    out, err, rc = ssh.execute("10.0.0.3", "pwd", "uptime", base_dir=".")

    assert (out, err, rc) == ("plink-out", "", 0)
    assert len(calls) == 1                        # 一次即止，无重试
    assert "-batch" in calls[0]


def test_plink_accepts_host_key_then_retries_once(monkeypatch):
    """主机密钥未缓存 → 就地接受一次 → 补发一次（而不是重试 3 轮 + sleep）。"""
    _reset()
    results = iter([
        ("", "The server's host key is not cached in the registry", 1),
        ("ok-after-accept", "", 0),
    ])
    accepted = []
    monkeypatch.setattr(ssh, "paramiko_available", lambda: False)
    monkeypatch.setattr(ssh, "run_command", lambda *a, **k: next(results))
    monkeypatch.setattr(ssh, "accept_host_key",
                        lambda host, password: accepted.append(host))

    out, _err, rc = ssh.execute("10.0.0.4", "pwd", "uptime", base_dir=".")

    assert (out, rc) == ("ok-after-accept", 0)
    assert accepted == ["10.0.0.4"]


def test_plink_does_not_retry_on_command_failure(monkeypatch):
    _reset()
    calls = []
    monkeypatch.setattr(ssh, "paramiko_available", lambda: False)
    monkeypatch.setattr(
        ssh, "run_command",
        lambda *a, **k: (calls.append(1), ("", "command not found", 127))[1])

    _out, err, rc = ssh.execute("10.0.0.5", "pwd", "bogus", base_dir=".")

    assert rc == 127 and "not found" in err
    assert len(calls) == 1                        # 命令自身失败不换通道重跑


def test_is_host_key_error_recognizes_plink_messages():
    assert ssh.is_host_key_error("The server's host key is not cached") is True
    assert ssh.is_host_key_error("Host key verification failed") is True
    assert ssh.is_host_key_error("Access denied") is False
    assert ssh.is_host_key_error("") is False


def test_file_exists_single_command(monkeypatch):
    _reset()
    seen = []

    def _fake_execute(host, password, command, base_dir=".", timeout=None):
        # pylint: disable=unused-argument
        seen.append(command)
        return "YES", "", 0

    monkeypatch.setattr(ssh, "execute", _fake_execute)

    assert ssh.file_exists("10.0.0.6", "pwd", "/data/a.csv") is True
    assert seen == ["test -f /data/a.csv && echo YES"]


# ---------------------------------------------------------------- SFTP 文件传输

class _FakeSftp:
    def __init__(self):
        self.puts = []
        self.gets = []

    def put(self, local_file, remote_file):
        self.puts.append((local_file, remote_file))

    def get(self, remote_file, local_file):
        self.gets.append((remote_file, local_file))

    def close(self):
        return None


class _SftpClient(_FakeClient):
    def __init__(self, fail_sftp=False):
        super().__init__()
        self.sftp = _FakeSftp()
        self.fail_sftp = fail_sftp

    def open_sftp(self):
        if self.fail_sftp:
            raise OSError("sftp subsystem disabled")
        return self.sftp


def test_put_file_reuses_one_connection(monkeypatch, tmp_path):
    _reset()
    client = _SftpClient()
    created = []
    monkeypatch.setattr(ssh, "paramiko_available", lambda: True)
    monkeypatch.setattr(ssh, "_connect",
                        lambda host, password: (created.append(host), client)[1])
    local = tmp_path / "run.sh"
    local.write_text("#!/bin/sh\n", encoding="utf-8")

    assert ssh.put_file("10.0.0.7", "pwd", str(local), "/root/Box/run.sh")[2] == 0
    assert ssh.put_file("10.0.0.7", "pwd", str(local), "/root/boot_counter.sh")[2] == 0

    assert len(created) == 1                         # 两次上传只建连一次
    assert client.sftp.puts == [
        (str(local), "/root/Box/run.sh"),
        (str(local), "/root/boot_counter.sh"),
    ]


def test_put_file_falls_back_to_pscp(monkeypatch, tmp_path):
    _reset()
    client = _SftpClient(fail_sftp=True)
    _patch_paramiko(monkeypatch, client)
    local = tmp_path / "run.sh"
    local.write_text("#!/bin/sh\n", encoding="utf-8")

    calls = []
    monkeypatch.setattr(ssh, "run_command",
                        lambda cmd, timeout=None: (calls.append(cmd), ("", "", 0))[1])

    assert ssh.put_file("10.0.0.8", "pwd", str(local), "/root/Box/run.sh")[2] == 0
    assert len(calls) == 1 and "pscp" in calls[0]


def test_get_file_creates_local_folder(monkeypatch, tmp_path):
    _reset()
    client = _SftpClient()
    _patch_paramiko(monkeypatch, client)
    target = tmp_path / "switch_log" / "C16L-1" / "swich_counter.csv"

    assert ssh.get_file("10.0.0.9", "pwd", "/root/data/swich_counter.csv",
                        str(target))[2] == 0
    assert target.parent.is_dir()
    assert client.sftp.gets == [("/root/data/swich_counter.csv", str(target))]


# ---------------------------------------------------------------- SSH 前置探测/临时开启

def test_probe_ssh_connects_port_22_with_configured_timeout(monkeypatch):
    seen = {}

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    def fake_create(addr, timeout=None):
        seen["addr"] = addr
        seen["timeout"] = timeout
        return _Conn()

    monkeypatch.setattr(ssh.socket, "create_connection", fake_create)

    assert ssh.probe_ssh("10.0.0.16") is True
    assert seen == {"addr": ("10.0.0.16", 22), "timeout": ssh.SSH_PROBE_TIMEOUT}


def test_ensure_ssh_available_returns_true_when_port_open(monkeypatch):
    calls = []
    monkeypatch.setattr(ssh, "probe_ssh", lambda host, **kw: True)
    monkeypatch.setattr(ssh, "set_ssh",
                        lambda *a, **k: (calls.append((a, k)), (True, "ok"))[1])

    ok, msg = ssh.ensure_ssh_available("10.0.0.11", "C16L-D24-0001")

    assert ok is True
    assert "SSH 可用" in msg
    assert calls == []


def test_ensure_ssh_available_linux_protocol_disabled_prompts_manual_enable(monkeypatch):
    """协议通道关闭时 Linux 无法自动开 SSH：明确提示人工开启并带设备 ID/IP。"""
    calls = []
    monkeypatch.setattr(ssh, "probe_ssh", lambda host, **kw: False)
    monkeypatch.setattr(ssh, "USE_PROTOCOL_QUERY", False)
    monkeypatch.setattr(ssh, "set_linux_ssh",
                        lambda *a, **k: (calls.append((a, k)), (True, "ok"))[1])

    ok, msg = ssh.ensure_ssh_available("192.168.80.127", "D16-DB00-A0045")

    assert ok is False
    assert calls == []
    assert "D16-DB00-A0045" in msg and "192.168.80.127" in msg
    assert "协议通道未启用" in msg
    assert "Linux 消息协议" in msg
    assert "人工开启 SSH" in msg


def test_ensure_ssh_available_linux_enables_via_sdk1_and_reconnects(monkeypatch):
    """Linux 常规系列：TCP 22 不可达时走 9527 SDK1 协议临时开启并复探。"""
    probes = []
    enabled = []

    def fake_probe(_host, **_kw):
        probes.append(1)
        return len(probes) > 1

    def fake_set_linux_ssh(host, enable, timer_ms=0, **kwargs):
        enabled.append((host, enable, timer_ms, kwargs))
        return True, "已通过 Linux 消息协议开启 SSH"

    monkeypatch.setattr(ssh, "probe_ssh", fake_probe)
    monkeypatch.setattr(ssh, "set_linux_ssh", fake_set_linux_ssh)

    ok, msg = ssh.ensure_ssh_available(
        "192.168.81.110", "C08L-00-A0920", timer_ms=600000, retry_interval=0)

    assert ok is True
    assert enabled == [("192.168.81.110", True, 600000,
                        {"device_id": "C08L-00-A0920"})]
    assert len(probes) == 2
    assert "Linux 消息协议" in msg and "临时 600000ms" in msg
    assert "重新连通" in msg and "C08L-00-A0920" in msg


def test_ensure_ssh_available_linux_protocol_failure_reports_stage(monkeypatch):
    probes = []
    monkeypatch.setattr(ssh, "probe_ssh",
                        lambda host, **kw: (probes.append(host), False)[1])
    monkeypatch.setattr(ssh, "set_linux_ssh",
                        lambda *a, **k: (False, "设备固件不支持该方法（kUnsupportMethod）"))

    ok, msg = ssh.ensure_ssh_available("192.168.81.110", "C08L-00-A0920")

    assert ok is False
    assert len(probes) == 1
    assert "Linux 消息协议开启 SSH 失败" in msg
    assert "kUnsupportMethod" in msg
    assert "C08L-00-A0920" in msg


def test_check_ssh_toggle_eligibility_allows_only_all_linux(monkeypatch):
    monkeypatch.setattr(ssh, "USE_PROTOCOL_QUERY", True)
    ok, reason = ssh.check_ssh_toggle_eligibility([
        {"id": "C08L-00-A0920", "ip": "192.168.81.110"},
        {"id": "C16L-D00-A1100", "ip": "192.168.81.141"},
        {"id": "Q910-00-0001", "ip": "192.168.81.142"},
    ])
    assert ok is True and reason == ""

    ok, reason = ssh.check_ssh_toggle_eligibility([])
    assert ok is False and "勾选" in reason

    ok, reason = ssh.check_ssh_toggle_eligibility([
        {"id": "C08L-00-A0920", "ip": "192.168.81.110"},
        {"id": "A3L-00-A0121", "ip": "192.168.81.120"},
    ])
    assert ok is False
    assert "仅 Linux（常规系列）设备支持开关 SSH" in reason
    assert "A3L-00-A0121" in reason

    ok, reason = ssh.check_ssh_toggle_eligibility([
        {"id": "C08L-00-A0920", "ip": ""},
    ])
    assert ok is False and "IP 未就绪" in reason

    monkeypatch.setattr(ssh, "USE_PROTOCOL_QUERY", False)
    ok, reason = ssh.check_ssh_toggle_eligibility([
        {"id": "C08L-00-A0920", "ip": "192.168.81.110"},
    ])
    assert ok is False and "协议通道未启用" in reason


def test_ssh_timer_ms_from_seconds():
    assert ssh.ssh_timer_ms_from_seconds("0") == 0
    assert ssh.ssh_timer_ms_from_seconds(0) == 0
    assert ssh.ssh_timer_ms_from_seconds("600") == 600000
    assert ssh.ssh_timer_ms_from_seconds(1209600) == 1209600000
    for bad in ("", "-1", "abc", "1.5", True, None, -1):
        try:
            ssh.ssh_timer_ms_from_seconds(bad)
        except ValueError:
            continue
        raise AssertionError(f"应拒绝非法 SSH 时长: {bad!r}")
    try:
        ssh.ssh_timer_ms_from_seconds(ssh.MAX_SSH_TIMER_MS // 1000 + 1)
    except ValueError as exc:
        assert "过长" in str(exc)
    else:
        raise AssertionError("超长时长应报错")


def test_set_linux_ssh_wraps_protocol_result_and_guards_devices(monkeypatch):
    calls = []

    def fake_set(host, enable, timer_ms=0, **kwargs):
        calls.append((host, enable, timer_ms, kwargs))
        if host == "10.0.0.9":
            return False, "设备固件不支持该方法（kUnsupportMethod）"
        return True, "kSuccess"

    monkeypatch.setattr(ssh.linux_sdk1, "set_ssh_enable", fake_set)

    ok, msg = ssh.set_linux_ssh("192.168.81.110", True, 600000,
                                device_id="C08L-00-A0920")
    assert ok is True
    assert "开启 SSH" in msg and "临时 600000ms" in msg and "600 秒" in msg
    assert calls[-1][:3] == ("192.168.81.110", True, 600000)

    ok, msg = ssh.set_linux_ssh("192.168.81.110", True, 0,
                                device_id="C08L-00-A0920")
    assert ok is True and "永久开启" in msg

    ok, msg = ssh.set_linux_ssh("192.168.81.110", False, 0,
                                device_id="C08L-00-A0920")
    assert ok is True and "关闭 SSH" in msg and "sshEnable=false" in msg

    ok, msg = ssh.set_linux_ssh("10.0.0.9", True, 0, device_id="C08L-00-A0920")
    assert ok is False and "kUnsupportMethod" in msg

    ok, msg = ssh.set_linux_ssh("192.168.81.120", True, 0,
                                device_id="A3L-00-A0121")
    assert ok is False and "不是 Linux（常规系列）设备" in msg

    ok, msg = ssh.set_linux_ssh("192.168.81.142", True, 0,
                                device_id="Q910-00-0001")
    assert ok is True and "开启 SSH" in msg
    assert calls[-1][:3] == ("192.168.81.142", True, 0)


def test_ensure_ssh_available_android_enables_temp_ssh_and_reconnects(monkeypatch):
    probes = []
    enabled = []

    def fake_probe(_host, **_kw):
        probes.append(1)
        return len(probes) > 1                   # 首次不可用，协议开启后复探成功

    def fake_set_ssh(host, enable, timer_ms=None, **_kw):
        enabled.append((host, enable, timer_ms))
        return True, "已通过协议开启 SSH"

    monkeypatch.setattr(ssh, "probe_ssh", fake_probe)
    monkeypatch.setattr(ssh, "set_ssh", fake_set_ssh)

    ok, msg = ssh.ensure_ssh_available(
        "10.0.0.12", "A3L-00-A0121", timer_ms=600000, retry_interval=0)

    assert ok is True
    assert enabled == [("10.0.0.12", True, 600000)]   # 临时时长透传
    assert len(probes) == 2
    assert "临时 600000ms" in msg and "重新连通" in msg
    assert "已通过协议开启 SSH" in msg
    assert "A3L-00-A0121" in msg


def test_ensure_ssh_available_protocol_failure_reports_stage(monkeypatch):
    probes = []
    monkeypatch.setattr(ssh, "probe_ssh",
                        lambda host, **kw: (probes.append(host), False)[1])
    monkeypatch.setattr(ssh, "set_ssh",
                        lambda *a, **k: (False, "协议返回非成功结果: kPermissionDenied"))

    ok, msg = ssh.ensure_ssh_available("10.0.0.13", "H16-00-0001")

    assert ok is False
    assert len(probes) == 1                       # 协议失败不再复探
    assert "协议开启 SSH 失败" in msg
    assert "kPermissionDenied" in msg
    assert "H16-00-0001" in msg and "10.0.0.13" in msg


def test_ensure_ssh_available_reprobe_failure_reports_stage(monkeypatch):
    monkeypatch.setattr(ssh, "probe_ssh", lambda host, **kw: False)
    monkeypatch.setattr(ssh, "set_ssh",
                        lambda *a, **k: (True, "已通过协议开启 SSH"))
    monkeypatch.setattr(ssh.time, "sleep", lambda seconds: None)

    ok, msg = ssh.ensure_ssh_available(
        "10.0.0.14", "H16-00-0002", timer_ms=300000,
        retry_attempts=2, retry_interval=0)

    assert ok is False
    assert "仍不可用" in msg and "重新探测失败" in msg
    assert "300000ms" in msg
    assert "H16-00-0002" in msg and "10.0.0.14" in msg


def test_ensure_ssh_available_protocol_disabled_prompts_manual_enable(monkeypatch):
    calls = []
    monkeypatch.setattr(ssh, "probe_ssh", lambda host, **kw: False)
    monkeypatch.setattr(ssh, "USE_PROTOCOL_QUERY", False)
    monkeypatch.setattr(ssh, "set_ssh",
                        lambda *a, **k: (calls.append(1), (True, "ok"))[1])

    ok, msg = ssh.ensure_ssh_available("10.0.0.15", "A3L-00-A0121")

    assert ok is False and calls == []
    assert "协议通道未启用" in msg and "人工开启 SSH" in msg
    assert "A3L-00-A0121" in msg and "10.0.0.15" in msg


# ---------------------------------------------------------------- Linux MAC / 设备名

def test_parse_linux_mac():
    assert ssh.parse_linux_mac("AA:BB:CC:DD:EE:FF\n") == "AA:BB:CC:DD:EE:FF"
    assert ssh.parse_linux_mac("  \r\n aa:bb ") == "aa:bb"
    assert ssh.parse_linux_mac("") == ""
    assert ssh.parse_linux_mac(None) == ""


def test_parse_linux_device_name_ignores_len_attr():
    xml = '<dev_info><name len="6">HAHA11</name><model len="2">X1</model></dev_info>'
    assert ssh.parse_linux_device_name(xml) == "HAHA11"
    assert ssh.parse_linux_device_name('<name len="6">  HAHA11  </name>') == "HAHA11"
    assert ssh.parse_linux_device_name(
        '<?xml version="1.0" encoding="utf-8"?><dev><name len="3">ABC</name></dev>') == "ABC"
    assert ssh.parse_linux_device_name('<root><other>x</other></root>') == ""
    assert ssh.parse_linux_device_name("") == ""
    assert ssh.parse_linux_device_name(None) == ""


def test_read_linux_mac_uses_ssh_and_reads_rand_eth_mac(monkeypatch):
    seen = {}

    def fake_execute(host, password, command, base_dir=".", timeout=None):
        # pylint: disable=unused-argument
        seen.update(host=host, password=password, command=command, timeout=timeout)
        return "AA:BB:CC:DD:EE:FF\n", "", 0

    monkeypatch.setattr(ssh, "execute", fake_execute)

    mac, err = ssh.read_linux_mac("192.168.81.110", "pwd")
    assert (mac, err) == ("AA:BB:CC:DD:EE:FF", "")
    assert seen["host"] == "192.168.81.110"
    assert "cat /root/Box/data/rand_eth_mac" in seen["command"]


def test_read_linux_mac_missing_file_prompts_firmware_too_old(monkeypatch):
    monkeypatch.setattr(ssh, "execute", lambda *a, **k: ("", "", 1))
    assert ssh.read_linux_mac("10.0.0.1", "pwd") == ("", "固件版本过低")
    monkeypatch.setattr(ssh, "execute", lambda *a, **k: ("", "", 0))
    assert ssh.read_linux_mac("10.0.0.1", "pwd") == ("", "固件版本过低")


def test_read_linux_mac_reports_ssh_stage_errors(monkeypatch):
    monkeypatch.setattr(ssh, "execute", lambda *a, **k: ("", "Access denied", 255))
    mac, err = ssh.read_linux_mac("10.0.0.1", "pwd")
    assert mac == "" and "SSH 执行失败" in err and "Access denied" in err

    def boom(*_args, **_kwargs):
        raise OSError("connection timed out")

    monkeypatch.setattr(ssh, "execute", boom)
    mac, err = ssh.read_linux_mac("10.0.0.1", "pwd")
    assert mac == "" and "SSH 连接失败" in err and "connection timed out" in err


def test_read_linux_device_name_parses_dev_info_xml(monkeypatch):
    seen = {}

    def fake_execute(host, password, command, base_dir=".", timeout=None):
        # pylint: disable=unused-argument
        seen["command"] = command
        return '<dev_info><name len="6">HAHA11</name></dev_info>', "", 0

    monkeypatch.setattr(ssh, "execute", fake_execute)

    name, err = ssh.read_linux_device_name("192.168.81.110", "pwd")
    assert (name, err) == ("HAHA11", "")
    assert "cat /root/Box/config/dev_info.xml" in seen["command"]


def test_read_linux_device_name_missing_or_unparseable_prompts_firmware_too_old(monkeypatch):
    monkeypatch.setattr(ssh, "execute", lambda *a, **k: ("", "", 1))
    assert ssh.read_linux_device_name("10.0.0.1", "pwd") == ("", "固件版本过低")
    monkeypatch.setattr(ssh, "execute", lambda *a, **k: ("<dev_info></dev_info>", "", 0))
    assert ssh.read_linux_device_name("10.0.0.1", "pwd") == ("", "固件版本过低")


# ---------------------------------------------------------------- Linux 播放器启动次数

def test_supports_linux_protocol_includes_q910():
    assert ssh.supports_linux_protocol("C08L-00-A0920") is True
    assert ssh.supports_linux_protocol("C16L-D00-A1100") is True
    assert ssh.supports_linux_protocol("Q910-00-0001") is True
    assert ssh.supports_linux_protocol("A3L-00-A0121") is False


def test_build_linux_start_count_command_runs_confirmed_script():
    cmd = ssh.build_linux_start_count_command()
    assert ssh.LINUX_START_COUNT_SCRIPT == "/root/Box/BoxPlayer/runBoxPlayer.sh"
    assert "/root/Box/BoxPlayer/runBoxPlayer.sh --start_count" in cmd
    assert "runBoxPlay.sh" not in cmd
    assert "grep -q" not in cmd


def test_parse_linux_start_count_variants():
    assert ssh.parse_linux_start_count("1") == 1
    assert ssh.parse_linux_start_count("1\n") == 1
    assert ssh.parse_linux_start_count("\n 42 \n") == 42
    assert ssh.parse_linux_start_count("warn\n7\n") == 7
    assert ssh.parse_linux_start_count("") is None
    assert ssh.parse_linux_start_count("BoxPlayer: failed") is None
    assert ssh.parse_linux_start_count("-1") is None


def _patch_start_count_ssh(monkeypatch, ensure=(True, "ok"), execute_result=("3", "", 0)):
    seen = {}

    def fake_ensure(host, device_id, **_kw):
        seen["ensure"] = (host, device_id)
        return ensure

    def fake_execute(host, password, command, **_kw):
        seen["execute"] = (host, password, command)
        return execute_result

    monkeypatch.setattr(ssh, "ensure_ssh_available", fake_ensure)
    monkeypatch.setattr(ssh, "execute", fake_execute)
    return seen


def test_read_linux_start_count_success_ensures_ssh_first(monkeypatch):
    seen = _patch_start_count_ssh(monkeypatch, execute_result=("1\n", "", 0))
    assert ssh.read_linux_start_count("192.168.81.110", "pwd", "C08L-00-A0920") == ("1", "")
    assert seen["ensure"] == ("192.168.81.110", "C08L-00-A0920")
    assert "/root/Box/BoxPlayer/runBoxPlayer.sh --start_count" in seen["execute"][2]
    assert "runBoxPlay.sh" not in seen["execute"][2]
    assert "grep -q" not in seen["execute"][2]


def test_read_linux_start_count_stage_errors(monkeypatch):
    _patch_start_count_ssh(monkeypatch, ensure=(False, "设备被占用"))
    value, error = ssh.read_linux_start_count("192.168.81.110", "pwd", "C08L-00-A0920")
    assert value == "" and error.startswith("SSH 准备阶段失败")
    assert "设备被占用" in error

    _patch_start_count_ssh(monkeypatch, execute_result=("", "connection failed", -1))
    value, error = ssh.read_linux_start_count("192.168.81.110", "pwd", "C08L-00-A0920")
    assert value == "" and error.startswith("SSH 执行阶段失败")

    marker = ssh.LINUX_START_COUNT_MISSING_MARK
    _patch_start_count_ssh(monkeypatch, execute_result=(marker, "", 3))
    value, error = ssh.read_linux_start_count("192.168.81.110", "pwd", "C08L-00-A0920")
    assert value == "" and error.startswith("脚本执行阶段失败")
    assert "固件版本过低" in error
    assert "脚本缺失" in error

    _patch_start_count_ssh(monkeypatch, execute_result=("", "failed to read", 1))
    value, error = ssh.read_linux_start_count("192.168.81.110", "pwd", "C08L-00-A0920")
    assert value == "" and error.startswith("脚本执行阶段失败")
    assert "failed to read" in error

    _patch_start_count_ssh(monkeypatch, execute_result=("", "", 0))
    value, error = ssh.read_linux_start_count("192.168.81.110", "pwd", "C08L-00-A0920")
    assert value == "" and error.startswith("结果解析阶段失败")

    _patch_start_count_ssh(monkeypatch, execute_result=("not-a-number", "", 0))
    value, error = ssh.read_linux_start_count("192.168.81.110", "pwd", "C08L-00-A0920")
    assert value == "" and error.startswith("结果解析阶段失败")

"""SSH 状态回读 + SSH 开关（Android/Linux 分流、资格判断、Q910 按 Linux 常规系列）。"""

import service.protocol.get_query as get_query
import service.ssh_status as ssh_status
from service.comm_settings import CommSettings
from ui.main_window import SshControlWorker, check_ssh_toggle_eligibility

ANDROID = {"id": "A3L-00-A0121", "ip": "10.0.0.1"}
LINUX = {"id": "C08L-00-A0920", "ip": "10.0.0.2"}


# ---------------------------------------------------------------- 回读

def test_parse_ssh_enable_variants():
    assert ssh_status.parse_ssh_enable(True) is True
    assert ssh_status.parse_ssh_enable("true") is True
    assert ssh_status.parse_ssh_enable("1") is True
    assert ssh_status.parse_ssh_enable(False) is False
    assert ssh_status.parse_ssh_enable("false") is False
    assert ssh_status.parse_ssh_enable("0") is False
    assert ssh_status.parse_ssh_enable(None) is None
    assert ssh_status.parse_ssh_enable("maybe") is None


def test_read_android_ssh_status(monkeypatch):
    reply = {"reply": {"result": "kSuccess",
                       "data": {"Development": {"sshEnable": True}}}}
    monkeypatch.setattr(get_query, "query_keys", lambda host, keys, **kw: reply)
    assert ssh_status.read_android_ssh_status("10.0.0.1") == "开启"

    reply = {"reply": {"result": "kSuccess",
                       "data": {"Development": {"sshEnable": False}}}}
    assert ssh_status.read_android_ssh_status("10.0.0.1") == "未开启"

    reply = {"reply": {"result": "kSuccess", "data": {"Development": {}}}}
    assert ssh_status.read_android_ssh_status("10.0.0.1") == "未知"

    monkeypatch.setattr(get_query, "query_keys", lambda *a, **k: None)
    assert ssh_status.read_android_ssh_status("10.0.0.1") == "未知"


def test_read_linux_ssh_status_and_channel_gate(monkeypatch):
    from service.protocol import linux_sdk1

    calls = []
    monkeypatch.setattr(
        linux_sdk1, "get_ssh_enable",
        lambda host, **kw: (calls.append(host), (True, 0, ""))[1])
    assert ssh_status.read_ssh_status(
        "C08L-00-A0920", "10.0.0.2", settings=CommSettings()) == "开启"
    assert calls == ["10.0.0.2"]

    # 9527 监听关闭：不再发起任何协议回读
    calls.clear()
    off = CommSettings(listen_linux_9527=False)
    assert ssh_status.read_ssh_status("C08L-00-A0920", "10.0.0.2", settings=off) == "未知"
    assert calls == []

    # Q910 按 Linux 常规系列同等对待：同样走 9527 GetSshEnable 回读
    assert ssh_status.read_ssh_status(
        "Q910-00-0001", "10.0.0.3", settings=CommSettings()) == "开启"
    assert calls == ["10.0.0.3"]


def test_read_android_ssh_status_respects_10001_gate(monkeypatch):
    called = []
    monkeypatch.setattr(get_query, "query_keys",
                        lambda *a, **k: called.append(1) or None)
    off = CommSettings(listen_android_10001=False)
    assert ssh_status.read_ssh_status("A3L-00-A0121", "10.0.0.1", settings=off) == "未知"
    assert called == []


# ---------------------------------------------------------------- 资格判断

def test_ssh_eligibility_android_direct_and_linux_and_mixed():
    for selected in ([ANDROID], [LINUX], [ANDROID, LINUX]):
        ok, reason = check_ssh_toggle_eligibility(selected, CommSettings())
        assert ok is True, reason
        assert reason == ""
    # Q910 按 Linux 常规系列同等支持远程开关 SSH
    ok, reason = check_ssh_toggle_eligibility(
        [{"id": "Q910-00-0001", "ip": "10.0.0.3"}], CommSettings())
    assert ok is True and reason == ""


def test_ssh_eligibility_rejects_unknown_missing_ip_and_empty():
    ok, reason = check_ssh_toggle_eligibility(
        [{"id": "XYZ-00-0001", "ip": "10.0.0.9"}], CommSettings())
    assert ok is False and "XYZ-00-0001" in reason

    ok, reason = check_ssh_toggle_eligibility(
        [{"id": "C08L-00-A0920", "ip": ""}], CommSettings())
    assert ok is False and "IP 未就绪" in reason

    ok, reason = check_ssh_toggle_eligibility([], CommSettings())
    assert ok is False and "勾选" in reason


def test_ssh_eligibility_respects_channel_switches():
    settings = CommSettings(listen_linux_9527=False, listen_android_10001=True)
    ok, reason = check_ssh_toggle_eligibility([LINUX], settings)
    assert ok is False and "9527" in reason and "监听" in reason
    ok, _reason = check_ssh_toggle_eligibility([ANDROID], settings)
    assert ok is True

    settings = CommSettings(listen_linux_9527=True, listen_android_10001=False)
    ok, reason = check_ssh_toggle_eligibility([ANDROID], settings)
    assert ok is False and "10001" in reason
    ok, _reason = check_ssh_toggle_eligibility([LINUX], settings)
    assert ok is True

    # 混合选择里只要包含被关闭通道的设备就禁用并列出该设备
    settings = CommSettings(listen_linux_9527=True, listen_android_10001=False)
    ok, reason = check_ssh_toggle_eligibility([ANDROID, LINUX], settings)
    assert ok is False and "A3L-00-A0121" in reason and "10001" in reason


# ---------------------------------------------------------------- worker 分流

def _run_worker(worker):
    done, finished = [], []
    worker.device_done.connect(lambda d, ok, msg: done.append((d, ok, msg)))
    worker.finished_signal.connect(lambda ok, total: finished.append((ok, total)))
    worker.run()
    return done, finished


def test_ssh_worker_dispatches_by_device_type(monkeypatch):
    from service import ssh_service
    from service.protocol import set_query

    calls = []

    def fake_set_ssh(ip, enable, timer_ms=None, **kwargs):
        calls.append(("android", ip, enable, timer_ms))
        if ip == "10.0.0.9":
            return False, "协议返回非成功结果: kUnsupportMethod"
        return True, "已通过协议开启 SSH"

    def fake_linux_ssh(ip, enable, timer_ms=0, **kwargs):
        calls.append(("linux", ip, enable, timer_ms, kwargs.get("device_id")))
        return True, "已通过 Linux 消息协议（TCP 9527）开启 SSH（永久开启（sshTimer=0））"

    monkeypatch.setattr(set_query, "set_ssh", fake_set_ssh)
    monkeypatch.setattr(ssh_service, "set_linux_ssh", fake_linux_ssh)

    worker = SshControlWorker(
        [("A3L-00-A0121", "10.0.0.1"),
         ("C08L-00-A0920", "10.0.0.2"),
         ("B8H-26-00265", "10.0.0.9")],
        action="enable", timer_ms=0)
    done, finished = _run_worker(worker)

    assert calls == [
        ("android", "10.0.0.1", True, 0),
        ("linux", "10.0.0.2", True, 0, "C08L-00-A0920"),
        ("android", "10.0.0.9", True, 0),
    ]
    assert [item[0] for item in done] == ["A3L-00-A0121", "C08L-00-A0920", "B8H-26-00265"]
    assert [item[1] for item in done] == [True, True, False]
    assert "MagicPlayer TCP 10001" in done[0][2]
    assert "kUnsupportMethod" in done[2][2]
    assert finished == [(2, 3)]


def test_ssh_status_worker_reports_each_device(monkeypatch):
    from ui.workers.ssh_status_worker import SshStatusWorker

    monkeypatch.setattr(ssh_status, "read_ssh_status",
                        lambda device_id, ip: "开启" if device_id.startswith("A3L") else "未知")
    worker = SshStatusWorker([
        {"id": "A3L-00-A0121", "ip": "10.0.0.1"},
        {"id": "C08L-00-A0920", "ip": "10.0.0.2"},
        {"id": "", "ip": "10.0.0.3"},
    ])
    got, finished = [], []
    worker.device_status.connect(lambda d, s: got.append((d, s)))
    worker.finished_all.connect(lambda: finished.append(1))
    worker.run()
    assert sorted(got) == [("A3L-00-A0121", "开启"), ("C08L-00-A0920", "未知")]
    assert finished == [1]


def test_ssh_worker_disable_uses_protocol_semantics(monkeypatch):
    from service import ssh_service
    from service.protocol import set_query

    android_calls, linux_calls = [], []
    monkeypatch.setattr(
        set_query, "set_ssh",
        lambda ip, enable, timer_ms=None, **kw: (
            android_calls.append((ip, enable, timer_ms)) or (True, "已通过协议关闭 SSH")))
    monkeypatch.setattr(
        ssh_service, "set_linux_ssh",
        lambda ip, enable, timer_ms=0, **kw: (
            linux_calls.append((ip, enable, timer_ms, kw.get("device_id")))
            or (True, "已关闭")))
    worker = SshControlWorker(
        [("A3L-00-A0121", "10.0.0.1"), ("C08L-00-A0920", "10.0.0.2")],
        action="disable")
    done, finished = _run_worker(worker)
    assert android_calls == [("10.0.0.1", False, None)]
    assert linux_calls == [("10.0.0.2", False, 0, "C08L-00-A0920")]
    assert all(ok for _id, ok, _msg in done)
    assert finished == [(2, 2)]

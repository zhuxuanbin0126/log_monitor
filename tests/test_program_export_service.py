"""节目导出（business.program_export_service）：命令口径、落盘路径、清理与失败分支。

全部设备交互被 monkeypatch，不接触真机。
"""

from business import program_export_service as svc


def _patch_device(monkeypatch, *, android=False, exec_rc=0, pull_writes=True, config=None,
                  ssh_probe=True, ensure_ok=True):
    """打桩设备交互，返回记录用的 calls 字典。"""
    calls = {"exec": [], "pull": [], "probe": [], "ensure": [], "set_ssh": []}
    monkeypatch.setattr(
        svc, "get_upgrade_config",
        lambda model: {"remote_dir": "/data/media/0/MagicPlayer"} if config is None else config(model))
    monkeypatch.setattr(svc.ToolService, "is_android_device", staticmethod(lambda device_id: android))

    def fake_exec(device_id, ip, password, command, base_dir=".", **kwargs):
        calls["exec"].append(command)
        return ("-rw-r--r-- project.tar.gz", "", exec_rc)

    def fake_pull(device_id, ip, password, remote_file, local_file):
        calls["pull"].append((remote_file, local_file))
        if not pull_writes:
            return "", "pull failed", 1
        import os
        os.makedirs(os.path.dirname(local_file), exist_ok=True)
        with open(local_file, "wb") as handle:
            handle.write(b"payload")
        return "", "", 0

    monkeypatch.setattr(svc.ToolService, "execute_command", staticmethod(fake_exec))
    monkeypatch.setattr(svc.ToolService, "pull_file", staticmethod(fake_pull))
    monkeypatch.setattr(svc.ssh_service, "probe_ssh", lambda ip: calls["probe"].append(ip) or ssh_probe)

    def fake_ensure(ip, device_id, **kwargs):
        calls["ensure"].append((ip, device_id))
        return ensure_ok, "ok" if ensure_ok else "协议开启 SSH 失败"

    def fake_set_ssh(ip, enable, timer_ms=0, **kwargs):
        calls["set_ssh"].append((ip, enable, timer_ms, kwargs.get("device_id", "")))
        return True, "ok"

    monkeypatch.setattr(svc.ssh_service, "ensure_ssh_available", fake_ensure)
    monkeypatch.setattr(svc.ssh_service, "set_linux_ssh", fake_set_ssh)
    return calls


def test_android_pack_command_targets_playtask_resource(monkeypatch, tmp_path):
    calls = _patch_device(monkeypatch, android=True)
    result = svc.ProgramExportService.export_program("A3L-0001", "1.2.3.4", "pw", str(tmp_path))

    assert result.success is True
    assert result.data == str(tmp_path / "A3L-0001" / "project.tar.gz")
    pack_cmd = calls["exec"][0]
    assert "cd /data/media/0/MagicPlayer" in pack_cmd
    assert "tar -zcf project.tar.gz PlayTask Resource" in pack_cmd
    # 导出后必须清理设备端临时包
    assert calls["exec"][-1] == "rm -f /data/media/0/MagicPlayer/project.tar.gz"


def test_linux_pack_command_excludes_archive_itself(monkeypatch, tmp_path):
    calls = _patch_device(
        monkeypatch, android=False,
        config=lambda model: {"remote_dir": "/root/Box/project"})
    result = svc.ProgramExportService.export_program("D16-0001", "1.2.3.4", "pw", str(tmp_path))

    assert result.success is True
    pack_cmd = calls["exec"][0]
    assert pack_cmd.startswith("cd /root/Box/project && rm -f project.tar.gz && tar -zcf project.tar.gz")
    assert "--exclude=project.tar.gz" in pack_cmd
    # 只打顶层节目文件（*.*），不递归 sdk/api/temp 等系统子目录
    assert pack_cmd.endswith(" *.*")


def test_pack_failure_stops_before_pull(monkeypatch, tmp_path):
    calls = _patch_device(monkeypatch, exec_rc=1)
    result = svc.ProgramExportService.export_program("A3L-0001", "1.2.3.4", "pw", str(tmp_path))

    assert result.success is False
    assert "设备端打包节目失败" in result.error
    assert calls["pull"] == []
    assert calls["exec"][-1].startswith("rm -f ")


def test_pull_failure_reports_error(monkeypatch, tmp_path):
    _patch_device(monkeypatch, pull_writes=False)
    result = svc.ProgramExportService.export_program("A3L-0001", "1.2.3.4", "pw", str(tmp_path))

    assert result.success is False
    assert "拉取节目包失败" in result.error


def test_missing_send_config_is_reported(monkeypatch, tmp_path):
    _patch_device(monkeypatch, config=lambda model: None)
    result = svc.ProgramExportService.export_program("Q910-0001", "1.2.3.4", "pw", str(tmp_path))

    assert result.success is False
    assert "发送节目配置" in result.error


def test_local_path_layout(tmp_path):
    assert svc.ProgramExportService.local_path(str(tmp_path), "A3L-0001") == str(
        tmp_path / "A3L-0001" / "project.tar.gz")


def test_linux_export_enables_ssh_when_closed_and_restores_it(monkeypatch, tmp_path):
    calls = _patch_device(
        monkeypatch, android=False, ssh_probe=False,
        config=lambda model: {"remote_dir": "/root/Box/project"})
    result = svc.ProgramExportService.export_program("D16-0001", "1.2.3.4", "pw", str(tmp_path))

    assert result.success is True
    assert calls["probe"] == ["1.2.3.4"]
    assert calls["ensure"] == [("1.2.3.4", "D16-0001")]
    # 先清理设备端临时包，再恢复 SSH 关闭
    assert calls["exec"][-1] == "rm -f /root/Box/project/project.tar.gz"
    assert calls["set_ssh"] == [("1.2.3.4", False, 0, "D16-0001")]


def test_linux_export_keeps_existing_ssh_state(monkeypatch, tmp_path):
    calls = _patch_device(
        monkeypatch, android=False, ssh_probe=True,
        config=lambda model: {"remote_dir": "/root/Box/project"})
    result = svc.ProgramExportService.export_program("D16-0001", "1.2.3.4", "pw", str(tmp_path))

    assert result.success is True
    assert calls["ensure"] == [] and calls["set_ssh"] == []
    assert calls["exec"][-1] == "rm -f /root/Box/project/project.tar.gz"


def test_linux_export_reports_ssh_stage_failure(monkeypatch, tmp_path):
    calls = _patch_device(
        monkeypatch, android=False, ssh_probe=False, ensure_ok=False,
        config=lambda model: {"remote_dir": "/root/Box/project"})
    result = svc.ProgramExportService.export_program("D16-0001", "1.2.3.4", "pw", str(tmp_path))

    assert result.success is False
    assert "SSH 通道" in result.error and "协议开启 SSH 失败" in result.error
    assert calls["exec"] == [] and calls["pull"] == []
    assert calls["set_ssh"] == [("1.2.3.4", False, 0, "D16-0001")]


def test_android_export_does_not_probe_or_toggle_ssh(monkeypatch, tmp_path):
    calls = _patch_device(monkeypatch, android=True)
    result = svc.ProgramExportService.export_program("A3L-0001", "1.2.3.4", "pw", str(tmp_path))

    assert result.success is True
    assert calls["probe"] == [] and calls["ensure"] == [] and calls["set_ssh"] == []

"""旧「发送节目」（DeviceMonitorService.upgrade_program）命令口径与路径翻译单测。"""

from business import device_monitor_service as dms
from service.device_utils import fuse_storage_path


def _service():
    return dms.DeviceMonitorService.__new__(dms.DeviceMonitorService)


def _patch(monkeypatch, *, android, config):
    calls = {"push": [], "exec": []}

    class FakeToolService:
        @staticmethod
        def is_android_device(_device_id):
            return android

        @staticmethod
        def push_file(device_id, ip, password, local_file, remote_file, use_reliable=True):
            calls["push"].append((local_file, remote_file, use_reliable))
            return "ok", "", 0

        @staticmethod
        def execute_command(device_id, ip, password, command, base_dir=".", prefer_root=False):
            calls["exec"].append((command, prefer_root))
            return "", "", 0

    monkeypatch.setattr(dms, "ToolService", FakeToolService)
    monkeypatch.setattr(dms, "get_upgrade_config", lambda _prefix: config)
    return calls


def test_fuse_storage_path_maps_raw_to_storage_view():
    assert fuse_storage_path("/data/media/0/MagicPlayer") == "/storage/emulated/0/MagicPlayer"
    assert fuse_storage_path("/data/media/0/MagicPlayer/PlayTask") == (
        "/storage/emulated/0/MagicPlayer/PlayTask")
    assert fuse_storage_path("/root/Box/project") == "/root/Box/project"


def test_android_upgrade_program_writes_through_fuse_view(monkeypatch, tmp_path):
    local = tmp_path / "A3L_project.tar.gz"
    local.write_bytes(b"pkg")
    config = {
        "program_name": "{model}_project.tar.gz",
        "remote_dir": "/data/media/0/MagicPlayer",
        "restart_cmd": "am start -S cn.huidu.lcd.player/.PlayerActivity",
        "pre_commands": [],
    }
    calls = _patch(monkeypatch, android=True, config=config)
    result = _service().upgrade_program(
        "192.168.80.216", "pw", "A3L-00-A0121", "安卓 11",
        custom_file_paths={"A3L": str(local)})
    assert result.success is True
    assert calls["push"][0][1] == "/storage/emulated/0/MagicPlayer/project.tar.gz"
    extract_cmd, prefer_root = calls["exec"][0]
    assert "/storage/emulated/0/MagicPlayer/project.tar.gz" in extract_cmd
    assert "-C /storage/emulated/0/MagicPlayer" in extract_cmd
    assert prefer_root is True
    assert calls["exec"][-1] == ("am start -S cn.huidu.lcd.player/.PlayerActivity", True)


def test_linux_upgrade_program_keeps_configured_remote_dir(monkeypatch, tmp_path):
    local = tmp_path / "D16_project.tar.gz"
    local.write_bytes(b"pkg")
    config = {
        "program_name": "{model}_project.tar.gz",
        "remote_dir": "/root/Box/project",
        "restart_cmd": "/root/Box/run.sh",
        "pre_commands": ["rm /root/Box/project/*.*"],
    }
    calls = _patch(monkeypatch, android=False, config=config)
    result = _service().upgrade_program(
        "192.168.80.3", "pw", "D16-D00-A0003", "Linux",
        custom_file_paths={"D16": str(local)})
    assert result.success is True
    assert calls["push"][0][1] == "/root/Box/project/project.tar.gz"
    assert calls["exec"][0] == ("rm /root/Box/project/*.*", True)
    extract_cmd, _ = calls["exec"][1]
    assert "-C /root/Box/project" in extract_cmd

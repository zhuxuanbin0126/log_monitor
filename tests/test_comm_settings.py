"""通信管理设置：默认值、持久化、非法回落与按设备类型映射通道开关。"""

import json

import config
import service.comm_settings as comm


def test_defaults_and_roundtrip(tmp_path):
    path = tmp_path / "comm_settings.json"
    defaults = comm.load_comm_settings(str(path))
    assert defaults.listen_linux_9527 is True
    assert defaults.listen_android_10001 is True
    assert defaults.heartbeat_interval_seconds == 5
    assert defaults.heartbeat_interval_seconds == config.COMM_HEARTBEAT_INTERVAL_SECONDS_DEFAULT
    assert defaults.manual_find_enabled is False
    assert defaults.manual_targets == ""

    custom = comm.CommSettings(
        listen_linux_9527=False,
        listen_android_10001=True,
        heartbeat_interval_seconds=12,
        manual_find_enabled=True,
        manual_targets="192.168.1.10",
    )
    assert comm.save_comm_settings(custom, str(path)) is True
    loaded = comm.load_comm_settings(str(path))
    assert loaded == custom.normalized()
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["heartbeat_interval_seconds"] == 12
    assert raw["listen_linux_9527"] is False


def test_invalid_file_and_out_of_range_values(tmp_path):
    path = tmp_path / "comm_settings.json"
    path.write_text("{bad json", encoding="utf-8")
    assert comm.load_comm_settings(str(path)).heartbeat_interval_seconds == 5

    path.write_text(json.dumps({
        "heartbeat_interval_seconds": 999999,
        "listen_android_10001": False,
    }), encoding="utf-8")
    loaded = comm.load_comm_settings(str(path))
    assert loaded.listen_android_10001 is False
    assert loaded.heartbeat_interval_seconds == config.COMM_HEARTBEAT_INTERVAL_SECONDS_MAX

    clamped = comm.CommSettings(heartbeat_interval_seconds=0).normalized()
    assert clamped.heartbeat_interval_seconds == config.COMM_HEARTBEAT_INTERVAL_SECONDS_MIN


def test_channel_enabled_maps_by_device_type():
    linux_off = comm.CommSettings(listen_linux_9527=False, listen_android_10001=True)
    assert comm.is_channel_enabled("A3L-00-A0121", linux_off) is True
    assert comm.is_channel_enabled("C08L-00-A0920", linux_off) is False
    assert comm.is_channel_enabled("Q910-D26-002B8", linux_off) is False

    android_off = comm.CommSettings(listen_linux_9527=True, listen_android_10001=False)
    assert comm.is_channel_enabled("H16-00-0001", android_off) is False
    assert comm.is_channel_enabled("D16-00-0001", android_off) is True
    assert comm.is_channel_enabled("XYZ-00-0001", android_off) is True


def test_apply_runtime_flags_updates_protocol_modules():
    import service.adb_device_manager as adb_manager
    import service.tool_service as tool_service

    previous = comm.current_settings()
    try:
        comm.apply_runtime_flags(comm.CommSettings(listen_android_10001=False))
        assert tool_service.USE_PROTOCOL_QUERY is False
        assert adb_manager.USE_PROTOCOL_QUERY is False

        comm.apply_runtime_flags(comm.CommSettings(listen_android_10001=True))
        assert tool_service.USE_PROTOCOL_QUERY is True
        assert adb_manager.USE_PROTOCOL_QUERY is True
    finally:
        comm.apply_runtime_flags(previous)

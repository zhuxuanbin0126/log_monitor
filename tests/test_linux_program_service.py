"""Linux（常规系列）协议发送节目离线测试：boo 校验/改写、回读校验、发送分流。"""

import base64
import hashlib
import shutil
import tarfile
from xml.etree import ElementTree

import pytest

from business import linux_program_service as service_mod
from business.linux_program_service import (
    PreparedLinuxProgram, prepare_linux_program, send_linux_program,
    verify_linux_readback,
)
from business.protocol_program_service import ProtocolProgramError


BOO_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<Node Level="1" Type="HD_Controller_Plugin">
  <Attribute Name="DeviceModel">{device_model}</Attribute>
  <Attribute Name="Width">{width}</Attribute>
  <Attribute Name="Height">{height}</Attribute>
  <Attribute Name="__NAME__">C08L</Attribute>
  <Node Level="2" Type="HD_OrdinaryScene_Plugin">
    <Attribute Name="__NAME__">{scene_name}</Attribute>
    <Attribute Name="__GUID__">{{prog-1}}</Attribute>
    <Node Level="3" Type="HD_Frame_Plugin">
      <Attribute Name="Width">{width}</Attribute>
      <Attribute Name="Height">{height}</Attribute>
      <Attribute Name="__NAME__">图片1</Attribute>
      <Node Level="4" Type="HD_Photo_Plugin">
        <Attribute Name="KeepRatio">0</Attribute>
        <Attribute Name="__NAME__">sample</Attribute>
        <List Name="__FileList__" Index="-1">
          <ListItem FileName="{image_path}" FileKey="Photo"{md5_attr}/>
        </List>
      </Node>
    </Node>
  </Node>
</Node>
"""


def _write_boo(tmp_path, image_bytes=b"image-bytes", *, declared_md5=None,
               image_name="photo.png", width=1024, height=192,
               scene_name="节目1", boo_name="C08L.boo", device_model="C08L",
               image_path=None):
    image = tmp_path / image_name
    image.write_bytes(image_bytes)
    md5_attr = f' MD5="{declared_md5}"' if declared_md5 is not None else ""
    boo = tmp_path / boo_name
    boo.write_text(BOO_TEMPLATE.format(
        width=width, height=height, scene_name=scene_name, device_model=device_model,
        image_path=image_path if image_path is not None else image.as_posix(),
        md5_attr=md5_attr), encoding="utf-8")
    return boo, image, hashlib.md5(image_bytes).hexdigest()


def _build_linux_archive(tmp_path, *, image_bytes=b"image-bytes", device_model="C16L",
                         width=128, height=512, scene_name="节目1"):
    """构造 Linux 工厂形态 project.tar.gz（<md5>.boo + <md5>.png + temp/project 目录）。"""
    md5 = hashlib.md5(image_bytes).hexdigest()
    staging = tmp_path / "archive_src"
    staging.mkdir()
    (staging / f"{md5}.png").write_bytes(image_bytes)
    boo_text = BOO_TEMPLATE.format(
        width=width, height=height, scene_name=scene_name, device_model=device_model,
        image_path=f"/root/Box/project/{md5}.png", md5_attr=f' MD5="{md5}"')
    (staging / "orig.boo").write_text(boo_text, encoding="utf-8")
    empty = staging / "temp" / "project"
    empty.mkdir(parents=True)
    archive = tmp_path / "project.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(staging / f"{md5}.png", arcname=f"{md5}.png")
        tar.add(staging / "orig.boo", arcname="orig.boo")
        tar.add(empty, arcname="temp/project")
    return archive, boo_text, md5


def _cleanup(prepared):
    shutil.rmtree(prepared.temp_dir, ignore_errors=True)


def test_prepare_linux_boo_rewrites_assets_and_boo_md5(tmp_path):
    boo, image, md5 = _write_boo(tmp_path)
    prepared = prepare_linux_program(str(boo))
    try:
        assert (prepared.screen_width, prepared.screen_height) == (1024, 192)
        assert prepared.program_names == ["节目1"]
        assert len(prepared.asset_files) == 1
        asset = prepared.asset_files[0]
        assert asset.name == f"{md5}.png"
        assert asset.md5 == md5
        assert bytes(open(asset.local_path, "rb").read()) == b"image-bytes"
        assert prepared.files[-1].name == f"{prepared.boo_md5}.boo"
        assert prepared.files[-1].name.endswith(".boo")

        rebuilt = ElementTree.parse(prepared.files[-1].local_path).getroot()
        item = next(rebuilt.iter("ListItem"))
        assert item.get("MD5") == md5
        assert item.get("FileName") == f"{md5}.png"
        assert item.get("FileSize") == str(len(b"image-bytes"))
    finally:
        _cleanup(prepared)


def test_prepare_linux_boo_md5_mismatch_and_missing_asset(tmp_path):
    boo, _image, _md5 = _write_boo(tmp_path, declared_md5="0" * 32)
    with pytest.raises(ProtocolProgramError) as err:
        prepare_linux_program(str(boo))
    assert err.value.stage == "校验素材"
    assert "md5" in err.value.message

    boo2, _image2, _md5_2 = _write_boo(tmp_path, boo_name="missing.boo")
    _image2.unlink()
    with pytest.raises(ProtocolProgramError) as err:
        prepare_linux_program(str(boo2))
    assert err.value.stage == "校验素材"
    assert "不存在" in err.value.message


def test_prepare_linux_boo_resolves_device_path_asset_from_boo_dir(tmp_path):
    """boo 内 FileName 是设备绝对路径 /root/Box/project/<md5>.png 时按同目录素材解析。"""
    boo, image, md5 = _write_boo(
        tmp_path, image_name="photo.png",
        image_path="/root/Box/project/photo.png")
    prepared = prepare_linux_program(str(boo), device_model="C16L")
    try:
        assert prepared.device_model == "C16L"
        assert prepared.asset_files[0].name == f"{md5}.png"
        assert prepared.asset_files[0].md5 == md5
        rebuilt = ElementTree.parse(prepared.files[-1].local_path).getroot()
        assert next(rebuilt.iter("ListItem")).get("MD5") == md5
        model = [node.text for node in rebuilt
                 if node.tag == "Attribute" and node.get("Name") == "DeviceModel"]
        assert model == ["C16L"]
        assert image.exists()
    finally:
        _cleanup(prepared)


def test_prepare_linux_project_tar_gz_rewrites_model_and_assets(tmp_path):
    """工厂 project.tar.gz（<md5>.boo + <md5>.png + temp/project）可走协议发送准备。"""
    archive, _boo_text, md5 = _build_linux_archive(tmp_path, device_model="C16L")
    prepared = prepare_linux_program(str(archive), device_model="C08L")
    try:
        assert prepared.device_model == "C08L"
        assert (prepared.screen_width, prepared.screen_height) == (128, 512)
        assert prepared.program_names == ["节目1"]
        assert len(prepared.asset_files) == 1
        asset = prepared.asset_files[0]
        assert asset.name == f"{md5}.png" and asset.md5 == md5 and asset.size == 11
        assert prepared.boo_name == f"{prepared.boo_md5}.boo"
        rebuilt = ElementTree.parse(prepared.files[-1].local_path).getroot()
        model = [node.text for node in rebuilt
                 if node.tag == "Attribute" and node.get("Name") == "DeviceModel"]
        assert model == ["C08L"]
        item = next(rebuilt.iter("ListItem"))
        assert item.get("MD5") == md5
        assert item.get("FileName") == f"{md5}.png"
        assert item.get("FileSize") == "11"
    finally:
        _cleanup(prepared)


def test_prepare_linux_boo_bakes_sample_image_by_area(tmp_path, monkeypatch):
    boo, _image, _md5 = _write_boo(tmp_path, image_name="sample.png",
                                   image_bytes=b"sample-bytes")
    monkeypatch.setattr(service_mod, "is_sample_image_md5", lambda _md5: True)
    seen = {}

    def fake_tile(source, width, height):
        seen["args"] = (source, width, height)
        return b"TILED-1024x192"

    monkeypatch.setattr(service_mod, "tile_png_bytes", fake_tile)
    prepared = prepare_linux_program(str(boo))
    try:
        assert seen["args"] == (b"sample-bytes", 1024, 192)
        tiled_md5 = hashlib.md5(b"TILED-1024x192").hexdigest()
        asset = prepared.asset_files[0]
        assert asset.name == f"{tiled_md5}.png"
        assert open(asset.local_path, "rb").read() == b"TILED-1024x192"
        rebuilt = ElementTree.parse(prepared.files[-1].local_path).getroot()
        item = next(rebuilt.iter("ListItem"))
        assert item.get("MD5") == tiled_md5
    finally:
        _cleanup(prepared)


def test_prepare_linux_rejects_unsupported_and_invalid_archive(tmp_path):
    xml = tmp_path / "PlayTask.xml"
    xml.write_text("<PlayTask/>", encoding="utf-8")
    with pytest.raises(ProtocolProgramError) as err:
        prepare_linux_program(str(xml))
    assert err.value.stage == "解析节目"
    assert ".boo" in err.value.message

    archive = tmp_path / "project.tar.gz"
    archive.write_bytes(b"not-tar")
    with pytest.raises(ProtocolProgramError) as err:
        prepare_linux_program(str(archive))
    assert err.value.stage == "解析节目"


def _readback_reply(prepared, *, width=None, height=None, scene_name="节目1"):
    asset = prepared.asset_files[0]
    xml = f"""<?xml version='1.0' encoding='UTF-8'?>
<Node Level="1" Type="HD_Controller_Plugin">
  <Attribute Name="DeviceModel">{prepared.device_model or 'C08L'}</Attribute>
  <Attribute Name="Width">{width or prepared.screen_width}</Attribute>
  <Attribute Name="Height">{height or prepared.screen_height}</Attribute>
  <Node Level="2" Type="HD_OrdinaryScene_Plugin">
    <Attribute Name="__NAME__">{scene_name}</Attribute>
    <Node Level="4" Type="HD_Photo_Plugin">
      <List Name="__FileList__">
        <ListItem FileName="/root/Box/project/{asset.name}" MD5="{asset.md5}" FileKey="Photo"/>
      </List>
    </Node>
  </Node>
</Node>"""
    content = base64.b64encode(xml.encode("utf-8")).decode("ascii")
    return ('<?xml version="1.0" encoding="utf-8"?><sdk guid="##GUID">'
            '<out method="GetAllProgram" result="kSuccess">'
            f'<programs content="{content}"/></out></sdk>')


SCREEN_OK = ('<?xml version="1.0" encoding="utf-8"?><sdk guid="##GUID">'
             '<out method="GetScreenInfo" result="kSuccess">'
             '<size value="1"/><index value="0"/>'
             '<width value="1024"/><height value="192"/>'
             '<programName value="节目1"/></out></sdk>')
PLAY_STATUS_OK = ('<?xml version="1.0" encoding="utf-8"?><sdk guid="##GUID">'
                  '<out method="GetPlayStatus" result="kSuccess">'
                  '<status value="1"/></out></sdk>')


class _FakeXmlSession:
    all_program = ""
    screen_reply = SCREEN_OK

    def __init__(self, host, **_kwargs):
        self.host = host

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def request_xml(self, xml_text):
        if "GetAllProgram" in xml_text:
            return _FakeXmlSession.all_program
        if "GetScreenInfo" in xml_text:
            return _FakeXmlSession.screen_reply
        if "GetPlayStatus" in xml_text:
            return PLAY_STATUS_OK
        return ""


def test_verify_linux_readback_checks_content_screen_and_playback(tmp_path, monkeypatch):
    boo, _image, _md5 = _write_boo(tmp_path)
    prepared = prepare_linux_program(str(boo))
    progress = []
    try:
        _FakeXmlSession.all_program = _readback_reply(prepared)
        _FakeXmlSession.screen_reply = SCREEN_OK
        monkeypatch.setattr(service_mod, "LinuxSdk1Session", _FakeXmlSession)
        verify_linux_readback("1.2.3.4", prepared, progress=progress.append)
        assert any("GetPlayStatus status=1" in text for text in progress)

        _FakeXmlSession.all_program = _readback_reply(prepared, width=8, height=8)
        monkeypatch.setattr(service_mod.time, "sleep", lambda _s: None)
        with pytest.raises(ProtocolProgramError) as err:
            verify_linux_readback("1.2.3.4", prepared)
        assert err.value.stage == "校验回读"
        assert "分辨率不一致" in err.value.message

        _FakeXmlSession.all_program = _readback_reply(prepared)
        _FakeXmlSession.screen_reply = SCREEN_OK.replace(
            '<index value="0"/>', '<index value="-1"/>')
        with pytest.raises(ProtocolProgramError) as err:
            verify_linux_readback("1.2.3.4", prepared)
        assert err.value.stage == "校验回读"
        assert "播放索引未就绪" in err.value.message

        _FakeXmlSession.screen_reply = SCREEN_OK.replace(
            '<programName value="节目1"/>', '<programName value=""/>')
        with pytest.raises(ProtocolProgramError) as err:
            verify_linux_readback("1.2.3.4", prepared)
        assert err.value.stage == "校验回读"
        assert "播放节目不一致" in err.value.message
    finally:
        _cleanup(prepared)


def test_send_linux_program_dispatch_and_errors(tmp_path, monkeypatch):
    boo, _image, _md5 = _write_boo(tmp_path)
    messages = []

    monkeypatch.setattr(service_mod, "probe_protocol", lambda _ip: True)

    class _FakeProgramSession:
        instances = []

        def __init__(self, host, **_kwargs):
            self.host = host
            self.connected = False
            self.sent = None
            _FakeProgramSession.instances.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def connect(self, progress=None):
            self.connected = True

        def update_project(self, files, progress=None, cancel_event=None):
            self.sent = files
            return {"removed": 1, "uploaded": [f.name for f in files],
                    "uploaded_bytes": sum(f.size for f in files), "resumed": ""}

    verified = []
    monkeypatch.setattr(service_mod, "LinuxProgramSession", _FakeProgramSession)
    monkeypatch.setattr(service_mod, "verify_linux_readback",
                        lambda ip, prepared, progress=None: verified.append((ip, prepared)))
    result = send_linux_program(
        "C08L-00-A0920", "192.168.81.110", str(boo), progress=messages.append)
    assert result.success is True
    assert "Linux SDK1" in result.data
    assert _FakeProgramSession.instances[0].connected is True
    assert len(_FakeProgramSession.instances[0].sent) == 2
    assert verified and verified[0][0] == "192.168.81.110"

    # Q910 为 C36 定制版 Linux 常规系列 → 同样走 Linux SDK1 协议发送
    q910 = send_linux_program("Q910-00-0001", "192.168.81.111", str(boo))
    assert q910.success is True
    assert "Linux SDK1" in q910.data

    # 协议探测失败 → 检查协议通道阶段失败
    monkeypatch.setattr(service_mod, "probe_protocol", lambda _ip: False)
    failed = send_linux_program("C16L-D00-A1100", "192.168.81.141", str(boo))
    assert failed.success is False
    assert "检查协议通道" in failed.error


def test_send_linux_program_falls_back_to_ssh_when_protocol_unavailable(tmp_path, monkeypatch):
    boo, _image, _md5 = _write_boo(tmp_path)
    calls = []

    monkeypatch.setattr(service_mod, "probe_protocol", lambda _ip: False)

    def fake_import(device_id, ip, password, package_path,
                    progress=None, cancel_event=None):
        calls.append((device_id, ip, password, package_path))
        return service_mod.OperationResult(True, data=f"{device_id} SSH 导入节目成功")

    monkeypatch.setattr(service_mod, "import_linux_program_via_ssh", fake_import)
    result = send_linux_program(
        "C08L-00-A0920", "192.168.81.110", str(boo), password="pw")
    assert result.success is True
    assert "已回落 SSH 导入" in result.data
    assert calls == [("C08L-00-A0920", "192.168.81.110", "pw", str(boo))]

    monkeypatch.setattr(
        service_mod, "import_linux_program_via_ssh",
        lambda *args, **kwargs: service_mod.OperationResult(False, error="SSH 不可达"))
    failed = send_linux_program(
        "C08L-00-A0920", "192.168.81.110", str(boo), password="pw")
    assert failed.success is False
    assert "检查协议通道" in failed.error and "SSH 不可达" in failed.error

    # 显式关闭兜底时不再尝试 SSH
    monkeypatch.setattr(
        service_mod, "import_linux_program_via_ssh",
        lambda *args, **kwargs: pytest.fail("不应调用 SSH 兜底"))
    disabled = send_linux_program(
        "C08L-00-A0920", "192.168.81.110", str(boo), password="pw",
        allow_ssh_fallback=False)
    assert disabled.success is False and "检查协议通道" in disabled.error


def test_build_ssh_import_commands_follows_import_project_flow():
    md5_name = "a" * 32 + ".png"
    steps = service_mod.build_ssh_import_commands(
        "/root/Box/project", ["old.boo", md5_name, "swich_counter.csv", "sdk"], "C08L")
    commands = [command for _stage, command in steps]
    joined = " | ".join(commands)
    assert any("rm -f old.boo" in cmd and md5_name in cmd for cmd in commands)
    assert "swich_counter.csv" not in joined and "sdk" not in joined
    assert "cd /root/Box/project/temp && tar -zxf project.tar.gz -C /root/Box/project/" in joined
    assert ('sed -i \'s/.*Name="DeviceModel".*/    '
            '<Attribute Name="DeviceModel">C08L<\\/Attribute>/\' /root/Box/project/*.boo && sync') in joined

    with pytest.raises(ProtocolProgramError):
        service_mod.build_ssh_import_commands("/root/Box/project", [], "C08L; rm -rf /")


def _patch_ssh_import(monkeypatch, tmp_path, *, probe_ssh=True):
    archive, boo_text, md5 = _build_linux_archive(
        tmp_path, image_bytes=b"baseline-png", device_model="C08L")
    archive_md5 = hashlib.md5(archive.read_bytes()).hexdigest()
    calls = {"exec": [], "put": [], "restore": [], "ensure": []}

    def fake_execute(host, password, command, base_dir=".", timeout=30.0):
        calls["exec"].append(command)
        if command.startswith("ls -1p "):
            return f"old.boo\n{md5}.png\nswich_counter.csv\nsdk/\n", "", 0
        if command.startswith("md5sum /root/Box/project/temp/project.tar.gz"):
            return f"{archive_md5}  /root/Box/project/temp/project.tar.gz\n", "", 0
        if "for f in /root/Box/project/*.boo" in command:
            return "/root/Box/project/orig.boo\n", "", 0
        if command == "cat /root/Box/project/orig.boo":
            return boo_text, "", 0
        if command.startswith(f"md5sum /root/Box/project/{md5}.png"):
            return f"{md5}  /root/Box/project/{md5}.png\n", "", 0
        return "", "", 0

    def fake_put(host, password, local_file, remote_file):
        calls["put"].append((local_file, remote_file))
        return "", "", 0

    def fake_ensure(host, device_id, **kwargs):
        calls["ensure"].append((host, device_id))
        return True, "opened"

    def fake_set_ssh(host, enable, timer_ms=0, **kwargs):
        calls["restore"].append((host, enable, timer_ms, kwargs.get("device_id", "")))
        return True, "ok"

    monkeypatch.setattr(service_mod.ssh_service, "probe_ssh", lambda _ip, **_kw: probe_ssh)
    monkeypatch.setattr(service_mod.ssh_service, "ensure_ssh_available", fake_ensure)
    monkeypatch.setattr(service_mod.ssh_service, "set_linux_ssh", fake_set_ssh)
    monkeypatch.setattr(service_mod.ssh_service, "execute", fake_execute)
    monkeypatch.setattr(service_mod.ssh_service, "put_file", fake_put)
    return archive, md5, calls


def test_import_linux_program_via_ssh_success(tmp_path, monkeypatch):
    archive, md5, calls = _patch_ssh_import(monkeypatch, tmp_path)
    progress = []
    result = service_mod.import_linux_program_via_ssh(
        "C08L-00-A0920", "192.168.81.110", "pw", str(archive),
        progress=progress.append)
    assert result.success is True
    assert "SSH 导入节目成功" in result.data
    assert calls["put"] == [(str(archive), "/root/Box/project/temp/project.tar.gz")]
    assert calls["ensure"] == [] and calls["restore"] == []
    joined = " | ".join(calls["exec"])
    assert "rm -f old.boo" in joined and f"{md5}.png" in joined
    assert "swich_counter.csv" not in joined
    assert "tar -zxf project.tar.gz -C /root/Box/project/" in joined
    assert '<Attribute Name="DeviceModel">C08L<\\/Attribute>' in joined


def test_import_linux_program_via_ssh_opens_and_restores_ssh(tmp_path, monkeypatch):
    archive, _md5, calls = _patch_ssh_import(monkeypatch, tmp_path, probe_ssh=False)
    result = service_mod.import_linux_program_via_ssh(
        "C08L-00-A0920", "192.168.81.110", "pw", str(archive))
    assert result.success is True
    assert calls["ensure"] == [("192.168.81.110", "C08L-00-A0920")]
    assert calls["restore"] == [("192.168.81.110", False, 0, "C08L-00-A0920")]
    assert "临时开启" in result.data


def _linux_boo(widget_type: str, widget_attrs: str = "", widget_lists: str = "",
               scene_name: str = "节目1", area_name: str = "区域1",
               widget_name: str = "控件1") -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<Node Level="1" Type="HD_Controller_Plugin">
  <Attribute Name="DeviceModel">C08L</Attribute>
  <Attribute Name="Width">1024</Attribute><Attribute Name="Height">192</Attribute>
  <Node Level="2" Type="HD_OrdinaryScene_Plugin">
    <Attribute Name="__NAME__">{scene_name}</Attribute>
    <Node Level="3" Type="HD_Frame_Plugin">
      <Attribute Name="Width">512</Attribute><Attribute Name="Height">192</Attribute>
      <Attribute Name="__NAME__">{area_name}</Attribute>
      <Node Level="4" Type="{widget_type}">
        <Attribute Name="__NAME__">{widget_name}</Attribute>
        {widget_attrs}
        {widget_lists}
      </Node>
    </Node>
  </Node>
</Node>"""


def test_linux_supported_plugin_mapping_covers_reference_face():
    """参考源码 SuportController + C08L 设备插件目录确认的常规系列支持面可识别。"""
    from xml.etree import ElementTree
    supported = [
        "HD_Video_Plugin", "HD_Photo_Plugin", "HD_Text_Plugin", "HD_SingleLineText_Plugin",
        "HD_Clock_Plugin", "HD_CALENDAR_Plugin", "HD_Time_Plugin", "HD_Weather_Plugin",
        "HD_Sensor_Plugin", "HD_animationText_Plugin", "HD_Neon_Plugin", "HD_TABLE_Plugin",
        "HD_EWATCH_Plugin", "HD_DynamicData_Plugin", "HD_Document_Plugin", "HD_WPS_Plugin",
        "HD_Text3D_Plugin", "HD_NetworkData_Plugin", "HD_Modbus_Plugin",
        "HD_Humidity_Plugin", "HD_Temperature_Plugin",
    ]
    for raw in supported:
        assert raw in service_mod.LINUX_SUPPORTED_PLUGIN_TYPES
        root = ElementTree.fromstring(_linux_boo(raw))
        service_mod.validate_linux_plugins(root)


@pytest.mark.parametrize("raw_type, label, reason_part", [
    ("HD_QRCODE_Plugin", "二维码", "IsLcdDevice"),
    ("HD_Web_Plugin", "HTML", "web_plugin.cpp:44"),
    ("HD_HDMI_IN_Plugin", "HDMI IN", "hdmiin_plugin.cpp:49"),
    ("HD_LIVESTREAM_Plugin", "流媒体", "LiveStream_plugin.cpp:36"),
])
def test_prepare_linux_rejects_unsupported_plugin_with_context_and_reason(
        tmp_path, raw_type, label, reason_part):
    boo = tmp_path / "unsupported.boo"
    boo.write_text(_linux_boo(
        raw_type, scene_name="节目2", area_name="二维码1", widget_name="二维码2"),
        encoding="utf-8")
    with pytest.raises(ProtocolProgramError) as err:
        prepare_linux_program(str(boo), device_model="C08L")
    assert err.value.stage == "解析节目"
    msg = err.value.message
    assert "节目『节目2』" in msg and "区域『二维码1』" in msg and "控件『二维码2』" in msg
    assert label in msg and raw_type in msg and reason_part in msg
    assert "不支持" in msg


def test_prepare_linux_unknown_plugin_rejected_with_confirm_hint(tmp_path):
    boo = tmp_path / "unknown.boo"
    boo.write_text(_linux_boo("HD_FancyWidget_Plugin"), encoding="utf-8")
    with pytest.raises(ProtocolProgramError) as err:
        prepare_linux_program(str(boo))
    msg = err.value.message
    assert "HD_FancyWidget_Plugin" in msg and "需真机确认" in msg
    assert "控件『控件1』" in msg


def test_prepare_linux_text_injects_showtext_when_page_images_absent(tmp_path):
    play = base64.b64encode("Linux文本测试".encode("utf-8")).decode()
    boo = tmp_path / "text.boo"
    boo.write_text(_linux_boo(
        "HD_Text_Plugin",
        widget_attrs=f'<Attribute Name="PlayText">{play}</Attribute>',
        widget_lists='<List Name="__FileList__" Index="-1"/>'), encoding="utf-8")
    prepared = prepare_linux_program(str(boo))
    try:
        assert prepared.asset_files == []
        rebuilt = ElementTree.parse(prepared.files[-1].local_path).getroot()
        node = next(n for n in rebuilt.iter("Node") if n.get("Type") == "HD_Text_Plugin")
        attrs = {c.get("Name"): (c.text or "").strip() for c in node if c.tag == "Attribute"}
        assert attrs["ShowText"] == "Linux文本测试"
    finally:
        _cleanup(prepared)


def test_prepare_linux_clock_and_animation_require_source_assets(tmp_path):
    clock = tmp_path / "clock.boo"
    clock.write_text(_linux_boo(
        "HD_Clock_Plugin", widget_attrs='<Attribute Name="ClockType">1</Attribute>'),
        encoding="utf-8")
    with pytest.raises(ProtocolProgramError) as err:
        prepare_linux_program(str(clock))
    assert err.value.stage == "校验素材"
    assert "HD_Clock_Plugin" in err.value.message
    assert "缺少 Linux 运行期源图素材" in err.value.message

    anim = tmp_path / "anim.boo"
    anim.write_text(_linux_boo(
        "HD_animationText_Plugin", widget_attrs='<Attribute Name="Text">动画</Attribute>'),
        encoding="utf-8")
    with pytest.raises(ProtocolProgramError) as err:
        prepare_linux_program(str(anim))
    assert err.value.stage == "校验素材"
    assert "PathData" in err.value.message and "DescentVector" in err.value.message


def test_prepare_linux_clock_weather_rewrite_source_images(tmp_path):
    asset = tmp_path / "src.png"
    asset.write_bytes(b"clock-source")
    md5 = hashlib.md5(b"clock-source").hexdigest()
    boo = tmp_path / "clock_ok.boo"
    boo.write_text(_linux_boo(
        "HD_Clock_Plugin",
        widget_attrs='<Attribute Name="ClockType">1</Attribute>',
        widget_lists=(
            '<List Name="__FileList__" Index="-1">'
            f'<ListItem FileName="{asset.as_posix()}" FileKey="_timeNumber" MD5="{md5}"/>'
            '</List>')), encoding="utf-8")
    prepared = prepare_linux_program(str(boo))
    try:
        assert [a.name for a in prepared.asset_files] == [f"{md5}.png"]
        rebuilt = ElementTree.parse(prepared.files[-1].local_path).getroot()
        item = next(rebuilt.iter("ListItem"))
        assert item.get("FileName") == f"{md5}.png" and item.get("MD5") == md5
    finally:
        _cleanup(prepared)

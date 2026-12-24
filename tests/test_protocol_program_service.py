"""协议发送节目服务（business.protocol_program_service）离线测试。

设备交互全部 monkeypatch（PlayTaskSession / Query / Command.exec），不触网。
"""

import hashlib
import struct
import tarfile
from pathlib import Path

import pytest

from business import protocol_program_service as svc
from service.protocol.playtask import PlayTaskResult

PLAYTASK_XML = """<?xml version="1.0" encoding="UTF-8"?><PlayTask>
  <int name="mWidth" value="4096"/>
  <int name="mHeight" value="3200"/>
  <String name="mName" value="测试屏"/>
  <String name="mUuid" value="{task-uuid}"/>
  <String name="mVersion" value="1"/>
  <List name="children">
    <Program>
      <String name="mName" value="节目1"/>
      <String name="mUuid" value="{prog-uuid}"/>
      <int name="mDuration" value="5000"/>
      <List name="children">
        <Area>
          <String name="mName" value="图片1"/>
          <int name="mX" value="0"/>
          <int name="mY" value="0"/>
          <int name="mWidth" value="4096"/>
          <int name="mHeight" value="3200"/>
          <List name="children">
            <Image>
              <String name="mName" value="sample"/>
              <String name="mImagePath" value="/storage/emulated/0/MagicPlayer/Resource/Image/img-md5.png"/>
              <List name="children"/>
            </Image>
          </List>
        </Area>
      </List>
    </Program>
  </List>
</PlayTask>
"""


def _build_package(tmp_path, *, image_bytes=b"\x89PNG" + b"0" * 100,
                   md5_override=None, name="project.tar.gz", include_resource=True,
                   xml=PLAYTASK_XML):
    md5 = hashlib.md5(image_bytes).hexdigest()
    file_list_md5 = md5_override if md5_override is not None else md5
    file_list_xml = f"""<?xml version="1.0" encoding="UTF-8"?><List>
  <FileInfo>
    <String name="md5" value="{file_list_md5}"/>
    <String name="name" value="logical-image.png"/>
    <String name="path" value="/storage/emulated/0/MagicPlayer/Resource/Image/img-md5.png"/>
    <long name="size" value="{len(image_bytes)}"/>
  </FileInfo>
</List>
""".encode("utf-8")
    pkg = tmp_path / name
    with tarfile.open(pkg, "w:gz") as tar:
        src_root = tmp_path / "src"
        files = {
            "PlayTask/PlayTask.xml": xml.encode("utf-8"),
            "Resource/FileList.xml": file_list_xml,
        }
        if include_resource:
            files["Resource/Image/img-md5.png"] = image_bytes
        for arcname, content in files.items():
            src = src_root / arcname
            src.parent.mkdir(parents=True, exist_ok=True)
            src.write_bytes(content)
            tar.add(src, arcname=arcname)
    return pkg


def _cleanup(prepared):
    import shutil
    shutil.rmtree(prepared.temp_dir, ignore_errors=True)


# ---------------------------------------------------------------- prepare

def test_prepare_package_success(tmp_path):
    pkg = _build_package(tmp_path)
    prepared = svc.ProtocolProgramService.prepare_package(str(pkg))
    try:
        assert prepared.play_task["screenSize"] == {"width": 4096, "height": 3200}
        assert [p["name"] for p in prepared.play_task["programs"]] == ["节目1"]
        assert prepared.play_task["programs"][0]["areas"][0]["widgets"][0]["content"]["image"] == "logical-image.png"
        assert [(f.name, f.size, f.file_type) for f in prepared.files] == [
            ("logical-image.png", 104, "Image")]
        assert prepared.files[0].md5 == hashlib.md5(b"\x89PNG" + b"0" * 100).hexdigest()
    finally:
        _cleanup(prepared)


def test_prepare_package_md5_mismatch_stage(tmp_path):
    pkg = _build_package(tmp_path, md5_override="0" * 32)
    with pytest.raises(svc.ProtocolProgramError) as err:
        svc.ProtocolProgramService.prepare_package(str(pkg))
    assert err.value.stage == "校验素材"
    assert "md5" in err.value.message


def test_prepare_package_missing_resource_stage(tmp_path):
    pkg = _build_package(tmp_path, include_resource=False)
    with pytest.raises(svc.ProtocolProgramError) as err:
        svc.ProtocolProgramService.prepare_package(str(pkg))
    assert err.value.stage == "校验素材"
    assert "img-md5.png" in err.value.message


def test_prepare_package_unknown_widget_stage(tmp_path):
    xml = PLAYTASK_XML.replace("<Image>", "<UnknownWidget>").replace("</Image>", "</UnknownWidget>")
    pkg = _build_package(tmp_path, xml=xml)
    with pytest.raises(svc.ProtocolProgramError) as err:
        svc.ProtocolProgramService.prepare_package(str(pkg))
    assert err.value.stage == "校验节目包"
    assert "UnknownWidget" in err.value.message


def test_prepare_package_invalid_package_stage(tmp_path):
    bad = tmp_path / "project.tar.gz"
    bad.write_bytes(b"not tar")
    with pytest.raises(svc.ProtocolProgramError) as err:
        svc.ProtocolProgramService.prepare_package(str(bad))
    assert err.value.stage == "打开节目包"


# ---------------------------------------------------------------- send

class FakeSession:
    instances = []

    def __init__(self, host, **_kwargs):
        self.host = host
        self.connected = False
        self.sent = None
        FakeSession.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def connect(self, on_progress=None):
        self.connected = True
        if on_progress:
            on_progress("握手完成")

    def send_play_task(self, play_task, files, on_progress=None, cancel_event=None):
        self.sent = (play_task, files, cancel_event)
        return PlayTaskResult(ok=True, accepted=True, final_result="kSuccess",
                              uploaded_bytes=sum(f.size for f in files))


def test_send_program_rejects_unsupported_device_stage(monkeypatch, tmp_path):
    monkeypatch.setattr(svc, "is_android_device", lambda _id: False)
    result = svc.ProtocolProgramService.send_program(
        "XYZ-0001", "1.2.3.4", "pw", str(tmp_path / "pkg.tar.gz"))
    assert result.success is False
    assert "检查协议通道" in result.error
    assert "Android" in result.error and "Linux" in result.error


def test_send_program_dispatches_linux_to_linux_service(monkeypatch, tmp_path):
    calls = []

    def fake_send(device_id, ip, package_path, progress=None, cancel_event=None,
                  password=""):
        calls.append((device_id, ip, package_path, password))
        return svc.OperationResult(True, data="linux ok")

    monkeypatch.setattr(
        "business.linux_program_service.send_linux_program", fake_send)
    result = svc.ProtocolProgramService.send_program(
        "C08L-00-A0920", "192.168.81.110", "pw", str(tmp_path / "C08L.boo"))
    assert result.success is True and result.data == "linux ok"
    assert calls == [("C08L-00-A0920", "192.168.81.110",
                      str(tmp_path / "C08L.boo"), "pw")]


def test_send_program_rejects_protocol_unavailable_stage(monkeypatch, tmp_path):
    monkeypatch.setattr(svc, "is_android_device", lambda _id: True)
    monkeypatch.setattr(svc, "is_protocol_supported", lambda _ip: False)
    result = svc.ProtocolProgramService.send_program(
        "A6L-0001", "1.2.3.4", "pw", str(tmp_path / "pkg.tar.gz"))
    assert result.success is False
    assert "检查协议通道" in result.error


def test_send_program_success_sets_clear_old_and_verifies(monkeypatch, tmp_path):
    pkg = _build_package(tmp_path)
    FakeSession.instances = []
    monkeypatch.setattr(svc, "is_android_device", lambda _id: True)
    monkeypatch.setattr(svc, "is_protocol_supported", lambda _ip: True)
    monkeypatch.setattr(svc, "PlayTaskSession", FakeSession)
    verified = {}

    def fake_verify(device_id, ip, prepared, progress=None):
        verified.update(device_id=device_id, ip=ip, files=[f.name for f in prepared.files])
        if progress:
            progress(f"[{device_id}] 回读一致")

    monkeypatch.setattr(svc.ProtocolProgramService, "verify_readback", staticmethod(fake_verify))
    progress = []
    result = svc.ProtocolProgramService.send_program(
        "A6L-0001", "192.168.81.58", "pw", str(pkg), progress=progress.append)

    assert result.success is True
    assert "协议发送节目成功" in result.data
    session = FakeSession.instances[0]
    assert session.connected is True
    play_task, files, _cancel = session.sent
    assert play_task["clearOld"] is True
    assert [f["name"] for f in play_task["files"]] == ["logical-image.png"]
    assert [f.name for f in files] == ["logical-image.png"]
    assert verified == {"device_id": "A6L-0001", "ip": "192.168.81.58",
                        "files": ["logical-image.png"]}
    assert any("本地 md5 一致" in line for line in progress)
    assert any("回读一致" in line for line in progress)


def test_send_program_failure_keeps_stage_and_cleans_temp(monkeypatch, tmp_path):
    pkg = _build_package(tmp_path)
    temp_dirs = []
    original_prepare = svc.ProtocolProgramService.prepare_package

    def capture_prepare(path):
        prepared = original_prepare(path)
        temp_dirs.append(prepared.temp_dir)
        return prepared

    class FailingSession(FakeSession):
        def send_play_task(self, play_task, files, on_progress=None, cancel_event=None):
            return PlayTaskResult(ok=False, accepted=True, stage="上传素材",
                                  error="设备未确认文件接收完成（未收到 0x8006）")

    monkeypatch.setattr(svc, "is_android_device", lambda _id: True)
    monkeypatch.setattr(svc, "is_protocol_supported", lambda _ip: True)
    monkeypatch.setattr(svc.ProtocolProgramService, "prepare_package", staticmethod(capture_prepare))
    monkeypatch.setattr(svc, "PlayTaskSession", FailingSession)
    result = svc.ProtocolProgramService.send_program(
        "A6L-0001", "192.168.81.58", "pw", str(pkg))
    assert result.success is False
    assert "上传素材" in result.error
    assert temp_dirs and not svc.os.path.isdir(temp_dirs[0])


# ---------------------------------------------------------------- readback

class PreparedStub:
    def __init__(self):
        self.play_task = {
            "programs": [{"name": "节目1", "uuid": "{prog-uuid}"}],
            "files": [{"name": "logical-image.png", "md5": "a" * 32}],
        }
        self.files = []


def test_verify_program_info_mismatch_stage(monkeypatch):
    monkeypatch.setattr(svc.time, "sleep", lambda _s: None)
    monkeypatch.setattr(svc, "query_keys", lambda *a, **k: {
        "reply": {"result": "kSuccess", "data": {
            "PlayTaskInfo": {"programs": [{"name": "别的节目", "uuid": "{x}"}]},
            "Player": {"programCount": 1}}}})
    with pytest.raises(svc.ProtocolProgramError) as err:
        svc.ProtocolProgramService._verify_program_info("1.2.3.4", PreparedStub())
    assert err.value.stage == "校验回读"
    assert "不一致" in err.value.message


def test_verify_device_files_md5_mismatch_stage(monkeypatch):
    monkeypatch.setattr(svc.time, "sleep", lambda _s: None)
    wrong_fl = """<?xml version="1.0" encoding="UTF-8"?><List><FileInfo>
      <String name="name" value="logical-image.png"/>
      <String name="md5" value="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"/>
      <String name="path" value="/storage/emulated/0/MagicPlayer/Resource/Image/x.png"/>
      <long name="size" value="1"/></FileInfo></List>"""
    monkeypatch.setattr(svc, "exec_command_triple", lambda *a, **k: (wrong_fl, "", 0))
    with pytest.raises(svc.ProtocolProgramError) as err:
        svc.ProtocolProgramService._verify_device_files("A6L-0001", "1.2.3.4", PreparedStub())
    assert err.value.stage == "校验回读"
    assert "FileList.xml" in err.value.message


def test_verify_device_files_success_checks_disk_md5(monkeypatch):
    file_list = """<?xml version="1.0" encoding="UTF-8"?><List><FileInfo>
      <String name="name" value="logical-image.png"/>
      <String name="md5" value="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"/>
      <String name="path" value="/data/media/0/MagicPlayer/Resource/Image/x.png"/>
      <long name="size" value="1"/></FileInfo></List>"""
    calls = []

    def fake_exec(_ip, command, **_kwargs):
        calls.append(command)
        if command.startswith("cat "):
            return file_list, "", 0
        return "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa  /storage/emulated/0/MagicPlayer/Resource/Image/x.png\n", "", 0

    monkeypatch.setattr(svc, "exec_command_triple", fake_exec)
    svc.ProtocolProgramService._verify_device_files("A6L-0001", "1.2.3.4", PreparedStub())
    assert calls[0].startswith("cat ")
    assert "md5sum" in calls[1]
    assert "/storage/emulated/0/MagicPlayer/Resource/Image/x.png" in calls[1]


def test_verify_device_files_disk_corrupt_stage(monkeypatch):
    file_list = """<?xml version="1.0" encoding="UTF-8"?><List><FileInfo>
      <String name="name" value="logical-image.png"/>
      <String name="md5" value="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"/>
      <String name="path" value="/storage/emulated/0/MagicPlayer/Resource/Image/x.png"/>
      <long name="size" value="1"/></FileInfo></List>"""

    def fake_exec(_ip, command, **_kwargs):
        if command.startswith("cat "):
            return file_list, "", 0
        return "cccccccccccccccccccccccccccccccc  /storage/emulated/0/MagicPlayer/Resource/Image/x.png\n", "", 0

    monkeypatch.setattr(svc, "exec_command_triple", fake_exec)
    with pytest.raises(svc.ProtocolProgramError) as err:
        svc.ProtocolProgramService._verify_device_files("A6L-0001", "1.2.3.4", PreparedStub())
    assert err.value.stage == "校验回读"
    assert "落盘 md5 不一致" in err.value.message


# ---------------------------------------------------------------- boo 分流

def _build_boo(tmp_path, *, asset_exists=True):
    image = tmp_path / "assets" / "sample.png"
    image.parent.mkdir(parents=True, exist_ok=True)
    content = b"\x89PNG" + b"1" * 50
    if asset_exists:
        image.write_bytes(content)
    md5 = hashlib.md5(content).hexdigest()
    boo = f"""<?xml version="1.0" encoding="UTF-8"?>
<Node Level="1" Type="HD_Controller_Plugin">
  <Attribute Name="Width">2560</Attribute><Attribute Name="Height">1024</Attribute>
  <Attribute Name="__NAME__">A6L-boo</Attribute>
  <Node Level="2" Type="HD_OrdinaryScene_Plugin">
    <Attribute Name="FixedDuration">30000</Attribute>
    <Attribute Name="__NAME__">节目1</Attribute><Attribute Name="__GUID__">{{prog-uuid}}</Attribute>
    <Node Level="3" Type="HD_Frame_Plugin">
      <Attribute Name="X">0</Attribute><Attribute Name="Y">0</Attribute>
      <Attribute Name="Width">2560</Attribute><Attribute Name="Height">1024</Attribute>
      <Attribute Name="__NAME__">图片1</Attribute><Attribute Name="__GUID__">{{area-uuid}}</Attribute>
      <Node Level="4" Type="HD_Photo_Plugin">
        <Attribute Name="DispEffect">0</Attribute>
        <Attribute Name="HoldTime">50</Attribute>
        <Attribute Name="ClearEffect">255</Attribute>
        <Attribute Name="__NAME__">sample</Attribute><Attribute Name="__GUID__">{{img-uuid}}</Attribute>
        <List Name="__FileList__" Index="-1">
          <ListItem FileName="{image.as_posix()}" FileKey="Photo"/>
        </List>
      </Node>
    </Node>
  </Node>
</Node>"""
    path = tmp_path / "A6L-2560x1024.boo"
    path.write_text(boo, encoding="utf-8")
    return path, image, md5


def test_prepare_program_dispatches_boo(tmp_path):
    boo_path, image, md5 = _build_boo(tmp_path)
    prepared = svc.ProtocolProgramService.prepare_program(str(boo_path))
    assert prepared.info.source_kind == "boo"
    assert [p["name"] for p in prepared.play_task["programs"]] == ["节目1"]
    assert [(f.name, f.md5) for f in prepared.files] == [("sample.png", md5)]
    assert Path(prepared.files[0].local_path) == image
    assert prepared.files[0].file_type == "Image"


def test_send_program_boo_dispatch_success(monkeypatch, tmp_path):
    boo_path, image, md5 = _build_boo(tmp_path)
    FakeSession.instances = []
    monkeypatch.setattr(svc, "is_android_device", lambda _id: True)
    monkeypatch.setattr(svc, "is_protocol_supported", lambda _ip: True)
    monkeypatch.setattr(svc, "PlayTaskSession", FakeSession)
    verified = {}

    def fake_verify(device_id, ip, prepared, progress=None):
        verified.update(device_id=device_id, files=[f.name for f in prepared.files],
                        kind=prepared.info.source_kind)

    monkeypatch.setattr(svc.ProtocolProgramService, "verify_readback", staticmethod(fake_verify))
    progress = []
    result = svc.ProtocolProgramService.send_program(
        "A6L-0001", "192.168.81.58", "pw", str(boo_path), progress=progress.append)

    assert result.success is True
    assert "boo 节目文件" in result.data
    session = FakeSession.instances[0]
    play_task, files, _cancel = session.sent
    assert play_task["clearOld"] is True
    assert [p["name"] for p in play_task["programs"]] == ["节目1"]
    assert [f.name for f in files] == ["sample.png"]
    assert Path(files[0].local_path) == image
    assert files[0].md5 == md5
    assert verified == {"device_id": "A6L-0001", "files": ["sample.png"], "kind": "boo"}
    assert any("boo 节目文件校验通过" in line for line in progress)
    assert any(f"素材: sample.png md5={md5}" in line for line in progress)


def test_prepare_package_bakes_sample_image_tile(monkeypatch, tmp_path):
    from business import sample_image as si

    src_png = tmp_path / "src_sample.png"
    # 2×2 RGBA：四个像素各不相同，便于验证平铺布局
    pixels = bytes([
        255, 0, 0, 255, 0, 255, 0, 255,
        0, 0, 255, 255, 255, 255, 0, 255,
    ])
    src_png.write_bytes(si._encode_png(2, 2, 4, pixels))
    src_bytes = src_png.read_bytes()
    src_md5 = hashlib.md5(src_bytes).hexdigest()
    monkeypatch.setattr(si, "SAMPLE_IMAGE_MD5", src_md5)
    xml = (PLAYTASK_XML
           .replace('<int name="mWidth" value="4096"/>', '<int name="mWidth" value="4"/>')
           .replace('<int name="mHeight" value="3200"/>', '<int name="mHeight" value="2"/>')
           .replace("/storage/emulated/0/MagicPlayer/Resource/Image/img-md5.png",
                    f"/storage/emulated/0/MagicPlayer/Resource/Image/{src_md5}.png"))
    file_list_xml = f"""<?xml version="1.0" encoding="UTF-8"?><List>
  <FileInfo>
    <String name="md5" value="{src_md5}"/>
    <String name="name" value="sample.png"/>
    <String name="path" value="/storage/emulated/0/MagicPlayer/Resource/Image/{src_md5}.png"/>
    <long name="size" value="{len(src_bytes)}"/>
  </FileInfo>
</List>
""".encode("utf-8")
    pkg = tmp_path / "sample_pkg.tar.gz"
    with tarfile.open(pkg, "w:gz") as tar:
        files = {
            "PlayTask/PlayTask.xml": xml.encode("utf-8"),
            "Resource/FileList.xml": file_list_xml,
            f"Resource/Image/{src_md5}.png": src_bytes,
        }
        for arcname, content in files.items():
            p = tmp_path / "src" / arcname
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content)
            tar.add(p, arcname=arcname)

    prepared = svc.ProtocolProgramService.prepare_package(str(pkg))
    try:
        widget = prepared.play_task["programs"][0]["areas"][0]["widgets"][0]
        assert widget["content"]["fit"] == "tile"
        assert widget["content"]["image"] == "sample.png"
        expected_png = si.tile_png_bytes(src_bytes, 4, 2)
        expected_md5 = hashlib.md5(expected_png).hexdigest()
        assert prepared.files[0].name == "sample.png"
        assert prepared.files[0].md5 == expected_md5
        assert prepared.files[0].size == len(expected_png)
        assert open(prepared.files[0].local_path, "rb").read() == expected_png
        file_entry = prepared.play_task["files"][0]
        assert file_entry["md5"] == expected_md5
        assert file_entry["size"] == len(expected_png)
        assert file_entry["path"] == (
            f"/storage/emulated/0/MagicPlayer/Resource/Image/{expected_md5}.png")
    finally:
        _cleanup(prepared)


def test_send_program_boo_missing_asset_error_stage(monkeypatch, tmp_path):
    boo_path, _image, _md5 = _build_boo(tmp_path, asset_exists=False)
    FakeSession.instances = []
    monkeypatch.setattr(svc, "is_android_device", lambda _id: True)
    monkeypatch.setattr(svc, "is_protocol_supported", lambda _ip: True)
    monkeypatch.setattr(svc, "PlayTaskSession", FakeSession)
    result = svc.ProtocolProgramService.send_program(
        "A6L-0001", "192.168.81.58", "pw", str(boo_path))
    assert result.success is False
    assert "校验素材" in result.error
    assert "sample.png" in result.error
    assert "assets" in result.error
    assert FakeSession.instances == []

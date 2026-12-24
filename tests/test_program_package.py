"""节目包解析（business.program_package）：结构提取、素材清点、失败分阶段。"""

import hashlib
import os
import tarfile

import pytest

from business import program_package as pp

PLAYTASK_XML = """<?xml version="1.0" encoding="UTF-8"?><PlayTask>
  <int name="mWidth" value="4096"/>
  <int name="mHeight" value="3200"/>
  <String name="mName" value="显示屏14"/>
  <List name="children">
    <Program>
      <String name="mName" value="节目1"/>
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
              <String name="mImagePath" value="/storage/emulated/0/MagicPlayer/Resource/Image/abc.png"/>
              <Effect name="mEffect"><int name="mDisplayTime" value="5000"/></Effect>
              <List name="children"/>
            </Image>
            <Video>
              <String name="mName" value="视频1"/>
              <String name="mVideoPath" value="/storage/emulated/0/MagicPlayer/Resource/Video/missing.mp4"/>
              <List name="children"/>
            </Video>
          </List>
        </Area>
      </List>
    </Program>
  </List>
</PlayTask>
"""

FILELIST_XML = """<?xml version="1.0" encoding="UTF-8"?><List>
  <FileInfo>
    <String name="md5" value="0b89761067d53ca6cdcfb90d54b866bb"/>
    <String name="name" value="abc.png"/>
    <String name="path" value="/storage/emulated/0/MagicPlayer/Resource/Image/abc.png"/>
    <long name="size" value="823534"/>
  </FileInfo>
</List>
"""

LINUX_BOO_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<Node Level="1" Type="HD_Controller_Plugin">
  <Attribute Name="DeviceModel">{device_model}</Attribute>
  <Attribute Name="Width">128</Attribute>
  <Attribute Name="Height">512</Attribute>
  <Attribute Name="__NAME__">C08L</Attribute>
  <Node Level="2" Type="HD_OrdinaryScene_Plugin">
    <Attribute Name="FixedDuration">30000</Attribute>
    <Attribute Name="__NAME__">节目1</Attribute>
    <Attribute Name="__GUID__">{{prog-1}}</Attribute>
    <Node Level="3" Type="HD_Frame_Plugin">
      <Attribute Name="X">0</Attribute>
      <Attribute Name="Y">0</Attribute>
      <Attribute Name="Width">128</Attribute>
      <Attribute Name="Height">512</Attribute>
      <Attribute Name="__NAME__">图片1</Attribute>
      <Node Level="4" Type="HD_Photo_Plugin">
        <Attribute Name="__NAME__">sample</Attribute>
        <List Name="__FileList__" Index="0">
          <ListItem FileName="{file_name}" MD5="{md5}" FileKey="Photo"/>
        </List>
      </Node>
    </Node>
  </Node>
</Node>
"""


def _build_package(tmp_path, members, name="project.tar.gz"):
    """按 ``{arcname: bytes|None}`` 造一个节目包（None 表示写目录占位文件也可省略）。"""
    pkg = tmp_path / name
    with tarfile.open(pkg, "w:gz") as tar:
        for arcname, content in members.items():
            src = tmp_path / "src" / arcname
            src.parent.mkdir(parents=True, exist_ok=True)
            src.write_bytes(content or b"x")
            tar.add(src, arcname=arcname)
    return pkg


@pytest.fixture
def normal_package(tmp_path):
    return _build_package(tmp_path, {
        "PlayTask/PlayTask.xml": PLAYTASK_XML.encode("utf-8"),
        "Resource/FileList.xml": FILELIST_XML.encode("utf-8"),
        "Resource/Image/abc.png": b"\x89PNG" + b"0" * 100,
    })


def test_parse_package_structure_and_assets(normal_package):
    info = pp.parse_package(str(normal_package), source_device="A3L-0001")

    assert (info.screen_width, info.screen_height) == (4096, 3200)
    assert info.source_device == "A3L-0001"
    assert info.program_xml == "PlayTask.xml"
    assert [p.name for p in info.programs] == ["节目1"]
    assert info.programs[0].duration_ms == 5000
    assert info.area_count == 1
    assert info.widget_counts == {"Image": 1, "Video": 1}

    image_asset, video_asset = info.assets
    assert image_asset.filename == "abc.png"
    assert image_asset.logical_name == "abc.png"
    assert image_asset.md5 == "0b89761067d53ca6cdcfb90d54b866bb"
    assert image_asset.in_package is True
    assert image_asset.location == "节目1/图片1/sample"
    assert video_asset.in_package is False
    assert video_asset.md5 == ""
    assert [a.filename for a in info.missing_assets] == ["missing.mp4"]

    assert info.file_list == [{
        "md5": "0b89761067d53ca6cdcfb90d54b866bb",
        "name": "abc.png",
        "path": "/storage/emulated/0/MagicPlayer/Resource/Image/abc.png",
        "size": "823534",
    }]
    # 素材缺失必须显式提示，不能静默
    assert any("包内不存在" in w for w in info.warnings)


def test_parse_package_missing_file_stage(tmp_path):
    with pytest.raises(pp.ProgramPackageError) as err:
        pp.parse_package(str(tmp_path / "nope.tar.gz"))
    assert err.value.stage == "打开节目包"


def test_parse_package_not_tar_stage(tmp_path):
    fake = tmp_path / "project.tar.gz"
    fake.write_bytes(b"not a tar")
    with pytest.raises(pp.ProgramPackageError) as err:
        pp.parse_package(str(fake))
    assert err.value.stage == "打开节目包"


def test_parse_package_without_xml_stage(tmp_path):
    pkg = _build_package(tmp_path, {"PlayTask/readme.txt": b"hello"})
    with pytest.raises(pp.ProgramPackageError) as err:
        pp.parse_package(str(pkg))
    assert err.value.stage == "定位节目 XML"


def test_parse_package_rejects_path_traversal(tmp_path):
    pkg = tmp_path / "evil.tar.gz"
    payload = tmp_path / "evil.txt"
    payload.write_text("<PlayTask/>", encoding="utf-8")
    with tarfile.open(pkg, "w:gz") as tar:
        tar.add(payload, arcname="../evil.xml")
    with pytest.raises(pp.ProgramPackageError) as err:
        pp.parse_package(str(pkg))
    assert err.value.stage == "解压节目包"
    assert "目录穿越" in err.value.message


def test_describe_package_reports_basic_info(normal_package):
    info = pp.describe_package(str(normal_package), source_device="D16-0002")
    assert info.exists is True
    assert info.size_bytes > 0
    assert len(info.modified_at) == 19
    assert info.source_device == "D16-0002"


def test_find_exported_package_picks_newest_of_model(tmp_path):
    base = tmp_path / "program_export"
    for device_id in ("A3L-0001", "A3L-0002", "D16-0001"):
        target = base / device_id / pp.PROGRAM_ARCHIVE
        target.parent.mkdir(parents=True)
        target.write_bytes(b"x")
        # 让 A3L-0001 时间更早，A3L-0002 更新
        stamp = 1_700_000_000 if device_id == "A3L-0001" else 1_800_000_000
        os.utime(target, (stamp, stamp))

    found = pp.find_exported_package(str(base), "A3L")
    assert found is not None
    assert found.source_device == "A3L-0002"
    assert pp.find_exported_package(str(base), "C16H") is None
    assert pp.find_exported_package(str(tmp_path / "absent"), "A3L") is None


# ---------------------------------------------------------------- Linux 节目包

def _linux_package(tmp_path, *, image_bytes=b"linux-image-bytes", declared_md5=None,
                   include_asset=True, device_model="C08L", boo_name="linux.boo",
                   asset_name=None, extra_members=None):
    image_md5 = hashlib.md5(image_bytes).hexdigest()
    asset_name = asset_name or f"{image_md5}.png"
    boo_text = LINUX_BOO_TEMPLATE.format(
        device_model=device_model, md5=declared_md5 if declared_md5 is not None else image_md5,
        file_name=f"/root/Box/project/{asset_name}")
    members = {boo_name: boo_text.encode("utf-8")}
    if include_asset:
        members[asset_name] = image_bytes
    members.update(extra_members or {})
    return _build_package(tmp_path, members), image_md5, boo_name, asset_name


def test_parse_linux_package_structure_assets_and_device_model(tmp_path):
    pkg, image_md5, boo_name, asset_name = _linux_package(tmp_path)
    info = pp.parse_package(str(pkg), source_device="C08L-00-A0920")

    assert info.source_kind == "package"
    assert info.device_kind == "linux"
    assert info.device_model == "C08L"
    assert info.program_xml == boo_name
    assert (info.screen_width, info.screen_height) == (128, 512)
    assert [p.name for p in info.programs] == ["节目1"]
    assert info.programs[0].duration_ms == 30000
    assert info.programs[0].areas[0].width == 128
    assert info.programs[0].areas[0].height == 512
    assert info.widget_counts == {"Image": 1}

    assert len(info.assets) == 1
    asset = info.assets[0]
    assert asset.logical_name == asset_name
    assert asset.filename == asset_name
    assert asset.md5 == image_md5
    assert asset.declared_md5 == image_md5
    assert asset.size_bytes == len(b"linux-image-bytes")
    assert asset.in_package is True
    assert asset.package_path == asset_name
    assert asset.md5_mismatch is False
    assert info.missing_assets == []
    assert info.warnings == []


def test_detect_device_kind_prefers_device_prefix_then_content(tmp_path):
    assert pp.detect_device_kind("C08L-00-A0920", "android") == "linux"
    assert pp.detect_device_kind("A3L-0001", "linux") == "android"
    assert pp.detect_device_kind("", "linux") == "linux"
    assert pp.detect_device_kind("", "android") == "android"
    assert pp.detect_device_kind("UNKNOWN-0001", "") == ""

    pkg, *_rest = _linux_package(tmp_path)
    info = pp.parse_package(str(pkg))
    assert info.device_kind == "linux"


def test_parse_linux_package_missing_asset_warns_not_fails(tmp_path):
    pkg, image_md5, _boo_name, asset_name = _linux_package(tmp_path, include_asset=False)
    info = pp.parse_package(str(pkg), source_device="C08L-00-A0920")

    assert info.screen_width == 128 and info.screen_height == 512
    assert len(info.assets) == 1
    asset = info.assets[0]
    assert asset.logical_name == asset_name
    assert asset.in_package is False
    assert asset.package_path == ""
    assert asset.md5 == image_md5
    assert [item.filename for item in info.missing_assets] == [asset_name]
    joined = "\n".join(info.warnings)
    assert "包内不存在" in joined
    assert asset_name in joined


def test_parse_linux_package_md5_mismatch_warns_not_fails(tmp_path):
    pkg, image_md5, _boo_name, asset_name = _linux_package(
        tmp_path, declared_md5="0" * 32)
    info = pp.parse_package(str(pkg), source_device="C08L-00-A0920")

    assert len(info.assets) == 1
    asset = info.assets[0]
    assert asset.in_package is True
    assert asset.package_path == asset_name
    assert asset.md5 == image_md5
    assert asset.declared_md5 == "0" * 32
    assert asset.md5_mismatch is True
    joined = "\n".join(info.warnings)
    assert "md5" in joined and "不一致" in joined
    assert asset_name in joined


def test_parse_linux_package_rejects_path_traversal(tmp_path):
    pkg = tmp_path / "evil_linux.tar.gz"
    payload = tmp_path / "evil.boo"
    payload.write_text("<Node Type='HD_Controller_Plugin'/>", encoding="utf-8")
    with tarfile.open(pkg, "w:gz") as tar:
        tar.add(payload, arcname="../evil.boo")
    with pytest.raises(pp.ProgramPackageError) as err:
        pp.parse_package(str(pkg))
    assert err.value.stage == "解压节目包"
    assert "目录穿越" in err.value.message


def test_parse_package_rejects_ambiguous_or_unknown_structure(tmp_path):
    multiple = _build_package(tmp_path, {"a.boo": b"<a/>", "b.boo": b"<b/>"})
    with pytest.raises(pp.ProgramPackageError) as err:
        pp.parse_package(str(multiple))
    assert err.value.stage == "定位节目 XML"
    assert "多个 .boo" in err.value.message

    bad_boo = _build_package(tmp_path, {"bad.boo": b"not xml"})
    with pytest.raises(pp.ProgramPackageError) as err:
        pp.parse_package(str(bad_boo))
    assert err.value.stage == "解析节目 XML"
    assert "bad.boo" in err.value.message

    unknown = _build_package(tmp_path, {"notes/readme.txt": b"hello"})
    with pytest.raises(pp.ProgramPackageError) as err:
        pp.parse_package(str(unknown))
    assert err.value.stage == "定位节目 XML"


def test_parse_package_prefers_playtask_xml_over_linux_boo(tmp_path):
    pkg = _build_package(tmp_path, {
        "PlayTask/PlayTask.xml": PLAYTASK_XML.encode("utf-8"),
        "Resource/FileList.xml": FILELIST_XML.encode("utf-8"),
        "Resource/Image/abc.png": b"\x89PNG" + b"0" * 100,
        "linux.boo": LINUX_BOO_TEMPLATE.format(
            device_model="C08L", md5="0" * 32,
            file_name="/root/Box/project/00000000000000000000000000000000.png").encode("utf-8"),
    })
    info = pp.parse_package(str(pkg))
    assert info.device_kind == "android"
    assert info.program_xml == "PlayTask.xml"
    assert (info.screen_width, info.screen_height) == (4096, 3200)
    assert info.widget_counts == {"Image": 1, "Video": 1}

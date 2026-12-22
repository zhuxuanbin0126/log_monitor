"""HDPlayer .boo 解析 → 中间 PlayTask XML → 协议 JSON（business.boo_program）离线测试。"""

import base64
import hashlib
from pathlib import Path

import pytest

from business import boo_program as boo_mod
from business.boo_program import BooProgramError
from business.protocol_program_service import ProtocolProgramError, ProtocolProgramService

BOO_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<Node Level="1" Type="HD_Controller_Plugin">
  <Attribute Name="Width">2560</Attribute>
  <Attribute Name="Height">1024</Attribute>
  <Attribute Name="__NAME__">A6L-test</Attribute>
  <Node Level="2" Type="HD_OrdinaryScene_Plugin">
    <Attribute Name="FixedDuration">30000</Attribute>
    <Attribute Name="UseSpacifiled">0</Attribute>
    <Attribute Name="__NAME__">节目1</Attribute>
    <Attribute Name="__GUID__">{{prog-1}}</Attribute>
    <Node Level="3" Type="HD_Frame_Plugin">
      <Attribute Name="X">0</Attribute>
      <Attribute Name="Y">0</Attribute>
      <Attribute Name="Width">2560</Attribute>
      <Attribute Name="Height">1024</Attribute>
      <Attribute Name="Alpha">255</Attribute>
      <Attribute Name="__NAME__">图片1</Attribute>
      <Attribute Name="__GUID__">{{area-1}}</Attribute>
      <Node Level="4" Type="{image_plugin}">
        <Attribute Name="DispEffect">0</Attribute>
        <Attribute Name="DispTime">4</Attribute>
        <Attribute Name="HoldTime">50</Attribute>
        <Attribute Name="ClearEffect">255</Attribute>
        <Attribute Name="ClearTime">4</Attribute>
        <Attribute Name="{image_md5_attr}"/>
        <Attribute Name="__NAME__">sample</Attribute>
        <Attribute Name="__GUID__">{{img-1}}</Attribute>
        <List Name="__FileList__" Index="-1">
          <ListItem FileName="{image_origin}" FileKey="Photo"/>
        </List>
      </Node>
    </Node>
  </Node>
  <Node Level="2" Type="HD_OrdinaryScene_Plugin">
    <Attribute Name="FixedDuration">30000</Attribute>
    <Attribute Name="__NAME__">节目2</Attribute>
    <Attribute Name="__GUID__">{{prog-2}}</Attribute>
    <Node Level="3" Type="HD_Frame_Plugin">
      <Attribute Name="X">0</Attribute>
      <Attribute Name="Y">0</Attribute>
      <Attribute Name="Width">2560</Attribute>
      <Attribute Name="Height">1024</Attribute>
      <Attribute Name="Alpha">255</Attribute>
      <Attribute Name="__NAME__">视频1</Attribute>
      <Attribute Name="__GUID__">{{area-2}}</Attribute>
      <Node Level="4" Type="HD_Video_Plugin">
        <Attribute Name="FileMd5">{video_md5}</Attribute>
        <Attribute Name="Volume">77</Attribute>
        <Attribute Name="__NAME__">{video_name}</Attribute>
        <Attribute Name="__GUID__">{{vid-1}}</Attribute>
        <List Name="__FileList__" Index="-1">
          <ListItem FileName="{video_origin}" FileKey="Video"/>
        </List>
      </Node>
    </Node>
  </Node>
</Node>
"""


def _write_boo(tmp_path, **overrides):
    assets = tmp_path / "assets"
    assets.mkdir(exist_ok=True)
    image_bytes = overrides.pop("image_bytes", b"png-content")
    video_bytes = overrides.pop("video_bytes", b"mkv-content")
    image_file = assets / overrides.pop("image_name", "sample.png")
    video_file = assets / overrides.pop("video_name", "clip.mkv")
    image_file.write_bytes(image_bytes)
    video_file.write_bytes(video_bytes)
    image_md5 = hashlib.md5(image_bytes).hexdigest()
    video_md5 = hashlib.md5(video_bytes).hexdigest()
    fields = {
        "image_plugin": "HD_Photo_Plugin",
        "image_origin": image_file.as_posix(),
        "image_md5_attr": "KeepRatio",
        "video_origin": video_file.as_posix(),
        "video_name": video_file.name,
        "video_md5": video_md5,
    }
    fields.update(overrides)
    path = tmp_path / "test.boo"
    path.write_text(BOO_TEMPLATE.format(**fields), encoding="utf-8")
    return path, image_file, video_file, image_md5, video_md5


def test_parse_boo_structure_assets_and_playtask(tmp_path):
    boo_path, image_file, video_file, image_md5, video_md5 = _write_boo(tmp_path)
    program = boo_mod.load_boo(str(boo_path))
    info = program.info

    assert info.source_kind == "boo"
    assert (info.screen_width, info.screen_height) == (2560, 1024)
    assert [p.name for p in info.programs] == ["节目1", "节目2"]
    assert [p.duration_ms for p in info.programs] == [30000, 30000]
    assert info.widget_counts == {"Image": 1, "Video": 1}
    assert info.programs[0].areas[0].x == 0 and info.programs[0].areas[0].width == 2560

    assert [(a.filename, a.md5, a.in_package, a.size_bytes) for a in info.assets] == [
        ("sample.png", image_md5, True, len(b"png-content")),
        ("clip.mkv", video_md5, True, len(b"mkv-content")),
    ]
    assert Path(info.assets[0].local_path) == image_file
    assert Path(info.assets[1].local_path) == video_file

    play_task = program.play_task
    assert play_task["name"] == "A6L-test"
    assert play_task["screenSize"] == {"width": 2560, "height": 1024}
    assert [p["name"] for p in play_task["programs"]] == ["节目1", "节目2"]
    assert play_task["programs"][0]["playControl"]["duration"] == 30000
    image = play_task["programs"][0]["areas"][0]["widgets"][0]
    assert image["type"] == "Image"
    assert image["content"]["image"] == "sample.png"
    assert image["content"]["effect"]["displayTime"] == 50
    video = play_task["programs"][1]["areas"][0]["widgets"][0]
    assert video["type"] == "Video"
    assert video["content"]["video"] == "clip.mkv"
    assert video["content"]["volume"] == 77
    # Video 无 DispEffect：走默认特效（displayTime 兜底 5000）
    assert video["content"]["effect"]["displayTime"] == 5000

    assert [(f["fileType"], f["name"], f["md5"], f["size"]) for f in play_task["files"]] == [
        ("Image", "sample.png", image_md5, len(b"png-content")),
        ("Video", "clip.mkv", video_md5, len(b"mkv-content")),
    ]
    assert play_task["files"][0]["path"] == (
        f"/storage/emulated/0/MagicPlayer/Resource/Image/{image_md5}.png")
    assert play_task["files"][1]["path"] == (
        f"/storage/emulated/0/MagicPlayer/Resource/Video/{video_md5}.mkv")

    parsed = boo_mod.parse_boo_package(str(boo_path))
    assert parsed.source_kind == "boo"
    assert parsed.warnings == []


def test_boo_missing_asset_reported_and_blocked(tmp_path):
    missing = tmp_path / "not_here" / "gone.png"
    boo_path, *_rest = _write_boo(tmp_path, image_origin=missing.as_posix())

    info = boo_mod.parse_boo_package(str(boo_path))
    assert info.assets[0].filename == "gone.png"
    assert info.assets[0].in_package is False
    assert info.assets[0].md5 == ""
    joined = "\n".join(info.warnings)
    assert "本地不存在" in joined
    assert missing.as_posix() in joined

    with pytest.raises(ProtocolProgramError) as err:
        ProtocolProgramService.prepare_boo(str(boo_path))
    assert err.value.stage == "校验素材"
    assert "gone.png" in err.value.message
    assert missing.as_posix() in err.value.message


def test_boo_declared_md5_mismatch_blocked(tmp_path):
    boo_path, *_rest = _write_boo(tmp_path, video_md5="0" * 32)
    with pytest.raises(ProtocolProgramError) as err:
        ProtocolProgramService.prepare_boo(str(boo_path))
    assert err.value.stage == "校验素材"
    assert "md5" in err.value.message
    assert "clip.mkv" in err.value.message


def test_boo_prepare_builds_upload_files_from_original_paths(tmp_path):
    boo_path, image_file, video_file, image_md5, video_md5 = _write_boo(tmp_path)
    prepared = ProtocolProgramService.prepare_boo(str(boo_path))
    try:
        assert prepared.info.source_kind == "boo"
        assert prepared.temp_dir == ""
        assert [(f.name, f.md5, f.size, f.file_type) for f in prepared.files] == [
            ("sample.png", image_md5, len(b"png-content"), "Image"),
            ("clip.mkv", video_md5, len(b"mkv-content"), "Video"),
        ]
        assert Path(prepared.files[0].local_path) == image_file
        assert Path(prepared.files[1].local_path) == video_file
    finally:
        # boo 路径不复制素材，无临时目录需要清理
        assert prepared.temp_dir == ""


def test_boo_text_clock_effect_and_play_control_mapping(tmp_path):
    asset = tmp_path / "bg.png"
    asset.write_bytes(b"bg")
    text = base64.b64encode("你好".encode("utf-8")).decode("ascii")
    boo = f"""<?xml version="1.0" encoding="UTF-8"?>
<Node Level="1" Type="HD_Controller_Plugin">
  <Attribute Name="Width">1920</Attribute><Attribute Name="Height">1080</Attribute>
  <Node Level="2" Type="HD_OrdinaryScene_Plugin">
    <Attribute Name="FixedDuration">10000</Attribute>
    <Attribute Name="UseSpacifiled">1</Attribute>
    <Attribute Name="Monday">1</Attribute><Attribute Name="Friday">1</Attribute>
    <Attribute Name="SpaceStartTime">08:00:00</Attribute><Attribute Name="SpaceStopTime">18:30:00</Attribute>
    <Attribute Name="__NAME__">文本节目</Attribute><Attribute Name="__GUID__">{{p}}</Attribute>
    <Node Level="3" Type="HD_Frame_Plugin">
      <Attribute Name="X">10</Attribute><Attribute Name="Y">20</Attribute>
      <Attribute Name="Width">300</Attribute><Attribute Name="Height">100</Attribute>
      <Attribute Name="Alpha">128</Attribute><Attribute Name="AreaRotation">90</Attribute>
      <Attribute Name="__NAME__">文本区</Attribute><Attribute Name="__GUID__">{{a}}</Attribute>
      <Node Level="4" Type="HD_SingleLineText_Plugin">
        <Attribute Name="PlayText">{text}</Attribute>
        <Attribute Name="TextColor">#ff0000</Attribute>
        <Attribute Name="TextFontName">sans</Attribute>
        <Attribute Name="TextFontSize">48</Attribute>
        <Attribute Name="ContentHAlign">2</Attribute>
        <Attribute Name="ColorfulTextEnable">1</Attribute>
        <Attribute Name="ColorfulTextIndex">3</Attribute>
        <Attribute Name="ColorfulTextSpeed">2</Attribute>
        <Attribute Name="DispEffect">26</Attribute>
        <Attribute Name="DispTime">100</Attribute>
        <Attribute Name="Speed">7</Attribute>
        <Attribute Name="HoldTime">200</Attribute>
        <Attribute Name="ClearEffect">255</Attribute>
        <Attribute Name="ClearTime">30</Attribute>
        <Attribute Name="__NAME__">跑马灯</Attribute><Attribute Name="__GUID__">{{w}}</Attribute>
        <List Name="__FileList__" Index="-1">
          <ListItem FileName="{asset.as_posix()}" FileKey="Text"/>
        </List>
      </Node>
    </Node>
  </Node>
</Node>"""
    path = tmp_path / "text.boo"
    path.write_text(boo, encoding="utf-8")
    program = boo_mod.load_boo(str(path))
    task = program.play_task
    prog = task["programs"][0]
    assert prog["playControl"]["duration"] == 10000
    assert prog["playControl"]["weekRanges"] == [{"daysOfWeek": ["Mon", "Fri"]}]
    assert prog["playControl"]["timeRanges"] == [{"startTime": "08:00:00", "endTime": "18:30:00"}]
    area = prog["areas"][0]
    assert area["rotation"] == 90 and area["alpha"] == pytest.approx(128 / 255, abs=1e-5)
    widget = area["widgets"][0]
    assert widget["type"] == "Text"
    content = widget["content"]
    assert content["content"] == "你好"
    assert content["alignment"] == "center|center"
    assert content["fontStyle"] == {"fontName": "sans", "fontSize": 48, "color": "#FFFF0000"}
    assert content["dazzleStyle"] == 3 and content["dazzleSpeed"] == 2
    assert content["files"] == ["bg.png"]
    assert content["effect"] == {
        "effectType": 101, "effectTime": 100, "exitEffectType": 255, "exitEffectTime": 30,
        "displayTime": 200, "speed": 7, "inSpeed": 7, "outSpeed": 7,
        "endToEnd": True, "speedType": 2,
    }
    assert task["files"][0]["name"] == "bg.png"
    assert task["files"][0]["md5"] == hashlib.md5(b"bg").hexdigest()


def test_boo_unknown_widget_blocked(tmp_path):
    boo_path, *_rest = _write_boo(tmp_path, image_plugin="HD_FancyWidget_Plugin")
    program = boo_mod.load_boo(str(boo_path))
    assert "HD_FancyWidget_Plugin" in program.unknown_widgets
    assert any("暂不支持的 boo 控件类型" in w for w in program.info.warnings)
    with pytest.raises(ProtocolProgramError) as err:
        ProtocolProgramService.prepare_boo(str(boo_path))
    assert err.value.stage == "转换节目"
    assert "HD_FancyWidget_Plugin" in err.value.message


def test_boo_image_without_file_list_blocked(tmp_path):
    boo = """<?xml version="1.0" encoding="UTF-8"?>
<Node Level="1" Type="HD_Controller_Plugin">
  <Attribute Name="Width">100</Attribute><Attribute Name="Height">100</Attribute>
  <Node Level="2" Type="HD_OrdinaryScene_Plugin">
    <Attribute Name="__NAME__">节目1</Attribute><Attribute Name="__GUID__">{p}</Attribute>
    <Node Level="3" Type="HD_Frame_Plugin">
      <Attribute Name="Width">100</Attribute><Attribute Name="Height">100</Attribute>
      <Attribute Name="__NAME__">区域1</Attribute><Attribute Name="__GUID__">{a}</Attribute>
      <Node Level="4" Type="HD_Photo_Plugin">
        <Attribute Name="__NAME__">空图片</Attribute><Attribute Name="__GUID__">{w}</Attribute>
        <List Name="__FileList__" Index="-1"/>
      </Node>
    </Node>
  </Node>
</Node>"""
    path = tmp_path / "empty_image.boo"
    path.write_text(boo, encoding="utf-8")
    with pytest.raises(ProtocolProgramError) as err:
        ProtocolProgramService.prepare_boo(str(path))
    assert err.value.stage == "转换节目"
    assert "空图片" in err.value.message or "图片控件" in err.value.message


def test_boo_invalid_xml_and_missing_file_stages(tmp_path):
    bad = tmp_path / "bad.boo"
    bad.write_text("<Node", encoding="utf-8")
    with pytest.raises(BooProgramError) as err:
        boo_mod.load_boo(str(bad))
    assert err.value.stage == "解析 boo 文件"

    with pytest.raises(BooProgramError) as err:
        boo_mod.load_boo(str(tmp_path / "nope.boo"))
    assert err.value.stage == "打开 boo 文件"

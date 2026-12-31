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
    # 参考实现 Photo UpdateJsonNode：静止特效（DispEffect=0）经 SetLcdToLedEffect 后
    # displayTime=HoldTime*100=5000，speedType=1（非旧占位值 50）
    assert image["content"]["effect"]["displayTime"] == 5000
    assert image["content"]["effect"]["speedType"] == 1
    video = play_task["programs"][1]["areas"][0]["widgets"][0]
    assert video["type"] == "Video"
    assert video["content"]["video"] == "clip.mkv"
    assert video["content"]["volume"] == 77
    # 参考实现 Video 内容不含 effect 字段（协议 §4.2 亦无 effect）
    assert "effect" not in video["content"]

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
    assert content["dazzleStyle"] == 3 and content["dazzleSpeed"] == 1
    assert content["files"] == ["bg.png"]
    # 参考实现 TextEffect UpdateJsonNode：连续移动仅下发 effectType/endToEnd/fastEnter/
    # moveByFrame/speed（合成 fixture 无 SpeedTimeIndex，reverse_speed(0)=0）
    assert content["effect"] == {
        "effectType": 101, "endToEnd": False, "fastEnter": False,
        "moveByFrame": True, "speed": 0,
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


def _boo_widget_boo(widgets_xml: str) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<Node Level="1" Type="HD_Controller_Plugin">
  <Attribute Name="Width">1024</Attribute><Attribute Name="Height">192</Attribute>
  <Attribute Name="NewSpecialEffect">close</Attribute>
  <Node Level="2" Type="HD_OrdinaryScene_Plugin">
    <Attribute Name="__NAME__">节目1</Attribute><Attribute Name="__GUID__">{{p}}</Attribute>
    <Node Level="3" Type="HD_Frame_Plugin">
      <Attribute Name="Width">512</Attribute><Attribute Name="Height">192</Attribute>
      <Attribute Name="__NAME__">区域1</Attribute><Attribute Name="__GUID__">{{a}}</Attribute>
      {widgets_xml}
    </Node>
  </Node>
</Node>"""


def test_boo_h8_plugins_clock_calendar_timer_weather_animation_mapping(tmp_path):
    """H8.boo 里 H8 插件（数字钟/农历/计时/天气/动画字/电子表/传感器/霓虹/二维码/
    HTML/HDMI IN/动态数据）按参考 UpdateJsonNode 映射且忽略制作机预览 FileList。"""
    widgets = """
      <Node Level="4" Type="HD_Clock_Plugin">
        <Attribute Name="__NAME__">时钟</Attribute><Attribute Name="__GUID__">{c}</Attribute>
        <Attribute Name="ClockType">1</Attribute>
        <Attribute Name="Digital_TopTexy_d">1</Attribute><Attribute Name="DigitalTopText">LED</Attribute>
        <Attribute Name="DigitalTimeFName">宋体</Attribute><Attribute Name="DigitalTopTextFSize">24</Attribute>
        <Attribute Name="DigitalTopTextColor">255</Attribute><Attribute Name="DigitalDateColor">16711680</Attribute>
        <Attribute Name="DigitalTimeColor">255</Attribute><Attribute Name="DigitalWeekColor">65280</Attribute>
        <Attribute Name="DigitalLunarColor">65535</Attribute>
        <Attribute Name="Digital_Week_d">1</Attribute><Attribute Name="Digital_Date_d">1</Attribute>
        <Attribute Name="Digital_Time_d">1</Attribute><Attribute Name="Digital_Lunar_d">1</Attribute>
        <Attribute Name="DigitalWeekformat">0</Attribute><Attribute Name="LcdTimeZone">Asia/Shanghai</Attribute>
        <Attribute Name="TimeAdjust">00A00B00</Attribute>
        <List Name="__FileList__"><ListItem FileName="C:/miss/preview.png" FileKey="_timeNumber"/></List>
      </Node>
      <Node Level="4" Type="HD_Time_Plugin">
        <Attribute Name="__NAME__">计时</Attribute><Attribute Name="__GUID__">{t}</Attribute>
        <Attribute Name="TimeType">0</Attribute><Attribute Name="TargetTime">2025/04/22 00:10:00</Attribute>
        <Attribute Name="Year">1</Attribute><Attribute Name="Day">1</Attribute><Attribute Name="Hour">1</Attribute>
        <Attribute Name="Minute">1</Attribute><Attribute Name="SetSecond">1</Attribute>
        <Attribute Name="TopText">距离**</Attribute><Attribute Name="TimeText_f_name">宋体</Attribute>
        <Attribute Name="TimeText_f_size">16</Attribute><Attribute Name="TimeTextColor">39423</Attribute>
        <List Name="__FileList__"><ListItem FileName="C:/miss/toptext.png" FileKey="toptext"/></List>
      </Node>
      <Node Level="4" Type="HD_Weather_Plugin">
        <Attribute Name="__NAME__">天气</Attribute><Attribute Name="__GUID__">{w}</Attribute>
        <Attribute Name="isNewVersion">1</Attribute><Attribute Name="DisplayStyle">0</Attribute>
        <Attribute Name="ChooseCity">1</Attribute><Attribute Name="ChooseTemperature">1</Attribute>
        <Attribute Name="CityFontName">宋体</Attribute><Attribute Name="CityFontColour">1968840</Attribute>
        <Attribute Name="CityFontSize">16</Attribute><Attribute Name="AreaID">CH101010100</Attribute>
        <Attribute Name="CustomAreaNam">北京</Attribute><Attribute Name="HoldTime">50</Attribute>
        <Attribute Name="LateralIntervalSpace">2</Attribute><Attribute Name="IntervalSpace">2</Attribute>
        <List Name="__FileList__"><ListItem FileName="C:/miss/a.png" FileKey="newCity"/></List>
      </Node>
      <Node Level="4" Type="HD_CALENDAR_Plugin">
        <Attribute Name="__NAME__">农历</Attribute><Attribute Name="__GUID__">{cal}</Attribute>
        <Attribute Name="Digital_TopText_d">0</Attribute><Attribute Name="DigitalTopTextFName">宋体</Attribute>
        <Attribute Name="DigitalTopTextFSize">16</Attribute><Attribute Name="DigitalTopTextColor">255</Attribute>
        <Attribute Name="Digital_ChineseEra_d">1</Attribute><Attribute Name="Digital_Lunar_d">1</Attribute>
        <Attribute Name="Digital_SolarTerms_d">1</Attribute><Attribute Name="Digital_Festival_d">1</Attribute>
        <List Name="ChineseFestivalV1"><ListItem date="7-7" festival="七夕节"/></List>
        <List Name="GregorianFestivalV1"><ListItem date="6-1" festival="儿童节"/></List>
        <List Name="__FileList__"><ListItem FileName="C:/miss/c.png" FileKey="_toptext"/></List>
      </Node>
      <Node Level="4" Type="HD_animationText_Plugin">
        <Attribute Name="__NAME__">动画字</Attribute><Attribute Name="__GUID__">{an}</Attribute>
        <Attribute Name="Text">动画字</Attribute>
        <Attribute Name="HtmlString">&lt;span style="font-family:'微软雅黑'; font-size:78pt;"&gt;动画字&lt;/span&gt;</Attribute>
        <Attribute Name="EffectType">1</Attribute><Attribute Name="ContinueStyle">0</Attribute>
        <Attribute Name="AnimationSpeed">5</Attribute><Attribute Name="HoldTime">50</Attribute>
        <Attribute Name="CheckNeonBg">1</Attribute>
        <Attribute Name="NeonEffect">6</Attribute><Attribute Name="CheckDazzle">1</Attribute>
        <Attribute Name="ColorGradient">0</Attribute><Attribute Name="CheckColorGradient">1</Attribute>
        <List Name="TextWidth">
          <ListItem text_width="300"/><ListItem text_width="300"/><ListItem text_width="300"/>
        </List>
        <List Name="TextAttribute">
          <ListItem Color="0" fontSize="78" fontName="微软雅黑" bold="0" italic="0" underline="0"/>
        </List>
        <List Name="__FileList__"><ListItem FileName="C:/miss/PathData.bin" FileKey="PathData"/></List>
      </Node>
      <Node Level="4" Type="HD_EWatch_Plugin">
        <Attribute Name="__NAME__">电子表</Attribute><Attribute Name="__GUID__">{e}</Attribute>
        <Attribute Name="NewVersio">1</Attribute><Attribute Name="ShowSecond">1</Attribute>
        <Attribute Name="ShowMillisecond">1</Attribute><Attribute Name="TimeTextSize">16</Attribute>
        <Attribute Name="TimeTextColor">16777215</Attribute><Attribute Name="TimeStrokeColor">13421772</Attribute>
        <Attribute Name="DateWithTimeInterval">11</Attribute><Attribute Name="BaseColor">0</Attribute>
        <Attribute Name="Padding">10</Attribute><Attribute Name="Alignment">132</Attribute>
      </Node>
      <Node Level="4" Type="HD_Sensor_Plugin">
        <Attribute Name="__NAME__">传感器</Attribute><Attribute Name="__GUID__">{s}</Attribute>
        <Attribute Name="DispEffect">0</Attribute><Attribute Name="ClearEffect">0</Attribute>
        <Attribute Name="DispTime">4</Attribute><Attribute Name="ClearTime">4</Attribute>
        <Attribute Name="HoldTime">50</Attribute>
        <Attribute Name="TopTextFontName">SimSun</Attribute><Attribute Name="SensorFontName">SimSun</Attribute>
        <Attribute Name="TopTextColor">255</Attribute><Attribute Name="SensorColor">255</Attribute>
        <List Name="__FileList__"><ListItem FileName="C:/miss/s.png" FileKey="topText"/></List>
      </Node>
      <Node Level="4" Type="HD_Neon_Plugin">
        <Attribute Name="__NAME__">霓虹</Attribute><Attribute Name="__GUID__">{n}</Attribute>
        <Attribute Name="Effect">4</Attribute><Attribute Name="StayTime">10</Attribute>
      </Node>
      <Node Level="4" Type="HD_QRCODE_Plugin">
        <Attribute Name="__NAME__">二维码</Attribute><Attribute Name="__GUID__">{q}</Attribute>
        <Attribute Name="Text">https://www.huidu.cn</Attribute><Attribute Name="Color">0</Attribute>
        <Attribute Name="BackgroundColor">16777215</Attribute><Attribute Name="Level">2</Attribute>
        <List Name="__FileList__"><ListItem FileName="C:/miss/qr.png" FileKey="QRCode"/></List>
      </Node>
      <Node Level="4" Type="HD_Web_Plugin">
        <Attribute Name="__NAME__">HTML</Attribute><Attribute Name="__GUID__">{h}</Attribute>
        <Attribute Name="WebUrl">https://www.baidu.com/</Attribute>
        <Attribute Name="RefreshTime">150</Attribute><Attribute Name="TimedRefresh">0</Attribute>
        <Attribute Name="HoldTime">300</Attribute><Attribute Name="scale">0</Attribute>
      </Node>
      <Node Level="4" Type="HD_HDMI_IN_Plugin">
        <Attribute Name="__NAME__">HDMI</Attribute><Attribute Name="__GUID__">{hd}</Attribute>
        <Attribute Name="HoldTime">100</Attribute><Attribute Name="NoSignalDisplay">0</Attribute>
      </Node>
      <Node Level="4" Type="HD_DynamicData_Plugin">
        <Attribute Name="__NAME__">动态数据</Attribute><Attribute Name="__GUID__">{d}</Attribute>
        <Attribute Name="ContentAlign">128</Attribute><Attribute Name="TransBgColor">1</Attribute>
        <Attribute Name="Html">aHRtbA==</Attribute><Attribute Name="DataSource">3239557654</Attribute>
        <Attribute Name="DispEffect">0</Attribute><Attribute Name="ClearEffect">0</Attribute>
        <Attribute Name="DispTime">4</Attribute><Attribute Name="HoldTime">50</Attribute>
        <List Name="__FileList__"><ListItem FileName="C:/miss/image.png" FileKey="DynamicData"/></List>
      </Node>
    """
    path = tmp_path / "h8_plugins.boo"
    path.write_text(_boo_widget_boo(widgets), encoding="utf-8")
    boo = boo_mod.load_boo(str(path))
    assert not boo.unknown_widgets
    assert not boo.missing_assets
    assert boo.info.widget_counts == {
        "Clock": 2, "Timer": 1, "Weather": 1, "AnimationText": 1,
        "EWatch": 1, "Sensor": 1, "Neon": 1, "QrCode": 1, "Html": 1,
        "HdmiIn": 1, "DynamicData": 1,
    }
    by_name = {w["name"]: w for a in boo.play_task["programs"][0]["areas"]
               for w in a["widgets"]}
    clock = by_name["时钟"]["content"]
    assert clock["clockType"] == 0 and clock["fixedText"] == "LED"
    assert clock["show"] == ["week", "date", "time", "lunar"]
    assert clock["textSize"] == 32 and clock["timeColor"] == "#ff0000"
    assert clock["format"]["timeFormat"] == "HH:mm:ss"
    assert clock["timeAdjust"] == 0 and clock["timeZone"] == "Asia/Shanghai"
    timer = by_name["计时"]["content"]
    assert timer["targetTime"] == 600000 and timer["mode"] == 2
    assert timer["format"] == "{yy}年{dd}天{HH}时{mm}分{ss}秒"
    weather = by_name["天气"]["content"]
    assert weather["style"] == 0 and weather["multiLine"] is True
    assert "city" in weather["show"] and "tmpRange" in weather["show"]
    assert weather["itemStyles"]["city"]["color"] == "#c80a1e"
    assert weather["effect"]["displayTime"] == 5000
    calendar = by_name["农历"]["content"]
    assert calendar["calendar"] == 0
    assert calendar["show"] == ["ChineseEra", "lunar", "SolarTerms", "Holiday"]
    assert calendar["holidays"] == [
        {"calendar": 2, "month": "7", "dayOfMonth": "7", "name": "七夕节"},
        {"calendar": 0, "month": "6", "dayOfMonth": "1", "name": "儿童节"},
    ]
    animation = by_name["动画字"]["content"]
    assert animation["pages"] == ["动", "画", "字"]
    assert animation["fontStyle"]["fontName"] == "微软雅黑"
    assert animation["fontStyle"]["fontSize"] == 104
    assert animation["neonStyle"] == 5 and animation["holdTime"] == 5000
    ewatch = by_name["电子表"]["content"]
    assert ewatch["components"][0]["format"] == 2
    assert ewatch["spacing"] == 13 and ewatch["alignment"] == "center"
    assert by_name["传感器"]["content"]["type"] == -1
    assert by_name["霓虹"]["content"] == {"neonStyle": 3, "duration": 10000}
    qrcode = by_name["二维码"]["content"]
    assert qrcode == {"content": "https://www.huidu.cn", "color": "#000000",
                      "bgColor": "#ffffff", "ecl": "Q"}
    html = by_name["HTML"]["content"]
    assert html["url"] == "https://www.baidu.com/"
    assert html["refreshInterval"] == 15000 and html["duration"] == 30000
    assert by_name["HDMI"]["content"] == {"duration": 10000, "channel": 0}
    dynamic = by_name["动态数据"]["content"]
    assert dynamic["source"] == "3239557654"
    assert dynamic["alignment"] == "middle" and dynamic["expressionGroups"] == []
    assert dynamic["effect"]["displayTime"] == 5000


def test_boo_office_uses_actual_md5_and_dynamic_html_plain_text(tmp_path):
    """参考 Table 上传实际内容 md5（忽略 boo 旧声明 md5）；dynamic showText 回填纯文本。"""
    table = tmp_path / "table.png"
    table.write_bytes(b"real-table-content")
    real_md5 = hashlib.md5(b"real-table-content").hexdigest()
    widgets = f"""
      <Node Level="4" Type="HD_TABLE_Plugin">
        <Attribute Name="__NAME__">表格</Attribute><Attribute Name="__GUID__">{{tb}}</Attribute>
        <Attribute Name="DispEffect">0</Attribute><Attribute Name="ClearEffect">0</Attribute>
        <Attribute Name="DispTime">4</Attribute><Attribute Name="ClearTime">4</Attribute>
        <Attribute Name="HoldTime">50</Attribute><Attribute Name="SpeedTimeIndex">4</Attribute>
        <List Name="__FileList__">
          <ListItem FileName="{table.as_posix()}" FileKey="Table" MD5="6d5bc3e856d1142c79c01884af09fd2d"/>
        </List>
      </Node>
      <Node Level="4" Type="HD_Text_Plugin">
        <Attribute Name="__NAME__">文本</Attribute><Attribute Name="__GUID__">{{tx}}</Attribute>
        <Attribute Name="PlayText">{base64.b64encode("参考文本".encode()).decode()}</Attribute>
        <Attribute Name="DispEffect">0</Attribute><Attribute Name="ClearEffect">0</Attribute>
        <Attribute Name="DispTime">4</Attribute><Attribute Name="ClearTime">4</Attribute>
        <Attribute Name="HoldTime">50</Attribute>
      </Node>
    """
    path = tmp_path / "office.boo"
    path.write_text(_boo_widget_boo(widgets), encoding="utf-8")
    boo = boo_mod.load_boo(str(path))
    assert not boo.md5_mismatches and not boo.missing_assets
    widgets = boo.play_task["programs"][0]["areas"][0]["widgets"]
    office = next(w for w in widgets if w["type"] == "Office")
    assert office["content"]["files"] == [f"{real_md5}.png"]
    assert office["content"]["interval"] == 5000
    assert office["content"]["effect"]["displayTime"] == 5000
    text = next(w for w in widgets if w["type"] == "Text")
    assert text["content"]["content"] == "参考文本"
    assert text["content"]["files"] == []

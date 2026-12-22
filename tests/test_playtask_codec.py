"""PlayTask XML → 协议 JSON 转换（business/playtask_codec.py）离线单测。"""

import pytest

from business.playtask_codec import build_files, build_playtask, file_type_of

XML = """<?xml version="1.0" encoding="UTF-8"?><PlayTask>
  <boolean name="mEnableStretch" value="false"/>
  <int name="mHeight" value="2304"/>
  <String name="mName" value="测试屏"/>
  <int name="mRotation" value="90"/>
  <long name="mTimeStamp" value="0"/>
  <String name="mUuid" value="{task-uuid}"/>
  <String name="mVersion" value="12345"/>
  <int name="mWidth" value="4096"/>
  <List name="children">
    <Program>
      <boolean name="mBGMLoop" value="true"/>
      <int name="mBGMVolume" value="-1"/>
      <int name="mBackgroundColor" value="0"/>
      <int name="mDuration" value="5000"/>
      <int name="mFixedDuration" value="0"/>
      <String name="mName" value="节目1"/>
      <boolean name="mOnlyFaceDetect" value="false"/>
      <int name="mPlayCount" value="1"/>
      <int name="mPlayCountPerDay" value="0"/>
      <String name="mThumbnailPath" value="/storage/emulated/0/MagicPlayer/Resource/Image/thumb-md5.png"/>
      <String name="mUuid" value="{prog-uuid}"/>
      <int name="mVersion" value="0"/>
      <List name="children">
        <Area>
          <float name="mAlpha" value="1.0"/>
          <int name="mBackgroundColor" value="0"/>
          <boolean name="mCarousel" value="true"/>
          <int name="mCornerRadius" value="0"/>
          <int name="mHeight" value="2304"/>
          <boolean name="mMotion" value="false"/>
          <String name="mName" value="区域1"/>
          <int name="mRotation" value="0"/>
          <int name="mStrokeColor" value="0"/>
          <int name="mStrokeWidth" value="0"/>
          <String name="mUuid" value="{area-uuid}"/>
          <int name="mWidth" value="4096"/>
          <int name="mX" value="0"/>
          <int name="mY" value="0"/>
          <List name="children">
            <Image>
              <Effect name="mEffect">
                <int name="mDisplayTime" value="5000"/>
                <int name="mEffectType" value="1"/>
                <int name="mEnterTime" value="200"/>
                <int name="mExitEffect" value="255"/>
                <int name="mExitTime" value="0"/>
                <int name="mSpeed" value="3"/>
                <int name="mInSpeed" value="5"/>
                <int name="mOutSpeed" value="5"/>
                <boolean name="mEndToEnd" value="false"/>
                <int name="mSpeedType" value="2"/>
              </Effect>
              <String name="mImagePath" value="/storage/emulated/0/MagicPlayer/Resource/Image/img-md5.png"/>
              <boolean name="mKeepAspectRatio" value="true"/>
              <int name="mDuration" value="5000"/>
              <int name="mSrcRowCount" value="0"/>
              <String name="mName" value="图片控件"/>
              <String name="mUuid" value="{img-uuid}"/>
              <List name="children"/>
            </Image>
            <Video>
              <String name="mVideoPath" value="/storage/emulated/0/MagicPlayer/Resource/Video/vid-md5.mp4"/>
              <boolean name="mKeepAspectRatio" value="false"/>
              <int name="mDuration" value="12000"/>
              <int name="mSrcRowCount" value="1"/>
              <int name="mVolume" value="80"/>
              <String name="mName" value="视频控件"/>
              <String name="mUuid" value="{vid-uuid}"/>
              <List name="children"/>
            </Video>
            <Text>
              <String name="mText" value="hello"/>
              <String name="mAlignment" value="center"/>
              <String name="mFontName" value="sans"/>
              <int name="mFontSize" value="32"/>
              <int name="mFontColor" value="4294967295"/>
              <int name="mDuration" value="5000"/>
              <String name="mName" value="文本控件"/>
              <String name="mUuid" value="{txt-uuid}"/>
              <List name="children"/>
            </Text>
          </List>
        </Area>
      </List>
    </Program>
  </List>
</PlayTask>
"""


def _file_infos():
    return [
        {"md5": "thumb-md5", "name": "thumb.png",
         "path": "/storage/emulated/0/MagicPlayer/Resource/Image/thumb-md5.png", "size": "10"},
        {"md5": "img-md5", "name": "logical-image.png",
         "path": "/storage/emulated/0/MagicPlayer/Resource/Image/img-md5.png", "size": "20"},
        {"md5": "vid-md5", "name": "logical-video.mp4",
         "path": "/storage/emulated/0/MagicPlayer/Resource/Video/vid-md5.mp4", "size": "30"},
    ]


def test_build_playtask_maps_structure_and_assets():
    result = build_playtask(XML, _file_infos())
    pt = result.playtask

    assert result.unknown_widgets == []
    assert result.missing_assets == []
    assert pt["name"] == "测试屏"
    assert pt["uuid"] == "{task-uuid}"
    assert pt["version"] == "12345"
    assert pt["screenSize"] == {"width": 4096, "height": 2304}
    assert pt["displayOptions"] == {"rotation": 90, "enableStretch": False}
    assert [p["name"] for p in pt["programs"]] == ["节目1"]

    program = pt["programs"][0]
    assert program["uuid"] == "{prog-uuid}"
    assert program["duration"] == 5000
    assert program["background"] == "#00000000"
    assert program["music"] == {"loop": True}
    assert program["playControl"]["playCount"] == 1
    assert program["thumbnailFile"] == "thumb.png"

    area = program["areas"][0]
    assert area["frame"] == {"x": 0, "y": 0, "width": 4096, "height": 2304}
    assert area["alpha"] == 1.0
    assert area["border"] == {"strokeWidth": 0, "strokeColor": "#00000000", "cornerRadius": 0}
    widgets = area["widgets"]
    assert [w["type"] for w in widgets] == ["Image", "Video", "Text"]

    image = widgets[0]["content"]
    assert image["image"] == "logical-image.png"  # 按设备全路径反查 FileList 的逻辑名
    assert image["keepAspectRatio"] is True
    assert image["duration"] == 5000
    assert image["effect"]["effectType"] == 1
    assert image["effect"]["effectTime"] == 200
    assert image["effect"]["speedType"] == 2

    video = widgets[1]["content"]
    assert video["video"] == "logical-video.mp4"
    assert video["duration"] == 12000
    assert video["volume"] == 80
    # Video 缺 Effect 时补默认特效（displayTime 取 duration）
    assert video["effect"]["displayTime"] == 12000
    assert video["effect"]["exitEffectType"] == 255

    text = widgets[2]["content"]
    assert text["content"] == "hello"
    assert text["fontStyle"]["fontSize"] == 32
    assert text["fontStyle"]["color"] == "#FFFFFFFF"

    assert [(f["fileType"], f["name"], f["md5"], f["size"]) for f in pt["files"]] == [
        ("Image", "thumb.png", "thumb-md5", 10),
        ("Image", "logical-image.png", "img-md5", 20),
        ("Video", "logical-video.mp4", "vid-md5", 30),
    ]


def test_build_playtask_reports_missing_asset_and_unknown_widget():
    xml = XML.replace(
        "/storage/emulated/0/MagicPlayer/Resource/Image/img-md5.png",
        "/storage/emulated/0/MagicPlayer/Resource/Image/not-in-list.png",
    ).replace("<Text>", "<FancyWidget>").replace("</Text>", "</FancyWidget>")
    result = build_playtask(xml, _file_infos())

    assert result.missing_assets == ["/storage/emulated/0/MagicPlayer/Resource/Image/not-in-list.png"]
    assert result.unknown_widgets == ["FancyWidget"]
    assert any("not-in-list.png" in w for w in result.warnings)
    assert result.playtask["programs"][0]["areas"][0]["widgets"][0]["content"]["image"] == "not-in-list.png"


def test_build_playtask_passthrough_and_fit():
    xml = """<PlayTask><int name="mWidth" value="10"/><int name="mHeight" value="10"/>
    <List name="children"><Program><String name="mName" value="P"/><List name="children">
    <Area><String name="mName" value="A"/><List name="children">
      <Image><String name="mName" value="I"/>
        <String name="mImagePath" value="/x/Resource/Image/a.png"/>
        <String name="mFit" value="102"/><int name="mDuration" value="3000"/></Image>
      <Timer><String name="mName" value="T"/><int name="mRawField" value="7"/></Timer>
    </List></Area></List></Program></List></PlayTask>"""
    infos = [{"md5": "a", "name": "a.png", "path": "/x/Resource/Image/a.png", "size": "1"}]
    result = build_playtask(xml, infos)
    widgets = result.playtask["programs"][0]["areas"][0]["widgets"]
    assert widgets[0]["content"]["fit"] == "stretch"
    assert widgets[0]["content"]["effect"]["displayTime"] == 3000
    assert widgets[1]["content"]["mRawField"] == "7"
    assert any("Timer" in w and "透传" in w for w in result.warnings)


def test_build_playtask_rejects_invalid_xml_and_wrong_root():
    with pytest.raises(ValueError):
        build_playtask("<PlayTask>", [])
    with pytest.raises(ValueError):
        build_playtask("<Other/>", [])


def _image_xml(image_path, extra=""):
    return f"""<PlayTask><int name="mWidth" value="10"/><int name="mHeight" value="10"/>
    <List name="children"><Program><String name="mName" value="P"/><List name="children">
    <Area><String name="mName" value="A"/><List name="children">
      <Image><String name="mName" value="I"/>
        <String name="mImagePath" value="{image_path}"/>{extra}</Image>
    </List></Area></List></Program></List></PlayTask>"""


def test_build_playtask_sample_image_defaults_to_tile():
    from business.sample_image import SAMPLE_IMAGE_MD5

    xml = _image_xml("/x/Resource/Image/sample.png")
    infos = [{"md5": SAMPLE_IMAGE_MD5, "name": "sample.png",
              "path": "/x/Resource/Image/sample.png", "size": "840"}]
    content = build_playtask(xml, infos).playtask["programs"][0]["areas"][0]["widgets"][0]["content"]
    assert content["fit"] == "tile"


def test_build_playtask_non_sample_image_keeps_default_behavior():
    xml = _image_xml("/x/Resource/Image/logo.png")
    infos = [{"md5": "a" * 32, "name": "logo.png",
              "path": "/x/Resource/Image/logo.png", "size": "1"}]
    content = build_playtask(xml, infos).playtask["programs"][0]["areas"][0]["widgets"][0]["content"]
    assert "fit" not in content


def test_build_playtask_sample_image_respects_explicit_stretch():
    from business.sample_image import SAMPLE_IMAGE_MD5

    xml = _image_xml("/x/Resource/Image/sample.png",
                     '<String name="mFit" value="stretch"/>')
    infos = [{"md5": SAMPLE_IMAGE_MD5, "name": "sample.png",
              "path": "/x/Resource/Image/sample.png", "size": "840"}]
    content = build_playtask(xml, infos).playtask["programs"][0]["areas"][0]["widgets"][0]["content"]
    assert content["fit"] == "stretch"


def test_file_type_and_build_files():
    assert file_type_of("a.png") == "Image"
    assert file_type_of("a.mkv") == "Video"
    assert file_type_of("a.mp3") == "Music"
    assert file_type_of("a.ttf") == "Font"
    assert file_type_of("a.bin") == "Other"
    assert build_files([{"name": "a.mkv", "path": "/p", "md5": "AB", "size": "12"}]) == [{
        "fileType": "Video", "name": "a.mkv", "path": "/p", "md5": "ab", "size": 12}]

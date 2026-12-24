#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""HDPlayer ``.boo`` 节目文件 → PlayTask 中间结构（XML 树）→ 协议 PlayTask JSON。

``.boo`` 是 HDPlayer 编辑器工程源文件（Node / Attribute / List 树），层级对应：
  HD_Controller_Plugin    → PlayTask（屏宽/屏高/名称）
  HD_OrdinaryScene_Plugin → Program（节目）
  HD_Frame_Plugin         → Area（区域）
  HD_*_Plugin             → Widget（Image / Video / Text / Clock / Html / …）

字段映射沿用 Asynchronous_Tool 的 ``playtask_editor_boo_parse``（只保留协议下发需要的
语义字段，不产出写回用的 ``src_*`` 备份）：先把 ``.boo`` 转成与设备端一致的
``<PlayTask>`` XML 树（中间结构），再复用 :func:`business.playtask_codec.build_playtask`
与 :func:`business.program_package.describe_playtask_root`，保证两条输入路径的结构
解析与协议转换口径一致。

素材：``.boo`` 的 ``__FileList__`` 记录制作机上的绝对路径。这里按原路径加载并计算
实际 md5 / 大小；缺失、与 boo 内 ``FileMd5`` 不一致、素材重名冲突都显式记录，
由发送侧阻断，不静默降级。
"""

from __future__ import annotations

import base64
import hashlib
import os
import posixpath
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple
from xml.etree import ElementTree

from business.playtask_codec import build_playtask, file_type_of
from business.program_package import (
    AssetRef, PackageInfo, describe_package, describe_playtask_root,
)

DEVICE_RESOURCE_ROOT = "/storage/emulated/0/MagicPlayer/Resource"

BOO_WIDGET_TYPE_MAP = {
    "HD_Video_Plugin": "Video",
    "HD_Image_Plugin": "Image",
    "HD_Photo_Plugin": "Image",
    "HD_Text_Plugin": "Text",
    "HD_SingleLineText_Plugin": "Text",
    "HD_Clock_Plugin": "Clock",
    "HD_HDMI_IN_Plugin": "HdmiIn",
    "HD_Web_Plugin": "Html",
    "HD_QrCode_Plugin": "QrCode",
    "HD_LIVESTREAM_Plugin": "LiveStream",
    "HD_Weather_Plugin": "Weather",
    "HD_AnimationText_Plugin": "AnimationText",
    "HD_Office_Plugin": "Office",
    "HD_Sensor_Plugin": "Sensor",
    "HD_NetworkData_Plugin": "NetworkData",
    "HD_Modbus_Plugin": "Modbus",
    "HD_Timer_Plugin": "Timer",
    "HD_Neon_Plugin": "Neon",
    "HD_EWatch_Plugin": "EWatch",
    "HD_DynamicData_Plugin": "DynamicData",
}
"""HDPlayer 插件类型 → PlayTask 控件标签（大小写不敏感兜底）。"""

_BOO_WIDGET_TYPE_MAP_CI: Dict[str, str] = {k.lower(): v for k, v in BOO_WIDGET_TYPE_MAP.items()}

_SUPPORTED_BOO_WIDGETS = frozenset({"Image", "Video", "Text", "Clock", "HdmiIn", "Html", "LiveStream"})
"""已实现字段映射的 boo 控件标签（其余类型显式报错，不静默输出空内容）。"""

_WEEK_FIELDS = (
    ("Monday", "Mon"), ("Tuesday", "Tues"), ("Wednesday", "Wed"),
    ("Thursday", "Thur"), ("Friday", "Fri"), ("Saturday", "Sat"), ("Sunday", "Sun"),
)
_WEEK_FLAG_OF = {"Mon": 1, "Tues": 2, "Wed": 4, "Thur": 8, "Fri": 16, "Sat": 32, "Sun": 64}

_BOO_HALIGN = {"1": "center|left", "2": "center|center", "3": "center|right"}
_BOO_DISP_EFFECT = {"26": 101, "27": 102}

_CLOCK_PICTURE_KEYS = {
    "_dial": "dial",
    "_hourhand": "hourHand",
    "_minutehand": "minuteHand",
    "_secondhand": "secondHand",
    "_centerdot": "centerDot",
}
_CLOCK_PICTURE_FIELDS = ("dial", "hourHand", "minuteHand", "secondHand", "centerDot")
_CLOCK_INHERENT_PICTURE = {
    "dial": "cd3795a5fe4583b5faca8412f9d6caf2.png",
    "hourHand": "b1c75075f5b7f98cc3c37b79fab8692e.png",
    "minuteHand": "f930cecd3f2003fafccbc423592919bd.png",
    "secondHand": "ba01367d274bd9a01984e4b9674f1ff1.png",
    "centerDot": "40760eec622bb58b580c4bfdf200ef70.png",
}
"""HDPlayer 出厂图片时钟部件（boo 未带 __FileList__ 时的默认素材名）。"""


class BooProgramError(Exception):
    """boo 解析/转换失败（带阶段，便于界面直接告知卡在哪一步）。"""

    def __init__(self, stage: str, message: str):
        super().__init__(f"{stage}失败: {message}")
        self.stage = stage
        self.message = message


@dataclass
class BooAsset:
    """boo 内引用的一项素材（逻辑名 + 制作机原路径 + 校验结果）。"""

    name: str
    origin_path: str = ""
    declared_md5: str = ""
    widget_type: str = ""
    location: str = ""
    md5: str = ""
    size: int = 0
    local_path: str = ""
    exists: bool = False
    package_path: str = ""
    """素材在节目包内的相对路径（仅压缩包解析时填充）。"""


@dataclass
class BooResolvedFile:
    """已通过本地校验、可交给协议上传的素材。"""

    name: str
    local_path: str
    md5: str
    size: int


@dataclass
class BooProgram:
    """boo 解析 + 转换结果。"""

    info: PackageInfo
    play_task: dict
    resolved_files: List[BooResolvedFile] = field(default_factory=list)
    unknown_widgets: List[str] = field(default_factory=list)
    missing_assets: List[str] = field(default_factory=list)
    missing_refs: List[str] = field(default_factory=list)
    md5_mismatches: List[str] = field(default_factory=list)
    conflicts: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


def is_boo_file(path: str) -> bool:
    """按扩展名判断是否 boo 节目文件。"""
    return str(path or "").lower().endswith(".boo")


def _md5_file(path: str) -> str:
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _attr_map(el: ElementTree.Element) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for child in el:
        if child.tag == "Attribute":
            out[child.get("Name", "")] = (child.text or "").strip()
    return out


def _file_items(el: ElementTree.Element) -> List[Tuple[str, str, str]]:
    items: List[Tuple[str, str, str]] = []
    for child in el:
        if child.tag != "List" or child.get("Name") != "__FileList__":
            continue
        for item in child:
            if item.tag == "ListItem":
                items.append((item.get("FileName", ""), item.get("FileKey", ""),
                              item.get("MD5", "")))
    return items


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes")


def _basename(raw: str) -> str:
    return posixpath.basename((raw or "").replace("\\", "/"))


def _argb_int(hexcolor: str) -> str:
    """HDPlayer ``#rrggbb`` / ``#rrggbbaa`` → 协议 ARGB 整型字符串。"""
    text = (hexcolor or "").strip().lstrip("#")
    if len(text) == 8:
        try:
            return str(int(text, 16))
        except ValueError:
            return "0"
    if len(text) == 6:
        try:
            return str((0xFF << 24) | int(text, 16))
        except ValueError:
            return "0"
    return "0"


def _alignment_of(value) -> str:
    return _BOO_HALIGN.get(str(value or "").strip(), "center|center")


def _time_adjust(value) -> str:
    text = str(value or "").strip()
    if not text:
        return "0"
    try:
        return str(int(text, 16) if len(text) == 8 else int(text))
    except ValueError:
        return "0"


def _clock_language(lcd_timezone) -> str:
    tz = str(lcd_timezone or "")
    if "Asia/Shanghai" in tz or "Asia/Chongqing" in tz or "Asia/Urumqi" in tz or not tz:
        return "zh"
    return "en"


def _hhmmss_to_sec(text: str) -> int:
    parts = str(text or "").strip().split(":")
    if len(parts) == 2:
        parts.append("0")
    if len(parts) != 3:
        raise ValueError(f"时间格式应为 HH:mm:ss: {text!r}")
    hour, minute, second = (int(part) for part in parts)
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        raise ValueError(f"时间越界: {text!r}")
    return hour * 3600 + minute * 60 + second


# ---------------------------------------------------------------- 中间结构（PlayTask XML 树）

def _add_scalar(parent: ElementTree.Element, tag: str, name: str, value) -> None:
    child = ElementTree.SubElement(parent, tag)
    child.set("name", name)
    child.set("value", str(value))


def _add_scalar_if(parent: ElementTree.Element, tag: str, name: str, value) -> None:
    if value is not None and str(value) != "":
        _add_scalar(parent, tag, name, value)


def _children_list(parent: ElementTree.Element) -> ElementTree.Element:
    node = ElementTree.SubElement(parent, "List")
    node.set("name", "children")
    return node


def _named_sub_list(parent: ElementTree.Element, name: str) -> ElementTree.Element:
    for child in parent:
        if child.tag == "List" and child.get("name") == name:
            return child
    node = ElementTree.SubElement(parent, "List")
    node.set("name", name)
    return node


def _numeric_text(value, default: str) -> str:
    text = str(value or "").strip()
    if not text:
        return str(default)
    try:
        float(text)
        return text
    except ValueError:
        return str(default)


def _effect_node(attrs: Dict[str, str]) -> Optional[ElementTree.Element]:
    """HDPlayer ``DispEffect/DispTime/Speed/HoldTime/ClearEffect/ClearTime`` → mEffect。"""
    disp_effect = str(attrs.get("DispEffect") or "").strip()
    if not disp_effect:
        return None
    effect_type = _BOO_DISP_EFFECT.get(disp_effect)
    if effect_type is None:
        try:
            effect_type = int(disp_effect)
        except ValueError:
            return None
    speed = _numeric_text(attrs.get("Speed"), 5)
    if speed in ("", "0", "0.0", "0.00"):
        speed = "9"
    node = ElementTree.Element("Effect")
    node.set("name", "mEffect")
    _add_scalar(node, "int", "mEffectType", effect_type)
    _add_scalar(node, "float", "mSpeed", speed)
    _add_scalar(node, "float", "mInSpeed", speed)
    _add_scalar(node, "float", "mOutSpeed", speed)
    _add_scalar(node, "boolean", "mEndToEnd", "true")
    _add_scalar(node, "boolean", "mMoveByFrame", "true")
    _add_scalar(node, "int", "mSpeedType", "2")
    _add_scalar(node, "int", "mEnterTime", _numeric_text(attrs.get("DispTime"), 0))
    _add_scalar(node, "int", "mDisplayTime", _numeric_text(attrs.get("HoldTime"), 0))
    _add_scalar(node, "int", "mExitEffect", _numeric_text(attrs.get("ClearEffect"), 255))
    _add_scalar(node, "int", "mExitTime", _numeric_text(attrs.get("ClearTime"), 0))
    return node


class _BooConverter:
    """把 .boo 节点树转换为 PlayTask XML 树，并登记素材引用。"""

    def __init__(self, boo_path: str):
        self.boo_dir = os.path.dirname(os.path.abspath(boo_path))
        self.assets: Dict[str, BooAsset] = {}
        self.asset_order: List[str] = []
        self.unknown_widgets: List[str] = []
        self.missing_refs: List[str] = []
        self.conflicts: List[str] = []
        self.warnings: List[str] = []

    def register_asset(self, raw_name: str, declared_md5: str, widget_type: str,
                       location: str) -> str:
        logical = _basename(raw_name)
        origin = str(raw_name or "").strip()
        declared = str(declared_md5 or "").strip().lower()
        if not logical:
            return ""
        existing = self.assets.get(logical)
        if existing is not None:
            if origin and existing.origin_path and origin != existing.origin_path:
                self.conflicts.append(
                    f"素材重名冲突: {logical} 同时引用 {existing.origin_path} 与 {origin}")
            if not existing.declared_md5 and declared:
                existing.declared_md5 = declared
            return logical
        self.assets[logical] = BooAsset(
            name=logical, origin_path=origin, declared_md5=declared,
            widget_type=widget_type, location=location)
        self.asset_order.append(logical)
        return logical

    # -- 控件 ----------------------------------------------------------

    def build_widget(self, el: ElementTree.Element, location: str) -> Optional[ElementTree.Element]:
        raw_type = el.get("Type", "")
        wtag = BOO_WIDGET_TYPE_MAP.get(raw_type) or _BOO_WIDGET_TYPE_MAP_CI.get(raw_type.lower())
        if wtag not in _SUPPORTED_BOO_WIDGETS:
            self.unknown_widgets.append(raw_type or "未知")
            return None
        attrs = _attr_map(el)
        node = ElementTree.Element(wtag)
        _add_scalar_if(node, "String", "mName", attrs.get("__NAME__", ""))
        _add_scalar_if(node, "String", "mUuid", attrs.get("__GUID__", ""))

        files = _file_items(el)
        if wtag == "Image":
            raw_name = files[0][0] if files else ""
            declared = attrs.get("FileMd5", "") or (files[0][2] if files else "")
            logical = (self.register_asset(raw_name, declared, wtag, location)
                       if raw_name else "")
            if not logical:
                self.missing_refs.append(f"{location}: 图片控件未在 __FileList__ 中引用素材")
            _add_scalar(node, "String", "mImagePath", logical)
        elif wtag == "Video":
            raw_name = files[0][0] if files else attrs.get("FileMd5", "")
            declared = attrs.get("FileMd5", "") or (files[0][2] if files else "")
            logical = (self.register_asset(raw_name, declared, wtag, location)
                       if raw_name else "")
            if not logical:
                self.missing_refs.append(f"{location}: 视频控件未在 __FileList__ 中引用素材")
            _add_scalar(node, "String", "mVideo", logical)
            _add_scalar(node, "String", "mVideoPath", logical)
            _add_scalar_if(node, "String", "mVolume", attrs.get("Volume", ""))
        elif wtag == "Text":
            self._fill_text(node, attrs)
        elif wtag == "Clock":
            self._fill_clock(node, el, attrs, location)
        elif wtag == "Html":
            _add_scalar_if(node, "String", "mUrl", attrs.get("WebUrl", ""))
        elif wtag == "LiveStream":
            _add_scalar_if(node, "String", "mUrl", attrs.get("Url", ""))
        elif wtag == "HdmiIn":
            _add_scalar_if(node, "int", "mChannel", attrs.get("HDMIINChannelIndex", ""))

        # 非时钟控件：<List Name="__FileList__"> 转入 mFile_*（Text 炫彩/背景素材靠它引用）
        if wtag != "Clock":
            for index, (fname, _key, fmd5) in enumerate(files):
                if not fname:
                    continue
                logical = self.register_asset(fname, fmd5, wtag, location)
                _add_scalar(node, "String", f"mFile_{index}", logical)

        effect = _effect_node(attrs)
        if effect is not None:
            node.append(effect)
        return node

    def _fill_text(self, node: ElementTree.Element, attrs: Dict[str, str]) -> None:
        raw_text = attrs.get("PlayText", "")
        if raw_text:
            try:
                text = base64.b64decode(raw_text).decode("utf-8", errors="replace").strip("\x00")
            except (ValueError, TypeError):
                text = raw_text
            _add_scalar(node, "String", "mText", text)
            _add_scalar(node, "String", "mContent", text)
        if attrs.get("TextColor"):
            _add_scalar(node, "String", "mFontColor", _argb_int(attrs["TextColor"]))
        _add_scalar_if(node, "String", "mFontName", attrs.get("TextFontName", ""))
        _add_scalar_if(node, "String", "mFontSize", attrs.get("TextFontSize", ""))
        _add_scalar(node, "String", "mAlignment", _alignment_of(attrs.get("ContentHAlign")))
        if _truthy(attrs.get("ColorfulTextEnable")):
            _add_scalar(node, "String", "mDazzleStyle", attrs.get("ColorfulTextIndex") or "1")
            _add_scalar_if(node, "String", "mDazzleSpeed", attrs.get("ColorfulTextSpeed", ""))

    def _fill_clock(self, node: ElementTree.Element, el: ElementTree.Element,
                    attrs: Dict[str, str], location: str) -> None:
        clock_type = str(attrs.get("ClockType") or attrs.get("PictrueClockType") or "0").strip()
        _add_scalar(node, "String", "mClockType", clock_type)
        _add_scalar(node, "String", "mTextSize",
                    attrs.get("DigitalTimeFSize") or attrs.get("AnalogDateFSize") or "16")
        _add_scalar_if(node, "String", "mTimeZone", attrs.get("LcdTimeZone", ""))
        _add_scalar_if(node, "String", "mTimeZoneOffset", attrs.get("TimeZone", ""))
        _add_scalar(node, "String", "mLanguage", _clock_language(attrs.get("LcdTimeZone")))
        _add_scalar(node, "String", "mTimeAdjust", _time_adjust(attrs.get("TimeAdjust")))
        _add_scalar(node, "String", "mCalendar", attrs.get("LunarFormat") or "0")
        if clock_type != "2":
            return
        parts: Dict[str, str] = {}
        for fname, key, fmd5 in _file_items(el):
            field = _CLOCK_PICTURE_KEYS.get((key or "").strip().lower())
            if field and fname:
                parts[field] = self.register_asset(fname, fmd5, "Image", location)
        for field, logical_name in _CLOCK_INHERENT_PICTURE.items():
            if field not in parts:
                parts[field] = self.register_asset(logical_name, "", "Image", location)
        for field in _CLOCK_PICTURE_FIELDS:
            if parts.get(field):
                _add_scalar(node, "String", f"mClockPic_{field}", parts[field])

    # -- 区域 / 节目 / 根 ----------------------------------------------

    def build_area(self, el: ElementTree.Element, location: str) -> ElementTree.Element:
        attrs = _attr_map(el)
        node = ElementTree.Element("Area")
        _add_scalar_if(node, "String", "mName", attrs.get("__NAME__", ""))
        _add_scalar_if(node, "String", "mUuid", attrs.get("__GUID__", ""))
        for attr, scalar_name in (("X", "mX"), ("Y", "mY"), ("Width", "mWidth"), ("Height", "mHeight")):
            if attrs.get(attr) is not None and attrs.get(attr) != "":
                _add_scalar(node, "int", scalar_name, attrs[attr])
        if attrs.get("Alpha"):
            try:
                alpha = int(attrs["Alpha"]) / 255
                _add_scalar(node, "float", "mAlpha", f"{alpha:g}")
            except ValueError:
                pass
        if attrs.get("AreaRotation"):
            _add_scalar(node, "int", "mRotation", attrs["AreaRotation"])
        children = _children_list(node)
        for child in el:
            if child.tag != "Node":
                continue
            child_attrs = _attr_map(child)
            child_name = child_attrs.get("__NAME__") or child.get("Type", "")
            widget = self.build_widget(child, f"{location}/{child_name}")
            if widget is not None:
                children.append(widget)
        return node

    def _fill_play_control(self, node: ElementTree.Element, attrs: Dict[str, str]) -> None:
        if str(attrs.get("UseSpacifiled", "")).strip() != "1":
            return
        days = [day for field, day in _WEEK_FIELDS if _truthy(attrs.get(field))]
        start = str(attrs.get("SpaceStartTime", "")).strip()
        end = str(attrs.get("SpaceStopTime", "")).strip()
        if start and end:
            try:
                start_sec, end_sec = _hhmmss_to_sec(start), _hhmmss_to_sec(end)
            except ValueError:
                start_sec = end_sec = None
            if start_sec is not None and end_sec is not None:
                time_list = _named_sub_list(node, "mTimeRanges")
                item = ElementTree.SubElement(time_list, "TimeRange")
                _add_scalar(item, "int", "mStartTime", start_sec)
                _add_scalar(item, "int", "mEndTime", end_sec)
        if days:
            flags = sum(_WEEK_FLAG_OF[day] for day in days)
            week_list = _named_sub_list(node, "mWeekRanges")
            item = ElementTree.SubElement(week_list, "WeekRange")
            _add_scalar(item, "int", "mWeekFlags", flags)

    def build_program(self, el: ElementTree.Element, index: int) -> ElementTree.Element:
        attrs = _attr_map(el)
        program_name = attrs.get("__NAME__") or f"节目{index}"
        node = ElementTree.Element("Program")
        _add_scalar_if(node, "String", "mName", attrs.get("__NAME__", ""))
        _add_scalar_if(node, "String", "mUuid", attrs.get("__GUID__", ""))
        _add_scalar_if(node, "int", "mFixedDuration", attrs.get("FixedDuration", ""))
        self._fill_play_control(node, attrs)
        children = _children_list(node)
        for child in el:
            if child.tag != "Node" or child.get("Type") != "HD_Frame_Plugin":
                continue
            area_attrs = _attr_map(child)
            area_name = area_attrs.get("__NAME__") or "未命名区域"
            children.append(self.build_area(child, f"{program_name}/{area_name}"))
        return node

    def build_root(self, root_el: ElementTree.Element) -> ElementTree.Element:
        attrs = _attr_map(root_el)
        node = ElementTree.Element("PlayTask")
        _add_scalar_if(node, "String", "mName", attrs.get("__NAME__", ""))
        for attr, scalar_name in (("Width", "mWidth"), ("Height", "mHeight"), ("Rotation", "mRotation")):
            if attrs.get(attr) is not None and attrs.get(attr) != "":
                _add_scalar(node, "int", scalar_name, attrs[attr])
        children = _children_list(node)
        index = 0
        for child in root_el:
            if child.tag != "Node" or child.get("Type") != "HD_OrdinaryScene_Plugin":
                continue
            index += 1
            children.append(self.build_program(child, index))
        return node

    # -- 素材解析 --------------------------------------------------------

    def resolve_assets(self) -> Tuple[List[BooAsset], List[BooResolvedFile],
                                      List[str], List[str]]:
        """按原路径加载素材并计算 md5/大小；返回 (全部素材, 可上传文件, 缺失描述, md5 不一致)。"""
        all_assets: List[BooAsset] = []
        resolved: List[BooResolvedFile] = []
        missing: List[str] = []
        mismatches: List[str] = []
        for name in self.asset_order:
            asset = self.assets[name]
            all_assets.append(asset)
            origin = asset.origin_path.strip()
            local = origin
            if local:
                if not os.path.isabs(local):
                    local = os.path.join(self.boo_dir, local.replace("/", os.sep))
                local = os.path.normpath(local)
            asset.local_path = local or origin
            if not origin or not os.path.isfile(local):
                missing.append(f"{name}（boo 引用路径: {origin or '空'}）")
                continue
            asset.exists = True
            asset.size = os.path.getsize(local)
            asset.md5 = _md5_file(local)
            if asset.declared_md5 and asset.declared_md5.lower() != asset.md5:
                mismatches.append(
                    f"{name} md5 与 boo FileMd5 不一致：boo {asset.declared_md5.lower()}，"
                    f"本地 {asset.md5}（{origin}）")
            resolved.append(BooResolvedFile(
                name=name, local_path=local, md5=asset.md5, size=asset.size))
        return all_assets, resolved, missing, mismatches

    def resolve_package_assets(self, asset_info) -> Tuple[List[BooAsset], List[BooResolvedFile],
                                                          List[str], List[str]]:
        """按节目包成员表校验素材（不访问本地文件系统）。

        ``asset_info(name, declared_md5)`` 返回 ``(包内成员名, 大小, 实际 md5)``；
        素材不在包内时返回 ``None``。
        """
        all_assets: List[BooAsset] = []
        resolved: List[BooResolvedFile] = []
        missing: List[str] = []
        mismatches: List[str] = []
        for name in self.asset_order:
            asset = self.assets[name]
            all_assets.append(asset)
            found = asset_info(name, asset.declared_md5)
            if not found:
                missing.append(f"{name}（boo 引用路径: {asset.origin_path or '空'}）")
                continue
            package_name, size, actual_md5 = found
            asset.exists = True
            asset.size = size
            asset.md5 = actual_md5
            asset.package_path = package_name
            expected = (asset.declared_md5 or "").strip().lower()
            if not expected:
                stem = posixpath.splitext(name)[0].lower()
                if len(stem) == 32 and all(ch in "0123456789abcdef" for ch in stem):
                    expected = stem
                    asset.declared_md5 = expected
            if expected and expected != actual_md5:
                mismatches.append(
                    f"{name} md5 与 boo 清单不一致：清单 {expected}，包内 {actual_md5}"
                    f"（{package_name}）")
            resolved.append(BooResolvedFile(
                name=name, local_path="", md5=actual_md5, size=size))
        return all_assets, resolved, missing, mismatches

    def file_infos(self, all_assets: List[BooAsset]) -> List[Dict[str, str]]:
        infos: List[Dict[str, str]] = []
        for asset in all_assets:
            fi_type = file_type_of(asset.name)
            ext = os.path.splitext(asset.name)[1]
            md5 = asset.md5 or asset.declared_md5
            device_path = f"{DEVICE_RESOURCE_ROOT}/{fi_type}/{md5}{ext}" if md5 else ""
            infos.append({
                "name": asset.name,
                "path": device_path,
                "md5": md5,
                "size": str(asset.size or 0),
                "originPath": asset.origin_path,
            })
        return infos


def _enrich_info_assets(info: PackageInfo, assets: List[BooAsset]) -> None:
    """把解析后的 md5 / 本地路径 / 存在性回填到界面用素材清单。"""
    by_name = {asset.name: asset for asset in assets}
    seen: List[AssetRef] = []
    for ref in info.assets:
        asset = by_name.get(ref.filename) or by_name.get(ref.logical_name)
        if asset is not None:
            ref.logical_name = asset.name
            ref.md5 = asset.md5 or asset.declared_md5
            ref.declared_md5 = asset.declared_md5
            ref.package_path = asset.package_path
            ref.local_path = asset.local_path or asset.origin_path
            ref.in_package = asset.exists
            ref.size_bytes = asset.size if asset.exists else None
        seen.append(ref)
    # 控件未在 XML 引用但被 boo 登记的素材（如只有 Text mFile_* 的）也展示出来
    referenced = {ref.logical_name or ref.filename for ref in seen}
    for asset in assets:
        if asset.name in referenced:
            continue
        seen.append(AssetRef(
            widget_type=asset.widget_type or "Other",
            device_path=asset.origin_path or asset.name,
            location=asset.location,
            in_package=asset.exists,
            size_bytes=asset.size if asset.exists else None,
            md5=asset.md5 or asset.declared_md5,
            declared_md5=asset.declared_md5,
            local_path=asset.local_path or asset.origin_path,
            logical_name=asset.name,
            package_path=asset.package_path,
        ))
    info.assets = seen


def load_boo(path: str, source_device: str = "", *,
             package_asset_info: Optional[Callable[[str, str], Optional[Tuple[str, int, str]]]] = None
             ) -> BooProgram:
    """解析 .boo 文件 → 中间 PlayTask XML 树 → 协议 PlayTask JSON + 素材校验结果。

    ``package_asset_info`` 非空时按节目包成员表校验素材（Linux 节目包解析），
    为空时保持原行为按 boo 引用的本地路径校验。

    Raises:
        BooProgramError: 文件不存在 / 非法 XML / 根节点不是 HD_Controller_Plugin。
    """
    basic = describe_package(path, source_device)
    if not basic.exists:
        raise BooProgramError("打开 boo 文件", f"文件不存在: {path}")
    if basic.size_bytes == 0:
        raise BooProgramError("打开 boo 文件", f"文件为空: {path}")
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise BooProgramError("读取 boo 文件", f"读取 {os.path.basename(path)} 失败（{exc}）") from exc
    try:
        root_el = ElementTree.fromstring(text.encode("utf-8"))
    except ElementTree.ParseError as exc:
        raise BooProgramError(
            "解析 boo 文件", f"{os.path.basename(path)} 不是合法 boo XML（{exc}）") from exc
    if root_el.tag != "Node" or root_el.get("Type") != "HD_Controller_Plugin":
        raise BooProgramError(
            "解析 boo 文件",
            f"根节点不是 HD_Controller_Plugin（实际 {root_el.tag}/{root_el.get('Type', '')}）")

    converter = _BooConverter(path)
    task_root = converter.build_root(root_el)
    if package_asset_info is not None:
        all_assets, resolved, missing, mismatches = converter.resolve_package_assets(
            package_asset_info)
    else:
        all_assets, resolved, missing, mismatches = converter.resolve_assets()
    file_infos = converter.file_infos(all_assets)
    xml_text = ElementTree.tostring(task_root, encoding="unicode")

    try:
        converted = build_playtask(xml_text, file_infos)
    except ValueError as exc:
        raise BooProgramError("转换节目", str(exc)) from exc

    width, height, programs, assets, warnings = describe_playtask_root(task_root)
    info = PackageInfo(
        path=path,
        size_bytes=basic.size_bytes,
        modified_at=basic.modified_at,
        source_device=source_device,
        program_xml=os.path.basename(path),
        screen_width=width,
        screen_height=height,
        programs=programs,
        assets=assets,
        file_list=file_infos,
        warnings=list(warnings),
        program_xml_text=xml_text,
        source_kind="boo",
        device_model=_attr_map(root_el).get("DeviceModel", "").strip(),
    )
    _enrich_info_assets(info, all_assets)

    converted_missing = [f"控件引用的素材未在清单中: {asset}" for asset in converted.missing_assets]
    all_warnings = list(info.warnings) + list(converter.warnings) + list(converted.warnings)
    if not programs:
        all_warnings.append("boo 内没有任何节目（HD_OrdinaryScene_Plugin）")
    if not width or not height:
        all_warnings.append("boo 缺少屏幕分辨率（Width/Height）")
    if converter.unknown_widgets:
        all_warnings.append(
            "存在暂不支持的 boo 控件类型: " + "、".join(sorted(set(converter.unknown_widgets))))
    if converter.missing_refs:
        all_warnings.extend(converter.missing_refs)
    if converter.conflicts:
        all_warnings.extend(converter.conflicts)
    if missing:
        if package_asset_info is not None:
            all_warnings.append(
                f"{len(missing)} 个素材在包内不存在: " + "；".join(missing[:5]))
        else:
            all_warnings.append(
                f"{len(missing)} 个素材在本地不存在（boo 引用的是制作机绝对路径）: "
                + "；".join(missing[:5]))
    all_warnings.extend(mismatches)
    all_warnings.extend(converted_missing)
    info.warnings = all_warnings

    return BooProgram(
        info=info,
        play_task=converted.playtask,
        resolved_files=resolved,
        unknown_widgets=list(converted.unknown_widgets) + list(converter.unknown_widgets),
        missing_assets=missing + converted_missing,
        missing_refs=list(converter.missing_refs),
        md5_mismatches=mismatches,
        conflicts=list(converter.conflicts),
        warnings=all_warnings,
    )


def parse_boo_package(path: str, source_device: str = "") -> PackageInfo:
    """供界面「解析」使用：返回与压缩包同结构的 :class:`PackageInfo`（不阻断缺失素材）。"""
    return load_boo(path, source_device=source_device).info

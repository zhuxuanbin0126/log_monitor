#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""HDPlayer ``.boo`` 节目文件 → PlayTask 中间结构（XML 树）→ 协议 PlayTask JSON。

``.boo`` 是 HDPlayer 编辑器工程源文件（Node / Attribute / List 树），层级对应：
  HD_Controller_Plugin    → PlayTask（屏宽/屏高/名称）
  HD_OrdinaryScene_Plugin → Program（节目）
  HD_Frame_Plugin         → Area（区域）
  HD_*_Plugin             → Widget（Image / Video / Text / Clock / Timer / …）

字段映射以 ``X:\\HDPlayer`` 各插件 ``UpdateJsonNode`` 源码为准（Android/LCD 机型走
``SendLCD`` 的 PlayTask JSON 协议）：控件内容按参考实现计算后写入中间 XML 的
``mContentJson`` 标量，再复用 :func:`business.playtask_codec.build_playtask` 产出
最终 JSON，保证中间树仍可被 :func:`business.program_package.describe_playtask_root`
统一清点节目/区域/插件。

素材：``.boo`` 的 ``__FileList__`` 里既有真正需要下发的素材（视频/图片/文本页图/
表格页图），也有 HDPlayer 在制作机生成的预览缓存（时钟/天气/日历/传感器/计时等
控件的预渲染图）。参考实现只下发真正被 JSON 引用的素材，预览缓存不参与协议上传；
表格（Office）按参考实现以页面图片实际内容 md5 命名并上传。
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import posixpath
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple
from xml.etree import ElementTree

from business.playtask_codec import build_playtask, file_type_of
from business.program_package import (
    AssetRef, PackageInfo, describe_package, describe_playtask_root,
)
from business.sample_image import is_sample_image_md5

DEVICE_RESOURCE_ROOT = "/storage/emulated/0/MagicPlayer/Resource"

BOO_WIDGET_TYPE_MAP = {
    "HD_Video_Plugin": "Video",
    "HD_Image_Plugin": "Image",
    "HD_Photo_Plugin": "Image",
    "HD_Text_Plugin": "Text",
    "HD_SingleLineText_Plugin": "Text",
    "HD_Clock_Plugin": "Clock",
    "HD_CALENDAR_Plugin": "Clock",  # 参考实现：农历控件 JSON type 仍为 Clock
    "HD_Time_Plugin": "Timer",
    "HD_Timer_Plugin": "Timer",
    "HD_HDMI_IN_Plugin": "HdmiIn",
    "HD_Web_Plugin": "Html",
    "HD_QrCode_Plugin": "QrCode",
    "HD_LIVESTREAM_Plugin": "LiveStream",
    "HD_Weather_Plugin": "Weather",
    "HD_AnimationText_Plugin": "AnimationText",
    "HD_Office_Plugin": "Office",
    "HD_Document_Plugin": "Office",
    "HD_TABLE_Plugin": "Office",
    "HD_Sensor_Plugin": "Sensor",
    "HD_NetworkData_Plugin": "NetworkData",
    "HD_Modbus_Plugin": "Modbus",
    "HD_Neon_Plugin": "Neon",
    "HD_EWatch_Plugin": "EWatch",
    "HD_DynamicData_Plugin": "DynamicData",
}
"""HDPlayer 插件类型 → PlayTask 控件标签（大小写不敏感兜底）。"""

_BOO_WIDGET_TYPE_MAP_CI: Dict[str, str] = {k.lower(): v for k, v in BOO_WIDGET_TYPE_MAP.items()}

_SUPPORTED_BOO_WIDGETS = frozenset({
    "Image", "Video", "Text", "Clock", "Timer", "Weather", "Sensor", "Neon",
    "EWatch", "Office", "QrCode", "AnimationText", "Html", "HdmiIn",
    "DynamicData", "LiveStream",
})
"""已实现字段映射的 boo 控件标签（其余类型显式报错，不静默输出空内容）。"""

_WEEK_FIELDS = (
    ("Monday", "Mon"), ("Tuesday", "Tues"), ("Wednesday", "Wed"),
    ("Thursday", "Thur"), ("Friday", "Fri"), ("Saturday", "Sat"), ("Sunday", "Sun"),
)
_WEEK_FLAG_OF = {"Mon": 1, "Tues": 2, "Wed": 4, "Thur": 8, "Fri": 16, "Sat": 32, "Sun": 64}

_BOO_HALIGN = {"1": "center|left", "2": "center|center", "3": "center|right"}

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

_SPEED_LIST = ("100", "200", "300", "400", "500", "600", "700", "800",
               "900", "1000", "2000", "5000", "10000")
"""参考实现 HEffectNode::GetSpeedList()（毫秒档位）。"""

# 参考实现 MainWindowRender.h：EffectType → LCDEffectType 映射（ToLCDEffect）
_EFFECT_TO_LCD = {
    0: 255,   # IMMEDIATE_SHOW → IM_CLEAR
    1: 1, 2: 2, 3: 3, 4: 4, 5: 5, 6: 6, 7: 7, 8: 8,
    9: 16, 10: 17, 11: 18, 12: 19,
    13: 11, 14: 9, 15: 12, 16: 10,
    17: 15, 18: 13, 19: 14,
    20: 0,    # NOT_CLEAR_AREA → IMMEDIATE_SHOW
    21: 101, 22: 102, 23: 103, 24: 104,
    25: 100,
    26: 101, 27: 102, 28: 103, 29: 104,
    30: 20,
}
_CONTINUE_MOVE_TYPES = frozenset({21, 22, 23, 24, 26, 27, 28, 29})
_SIMILAR_LED = 1
_WEEK_NAMES_ZH = ("星期日", "星期一", "星期二", "星期三", "星期四", "星期五", "星期六")
_WEEK_NAMES_EN = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
_WEEK_NAMES_EN_SHORT = ("Sun.", "Mon.", "Tues.", "Wed.", "Thurs.", "Fri.", "Sat.")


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
    ignore_declared: bool = False
    """参考实现不校验清单声明 md5 的素材（如 Table 生成页图）。"""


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


@dataclass
class _WidgetContext:
    """一个 boo 控件节点的转换上下文（素材解析完成后再生成 content JSON）。"""

    node: ElementTree.Element
    plugin_type: str
    wtag: str
    attrs: Dict[str, str]
    files: List[Tuple[str, str, str]]
    location: str
    frame_w: int
    frame_h: int
    primary_asset: str = ""
    extra_assets: Dict[str, Any] = field(default_factory=dict)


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


def _list_items(el: ElementTree.Element, name: str) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    for child in el:
        if child.tag != "List" or child.get("Name") != name:
            continue
        for item in child:
            if item.tag == "ListItem":
                out.append(dict(item.attrib))
    return out


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes")


def _ai(attrs: Dict[str, str], key: str, default: int = 0) -> int:
    """属性 → int（与 Qt QString::toInt 一致，缺失/非法回落默认值）。"""
    raw = str(attrs.get(key, "") or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        try:
            return int(float(raw))
        except ValueError:
            return default


def _af(attrs: Dict[str, str], key: str, default: float = 0.0) -> float:
    raw = str(attrs.get(key, "") or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _ab(attrs: Dict[str, str], key: str, default: bool = False) -> bool:
    raw = str(attrs.get(key, "") or "").strip()
    if raw == "":
        return default
    try:
        return int(float(raw)) != 0
    except ValueError:
        return _truthy(raw)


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


def _bgr_color_hex(value) -> str:
    """HDPlayer IntToColor/ColorToInt（0x00BBGGRR）→ QColor.name() ``#rrggbb``。"""
    try:
        num = int(str(value or "0").strip())
    except ValueError:
        num = 0
    num &= 0xFFFFFF
    red = num & 0xFF
    green = (num >> 8) & 0xFF
    blue = (num >> 16) & 0xFF
    return f"#{red:02x}{green:02x}{blue:02x}"


def _argb_color_hex(value) -> str:
    """EWatch BaseColor（0xAARRGGBB）→ 参考实现 ``#AARRGGBB`` 大写字符串。"""
    try:
        num = int(str(value or "0").strip()) & 0xFFFFFFFF
    except ValueError:
        num = 0
    return "#%02X%02X%02X%02X" % ((num >> 24) & 0xFF, (num >> 16) & 0xFF,
                                  (num >> 8) & 0xFF, num & 0xFF)


def _point_to_pixel(size) -> int:
    """参考实现 HFontManage::PointToPixelSize（非 GUI 线程按 96 DPI）。"""
    try:
        return int(float(size or 0) * 96.0 / 72.0)
    except (TypeError, ValueError):
        return 0


def _alignment_of(value) -> str:
    return _BOO_HALIGN.get(str(value or "").strip(), "center|center")


def _speed_at(index: int, default: int = 500) -> int:
    if 0 <= index < len(_SPEED_LIST):
        return int(_SPEED_LIST[index])
    return default


def _reverse_speed(speed, min_speed: int = 1, max_speed: int = 10) -> int:
    try:
        value = int(speed)
    except (TypeError, ValueError):
        return 0
    if value < min_speed or value > max_speed:
        return value
    return max_speed - (value - min_speed)


def _rend_hold_time(attrs: Dict[str, str]) -> int:
    """参考实现 HEffectNode::GetRendHoldTime（Android/LCD 设备 IsLCDDevice=true）。"""
    index = _ai(attrs, "SpeedTimeIndex", 0)
    if 0 <= index < len(_SPEED_LIST):
        speed_value = int(_SPEED_LIST[index]) // 100
        if _ai(attrs, "HoldTime", 0) < speed_value:
            return speed_value * 100
    return _ai(attrs, "HoldTime", 0) * 100


def _to_lcd_effect(value) -> int:
    try:
        raw = int(str(value or "0").strip())
    except ValueError:
        return -1
    if raw in _EFFECT_TO_LCD:
        return _EFFECT_TO_LCD[raw]
    return -1


def _disp_effect(attrs: Dict[str, str]) -> int:
    """参考实现 HEffectNode::GetDispEffect（21/22 归一到首尾相接特效）。"""
    raw = _ai(attrs, "DispEffect", 0)
    if raw == 21:
        return 26
    if raw == 22:
        return 27
    return raw


def _is_continue_move(disp: int) -> bool:
    return disp in _CONTINUE_MOVE_TYPES


def _lcd_effect_duration(lcd_effect: int, speed: int, width: int, height: int) -> int:
    """参考实现 HEffectNode::ToLcdEffectDuration（fps=60）。"""
    if lcd_effect in (1, 2, 5, 6):
        length = width
    elif lcd_effect in (3, 4, 7, 8):
        length = height
    elif lcd_effect in (11, 12):
        length = width
    elif lcd_effect in (9, 10):
        length = height
    elif lcd_effect == 13:
        length = width // 8
    elif lcd_effect == 14:
        length = height // 8
    elif lcd_effect in (16, 17, 18, 19):
        length = width * 2
    elif lcd_effect == 15:
        length = 255
    elif lcd_effect == 20:
        length = 30
    elif lcd_effect == 100:
        length = max(width, height)
    else:
        length = 0
    if lcd_effect == 20:
        pixel_per_frame = 3.0 / (11 - speed) if speed < 10 else speed - 8
    else:
        pixel_per_frame = float(speed)
    pixel_per_ms = pixel_per_frame * 60 / 1000.0
    if pixel_per_ms <= 0:
        return 0
    return int(length / pixel_per_ms)


def _apply_lcd_led_effect(effect: Dict[str, Any], in_effect: int, out_effect: int,
                          in_speed: int, out_speed: int, hold_time: int,
                          frame_w: int, frame_h: int) -> None:
    """参考实现 HEffectNode::SetLcdToLedEffect 写入的字段集合。"""
    dis = _to_lcd_effect(in_effect)
    clear = _to_lcd_effect(out_effect)
    inspeed = _reverse_speed(in_speed)
    outspeed = _reverse_speed(out_speed)
    duration = _lcd_effect_duration(dis, inspeed, frame_w, frame_h)
    duration_exit = _lcd_effect_duration(clear, outspeed, frame_w, frame_h)
    effect["effectTime"] = duration
    effect["exitEffectType"] = clear
    effect["exitEffectTime"] = duration_exit
    effect["inSpeed"] = inspeed
    effect["outSpeed"] = outspeed
    effect["displayTime"] = hold_time * 100 + duration_exit + duration
    effect["speedType"] = _SIMILAR_LED


def _iconv_html_to_text(raw_base64: str) -> str:
    """参考实现 HTextEffectNode::IconvHtmlToText（Qt 剪贴板富文本 → 纯文本）。"""
    if not raw_base64:
        return ""
    try:
        mem = base64.b64decode(raw_base64)
    except (ValueError, TypeError):
        mem = b""
    marker = b"9 1 0 8 0 0"
    start = mem.find(marker)
    if start >= 0:
        mem = mem[start:]
    out = bytearray()
    while True:
        idx = mem.find(b"\r\n")
        if idx == -1:
            end = mem.rfind(b")")
            if end != -1:
                out.extend(mem[:end])
            break
        chunk = mem[:idx]
        end = chunk.rfind(b")")
        if end != -1:
            out.extend(chunk[:end])
        mem = mem[idx + 2:]
    try:
        return bytes(out).decode("utf-16-le", errors="replace")
    except (UnicodeDecodeError, ValueError):
        return ""


def _decode_play_text(attrs: Dict[str, str]) -> str:
    """文本内容：参考 Generator 优先由 Html 富文本提取，缺失时回退 PlayText。"""
    html = attrs.get("Html", "")
    if html:
        text = _iconv_html_to_text(html)
        if text:
            return text
    raw = attrs.get("PlayText", "")
    if not raw:
        return ""
    try:
        return base64.b64decode(raw).decode("utf-8", errors="replace").strip("\x00")
    except (ValueError, TypeError):
        return raw


def _text_font_style(attrs: Dict[str, str]) -> Dict[str, Any]:
    style: Dict[str, Any] = {}
    if attrs.get("TextFontName"):
        style["fontName"] = attrs["TextFontName"]
    if attrs.get("TextFontSize"):
        style["fontSize"] = _ai(attrs, "TextFontSize", 0)
    if attrs.get("TextColor"):
        style["color"] = "#%08X" % (int(_argb_int(attrs["TextColor"])) & 0xFFFFFFFF)
    return style


def _text_effect(attrs: Dict[str, str], use_lcd: bool,
                 frame_w: int, frame_h: int) -> Optional[Dict[str, Any]]:
    disp = _disp_effect(attrs)
    dis = _to_lcd_effect(disp)
    if dis == 255:
        dis = 0
    if dis == -1:
        return None
    effect: Dict[str, Any] = {"effectType": dis}
    if _ab(attrs, "HeadCloseToTail"):
        effect["endToEnd"] = True
    elif _is_continue_move(disp):
        effect["endToEnd"] = False
    if _is_continue_move(disp):
        effect["fastEnter"] = _ab(attrs, "FastEnter")
    if use_lcd:
        if _is_continue_move(disp):
            effect["moveByFrame"] = True
            effect["speed"] = _reverse_speed(_ai(attrs, "SpeedTimeIndex", 0))
        else:
            effect["moveByFrame"] = False
            duration = _speed_at(_ai(attrs, "SpeedTimeIndex", 0), 500)
            hold_time = _ai(attrs, "HoldTime", 0) * 100 + duration
            effect["effectTime"] = duration
            effect["displayTime"] = hold_time
    else:
        effect["moveByFrame"] = True
        if _is_continue_move(disp):
            effect["speed"] = _reverse_speed(_ai(attrs, "DispTime", 0))
        else:
            _apply_lcd_led_effect(effect, disp, _ai(attrs, "ClearEffect", 0),
                                  _ai(attrs, "DispTime", 0), _ai(attrs, "ClearTime", 0),
                                  _ai(attrs, "HoldTime", 0), frame_w, frame_h)
    return effect


def _photo_effect(attrs: Dict[str, str], use_lcd: bool,
                  frame_w: int, frame_h: int) -> Optional[Dict[str, Any]]:
    disp = _disp_effect(attrs)
    dis = _to_lcd_effect(disp)
    if dis == 255:
        dis = 0
    if dis == -1:
        return None
    effect: Dict[str, Any] = {
        "effectType": dis,
        "speedType": _SIMILAR_LED,
        "endToEnd": _ab(attrs, "HeadCloseToTail"),
    }
    if use_lcd:
        if _is_continue_move(disp):
            effect["speed"] = _reverse_speed(_ai(attrs, "SpeedTimeIndex", 0))
        else:
            duration = _speed_at(_ai(attrs, "SpeedTimeIndex", 0), 500)
            hold_time = _rend_hold_time(attrs)
            if hold_time < duration:
                hold_time = duration
            effect["effectTime"] = duration
            effect["displayTime"] = hold_time
    else:
        if _is_continue_move(disp):
            effect["speed"] = _reverse_speed(_ai(attrs, "DispTime", 0))
        else:
            _apply_lcd_led_effect(effect, disp, _ai(attrs, "ClearEffect", 0),
                                  _ai(attrs, "DispTime", 0), _ai(attrs, "ClearTime", 0),
                                  _ai(attrs, "HoldTime", 0), frame_w, frame_h)
    return effect


def _simple_effect(attrs: Dict[str, str], use_lcd: bool, frame_w: int, frame_h: int,
                   *, cross_fade: bool = False) -> Optional[Dict[str, Any]]:
    """Office/Weather/Sensor/DynamicData 共用的参考特效分支。"""
    disp = _disp_effect(attrs)
    dis = _to_lcd_effect(disp)
    if dis == 255:
        dis = 0
    if dis == -1:
        return None
    if cross_fade:
        effect: Dict[str, Any] = {"effectType": dis, "endToEnd": not _is_continue_move(disp)}
    else:
        effect = {"effectType": dis}
        if _is_continue_move(disp):
            effect["endToEnd"] = True
    if use_lcd:
        if _is_continue_move(disp):
            effect["moveByFrame"] = True
            effect["speed"] = _reverse_speed(_ai(attrs, "SpeedTimeIndex", 0))
        else:
            effect["moveByFrame"] = False
            duration = _speed_at(_ai(attrs, "SpeedTimeIndex", 0), 500)
            hold_time = _rend_hold_time(attrs)
            if hold_time < duration:
                hold_time = duration
            effect["effectTime"] = duration
            effect["displayTime"] = hold_time
    else:
        effect["moveByFrame"] = True
        if _is_continue_move(disp):
            effect["speed"] = _reverse_speed(_ai(attrs, "DispTime", 0))
        else:
            _apply_lcd_led_effect(effect, disp, _ai(attrs, "ClearEffect", 0),
                                  _ai(attrs, "DispTime", 0), _ai(attrs, "ClearTime", 0),
                                  _ai(attrs, "HoldTime", 0), frame_w, frame_h)
    return effect


def _clock_time_adjust(attrs: Dict[str, str]) -> int:
    raw = attrs.get("TimeAdjust", "")
    try:
        value = int(raw[0:2]) * 3600 + int(raw[3:5]) * 60 + int(raw[6:8])
    except (ValueError, IndexError):
        return 0
    if _ai(attrs, "AdjustType", 0) == 1:
        value = -value
    return value


def _clock_custom_time_format(attrs: Dict[str, str]) -> str:
    fmt = attrs.get("CustomTimeFormat", "")
    if not fmt:
        return ""
    out = []
    i = 0
    while i < len(fmt):
        if i + 2 < len(fmt) and fmt[i:i + 3].lower() in ("sss", "zzz"):
            out.append("SSS")
            i += 3
            continue
        if fmt[i] == "A":
            out.append("a")
            i += 1
            continue
        out.append(fmt[i])
        i += 1
    return "".join(out)


def _clock_week_custom(week_type: int) -> List[str]:
    if week_type == 1:
        return list(_WEEK_NAMES_EN)
    if week_type == 2:
        return list(_WEEK_NAMES_EN_SHORT)
    if week_type == 4:
        return ["Duminica", "Luni", "Marti", "Miercuri", "Joi", "Vineri", "Sambata"]
    return list(_WEEK_NAMES_ZH)


def _clock_date_format(date_type: int, attrs: Dict[str, str]) -> Tuple[str, Optional[int]]:
    mapping = {
        0: "yyyy/MM/dd", 1: "MM/dd/yyyy", 2: "dd/MM/yyyy", 3: "MMM.dd,yyyy",
        4: "dd MMM,yyyy", 5: "yyyy年MM月dd日", 6: "MM月dd日", 7: "yyyy/MM/dd",
        8: "yyyy-MM-dd", 9: "dd.MM", 10: "MMM.dd yyyy", 11: "yyyy.MM.dd",
        12: "dd.MM.yyyy", 13: "MM.dd",
    }
    if date_type in mapping:
        return mapping[date_type], (1 if date_type == 7 else None)
    return attrs.get("CustomDateFormat", ""), None


def _clock_lunar_format(lunar_format: int) -> str:
    if lunar_format == 1:
        return "农历{DD}-{MM}-{YYYY}"
    if lunar_format == 2:
        return "农历{YYYY}-{MM}-{DD}"
    return "农历{MMM}{DDD}"


def _clock_time_format(attrs: Dict[str, str]) -> str:
    mode = _ai(attrs, "DigitalMode", 0)
    hour_fmt = "H" if mode == 0 else "h"
    time_type = _ai(attrs, "DigitalTimeType", 0)
    if time_type == 0:
        text = f"{hour_fmt}{hour_fmt}:mm:ss"
    elif time_type == 1:
        text = f"{hour_fmt}{hour_fmt}:mm"
    elif time_type == 2:
        text = f"{hour_fmt}{hour_fmt}时mm分ss秒"
    elif time_type == 3:
        text = f"{hour_fmt}{hour_fmt}时mm分"
    elif time_type == 4:
        text = f"{hour_fmt}:mm"
    elif time_type == 5:
        text = f"{hour_fmt}{hour_fmt}:mm:ss.SSS"
    elif time_type == 6:
        text = f"{hour_fmt}{hour_fmt}时mm分ss秒SSS毫秒"
    else:
        text = _clock_custom_time_format(attrs)
    if attrs.get("DigitalDispAMPM", "1").strip() not in ("", "0") and mode:
        text += " a"
    return text


def _font_style_obj(name: str, color: str, size: int, bold, italic, underline) -> Dict[str, Any]:
    style: Dict[str, Any] = {}
    if name:
        style["fontName"] = name
    if color:
        style["color"] = color
    if size is not None and size != -1:
        style["fontSize"] = size
    style["bold"] = bool(bold)
    style["italic"] = bool(italic)
    style["underline"] = bool(underline)
    return style


_WEATHER_STRINGS = {
    "humidity": "空气湿度",
    "windSpeed": "风速",
    "windDirection": "风向",
    "city": "城市",
    "date": "日期",
    "condition": "天气",
    "temperatureRange": "温度范围",
    "windDirectionAndSpeed": "风向、风速",
    "waitingData": "等待数据",
    "unknown": "未知",
    "airQuality": "空气质量",
}

_SENSOR_AQI = ["优", "良", "轻度污染", "中度污染", "重度污染", "严重污染"]
_SENSOR_WIND_DIRS = ["北风", "东北风", "东风", "东南风", "南风", "西南风", "西风", "西北风"]
_SENSOR_WIND_LEVELS = ["无风", "软风", "轻风", "微风", "和风", "劲风", "强风",
                       "疾风", "大风", "烈风", "狂风", "风暴", "飓风"]


def _sensor_unit(attrs: Dict[str, str], sensor_type: int) -> str:
    if sensor_type == 0:
        return "℉" if _ai(attrs, "TempUnit", 0) == 0 else "℃"
    if sensor_type == 1:
        return "" if _ai(attrs, "HumidityUnit", 0) == 0 else "%RH"
    if sensor_type in (2, 3):
        unit_key = "PM25Unit" if sensor_type == 2 else "PM10Unit"
        return "" if _ai(attrs, unit_key, 0) == 0 else "ug/m³"
    if sensor_type == 4:
        if _ai(attrs, "WindGrade", 0) != 0:
            return "" if _ai(attrs, "WindSpeedDisplayUnit", 0) == 0 else "级"
        if _ai(attrs, "GradeName", 0) != 0:
            return ""
        if _ai(attrs, "WindSpeedDisplayUnit", 0) == 0:
            return ""
        wind_unit = _ai(attrs, "WindUnit", 1)
        return {0: "MPH", 1: "m/s", 2: "km/s"}.get(wind_unit, "km/s")
    if sensor_type == 6:
        return "" if _ai(attrs, "NoiseUnit", 0) == 0 else "dB"
    if sensor_type == 7:
        return "" if _ai(attrs, "PressureUnit", 0) == 0 else "kPa"
    if sensor_type == 8:
        return "Lux" if _ai(attrs, "LightIntensityUnit", 0) != 0 else ""
    if sensor_type == 9:
        return "ml" if _ai(attrs, "RainfallUnit", 0) != 0 else ""
    if sensor_type == 10:
        return "ppm" if _ai(attrs, "Co2Unit", 0) != 0 else ""
    return ""


def _sensor_title_attr(sensor_type: int) -> str:
    return {
        0: "TemperatureTopText", 1: "HumidityTopText", 2: "PM2_5TopText",
        3: "PM10TopText", 4: "WindSpeedTopText", 5: "WindDirectionTopText",
        6: "NoiseTopText", 7: "PressureTopText", 8: "LightIntensityTopText",
        10: "CO2TopText",
    }.get(sensor_type, "")


def _animation_pages(text: str, widths: List[int], view_width: int) -> List[str]:
    """参考实现 HAnimationTextNode::SelectPath(1) 的分页结果。"""
    size = len(widths)
    if size <= 0 or view_width <= 0 or not text:
        return []
    num_list = [0]
    total = 0
    num = 0
    i = 1
    while i <= size:
        total += widths[i - 1]
        if total > view_width:
            if i - num == 1:
                num_list.append(i)
                total = 0
                num = i
            else:
                num_list.append(i - 1)
                total = 0
                num = i - 1
                i -= 1
        i += 1
    if size not in num_list:
        num_list.append(size)
    pages: List[str] = []
    text_index = 0
    for cut in num_list[1:]:
        pages.append(text[text_index:cut])
        text_index = cut
    return pages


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
        self.contexts: List[_WidgetContext] = []
        self.use_lcd_effect = True

    def register_asset(self, raw_name: str, declared_md5: str, widget_type: str,
                       location: str, *, ignore_declared: bool = False) -> str:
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
            widget_type=widget_type, location=location,
            ignore_declared=ignore_declared)
        self.asset_order.append(logical)
        return logical

    # -- 控件 ----------------------------------------------------------

    def build_widget(self, el: ElementTree.Element, location: str,
                     frame_w: int = 0, frame_h: int = 0) -> Optional[ElementTree.Element]:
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
        ctx = _WidgetContext(node=node, plugin_type=raw_type, wtag=wtag, attrs=attrs,
                             files=files, location=location,
                             frame_w=frame_w, frame_h=frame_h)
        if raw_type == "HD_animationText_Plugin":
            ctx.extra_assets["text_widths"] = _list_items(el, "TextWidth")
            ctx.extra_assets["text_attributes"] = _list_items(el, "TextAttribute")
        elif raw_type == "HD_CALENDAR_Plugin":
            ctx.extra_assets["chinese_festivals"] = _list_items(el, "ChineseFestivalV1")
            ctx.extra_assets["gregorian_festivals"] = _list_items(el, "GregorianFestivalV1")
        self._register_widget_assets(ctx)
        self.contexts.append(ctx)
        return node

    def _register_widget_assets(self, ctx: _WidgetContext) -> None:
        attrs, files, wtag = ctx.attrs, ctx.files, ctx.wtag
        if ctx.plugin_type == "HD_CALENDAR_Plugin":
            return  # 农历控件的 __FileList__ 是制作机预览缓存，协议由设备渲染
        if wtag == "Image":
            if files and files[0][0]:
                declared = attrs.get("FileMd5", "") or files[0][2]
                ctx.primary_asset = self.register_asset(files[0][0], declared, wtag, ctx.location)
            if not ctx.primary_asset:
                self.missing_refs.append(f"{ctx.location}: 图片控件未在 __FileList__ 中引用素材")
        elif wtag == "Video":
            raw = (files[0][0] if files and files[0][0] else attrs.get("FileMd5", ""))
            declared = attrs.get("FileMd5", "") or (files[0][2] if files else "")
            if raw:
                ctx.primary_asset = self.register_asset(raw, declared, wtag, ctx.location)
            if not ctx.primary_asset:
                self.missing_refs.append(f"{ctx.location}: 视频控件未在 __FileList__ 中引用素材")
        elif wtag == "Text":
            for fname, _key, fmd5 in files:
                if not fname:
                    continue
                key = self.register_asset(fname, fmd5, wtag, ctx.location)
                ctx.extra_assets.setdefault("files", []).append(key)
        elif wtag == "Clock":
            # 时钟普通/数字模式：预渲染图仅制作机预览，不下发；图片时钟才引用 5 个部件
            if str(attrs.get("ClockType") or attrs.get("PictrueClockType") or "0") == "2":
                parts: Dict[str, str] = {}
                for fname, key, fmd5 in files:
                    field_name = _CLOCK_PICTURE_KEYS.get((key or "").strip().lower())
                    if field_name and fname:
                        parts[field_name] = self.register_asset(
                            fname, fmd5, "Image", ctx.location)
                for field_name, logical_name in _CLOCK_INHERENT_PICTURE.items():
                    if field_name not in parts:
                        parts[field_name] = self.register_asset(
                            logical_name, "", "Image", ctx.location)
                ctx.extra_assets["clock_parts"] = parts
        elif wtag == "Office":
            keys: List[str] = []
            for fname, _key, fmd5 in files:
                if not fname:
                    continue
                # 参考实现以页面图片实际内容 md5 命名上传，boo 里旧 MD5 仅用于定位
                keys.append(self.register_asset(
                    fname, fmd5, "Office", ctx.location, ignore_declared=True))
            ctx.extra_assets["office_files"] = keys
        elif wtag == "AnimationText":
            if _ab(attrs, "CheckPictureFills"):
                for fname, key, fmd5 in files:
                    if (key or "").strip() == "FillImage" and fname:
                        ctx.extra_assets["fg_image"] = self.register_asset(
                            fname, fmd5, "Image", ctx.location)
                        break
            if _ab(attrs, "CheckNeonBg") and _ai(attrs, "NeonEffect", 0) > 28:
                for fname, key, fmd5 in files:
                    if (key or "").strip() == "NeonGifPath" and fname:
                        ctx.extra_assets["bg_image"] = self.register_asset(
                            fname, fmd5, "Image", ctx.location)
                        break
        elif wtag == "HdmiIn":
            if _ai(attrs, "NoSignalDisplay", 0) == 2:
                icon = attrs.get("NoSignalIconPath", "")
                if icon:
                    ctx.extra_assets["no_signal_icon"] = self.register_asset(
                        icon, "", "Image", ctx.location)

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
        frame_w = _ai(attrs, "Width", 0)
        frame_h = _ai(attrs, "Height", 0)
        children = _children_list(node)
        for child in el:
            if child.tag != "Node":
                continue
            child_attrs = _attr_map(child)
            child_name = child_attrs.get("__NAME__") or child.get("Type", "")
            widget = self.build_widget(child, f"{location}/{child_name}", frame_w, frame_h)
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
        self.use_lcd_effect = attrs.get("NewSpecialEffect", "") != "close"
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

    def _asset(self, key: str) -> Optional[BooAsset]:
        return self.assets.get(key) if key else None

    def _asset_name(self, key: str) -> str:
        asset = self._asset(key)
        return asset.name if asset else ""

    # -- 素材解析 --------------------------------------------------------

    def _locate_local_file(self, asset: BooAsset) -> str:
        origin = asset.origin_path.strip()
        if not origin:
            return ""
        candidates: List[str] = []
        local = origin
        if not os.path.isabs(local):
            local = os.path.join(self.boo_dir, local.replace("/", os.sep))
        candidates.append(os.path.normpath(local))
        base = _basename(origin)
        if base:
            candidates.append(os.path.join(self.boo_dir, base))
            if asset.widget_type == "Office":
                # 参考实现 Table 页面图由 HDPlayer 生成在 outputpath/Table/<md5>.png；
                # 导出 boo 只带绝对路径，跨机器时按同名缓存兜底（软链接缓存，不修改）。
                local_app = os.environ.get("LOCALAPPDATA", "")
                if local_app and os.path.isdir(local_app):
                    try:
                        entries = os.listdir(local_app)
                    except OSError:
                        entries = []
                    for entry in entries:
                        if not entry.lower().startswith("hdplayer"):
                            continue
                        candidates.append(os.path.join(
                            local_app, entry, "HDPlayer", "outputpath", "Table", base))
                        candidates.append(os.path.join(
                            local_app, entry, "outputpath", "Table", base))
        for candidate in candidates:
            if candidate and os.path.isfile(candidate):
                return candidate
        return candidates[0] if candidates else ""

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
            local = self._locate_local_file(asset)
            asset.local_path = local or asset.origin_path
            if not asset.origin_path or not os.path.isfile(local):
                missing.append(f"{asset.name}（boo 引用路径: {asset.origin_path or '空'}）")
                continue
            asset.exists = True
            asset.size = os.path.getsize(local)
            asset.md5 = _md5_file(local)
            if asset.widget_type == "Office":
                # 参考实现以页面图片实际内容 md5 作为上传逻辑名（旧清单 md5 不作为校验）
                ext = os.path.splitext(asset.name)[1] or ".png"
                asset.name = f"{asset.md5}{ext}"
            if (asset.declared_md5 and not asset.ignore_declared
                    and asset.declared_md5.lower() != asset.md5):
                mismatches.append(
                    f"{asset.name} md5 与 boo FileMd5 不一致：boo {asset.declared_md5.lower()}，"
                    f"本地 {asset.md5}（{asset.origin_path}）")
            resolved.append(BooResolvedFile(
                name=asset.name, local_path=local, md5=asset.md5, size=asset.size))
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
                missing.append(f"{asset.name}（boo 引用路径: {asset.origin_path or '空'}）")
                continue
            package_name, size, actual_md5 = found
            asset.exists = True
            asset.size = size
            asset.md5 = actual_md5
            asset.package_path = package_name
            if asset.widget_type == "Office":
                ext = os.path.splitext(asset.name)[1] or ".png"
                asset.name = f"{asset.md5}{ext}"
            expected = (asset.declared_md5 or "").strip().lower()
            if not expected:
                stem = posixpath.splitext(name)[0].lower()
                if len(stem) == 32 and all(ch in "0123456789abcdef" for ch in stem):
                    expected = stem
                    asset.declared_md5 = expected
            if expected and not asset.ignore_declared and expected != actual_md5:
                mismatches.append(
                    f"{asset.name} md5 与 boo 清单不一致：清单 {expected}，包内 {actual_md5}"
                    f"（{package_name}）")
            resolved.append(BooResolvedFile(
                name=asset.name, local_path="", md5=actual_md5, size=size))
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

    # -- 控件内容（参考实现 UpdateJsonNode） -----------------------------

    def finalize_widgets(self) -> None:
        for ctx in self.contexts:
            content = self._build_content(ctx)
            _add_scalar(ctx.node, "String", "mContentJson",
                        json.dumps(content, ensure_ascii=False, separators=(",", ":")))

    def _build_content(self, ctx: _WidgetContext) -> Dict[str, Any]:
        wtag = ctx.wtag
        if ctx.plugin_type == "HD_CALENDAR_Plugin":
            return self._content_calendar(ctx)
        if wtag == "Image":
            return self._content_image(ctx)
        if wtag == "Video":
            return self._content_video(ctx)
        if wtag == "Text":
            return self._content_text(ctx)
        if wtag == "Clock":
            return self._content_clock(ctx)
        if wtag == "Timer":
            return self._content_timer(ctx)
        if wtag == "Weather":
            return self._content_weather(ctx)
        if wtag == "Sensor":
            return self._content_sensor(ctx)
        if wtag == "Office":
            return self._content_office(ctx)
        if wtag == "EWatch":
            return self._content_ewatch(ctx)
        if wtag == "QrCode":
            return self._content_qrcode(ctx)
        if wtag == "Neon":
            return self._content_neon(ctx)
        if wtag == "DynamicData":
            return self._content_dynamic_data(ctx)
        if wtag == "AnimationText":
            return self._content_animation_text(ctx)
        if wtag == "Html":
            return self._content_html(ctx)
        if wtag == "HdmiIn":
            return self._content_hdmi_in(ctx)
        if wtag == "LiveStream":
            return {"url": ctx.attrs.get("Url", "")}
        return {}

    def _content_image(self, ctx: _WidgetContext) -> Dict[str, Any]:
        asset = self._asset(ctx.primary_asset)
        keep_ratio = _ab(ctx.attrs, "KeepRatio")
        content: Dict[str, Any] = {
            "image": asset.name if asset else "",
            "keepAspectRatio": keep_ratio,
            "dataSourceKey": ctx.attrs.get("DataSource", ""),
        }
        effect = _photo_effect(ctx.attrs, self.use_lcd_effect, ctx.frame_w, ctx.frame_h)
        if effect is None:
            raise BooProgramError(
                "转换节目",
                f"{ctx.location}: 无法识别的图片特效 DispEffect={ctx.attrs.get('DispEffect', '')}")
        content["effect"] = effect
        if asset is not None and is_sample_image_md5(asset.md5):
            content["fit"] = "tile"
        return content

    def _content_video(self, ctx: _WidgetContext) -> Dict[str, Any]:
        asset = self._asset(ctx.primary_asset)
        return {
            "video": asset.name if asset else "",
            "keepAspectRatio": _ab(ctx.attrs, "UseRatio"),
            "srcRowCount": _ai(ctx.attrs, "VFoldNumber", 0),
            "volume": _ai(ctx.attrs, "Volume", 0),
            "dataSourceKey": ctx.attrs.get("dataSource", ""),
        }

    def _content_text(self, ctx: _WidgetContext) -> Dict[str, Any]:
        attrs = ctx.attrs
        text = _decode_play_text(attrs)
        content: Dict[str, Any] = {}
        if text:
            content["content"] = text
        if not _ab(attrs, "TransBgColor"):
            try:
                raw = int(str(attrs.get("EditBgColor", "0")).strip()) & 0xFFFFFFFF
                red, green, blue = raw & 0xFF, (raw >> 8) & 0xFF, (raw >> 16) & 0xFF
                content["background"] = f"#ff{red:02x}{green:02x}{blue:02x}"
            except ValueError:
                pass
        if _ab(attrs, "ColorfulTextEnable"):
            content["dazzleStyle"] = _ai(attrs, "ColorfulTextIndex", 0)
            content["dazzleSpeed"] = int(math.ceil(_ai(attrs, "ColorfulTextSpeed", 0) / 1000.0))
        files = [self._asset_name(key) for key in ctx.extra_assets.get("files", [])]
        content["files"] = files
        effect = _text_effect(attrs, self.use_lcd_effect, ctx.frame_w, ctx.frame_h)
        if effect is None:
            raise BooProgramError(
                "转换节目",
                f"{ctx.location}: 无法识别的文字特效 DispEffect={attrs.get('DispEffect', '')}")
        content["effect"] = effect
        content["alignment"] = _alignment_of(attrs.get("ContentHAlign"))
        font_style = _text_font_style(attrs)
        if font_style:
            content["fontStyle"] = font_style
        if _ab(attrs, "EnableTTS"):
            content["enableTTS"] = True
        return content

    def _content_clock(self, ctx: _WidgetContext) -> Dict[str, Any]:
        attrs = ctx.attrs
        clock_type_raw = _ai(attrs, "ClockType", 0)
        content: Dict[str, Any] = {
            "timeAdjust": _clock_time_adjust(attrs),
            "language": "zh" if "Asia/" in attrs.get("LcdTimeZone", "") or not attrs.get("LcdTimeZone") else "en",
            "timeZone": attrs.get("LcdTimeZone", ""),
        }
        if clock_type_raw == 0:
            # 模拟时钟
            content["clockType"] = 1
            week_format = _ai(attrs, "AnalogWeekFormat", 0)
            font_name = attrs.get("AnalogTopTextFName", "")
            content["fixedText"] = attrs.get("AnalogTopText", "") if _ab(attrs, "Analog_TopTexy_d") else ""
            content["fontName"] = font_name
            content["textSize"] = _point_to_pixel(_ai(attrs, "AnalogTopTextFSize", 0))
            content["textColor"] = _bgr_color_hex(attrs.get("AnalogTopTextColor"))
            content["fixedTextColor"] = content["textColor"]
            content["dateColor"] = _bgr_color_hex(attrs.get("AnalogDateColor"))
            content["timeColor"] = _bgr_color_hex(attrs.get("AnalogAMPMColor"))
            content["weekColor"] = _bgr_color_hex(attrs.get("AnalogWeekColor"))
            content["lunarColor"] = _bgr_color_hex(attrs.get("AnalogLunarColor"))
            show: List[str] = []
            if _ab(attrs, "Analog_Lunar_d"):
                show.append("lunar")
            if _ab(attrs, "AnalogSwapArea"):
                if _ab(attrs, "Analog_Week_d"):
                    show.append("week")
                if _ab(attrs, "Analog_Date_d"):
                    show.append("date")
            else:
                if _ab(attrs, "Analog_Date_d"):
                    show.append("date")
                if _ab(attrs, "Analog_Week_d"):
                    show.append("week")
            content["show"] = show
            content["spacing"] = _ai(attrs, "AnalogSpace", 0)
            content["analog"] = {
                "hourScaleType": _ai(attrs, "HourScaleType", 0),
                "hourScaleColor": _bgr_color_hex(attrs.get("HourScaleColor")),
                "minuteScaleType": _ai(attrs, "MinuteScaleType", 0),
                "minuteScaleColor": _bgr_color_hex(attrs.get("MinuteScaleColor")),
                "hourHandType": _ai(attrs, "HourRectType", 0),
                "hourHandColor": _bgr_color_hex(attrs.get("HourHandColor")),
                "minuteHandType": _ai(attrs, "MinuteRectType", 0),
                "minuteHandColor": _bgr_color_hex(attrs.get("MinuteHandColor")),
                "secondHandType": _ai(attrs, "SecondRectType", 0),
                "secondHandColor": _bgr_color_hex(attrs.get("SecondHandColor")),
                "showAmPm": _ab(attrs, "Analog_AMPM_d"),
                "amPmColor": _bgr_color_hex(attrs.get("AnalogAMPMColor")),
            }
            date_format, calendar = _clock_date_format(_ai(attrs, "AnalogDateType", 0), attrs)
            fmt: Dict[str, Any] = {
                "dateFormat": date_format,
                "lunarFormat": _clock_lunar_format(_ai(attrs, "LunarFormat", 0)),
                "weekFormat": week_format,
                "customWeek": _clock_week_custom(week_format),
            }
            if calendar is not None:
                content["calendar"] = calendar
            content["format"] = fmt
        elif clock_type_raw == 2:
            # 图片时钟
            content["clockType"] = 2
            content["show"] = []
            content["spacing"] = _ai(attrs, "DigitalSpace", 0)
            content["multiLine"] = not _ab(attrs, "DigitalDisplayMode")
            content["fixedText"] = attrs.get("DigitalTopText", "") if _ab(attrs, "Digital_TopTexy_d") else ""
            content["fontName"] = attrs.get("DigitalTimeFName", "")
            content["textSize"] = _point_to_pixel(_ai(attrs, "DigitalTopTextFSize", 0))
            content["textColor"] = _bgr_color_hex(attrs.get("DigitalTopTextColor"))
            content["fixedTextColor"] = content["textColor"]
            content["dateColor"] = _bgr_color_hex(attrs.get("DigitalDateColor"))
            content["timeColor"] = _bgr_color_hex(attrs.get("DigitalTimeColor"))
            content["weekColor"] = _bgr_color_hex(attrs.get("DigitalWeekColor"))
            content["lunarColor"] = _bgr_color_hex(attrs.get("DigitalLunarColor"))
            parts = ctx.extra_assets.get("clock_parts", {})
            picture = {field: self._asset_name(parts.get(field, ""))
                       for field in _CLOCK_PICTURE_FIELDS if parts.get(field)}
            if picture:
                content["picture"] = picture
            date_format, calendar = _clock_date_format(_ai(attrs, "DigitalDateType", 0), attrs)
            fmt = {
                "dateFormat": date_format,
                "lunarFormat": _clock_lunar_format(_ai(attrs, "LunarFormat", 0)),
                "timeFormat": _clock_time_format(attrs),
                "weekFormat": _ai(attrs, "DigitalWeekformat", 0),
                "customWeek": _clock_week_custom(_ai(attrs, "DigitalWeekformat", 0)),
            }
            if calendar is not None:
                content["calendar"] = calendar
            content["format"] = fmt
        else:
            # 数字时钟（ClockType=1；boo 默认值 1 也落此分支）
            content["clockType"] = 0
            week_type = _ai(attrs, "DigitalWeekformat", 0)
            content["fixedText"] = attrs.get("DigitalTopText", "") if _ab(attrs, "Digital_TopTexy_d") else ""
            content["fontName"] = attrs.get("DigitalTimeFName", "")
            content["textSize"] = _point_to_pixel(_ai(attrs, "DigitalTopTextFSize", 16))
            content["textColor"] = _bgr_color_hex(attrs.get("DigitalTopTextColor"))
            content["fixedTextColor"] = content["textColor"]
            content["dateColor"] = _bgr_color_hex(attrs.get("DigitalDateColor"))
            content["timeColor"] = _bgr_color_hex(attrs.get("DigitalTimeColor"))
            content["weekColor"] = _bgr_color_hex(attrs.get("DigitalWeekColor"))
            content["lunarColor"] = _bgr_color_hex(attrs.get("DigitalLunarColor"))
            show = []
            if _ab(attrs, "DigitalSwapArea"):
                if _ab(attrs, "Digital_Date_d"):
                    show.append("date")
                if _ab(attrs, "Digital_Week_d"):
                    show.append("week")
            else:
                if _ab(attrs, "Digital_Week_d"):
                    show.append("week")
                if _ab(attrs, "Digital_Date_d"):
                    show.append("date")
            if _ab(attrs, "Digital_Time_d"):
                show.append("time")
            if _ab(attrs, "Digital_Lunar_d"):
                show.append("lunar")
            content["show"] = show
            content["spacing"] = _ai(attrs, "DigitalSpace", 0)
            content["multiLine"] = not _ab(attrs, "DigitalDisplayMode")
            date_format, calendar = _clock_date_format(_ai(attrs, "DigitalDateType", 0), attrs)
            fmt = {
                "dateFormat": date_format,
                "lunarFormat": _clock_lunar_format(_ai(attrs, "LunarFormat", 0)),
                "timeFormat": _clock_time_format(attrs),
                "weekFormat": week_type,
                "customWeek": _clock_week_custom(week_type),
            }
            if calendar is not None:
                content["calendar"] = calendar
            content["format"] = fmt
        return content

    def _content_calendar(self, ctx: _WidgetContext) -> Dict[str, Any]:
        attrs = ctx.attrs
        show: List[str] = []
        if _ab(attrs, "Digital_ChineseEra_d"):
            show.append("ChineseEra")
        if _ab(attrs, "Digital_Lunar_d"):
            show.append("lunar")
        if _ab(attrs, "Digital_SolarTerms_d"):
            show.append("SolarTerms")
        if _ab(attrs, "Digital_Festival_d"):
            show.append("Holiday")

        # 节假日列表由 build_widget 从原 boo 节点读取后放入 extra_assets
        holidays: List[Dict[str, Any]] = []
        for item in ctx.extra_assets.get("chinese_festivals", []):
            date = str(item.get("date", "")).split("-")
            if len(date) >= 2:
                holidays.append({"calendar": 2, "month": date[0],
                                 "dayOfMonth": date[1], "name": item.get("festival", "")})
        for item in ctx.extra_assets.get("gregorian_festivals", []):
            date = str(item.get("date", "")).split("-")
            if len(date) >= 2:
                holidays.append({"calendar": 0, "month": date[0],
                                 "dayOfMonth": date[1], "name": item.get("festival", "")})
        content: Dict[str, Any] = {
            "calendar": 0,
            "fixedText": attrs.get("DigitalTopText", "") if _ab(attrs, "Digital_TopText_d") else "",
            "multiLine": not _ab(attrs, "DigitalDisplayMode"),
            "language": "zh",
            "spacing": _ai(attrs, "DigitalSpace", 0),
            "show": show,
            "fontName": attrs.get("DigitalTopTextFName", ""),
            "textSize": _point_to_pixel(_ai(attrs, "DigitalTopTextFSize", 16)),
            "textColor": _bgr_color_hex(attrs.get("DigitalTopTextColor")),
            "fixedTextColor": _bgr_color_hex(attrs.get("DigitalTopTextColor")),
            "chineseEraColor": _bgr_color_hex(attrs.get("ChineseEraColor")),
            "solarTermsColor": _bgr_color_hex(attrs.get("SolarTermsColor")),
            "holidayColor": _bgr_color_hex(attrs.get("FestivalColor")),
            "lunarColor": _bgr_color_hex(attrs.get("LunarColor")),
            "holidays": holidays,
            "separator": ",",
        }
        return content

    def _content_timer(self, ctx: _WidgetContext) -> Dict[str, Any]:
        attrs = ctx.attrs
        target_time = attrs.get("TargetTime", "")
        parsed = None
        try:
            parsed = datetime.strptime(target_time, "%Y/%m/%d %H:%M:%S")
        except ValueError:
            parsed = None
        if parsed is not None:
            timestamp = int(parsed.timestamp() * 1000)
        else:
            timestamp = 0
        time_type = _ai(attrs, "TimeType", 0)
        mode = 0
        if time_type == 0:
            hour = parsed.hour if parsed else 0
            minute = parsed.minute if parsed else 0
            second = parsed.second if parsed else 0
            days = _ai(attrs, "Date", 0)
            timestamp = (hour * 3600 + minute * 60 + second + days * 86400) * 1000
            mode = 2
        elif time_type == 1:
            mode = 1
        content: Dict[str, Any] = {"targetTime": timestamp, "mode": mode}
        multi_line = _ab(attrs, "DisplayMode")
        style = _ai(attrs, "DispalyStyle", 0)
        unit_interval = _ai(attrs, "UnitInterval", 0)
        wrap = "\n" if multi_line else ""
        space = " " * max(0, unit_interval)
        single_point = ""
        if style == 3:
            wrap = space if multi_line else ""
            single_point = "."
        year_unit = {0: "年", 1: "年", 2: "Years", 3: ":", 4: "年"}.get(style, "")
        day_unit = {0: "天", 1: "天", 2: "Days", 3: ":", 4: "日"}.get(style, "")
        hour_unit = {0: "时", 1: "時", 2: "Hours", 3: ":", 4: "时"}.get(style, "")
        minute_unit = {0: "分", 1: "分", 2: "Minutes", 3: ":", 4: "分"}.get(style, "")
        second_unit = {0: "秒", 1: "秒", 2: "Seconds", 3: ":", 4: "秒"}.get(style, "")
        has_year = _ab(attrs, "Year")
        has_day = _ab(attrs, "Day")
        has_hour = _ab(attrs, "Hour")
        has_minute = _ab(attrs, "Minute")
        has_second = _ab(attrs, "SetSecond")
        has_ms = _ab(attrs, "Millisecond")
        fmt = ""
        if has_year:
            split = wrap if multi_line else space
            if style == 3 and not (has_day or has_hour or has_minute or has_second):
                fmt += "{yy}"
            else:
                fmt += "{yy}" + year_unit + split
        if has_day:
            if multi_line and not has_hour:
                split = wrap
            else:
                split = space
            if style == 3 and not (has_hour or has_minute or has_second):
                fmt += "{dd}"
            else:
                fmt += "{dd}" + day_unit + split
        if has_hour:
            split = wrap if multi_line else space
            if style == 3 and not (has_minute or has_second):
                fmt += "{HH}"
            else:
                fmt += "{HH}" + hour_unit + split
        if has_minute:
            if multi_line and not has_second and not has_ms:
                split = wrap
            else:
                split = space
            if style == 3 and not has_second:
                fmt += "{mm}"
            else:
                fmt += "{mm}" + minute_unit + split
        if has_second:
            split = space if has_ms else ""
            if style == 3:
                split = ""
            fmt += "{ss}" + second_unit + split
        if has_ms:
            fmt += single_point + "{SSS}"
        content["format"] = fmt
        content["title"] = attrs.get("TopText", "")
        content["spacing"] = _ai(attrs, "Space", 0)
        content["multiLine"] = multi_line
        align_value = _ai(attrs, "ContentAlign", 0)
        content["alignment"] = {0: "center", 1: "top|center", 2: "bottom|center"}.get(
            align_value, "center")
        content["fontStyle"] = _font_style_obj(
            attrs.get("TimeText_f_name", ""),
            _bgr_color_hex(attrs.get("TimeTextColor")),
            _point_to_pixel(_ai(attrs, "TimeText_f_size", 0)),
            _ai(attrs, "TimeText_f_bold", 0), _ai(attrs, "TopText_f_italic", 0),
            _ai(attrs, "TimeText_f_undline", 0))
        content["titleFontStyle"] = _font_style_obj(
            attrs.get("Toptext_f_name", ""),
            _bgr_color_hex(attrs.get("TopTextColor")),
            _point_to_pixel(_ai(attrs, "TopText_f_size", 0)),
            _ai(attrs, "TopText_f_bold", 0), _ai(attrs, "TopText_f_italic", 0),
            _ai(attrs, "TopText_f_undline", 0))
        content["timeFontStyle"] = _font_style_obj(
            attrs.get("TimeText_f_name", ""),
            _bgr_color_hex(attrs.get("TimeColor")),
            _point_to_pixel(_ai(attrs, "TimeText_f_size", 0)),
            _ai(attrs, "TimeText_f_bold", 0), _ai(attrs, "TimeText_f_italic", 0),
            _ai(attrs, "TimeText_f_undline", 0))
        content["accumulate"] = _ab(attrs, "AccumulateTime")
        return content

    def _content_weather(self, ctx: _WidgetContext) -> Dict[str, Any]:
        attrs = ctx.attrs
        content: Dict[str, Any] = {}
        show: List[str] = []
        item_styles: Dict[str, Any] = {}
        style = 0

        def add_item(flag: str, show_name: str, style_key: str, prefix: str):
            if not _ab(attrs, flag):
                return
            show.append(show_name)
            item_styles[style_key] = _font_style_obj(
                attrs.get(f"{prefix}FontName", ""),
                _bgr_color_hex(attrs.get(f"{prefix}FontColour")),
                _ai(attrs, f"{prefix}FontSize", 16),
                _ai(attrs, f"{prefix}FontBold", 0), _ai(attrs, f"{prefix}FontItalic", 0),
                _ai(attrs, f"{prefix}FontUnderline", 0))

        if _ai(attrs, "isNewVersion", 0) == 0:
            content["fontStyle"] = {"fontName": attrs.get("CityFontName", "")}
            display_style = _ai(attrs, "DisplayStyle", 0)
            if display_style == 0:
                content["speed"] = _reverse_speed(_ai(attrs, "MoveSpeed", 0), 1)
            if display_style in (0, 1):
                add_item("ChooseCity", "city", "city", "City")
                add_item("ChooseDate", "date", "date", "Date")
                add_item("ChooseTemperature", "tmpRange", "tmpRange", "Temperature")
                add_item("ChooseWeather", "cond", "condition", "Weather")
                add_item("ChooseWindSpeedAndDirection", "wind", "wind", "WindDirection")
                add_item("ChooseHumidity", "hum", "humidity", "Humidity")
                add_item("ChooseAirQuality", "aqi", "aqi", "AirQuality")
                add_item("ChoosePM25", "pm2_5", "pm2_5", "PM25")
                content["show"] = show
                content["itemStyles"] = item_styles
                content["tmpUnit"] = _ai(attrs, "TemperatureUnitSymbol", 0)
                content["spacing"] = _ai(attrs, "IntervalSpace", 0)
                content["multiLine"] = display_style == 1
                justify = _ai(attrs, "justifyText", 0)
                content["alignment"] = "left" if justify == 1 else ("right" if justify == 2 else "center")
                if display_style == 0:
                    content["alignment"] = "center"
            elif display_style == 2:
                style = 1
                if _ai(attrs, "graphicColor", 0) == 0:
                    content["bgColor"] = "#00000000"
                else:
                    content["bgColor"] = _bgr_color_hex(attrs.get("graphicColor"))
        else:
            display_style = _ai(attrs, "DisplayStyle", 0)
            if display_style == 1:
                content["speed"] = _reverse_speed(_ai(attrs, "MoveSpeed", 0), 1)
            exquisite = _ai(attrs, "newExquisiteDisplayType", 0) > 2
            if exquisite:
                style = 2
                color = _bgr_color_hex(attrs.get("newExquisiteDisplayColor1"))
                content["bgColor"] = "#00000000" if _ai(attrs, "newExquisiteDisplayColor1", 0) == 0 else color
                content["exquisiteStyle"] = _ai(attrs, "newExquisiteDisplayType", 0) - 2
                content["fontStyle"] = {
                    "fontName": attrs.get("CityFontName", ""),
                    "color": _bgr_color_hex(attrs.get("newExquisiteDisplayFontColor")),
                }
                content["customWeek"] = list(_WEEK_NAMES_ZH)
            else:
                add_item("ChooseCity", "city", "city", "City")
                add_item("ChooseDate", "date", "date", "Date")
                add_item("ChooseTemperature", "tmpRange", "tmpRange", "Temperature")
                add_item("ChooseWeather", "cond", "condition", "Weather")
                add_item("ChooseWindSpeedAndDirection", "wind", "wind", "WindDirection")
                add_item("ChooseHumidity", "hum", "humidity", "Humidity")
                add_item("ChooseAirQuality", "aqi", "aqi", "AirQuality")
                add_item("ChoosePM25", "pm2_5", "pm2_5", "PM25")
            content["show"] = show
            content["itemStyles"] = item_styles
            content["tmpUnit"] = _ai(attrs, "TemperatureUnitSymbol", 0)
            content["spacing"] = _ai(attrs, "IntervalSpace", 0)
            content["descSpacing"] = 0 if display_style == 1 else _ai(attrs, "LateralIntervalSpace", 0)
            content["multiLine"] = display_style == 0
            content["alignColon"] = _ab(attrs, "colonAlign")
            content["showDesc"] = 2 if _ai(attrs, "addPrefix", 0) == 0 else 1
            justify = _ai(attrs, "justifyText", 0)
            content["alignment"] = "left" if justify == 1 else ("right" if justify == 2 else "center")
            if display_style == 1:
                content["alignment"] = "center"
        dis = _to_lcd_effect(_ai(attrs, "ShiftInEffect", 0))
        if dis == 255:
            dis = 0
        if dis == -1:
            raise BooProgramError(
                "转换节目",
                f"{ctx.location}: 无法识别的天气特效 ShiftInEffect={attrs.get('ShiftInEffect', '')}")
        effect: Dict[str, Any] = {"effectType": dis}
        if _ab(attrs, "HeadCloseToTail"):
            effect["endToEnd"] = True
        effect["moveByFrame"] = True
        effect["speed"] = _reverse_speed(_ai(attrs, "ContinueSpeed", 0))
        _apply_lcd_led_effect(effect, _ai(attrs, "ShiftInEffect", 0),
                              _ai(attrs, "ShiftOutEffect", 0),
                              _ai(attrs, "ShiftInSpeed", 0), _ai(attrs, "ShiftOutSpeed", 0),
                              _ai(attrs, "HoldTime", 0), ctx.frame_w, ctx.frame_h)
        content["effect"] = effect
        content["strings"] = dict(_WEATHER_STRINGS)
        content["style"] = style
        content["cityCode"] = attrs.get("AreaID", "")
        content["cityName"] = attrs.get("CustomAreaNam", "")
        content["language"] = "zh"
        return content

    def _content_sensor(self, ctx: _WidgetContext) -> Dict[str, Any]:
        attrs = ctx.attrs
        sensor_type = _ai(attrs, "SensorType", 0)
        content: Dict[str, Any] = {
            "type": sensor_type,
            "multiLine": _ab(attrs, "MultiDisplay"),
            "swap": _ab(attrs, "SwapPos"),
            "spacing": _ai(attrs, "Space", 0) if _ab(attrs, "MultiDisplay") else 0,
            "adjust": _af(attrs, "AdjustValue", 0.0),
            "showLevel": _ab(attrs, "ShowLevel"),
            "highPrecision": _ab(attrs, "HighPrecision"),
            "tempUnit": _ai(attrs, "TempUnit", 0),
            "windUnit": _ai(attrs, "WindUnit", 0),
            "windGrade": _ab(attrs, "WindGrade"),
            "windName": _ab(attrs, "GradeName"),
        }
        items: List[Dict[str, Any]] = []
        item_defs = (
            ("HDTemperature", 0), ("HDHumidity", 1), ("HDPM2_5", 2), ("HDPM10", 3),
            ("HDWindSpeed", 4), ("HDWindDirection", 5), ("HDNoise", 6),
            ("HDPressure", 7), ("HDLightIntensity", 8), ("HDCO2", 10),
        )
        for flag, item_type in item_defs:
            if not _ab(attrs, flag):
                continue
            items.append({
                "type": item_type,
                "title": attrs.get(_sensor_title_attr(item_type), ""),
                "unit": _sensor_unit(attrs, item_type),
                "adjust": _af(attrs, "AdjustValue", 0.0),
                "spacing": 0 if _ab(attrs, "MultiDisplay") else _ai(attrs, "Space", 0),
                "swap": _ab(attrs, "SwapPos"),
                "highPrecision": _ab(attrs, "HighPrecision"),
            })
        if items:
            content["items"] = items
        else:
            content["type"] = -1
        content["separator"] = attrs.get("SeparatorText", "")
        content["align"] = 2
        effect = _simple_effect(attrs, self.use_lcd_effect, ctx.frame_w, ctx.frame_h)
        if effect is None:
            raise BooProgramError(
                "转换节目",
                f"{ctx.location}: 无法识别的传感器特效 DispEffect={attrs.get('DispEffect', '')}")
        content["effect"] = effect
        title_font = _font_style_obj(
            attrs.get("TopTextFontName", ""), _bgr_color_hex(attrs.get("TopTextColor")),
            _ai(attrs, "TopTextFontSize", 16), _ai(attrs, "textBold", 0),
            _ai(attrs, "textItalic", 0), _ai(attrs, "textUnderline", 0))
        sensor_font = _font_style_obj(
            attrs.get("SensorFontName", ""), _bgr_color_hex(attrs.get("SensorColor")),
            _ai(attrs, "SensorFontSize", 16), _ai(attrs, "sensorBold", 0),
            _ai(attrs, "sensorItalic", 0), _ai(attrs, "sensorUnderline", 0))
        content["titleFontStyle"] = title_font
        content["sensorFontStyle"] = sensor_font
        content["fontStyle"] = dict(sensor_font)
        content["strings"] = {
            "title": attrs.get(_sensor_title_attr(sensor_type), ""),
            "unit": _sensor_unit(attrs, sensor_type),
            "unknown": "未知",
            "aqiLevels": list(_SENSOR_AQI),
            "windDirections": list(_SENSOR_WIND_DIRS),
            "windLevels": list(_SENSOR_WIND_LEVELS),
        }
        return content

    def _content_office(self, ctx: _WidgetContext) -> Dict[str, Any]:
        attrs = ctx.attrs
        disp = _disp_effect(attrs)
        interval = _rend_hold_time(attrs) if not _is_continue_move(disp) else 5000
        effect = _simple_effect(attrs, self.use_lcd_effect, ctx.frame_w, ctx.frame_h)
        if effect is None:
            raise BooProgramError(
                "转换节目",
                f"{ctx.location}: 无法识别的表格特效 DispEffect={attrs.get('DispEffect', '')}")
        files = [self._asset_name(key) for key in ctx.extra_assets.get("office_files", [])]
        return {"interval": interval, "effect": effect, "files": files}

    def _content_ewatch(self, ctx: _WidgetContext) -> Dict[str, Any]:
        attrs = ctx.attrs
        content: Dict[str, Any] = {}
        if _ai(attrs, "NewVersio", 0) == 1:
            align_map = {1: "bottom", 2: "top"}
            content["lineAlign"] = align_map.get(_ai(attrs, "DateWithTimeAlignment", 0), "center")
            content["spacing"] = _ai(attrs, "DateWithTimeInterval", 0) + 2
            components: List[Dict[str, Any]] = []
            show_second = _ai(attrs, "ShowSecond", 0)
            millis = _ai(attrs, "ShowMillisecond", 0)
            if show_second == 0:
                components.append({
                    "name": "time", "textSize": _ai(attrs, "TimeTextSize", 0),
                    "textColor": _bgr_color_hex(attrs.get("TimeTextColor")),
                    "strokeColor": _bgr_color_hex(attrs.get("TimeStrokeColor")),
                    "format": 0,
                })
            elif show_second == 1:
                components.append({
                    "name": "time", "textSize": _ai(attrs, "TimeTextSize", 0),
                    "textColor": _bgr_color_hex(attrs.get("TimeTextColor")),
                    "strokeColor": _bgr_color_hex(attrs.get("TimeStrokeColor")),
                    "format": 2 if millis else 1,
                })
            elif show_second in (2, 3):
                components.append({
                    "name": "date", "textSize": _ai(attrs, "DateTextSize", 0),
                    "textColor": _bgr_color_hex(attrs.get("DateTextColor")),
                    "strokeColor": _bgr_color_hex(attrs.get("DateStrokeColor")),
                    "format": 0 if show_second == 2 else 1,
                })
                components.append({
                    "name": "time", "textSize": _ai(attrs, "TimeTextSize", 0),
                    "textColor": _bgr_color_hex(attrs.get("TimeTextColor")),
                    "strokeColor": _bgr_color_hex(attrs.get("TimeStrokeColor")),
                    "format": 2 if millis else 1,
                })
            content["components"] = components
            content["oblique"] = False
        else:
            content["textSize"] = _ai(attrs, "TextSize", 0)
            content["textColor"] = _bgr_color_hex(attrs.get("TextColor"))
            content["strokeColor"] = _bgr_color_hex(attrs.get("StrokeColor"))
            content["showSecond"] = _ai(attrs, "ShowSecond", 0) == 1
        content["baseColor"] = _argb_color_hex(attrs.get("BaseColor"))
        content["padding"] = _ai(attrs, "Padding", 0)
        alignment = ""
        value = _ai(attrs, "Alignment", 0)
        if value & 0x20:
            alignment = "top"
        if value & 0x84:
            alignment = f"{alignment}|center" if alignment else "center"
        if value & 0x40:
            alignment = f"{alignment}|bottom" if alignment else "bottom"
        if value & 0x01:
            alignment = f"{alignment}|left" if alignment else "left"
        if value & 0x02:
            alignment = f"{alignment}|right" if alignment else "right"
        content["alignment"] = alignment
        return content

    def _content_qrcode(self, ctx: _WidgetContext) -> Dict[str, Any]:
        attrs = ctx.attrs
        level = _ai(attrs, "Level", 2)
        ecl = {0: "L", 1: "M", 2: "Q", 3: "H"}.get(level, "Q")
        return {
            "content": attrs.get("Text", ""),
            "color": _bgr_color_hex(attrs.get("Color")),
            "bgColor": _bgr_color_hex(attrs.get("BackgroundColor")),
            "ecl": ecl,
        }

    def _content_neon(self, ctx: _WidgetContext) -> Dict[str, Any]:
        attrs = ctx.attrs
        return {
            "neonStyle": _ai(attrs, "Effect", 1) - 1,
            "duration": _ai(attrs, "StayTime", 0) * 1000,
        }

    def _content_dynamic_data(self, ctx: _WidgetContext) -> Dict[str, Any]:
        attrs = ctx.attrs
        align_value = _ai(attrs, "ContentAlign", 0)
        alignment = "middle"
        if align_value == 64:
            alignment = "bottom"
        elif align_value == 32:
            alignment = "top"
        content: Dict[str, Any] = {
            "alignment": alignment,
            "html": attrs.get("Html", ""),
            "source": attrs.get("DataSource", ""),
        }
        if not _ab(attrs, "TransBgColor"):
            content["backgroundColor"] = _bgr_color_hex(attrs.get("EditBgColor"))
        span_conditions = attrs.get("SpanConditions", "")
        if span_conditions:
            try:
                parsed = json.loads(span_conditions)
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, list):
                conditions = []
                for span in parsed:
                    if not isinstance(span, dict) or not isinstance(span.get("conditions"), list):
                        continue
                    styles = []
                    for style in span["conditions"]:
                        if not isinstance(style, dict):
                            continue
                        item = {"type": style.get("type", 0)}
                        if isinstance(style.get("expression"), list):
                            item["expression"] = style["expression"]
                        font_style = style.get("fontStyle")
                        if isinstance(font_style, dict):
                            font_obj = dict(font_style)
                            if "color" in font_obj:
                                font_obj["color"] = _bgr_color_hex(font_obj["color"])
                            if "bgColor" in font_obj:
                                font_obj["bgColor"] = _bgr_color_hex(font_obj["bgColor"])
                            item["fontStyle"] = font_obj
                        if "key" in style:
                            item["targetKey"] = style["key"]
                        styles.append(item)
                    if styles:
                        conditions.append({"id": span.get("id", ""), "styleConditions": styles})
                if conditions:
                    content["conditions"] = conditions
        html_style: Dict[str, Any] = {
            "hollow": _ab(attrs, "UseHollow"),
            "letterSpacing": _ai(attrs, "FontSpace", 0),
        }
        if _ab(attrs, "UseStroke"):
            html_style["strokeColor"] = _bgr_color_hex(attrs.get("StrokeColor"))
        content["htmlStyle"] = html_style
        content["pageTurnDirection"] = _ai(attrs, "PageTurnDirection", 0)
        expression_groups: List[Any] = []
        calc = attrs.get("Calculation", "")
        if calc:
            try:
                parsed_calc = json.loads(calc)
            except (ValueError, TypeError):
                parsed_calc = None
            if isinstance(parsed_calc, list):
                expression_groups = parsed_calc
        content["expressionGroups"] = expression_groups
        effect = _simple_effect(attrs, self.use_lcd_effect, ctx.frame_w, ctx.frame_h,
                                cross_fade=True)
        if effect is None:
            raise BooProgramError(
                "转换节目",
                f"{ctx.location}: 无法识别的动态数据特效 DispEffect={attrs.get('DispEffect', '')}")
        content["effect"] = effect
        return content

    def _content_animation_text(self, ctx: _WidgetContext) -> Dict[str, Any]:
        attrs = ctx.attrs
        text = attrs.get("Text", "")
        widths = []
        for item in ctx.extra_assets.get("text_widths", []):
            try:
                widths.append(int(item.get("text_width", "0")))
            except ValueError:
                widths.append(0)
        content: Dict[str, Any] = {"content": text}
        pages = _animation_pages(text, widths, ctx.frame_w)
        if pages:
            content["pages"] = pages
        font_style: Dict[str, Any] = {"fontSize": _point_to_pixel(9)}
        html = attrs.get("HtmlString", "")
        match = re.search(r"<span[^>]*style=(?:\"([^\"]*)\"|'([^']*)')", html, re.IGNORECASE)
        if match:
            style_text = match.group(1) if match.group(1) is not None else match.group(2)
            for part in style_text.split(";"):
                if ":" not in part:
                    continue
                key, value = (piece.strip() for piece in part.split(":", 1))
                key = key.lower()
                if key == "font-family":
                    value = value.strip("'\"")
                    font_style["fontName"] = value
                elif key == "font-size":
                    digits = re.search(r"(\d+)", value)
                    if digits:
                        font_style["fontSize"] = _point_to_pixel(int(digits.group(1)))
        attributes = ctx.extra_assets.get("text_attributes", [])
        if attributes:
            first = attributes[0]
            font_style["color"] = _bgr_color_hex(first.get("Color"))
            font_style["bold"] = _ab(first, "bold")
            font_style["italic"] = _ab(first, "italic")
            font_style["underline"] = _ab(first, "underline")
        else:
            font_style["color"] = "#ff0000"
            font_style["bold"] = False
            font_style["italic"] = False
            font_style["underline"] = False
        content["fontStyle"] = font_style
        content["hollow"] = _ab(attrs, "Hollow")
        content["spacing"] = _ai(attrs, "IntervalSpace", 0)
        if _ab(attrs, "EffectType"):
            effect_index = _ai(attrs, "ContinueStyle", 0)
        else:
            effect_index = 4 + _ai(attrs, "AnimationEffect", 0)
        content["effect"] = effect_index
        content["speed"] = _ai(attrs, "AnimationSpeed", 0)
        content["holdTime"] = _ai(attrs, "HoldTime", 0) * 100
        content["neon"] = _ab(attrs, "CheckNeonBg")
        content["neonStyle"] = _ai(attrs, "NeonEffect", 1) - 1
        content["dazzle"] = _ab(attrs, "CheckDazzle")
        if _ab(attrs, "CheckColorGradient"):
            content["dazzleStyle"] = _ai(attrs, "ColorGradient", 0)
        if ctx.extra_assets.get("fg_image"):
            content["fgImage"] = self._asset_name(ctx.extra_assets["fg_image"])
        if ctx.extra_assets.get("bg_image"):
            content["bgImage"] = self._asset_name(ctx.extra_assets["bg_image"])
        return content

    def _content_html(self, ctx: _WidgetContext) -> Dict[str, Any]:
        attrs = ctx.attrs
        url = attrs.get("WebUrl", "")
        if not url.lower().startswith(("http://", "https://")):
            url = "http://" + url
        return {
            "refreshInterval": _ai(attrs, "RefreshTime", 0) * 100,
            "autoRefresh": _ab(attrs, "TimedRefresh"),
            "maxRefreshCount": _ai(attrs, "maxRefreshCount", 0),
            "url": url,
            "duration": _ai(attrs, "HoldTime", 0) * 100,
            "offsetX": _ai(attrs, "offsetX", 0),
            "offsetY": _ai(attrs, "offsetY", 0),
            "scale": _ai(attrs, "scale", 0),
        }

    def _content_hdmi_in(self, ctx: _WidgetContext) -> Dict[str, Any]:
        attrs = ctx.attrs
        content: Dict[str, Any] = {"duration": _ai(attrs, "HoldTime", 0) * 100}
        if _ab(attrs, "SnaptshotEnable"):
            content["rect"] = {
                "x": _ai(attrs, "X", 0), "y": _ai(attrs, "Y", 0),
                "width": _ai(attrs, "Width", 0), "height": _ai(attrs, "Height", 0),
            }
        no_signal = _ai(attrs, "NoSignalDisplay", 0)
        if no_signal == 1:
            content["textNoSignal"] = attrs.get("NoSignalText", "")
        elif no_signal == 2 and ctx.extra_assets.get("no_signal_icon"):
            content["imageNoSignal"] = self._asset_name(ctx.extra_assets["no_signal_icon"])
        content["channel"] = _ai(attrs, "HDMIINChannelIndex", 0)
        return content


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
    converter.finalize_widgets()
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

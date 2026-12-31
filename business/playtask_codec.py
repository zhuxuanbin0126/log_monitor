#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""设备端 PlayTask.xml + FileList.xml → 协议 PlayTask JSON。

字段映射依据《PlayTask_XML解析文档》§3 与协议《MagicPlayer_PlayTask_Protocol》：
- PlayTask → Program → Area → Widget 层级，XML 标量 ``mName`` 等映射为协议字段；
- 素材引用：XML 控件持设备端全路径，协议以 FileList 里的 ``name``（唯一逻辑名）引用，
  按 path / name / md5 / basename 反查；
- 未知控件类型与缺失素材**显式上报**（``unknown_widgets`` / ``missing_assets``），
  不静默丢弃，由调用方阻断下发。

转换不依赖 Qt，便于离线单测；只读 XML 文本与 ``parse_package`` 的 ``file_list``。
"""

from __future__ import annotations

import json
import os
import posixpath
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from xml.etree import ElementTree

from business.program_package import WIDGET_LABELS
from business.sample_image import is_sample_image_md5

_SCALAR_TAGS = frozenset({"int", "long", "float", "boolean", "String", "string"})

_WEEK_ORDER = ("Mon", "Tues", "Wed", "Thur", "Fri", "Sat", "Sun")
_WEEK_FLAG_OF = {"Mon": 1, "Tues": 2, "Wed": 4, "Thur": 8, "Fri": 16, "Sat": 32, "Sun": 64}

_EXT_FILE_TYPE = {
    ".png": "Image", ".jpg": "Image", ".jpeg": "Image", ".bmp": "Image",
    ".gif": "Image", ".webp": "Image",
    ".mp4": "Video", ".m4v": "Video", ".mkv": "Video", ".avi": "Video",
    ".mov": "Video", ".ts": "Video", ".flv": "Video", ".wmv": "Video",
    ".mpeg": "Video", ".mpg": "Video", ".webm": "Video", ".3gp": "Video",
    ".mp3": "Music", ".wav": "Music", ".aac": "Music", ".flac": "Music", ".ogg": "Music",
    ".ttf": "Font", ".otf": "Font", ".ttc": "Font",
}

PARTIAL_WIDGET_TYPES = frozenset({
    "EWatch", "Timer", "Office", "AnimationText", "Neon", "Sensor", "NetworkData", "Modbus",
})

_FIT_TYPES = ("fill", "center", "stretch", "tile")
_FIT_INT_TO_STR = {
    0: "fill", 1: "center", 2: "stretch", 3: "tile",
    100: "fill", 101: "center", 102: "stretch", 103: "tile",
}

_DEFAULT_EFFECT_SPEC: Dict[str, Any] = {
    "effectType": 0,
    "effectTime": 0,
    "exitEffectType": 255,
    "exitEffectTime": 0,
    "speed": 0,
    "inSpeed": 5,
    "outSpeed": 5,
    "endToEnd": False,
    "speedType": 1,
}


@dataclass
class ConvertResult:
    """XML → PlayTask JSON 的转换结果。"""

    playtask: dict = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)
    unknown_widgets: List[str] = field(default_factory=list)
    missing_assets: List[str] = field(default_factory=list)


def file_type_of(name: str) -> str:
    """按扩展名推断协议 FileInfo.fileType（图片/视频/音频/字体，其余 Other）。"""
    return _EXT_FILE_TYPE.get(os.path.splitext(str(name or ""))[1].lower(), "Other")


# ---------------------------------------------------------------- XML 取值

def _children(node) -> List:
    """``<List name="children">`` 下的子节点。"""
    for child in node:
        if child.tag == "List" and child.get("name") == "children":
            return list(child)
    return []


def _named_list(node, name: str):
    for child in node:
        if child.tag == "List" and child.get("name") == name:
            return child
    return None


def _scalar(node, name: str, default: str = "") -> str:
    for child in node:
        if child.tag in _SCALAR_TAGS and child.get("name") == name:
            return child.get("value", default)
    return default


def _int(node, name: str, default: int = 0) -> int:
    raw = _scalar(node, name, "")
    if raw == "":
        return default
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return default


def _float(node, name: str, default: float = 0.0) -> float:
    raw = _scalar(node, name, "")
    if raw == "":
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _bool(node, name: str, default: bool = False) -> bool:
    raw = _scalar(node, name, "")
    if raw == "":
        return default
    return raw.strip().lower() == "true"


def argb_hex(value: int) -> str:
    """ARGB 整型 → 协议要求的 ``#AARRGGBB`` 字符串。"""
    return "#%08X" % (int(value) & 0xFFFFFFFF)


# ---------------------------------------------------------------- 播控过滤

def _sec_to_hhmmss(sec: int) -> str:
    sec = int(sec)
    if sec < 0 or sec > 86399:
        raise ValueError("sec out of range")
    hour, rem = divmod(sec, 3600)
    minute, second = divmod(rem, 60)
    return f"{hour:02d}:{minute:02d}:{second:02d}"


def _millis_to_date(millis: int) -> str:
    return datetime.fromtimestamp(int(millis) / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def _read_time_ranges(owner) -> List[Dict[str, str]]:
    lst = _named_list(owner, "mTimeRanges")
    if lst is None:
        return []
    out: List[Dict[str, str]] = []
    for item in lst:
        if item.tag != "TimeRange":
            continue
        raw_start, raw_end = _scalar(item, "mStartTime", ""), _scalar(item, "mEndTime", "")
        if raw_start == "" or raw_end == "":
            continue
        try:
            out.append({"startTime": _sec_to_hhmmss(int(float(raw_start))),
                        "endTime": _sec_to_hhmmss(int(float(raw_end)))})
        except ValueError:
            continue
    return out


def _read_play_control(prog) -> Dict[str, Any]:
    """读节目三维过滤（日期/时段/星期）为协议 playControl 字段。"""
    pc: Dict[str, Any] = {}
    date_lst = _named_list(prog, "mDateRanges")
    if date_lst is not None:
        ranges: List[Dict[str, Any]] = []
        for item in date_lst:
            if item.tag != "DateRange":
                continue
            raw_start, raw_end = _scalar(item, "mStartDate", ""), _scalar(item, "mEndDate", "")
            if raw_start == "" or raw_end == "":
                continue
            try:
                entry: Dict[str, Any] = {
                    "startDate": _millis_to_date(int(float(raw_start))),
                    "endDate": _millis_to_date(int(float(raw_end))),
                }
            except (ValueError, OverflowError):
                continue
            sub = _read_time_ranges(item)
            if sub:
                entry["timeRanges"] = sub
            ranges.append(entry)
        if ranges:
            pc["dateRanges"] = ranges

    time_ranges = _read_time_ranges(prog)
    if time_ranges:
        pc["timeRanges"] = time_ranges

    week_lst = _named_list(prog, "mWeekRanges")
    if week_lst is not None:
        weeks: List[Dict[str, Any]] = []
        for item in week_lst:
            if item.tag != "WeekRange":
                continue
            raw_flags = _scalar(item, "mWeekFlags", "")
            if raw_flags == "":
                continue
            try:
                flags = int(float(raw_flags))
            except ValueError:
                continue
            days = [day for day in _WEEK_ORDER if flags & _WEEK_FLAG_OF[day]]
            if not days:
                continue
            entry = {"daysOfWeek": days}
            sub = _read_time_ranges(item)
            if sub:
                entry["timeRanges"] = sub
            weeks.append(entry)
        if weeks:
            pc["weekRanges"] = weeks
    return pc


# ---------------------------------------------------------------- 文件清单

def build_files(file_infos: Optional[List[Dict[str, str]]]) -> List[dict]:
    """FileList 条目 → 协议 FileInfo 列表（字段顺序 fileType/name/path/md5/size）。"""
    files: List[dict] = []
    for info in file_infos or []:
        name = (info.get("name") or "").strip()
        if not name:
            continue
        try:
            size = int(float(info.get("size") or 0))
        except (TypeError, ValueError):
            size = 0
        files.append({
            "fileType": file_type_of(name),
            "name": name,
            "path": info.get("path", "") or "",
            "md5": (info.get("md5") or "").lower(),
            "size": size,
        })
    return files


def _build_ref_index(file_infos: List[Dict[str, str]]) -> Dict[str, Dict[str, str]]:
    """path / name / md5 / basename 四键索引（控件引用可能是全路径或文件名）。"""
    index: Dict[str, Dict[str, str]] = {}
    for info in file_infos or []:
        path = (info.get("path") or "").replace("\\", "/")
        name = (info.get("name") or "").replace("\\", "/")
        md5 = (info.get("md5") or "").lower()
        for key in (path, name, md5, posixpath.basename(path), posixpath.basename(name)):
            if key:
                index.setdefault(key, info)
    return index


def _resolve_asset(ref: str, by_ref: Dict[str, Dict[str, str]],
                   result: ConvertResult, location: str) -> str:
    normalized = (ref or "").replace("\\", "/")
    info = by_ref.get(normalized) or by_ref.get(posixpath.basename(normalized))
    if info is None:
        if ref and ref not in result.missing_assets:
            result.missing_assets.append(ref)
        result.warnings.append(f"{location} 引用的资源未在 FileList 中找到: {ref}")
        return posixpath.basename(normalized)
    return info.get("name") or posixpath.basename(info.get("path", ""))


# ---------------------------------------------------------------- 控件

def _parse_fit(widget) -> Optional[str]:
    for attr in ("mFit", "fit", "FillType"):
        raw = _scalar(widget, attr, "")
        if not raw:
            continue
        text = raw.strip().lower()
        if text.startswith("ft_"):
            text = text[3:]
        if text in _FIT_TYPES:
            return text
        try:
            mapped = _FIT_INT_TO_STR.get(int(text))
        except ValueError:
            continue
        if mapped:
            return mapped
    return None


def _build_effect(effect) -> dict:
    return {
        "effectType": _int(effect, "mEffectType"),
        "effectTime": _int(effect, "mEnterTime"),
        "exitEffectType": _int(effect, "mExitEffect", 255),
        "exitEffectTime": _int(effect, "mExitTime"),
        "displayTime": _int(effect, "mDisplayTime"),
        "speed": _int(effect, "mSpeed"),
        "inSpeed": _int(effect, "mInSpeed", 5),
        "outSpeed": _int(effect, "mOutSpeed", 5),
        "endToEnd": _bool(effect, "mEndToEnd"),
        "speedType": _int(effect, "mSpeedType", 2),
    }


def _default_effect(content: dict) -> dict:
    effect = dict(_DEFAULT_EFFECT_SPEC)
    try:
        duration = int(content.get("duration", 0) or 0)
    except (TypeError, ValueError):
        duration = 0
    effect["displayTime"] = duration if duration > 0 else 5000
    return effect


def _asset_md5(ref: str, by_ref: Dict[str, Dict[str, str]]) -> str:
    """取控件引用素材的 md5（FileList 的 md5 优先，文件名本身是 32 位 md5 时兜底）。"""
    normalized = (ref or "").replace("\\", "/")
    info = by_ref.get(normalized) or by_ref.get(posixpath.basename(normalized))
    md5 = (info or {}).get("md5", "").strip().lower()
    if md5:
        return md5
    stem = os.path.splitext(posixpath.basename(normalized))[0].lower()
    return stem if len(stem) == 32 else ""


def _widget_image(widget, by_ref, result, location) -> dict:
    raw_path = _scalar(widget, "mImagePath", "")
    content: Dict[str, Any] = {
        "image": _resolve_asset(raw_path, by_ref, result, location),
        "keepAspectRatio": _bool(widget, "mKeepAspectRatio"),
        "duration": _int(widget, "mDuration"),
        "srcRowCount": _int(widget, "mSrcRowCount"),
    }
    fit = _parse_fit(widget)
    # HDPlayer 示例图（sample.png）：未显式声明 fit 时默认平铺（参考项目 FILL_DEFAULT="tile"）；
    # 其它图片素材保持原行为（未声明时不写 fit，交设备默认 stretch）。
    if fit is None and is_sample_image_md5(_asset_md5(raw_path, by_ref)):
        fit = "tile"
    if fit is not None:
        content["fit"] = fit
    return content


def _widget_video(widget, by_ref, result, location) -> dict:
    raw_path = _scalar(widget, "mVideo", "") or _scalar(widget, "mVideoPath", "")
    content: Dict[str, Any] = {
        "video": _resolve_asset(raw_path, by_ref, result, location),
        "keepAspectRatio": _bool(widget, "mKeepAspectRatio"),
        "srcRowCount": _int(widget, "mSrcRowCount"),
        "duration": _int(widget, "mDuration"),
    }
    volume = _int(widget, "mVolume", -1)
    if volume >= 0:
        content["volume"] = volume
    return content


def _widget_hdmi_in(widget, _by_ref, _result, _location) -> dict:
    return {
        "channel": _int(widget, "mChannel"),
        "rotation": _int(widget, "mRotation"),
        "keepAspectRatio": _bool(widget, "mKeepAspectRatio"),
        "duration": _int(widget, "mDuration"),
    }


def _widget_html(widget, _by_ref, _result, _location) -> dict:
    return {
        "url": _scalar(widget, "mUrl", ""),
        "userAgent": _scalar(widget, "mUserAgent", ""),
        "scale": _int(widget, "mScale", 100),
        "duration": _int(widget, "mDuration"),
    }


def _widget_live_stream(widget, _by_ref, _result, _location) -> dict:
    return {
        "url": _scalar(widget, "mUrl", ""),
        "duration": _int(widget, "mDuration"),
    }


def _widget_text(widget, _by_ref, _result, _location) -> dict:
    text = _scalar(widget, "mText", "") or _scalar(widget, "mContent", "")
    content: Dict[str, Any] = {
        "content": text,
        "alignment": _scalar(widget, "mAlignment", ""),
        "dazzleStyle": _int(widget, "mDazzleStyle"),
        "dazzleSpeed": _int(widget, "mDazzleSpeed"),
        "enableTTS": _bool(widget, "mEnableTTS"),
        "duration": _int(widget, "mDuration"),
        "fontStyle": {
            "fontName": _scalar(widget, "mFontName", ""),
            "fontSize": _int(widget, "mFontSize"),
            "color": argb_hex(_int(widget, "mFontColor")),
        },
    }
    names: List[str] = []
    for child in widget:
        if child.tag in _SCALAR_TAGS and (child.get("name") or "").startswith("mFile_"):
            value = child.get("value", "")
            if value and value not in names:
                names.append(value)
    if names:
        content["files"] = names
    return content


def _widget_clock(widget, _by_ref, _result, _location) -> dict:
    content: Dict[str, Any] = {
        "clockType": _int(widget, "mClockType"),
        "textSize": _int(widget, "mTextSize"),
        "textColor": _scalar(widget, "mTextColor", ""),
        "timeZone": _scalar(widget, "mTimeZone", ""),
        "timeZoneOffset": _scalar(widget, "mTimeZoneOffset", ""),
        "timeAdjust": _int(widget, "mTimeAdjust"),
        "separator": _scalar(widget, "mSeparator", ""),
        "calendar": _int(widget, "mCalendar"),
        "language": _scalar(widget, "mLanguage", ""),
        "duration": _int(widget, "mDuration"),
    }
    picture: Dict[str, str] = {}
    for key in ("dial", "hourHand", "minuteHand", "secondHand", "centerDot"):
        value = _scalar(widget, f"mClockPic_{key}", "")
        if value:
            picture[key] = value
    if picture:
        content["picture"] = picture
    return content


def _widget_qrcode(widget, _by_ref, _result, _location) -> dict:
    return {
        "content": _scalar(widget, "mContent", ""),
        "color": argb_hex(_int(widget, "mColor")),
        "bgColor": argb_hex(_int(widget, "mBgColor")),
        "ecl": _scalar(widget, "mEcl", ""),
        "duration": _int(widget, "mDuration"),
    }


def _widget_weather(widget, _by_ref, _result, _location) -> dict:
    return {
        "style": _int(widget, "mStyle"),
        "cityCode": _scalar(widget, "mCityCode", ""),
        "cityName": _scalar(widget, "mCityName", ""),
        "tmpUnit": _int(widget, "mTmpUnit"),
        "duration": _int(widget, "mDuration"),
    }


def _widget_passthrough(widget, _by_ref, _result, _location) -> dict:
    """partial 类型：保留原始 m 前缀标量，不猜协议字段名。"""
    content: Dict[str, Any] = {}
    for child in widget:
        if child.tag in _SCALAR_TAGS:
            name = child.get("name") or ""
            if name.startswith("m") and name != "mEffect":
                content[name] = child.get("value", "")
    return content


_WIDGET_HANDLERS: Dict[str, Callable] = {
    "Image": _widget_image,
    "Video": _widget_video,
    "HdmiIn": _widget_hdmi_in,
    "Html": _widget_html,
    "LiveStream": _widget_live_stream,
    "Text": _widget_text,
    "Clock": _widget_clock,
    "QrCode": _widget_qrcode,
    "Weather": _widget_weather,
}


def _collect_widgets(node, path: str, out: List[Tuple[object, str]]) -> None:
    """按 program_package 同一口径递归收集控件节点（跳过标量与 Effect）。"""
    for child in node:
        if child.tag in _SCALAR_TAGS or child.tag == "Effect":
            continue
        if child.tag == "List":
            _collect_widgets(child, path, out)
            continue
        name = _scalar(child, "mName", "") or WIDGET_LABELS.get(child.tag, child.tag)
        out.append((child, f"{path}/{name}"))
        _collect_widgets(child, f"{path}/{name}", out)


def _build_widget(widget, by_ref, result: ConvertResult, location: str) -> dict:
    wtype = widget.tag
    base: Dict[str, Any] = {
        "name": _scalar(widget, "mName", ""),
        "type": wtype,
        "uuid": _scalar(widget, "mUuid", ""),
    }
    handler = _WIDGET_HANDLERS.get(wtype)
    override = _scalar(widget, "mContentJson", "")
    if override:
        # boo 路径：由 business.boo_program 按参考实现 UpdateJsonNode 计算完整 content
        try:
            content = json.loads(override)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"{location} 控件 content JSON 非法（{exc}）") from exc
        if not isinstance(content, dict):
            raise ValueError(f"{location} 控件 content JSON 不是对象")
        base["content"] = content
        return base
    if handler is not None:
        content = handler(widget, by_ref, result, location)
    elif wtype in PARTIAL_WIDGET_TYPES or wtype in WIDGET_LABELS:
        content = _widget_passthrough(widget, by_ref, result, location)
        result.warnings.append(f"{location}: 控件类型 {wtype} 字段映射待补全，按原始字段透传")
    else:
        result.unknown_widgets.append(wtype)
        result.warnings.append(f"{location}: 未支持的控件类型 {wtype}（不在 17 类协议清单）")
        return base

    effect = next((c for c in widget if c.tag == "Effect" and c.get("name") == "mEffect" and len(c)), None)
    if effect is not None and "effect" not in content:
        content["effect"] = _build_effect(effect)
    if wtype in ("Image", "Video") and "effect" not in content:
        content["effect"] = _default_effect(content)
    base["content"] = content
    return base


# ---------------------------------------------------------------- 主入口

def build_playtask(program_xml_text: str, file_infos: Optional[List[Dict[str, str]]]) -> ConvertResult:
    """把 ``PlayTask.xml`` 文本 + FileList 条目转成协议 PlayTask JSON。

    Raises:
        ValueError: XML 非法或根节点不是 ``<PlayTask>``。
    """
    result = ConvertResult()
    try:
        root = ElementTree.fromstring((program_xml_text or "").lstrip("\ufeff").encode("utf-8"))
    except ElementTree.ParseError as exc:
        raise ValueError(f"节目 XML 不是合法 XML（{exc}）") from exc
    if root.tag != "PlayTask":
        raise ValueError(f"节目 XML 根节点不是 <PlayTask>（实际 {root.tag}）")

    by_ref = _build_ref_index(file_infos or [])
    programs: List[dict] = []
    for prog_node in _children(root):
        if prog_node.tag != "Program":
            continue
        program = _build_program(prog_node, by_ref, result)
        programs.append(program)

    playtask: Dict[str, Any] = {
        "name": _scalar(root, "mName", ""),
        "uuid": _scalar(root, "mUuid", ""),
        "version": _scalar(root, "mVersion", "0"),
        "screenSize": {"width": _int(root, "mWidth"), "height": _int(root, "mHeight")},
        "displayOptions": {
            "rotation": _int(root, "mRotation"),
            "enableStretch": _bool(root, "mEnableStretch"),
        },
        "timestamp": _int(root, "mTimeStamp"),
        "programs": programs,
        "files": build_files(file_infos),
    }
    result.playtask = playtask
    if result.unknown_widgets:
        kinds = "、".join(sorted(set(result.unknown_widgets)))
        result.warnings.append(f"存在未支持的控件类型: {kinds}（转换不完整）")
    return result


def _build_program(prog_node, by_ref, result: ConvertResult) -> dict:
    volume = _int(prog_node, "mBGMVolume", -1)
    music: Dict[str, Any] = {"loop": _bool(prog_node, "mBGMLoop", True)}
    if volume >= 0:
        music["volume"] = volume
    play_control: Dict[str, Any] = {
        "duration": _int(prog_node, "mFixedDuration"),
        "playCount": _int(prog_node, "mPlayCount", 1),
        "playCountPerDay": _int(prog_node, "mPlayCountPerDay"),
        "onlyFaceDetect": _bool(prog_node, "mOnlyFaceDetect"),
    }
    play_control.update(_read_play_control(prog_node))

    program: Dict[str, Any] = {
        "name": _scalar(prog_node, "mName", ""),
        "uuid": _scalar(prog_node, "mUuid", ""),
        "version": _int(prog_node, "mVersion"),
        "duration": _int(prog_node, "mDuration"),
        "background": argb_hex(_int(prog_node, "mBackgroundColor")),
        "music": music,
        "playControl": play_control,
        "areas": [],
    }
    thumbnail = _scalar(prog_node, "mThumbnailPath", "")
    if thumbnail:
        thumb_info = (by_ref.get(thumbnail.replace("\\", "/"))
                      or by_ref.get(posixpath.basename(thumbnail.replace("\\", "/"))))
        if thumb_info and thumb_info.get("name"):
            program["thumbnailFile"] = thumb_info["name"]
    for child in prog_node:
        if child.tag == "FoldingOptions" and child.get("name") == "mFoldingOptionsNode":
            if _scalar(child, "mState", "") != "":
                program["foldingOptions"] = {"state": _int(child, "mState")}
            break
    for area_node in _children(prog_node):
        if area_node.tag == "Area":
            program["areas"].append(_build_area(area_node, by_ref, result, program["name"]))
    return program


def _build_area(area_node, by_ref, result: ConvertResult, program_name: str) -> dict:
    area_name = _scalar(area_node, "mName", "")
    widgets: List[Tuple[object, str]] = []
    _collect_widgets(area_node, f"{program_name}/{area_name}", widgets)
    return {
        "name": area_name,
        "uuid": _scalar(area_node, "mUuid", ""),
        "frame": {
            "x": _int(area_node, "mX"),
            "y": _int(area_node, "mY"),
            "width": _int(area_node, "mWidth"),
            "height": _int(area_node, "mHeight"),
        },
        "rotation": _int(area_node, "mRotation"),
        "alpha": _float(area_node, "mAlpha", 1.0),
        "background": argb_hex(_int(area_node, "mBackgroundColor")),
        "border": {
            "strokeWidth": _int(area_node, "mStrokeWidth"),
            "strokeColor": argb_hex(_int(area_node, "mStrokeColor")),
            "cornerRadius": _int(area_node, "mCornerRadius"),
        },
        "motion": _bool(area_node, "mMotion"),
        "carousel": _bool(area_node, "mCarousel"),
        "widgets": [_build_widget(w, by_ref, result, location) for w, location in widgets],
    }

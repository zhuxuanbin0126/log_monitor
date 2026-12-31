#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""Linux（常规系列）协议发送节目（SDK 1.0 二进制文件更新）+ SSH 兜底导入/导出。

流程：解析 ``.boo`` 或 ``project.tar.gz`` 节目工程 → 校验所有 ``__FileList__``
引用的本地素材存在且 md5 一致 → 按设备约定生成 ``<md5>.<ext>`` 素材与
``<md5>.boo`` 工程文件（示例图 sample.png 按所在区域尺寸平铺预渲染，与 Android
路径同一算法；根节点 ``DeviceModel`` 按目标机型改写，对齐工厂 importProject 流程）
→ 走 TCP 9527 Linux SDK 1.0 节目更新协议上传 → 协议回读 ``GetAllProgram`` /
``GetScreenInfo`` / ``GetPlayStatus`` 校验节目结构、素材 md5、屏幕尺寸与播放态。

协议通道不可用时可由 :func:`import_linux_program_via_ssh` 按工厂 ``importProject.hcase``
流程做 SSH/SFTP(pscp) 兜底导入；导出由 :mod:`business.program_export_service` 走
SSH/SFTP(pscp) 拉回 ``project.tar.gz``。
"""

from __future__ import annotations

import base64
import hashlib
import html as html_module
import os
import posixpath
import re
import shlex
import shutil
import tarfile
import tempfile
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple
from xml.etree import ElementTree

from business.boo_program import is_boo_file
from business.program_package import is_safe_member_name
from business.protocol_program_service import ProtocolProgramError
from business.sample_image import is_sample_image_md5, tile_png_bytes
from data_models import OperationResult
from device_config import get_upgrade_config
from service import ssh_service
from service.logging_service import get_logger
from service.protocol.client import host_lock
from service.protocol.linux_sdk1 import (
    LinuxProtocolError, LinuxSdk1Session, build_xml_request, describe_result,
    parse_out_result, probe_protocol,
)
from service.protocol.linux_sdk1_program import (
    LinuxProgramCancelled, LinuxProgramError, LinuxProgramSession, ProgramFile,
)

logger = get_logger(__name__)

READBACK_ATTEMPTS = 45
READBACK_RETRY_SECONDS = 1.0
"""设备在 0x1E 之后重建工程、0x1F 退出时重启 BoxPlayer（真机实测 15~40s 内 9527 可能超时、
GetScreenInfo 可能返回 index=-1/programName 为空），需留足重试窗口。"""
MARKER_NODE_TYPES = ("HD_OrdinaryScene_Plugin",)
ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".tar")
SSH_IMPORT_ARCHIVE = "project.tar.gz"
SSH_COMMAND_TIMEOUT = 120.0
"""SSH 导入时解压/改写/sync 等命令的超时（秒）"""

STRUCTURAL_NODE_TYPES = frozenset({
    "HD_Controller_Plugin", "HD_OrdinaryScene_Plugin", "HD_Frame_Plugin",
})

LINUX_SUPPORTED_PLUGIN_TYPES: Dict[str, str] = {
    "HD_Video_Plugin": "视频",
    "HD_Photo_Plugin": "图片",
    "HD_Text_Plugin": "多行文本",
    "HD_SingleLineText_Plugin": "单行文本",
    "HD_Clock_Plugin": "时钟",
    "HD_CALENDAR_Plugin": "农历",
    "HD_Time_Plugin": "计时",
    "HD_Weather_Plugin": "天气",
    "HD_Sensor_Plugin": "传感器",
    "HD_animationText_Plugin": "动画字",
    "HD_Neon_Plugin": "霓虹",
    "HD_TABLE_Plugin": "表格",
    "HD_EWATCH_Plugin": "电子表",
    "HD_DynamicData_Plugin": "动态数据",
    "HD_Document_Plugin": "文档",
    "HD_WPS_Plugin": "WPS",
    "HD_Text3D_Plugin": "3D文字",
    "HD_NetworkData_Plugin": "网络数据",
    "HD_Modbus_Plugin": "Modbus",
    "HD_Humidity_Plugin": "湿度",
    "HD_Temperature_Plugin": "温度",
}
"""常规系列（Linux）BoxPlayer 可加载的 boo 插件类型（参考源码 + 设备插件目录）。

依据：
- X:\\HDPlayer\\*_plugin\\*_plugin.cpp 的 ``SuportController``（默认返回 true；
  video 仅排除 D05/D06；document 仅排除 QF4；animationText/neon 仅排除 QF4；
  sensor 仅排除 H4K；weather/calendar/ewatch/clock/time/table/dynamicdata 等无限制）；
- C08L 真机 ``/root/Box/BoxPlayer/plugins/`` 实际带 ``.so``：video/photo/text/
  singlelinetext/clock/Calendar/time/weather/sensor/animationText/neon/table/ewatch/
  DynamicData/document/wps/NetworkData/modbus/humidity/temperatures/test3d。
"""

LINUX_UNSUPPORTED_PLUGIN_TYPES: Dict[str, Tuple[str, str]] = {
    "HD_QRCODE_Plugin": (
        "二维码",
        "参考 X:\\HDPlayer\\QRCode_plugin\\qrcode_plugin.cpp:36 SuportController 仅当 "
        "HAppConfig::IsLcdDevice(controller_name) 为真（安卓 LCD 系列）才支持；常规系列 "
        "Linux（C08L/C16L/D16/D36/Q910）为 false；C08L 设备 /root/Box/BoxPlayer/plugins "
        "亦无 libQRCode_plugin.so",
    ),
    "HD_LIVESTREAM_Plugin": (
        "流媒体",
        "参考 X:\\HDPlayer\\LiveStream_plugin\\LiveStream_plugin.cpp:36 SuportController "
        "仅 HAppConfig::IsLcdDevice(controller_name)（安卓 LCD 系列）；常规系列 Linux "
        "不支持，设备插件目录无 libLiveStream_plugin.so",
    ),
    "HD_Web_Plugin": (
        "HTML",
        "参考 X:\\HDPlayer\\web_plugin\\web_plugin.cpp:44 SuportController 仅 "
        "A4/A5/A6/B6 或 HAppConfig::GetLCEDeviceType()（安卓系列）返回 true；常规系列 "
        "Linux 不支持，设备插件目录无 libweb_plugin.so",
    ),
    "HD_HDMI_IN_Plugin": (
        "HDMI IN",
        "参考 X:\\HDPlayer\\hdmiin_plugin\\hdmiin_plugin.cpp:49 SuportController 仅 "
        "A4/A5/A6/B6 或 HAppConfig::GetLCEDeviceType()（安卓系列）返回 true；常规系列 "
        "Linux 不支持，设备插件目录无 libhdmiin_plugin.so",
    ),
    "HD_BUTTON_Plugin": (
        "按键",
        "参考 X:\\HDPlayer\\Button_plugin\\button_plugin.cpp:36 SuportController 仅 "
        "HAppConfig::IsLcdDevice(controller_name)（安卓 LCD 系列）；常规系列 Linux "
        "不支持，设备插件目录无 libButton_plugin.so",
    ),
    "HD_Sample_Plugin": (
        "示例",
        "参考 X:\\HDPlayer\\Sample_plugin 为示例节目模板插件，源码未找到 Linux "
        "BoxPlayer 渲染实现；设备插件目录无 libSample_plugin.so（源码未找到，需真机确认）",
    ),
}

REQUIRED_PLUGIN_ASSETS: Dict[str, Tuple[str, ...]] = {
    "HD_Photo_Plugin": ("photo",),
    "HD_Video_Plugin": ("video",),
    "HD_TABLE_Plugin": ("table",),
    "HD_animationText_Plugin": ("pathdata", "descentvector"),
}
"""各插件在 ``__FileList__`` 中明确按 key 定位的必选素材（大小写不敏感）。

- Photo/Video：参考 photo_node.cpp / video_node.cpp Generator 产出的源素材；
- Table：table_node.cpp Generator 产出页面图（未列 key 时按首项兜底）；
- AnimationText：animationtext_node.cpp:1237 InitPainterPath 读取 PathData/DescentVector；
- Clock/Calendar/Time/Weather/Sensor：参考对应插件 Generator 生成的源图（linux 运行期
  读取；Clock/Calendar 的 AllFileExists 还会逐 key 校验存在）；
- EWatch/Neon：Linux 运行期按 boo 属性自绘（无 FileList 必需素材）。
"""

_CLOCK_PICTURE_KEYS = ("_dial", "_hourhand", "_minutehand", "_secondhand", "_centerdot")
_TEXT_PAGE_KEYS = frozenset({"text", "singlelinetext", "dynamicdata"})


@dataclass
class PreparedLinuxProgram:
    """已通过本地校验、可直接按 SDK1 协议下发的 Linux 节目工程。"""

    boo_source: str
    boo_name: str
    boo_md5: str
    screen_width: int
    screen_height: int
    program_names: List[str]
    asset_files: List[ProgramFile]
    files: List[ProgramFile]
    temp_dir: str
    device_model: str = ""


def _md5_bytes(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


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


def _int_attr(attrs: Dict[str, str], name: str) -> int:
    try:
        return int(float(attrs.get(name, "")))
    except (TypeError, ValueError):
        return 0


def _set_widget_attribute(node: ElementTree.Element, name: str, value: str) -> None:
    """更新已存在的节点头属性文本（不新增无关属性）。"""
    for child in node:
        if child.tag == "Attribute" and child.get("Name") == name:
            child.text = value
            return


def _parent_map(root: ElementTree.Element) -> Dict[ElementTree.Element, ElementTree.Element]:
    return {child: parent for parent in root.iter() for child in parent}


def _area_size(parents: Dict[ElementTree.Element, ElementTree.Element],
               node: ElementTree.Element) -> Tuple[int, int]:
    """向上找最近的带合法 Width/Height 的祖先（通常为 HD_Frame_Plugin 区域）。"""
    current = parents.get(node)
    while current is not None:
        attrs = _attr_map(current)
        width = _int_attr(attrs, "Width")
        height = _int_attr(attrs, "Height")
        if width > 0 and height > 0:
            return width, height
        current = parents.get(current)
    return 0, 0


def _is_remote_reference(raw: str) -> bool:
    lowered = (raw or "").strip().lower()
    return "://" in lowered or lowered.startswith("rtsp:")


def _is_archive_file(path: str) -> bool:
    """Linux 节目包（工厂/导出形态 ``project.tar.gz``）判定。"""
    return str(path or "").lower().endswith(ARCHIVE_SUFFIXES)


def _resolve_source(raw: str, boo_dir: str, declared_md5: str = "") -> Optional[str]:
    """定位 boo 素材：原路径 → boo 同目录同名 → 同目录 ``<md5>.<ext>``。

    Linux 设备端/工厂包的 ``__FileList__.FileName`` 是设备绝对路径
    ``/root/Box/project/<md5>.<ext>``；本地发送/校验时需回落到 boo 同目录文件名。
    """
    path = (raw or "").strip()
    candidates: List[str] = []
    if path:
        local = path if os.path.isabs(path) else os.path.join(boo_dir, path.replace("/", os.sep))
        candidates.append(os.path.normpath(local))
        candidates.append(os.path.join(boo_dir, posixpath.basename(path.replace("\\", "/"))))
    digest = (declared_md5 or "").strip().lower()
    if digest:
        try:
            for name in sorted(os.listdir(boo_dir)):
                candidate = os.path.join(boo_dir, name)
                if os.path.isfile(candidate) and os.path.splitext(name)[0].lower() == digest:
                    candidates.append(candidate)
        except OSError:
            pass
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    # 参考实现 Table 页面图由 HDPlayer 生成在 outputpath/Table/<md5>.png；导出 boo 只带
    # 制作机绝对路径，跨机器时按同名缓存兜底（只读缓存，不修改源文件）
    base = posixpath.basename((path or "").replace("\\", "/"))
    local_app = os.environ.get("LOCALAPPDATA", "")
    if base and local_app and os.path.isdir(local_app):
        try:
            entries = os.listdir(local_app)
        except OSError:
            entries = []
        for entry in entries:
            if not entry.lower().startswith("hdplayer"):
                continue
            for cached in (
                    os.path.join(local_app, entry, "HDPlayer", "outputpath", "Table", base),
                    os.path.join(local_app, entry, "outputpath", "Table", base)):
                if os.path.isfile(cached):
                    return cached
    return None


def _ext_of(path: str, fallback_name: str = "") -> str:
    ext = os.path.splitext(path)[1] or os.path.splitext(fallback_name)[1]
    return ext or ".bin"


def _set_or_add_attribute(node: ElementTree.Element, name: str, value: str) -> None:
    for child in node:
        if child.tag == "Attribute" and child.get("Name") == name:
            child.text = value
            return
    attr = ElementTree.Element("Attribute")
    attr.set("Name", name)
    attr.text = value
    node.insert(0, attr)


def _iter_program_widgets(root: ElementTree.Element):
    """遍历每个节目下的控件节点，产出 ``(节目名, 区域名, 控件节点, 原始插件类型)``。"""
    parents = _parent_map(root)
    index = 0
    for program in root:
        if program.tag != "Node" or program.get("Type") != "HD_OrdinaryScene_Plugin":
            continue
        index += 1
        program_name = _attr_map(program).get("__NAME__", "") or f"节目{index}"
        for node in program.iter("Node"):
            if node is program:
                continue
            raw_type = (node.get("Type") or "").strip()
            if raw_type in STRUCTURAL_NODE_TYPES or not raw_type:
                continue
            area_name = program_name
            current = parents.get(node)
            while current is not None and current is not program:
                if current.get("Type") == "HD_Frame_Plugin":
                    area_name = _attr_map(current).get("__NAME__", "") or "未命名区域"
                    break
                current = parents.get(current)
            yield program_name, area_name, node, raw_type


def validate_linux_plugins(root: ElementTree.Element) -> None:
    """按常规系列 Linux 支持面校验插件；不支持时明确到节目/区域/控件/原因并阻止下发。"""
    issues: List[str] = []
    for program_name, area_name, node, raw_type in _iter_program_widgets(root):
        if raw_type in LINUX_SUPPORTED_PLUGIN_TYPES:
            continue
        widget_name = _attr_map(node).get("__NAME__", "") or "未命名控件"
        prefix = (f"节目『{program_name}』/ 区域『{area_name}』/ "
                  f"控件『{widget_name}』")
        if raw_type in LINUX_UNSUPPORTED_PLUGIN_TYPES:
            label, reason = LINUX_UNSUPPORTED_PLUGIN_TYPES[raw_type]
            issues.append(f"{prefix}（{label}，{raw_type}）：不支持 — {reason}")
        else:
            issues.append(
                f"{prefix}（未知插件，{raw_type}）：不支持 — X:\\HDPlayer\\hcommon\\"
                f"hd_plugin_type.h 未定义该类型或参考源码未找到对应插件实现/"
                f"SuportController，需真机确认；为避免设备静默丢弃控件，解析阶段已拒绝下发")
    if issues:
        suffix = f" …共 {len(issues)} 项" if len(issues) > 6 else ""
        raise ProtocolProgramError(
            "解析节目",
            "存在常规系列（Linux）不支持的插件: " + "；".join(issues[:6]) + suffix)


def _linux_base64_text(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        return base64.b64decode(text).decode("utf-8", errors="replace")
    except (ValueError, TypeError):
        return raw


def _linux_qt_html_to_text(attrs: Dict[str, str]) -> str:
    """参考 HTextEffectNode::IconvHtmlToText（Qt 剪贴板富文本 base64 → 纯文本）。"""
    raw = attrs.get("Html", "")
    if not raw:
        return ""
    try:
        mem = base64.b64decode(raw)
    except (ValueError, TypeError):
        mem = b""
    marker = b"9 1 0 8 0 0"
    start = mem.find(marker)
    if start >= 0:
        mem = mem[start:]
    out = bytearray()
    while mem:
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


def _strip_html_text(raw_html: str) -> str:
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw_html, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_module.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _looks_like_html(text: str) -> bool:
    lowered = (text or "").lstrip().lower()
    return lowered.startswith("<!doctype") or lowered.startswith("<html") or "<body" in lowered or "<span" in lowered


def _linux_plain_text(attrs: Dict[str, str]) -> str:
    """从 boo 文本属性提取设备可原生绘制的 ``ShowText`` 纯文本。

    参考 HTextEffectNode::GetImage() 非 Windows 分支优先读取 ``ShowText`` 由 BoxPlayer
    端 QPainter 实时绘制；未生成/未携带页图的 boo 用 PlayText（base64）或 Html 还原。
    """
    play_text = attrs.get("PlayText", "")
    if play_text:
        decoded = _linux_base64_text(play_text)
        cleaned = decoded.replace("\u2029", "\n").strip("\x00")
        if cleaned.strip():
            return cleaned
    html = attrs.get("Html", "")
    if html:
        from_qt = _linux_qt_html_to_text(attrs)
        if from_qt.strip():
            return from_qt.replace("\u2029", "\n").strip("\x00")
        decoded = _linux_base64_text(html)
        text = _strip_html_text(decoded)
        if text:
            return text
    return ""


def _node_file_items(node: ElementTree.Element) -> List[Tuple[ElementTree.Element, str, str, str]]:
    """返回节点下 ``__FileList__`` 的 ``(item 元素, FileName, FileKey, MD5)`` 列表。"""
    out: List[Tuple[ElementTree.Element, str, str, str]] = []
    for child in node:
        if child.tag != "List" or child.get("Name") != "__FileList__":
            continue
        for item in child:
            if item.tag != "ListItem":
                continue
            raw_name = (item.get("FileName") or "").strip()
            file_key = (item.get("FileKey") or "").strip()
            declared = (item.get("MD5") or "").strip().lower()
            out.append((item, raw_name, file_key, declared))
    return out


def _select_linux_asset_items(raw_type: str, attrs: Dict[str, str],
                              items: List[Tuple[ElementTree.Element, str, str, str]],
                              node: ElementTree.Element, context: str, boo_dir: str
                              ) -> Tuple[List[Tuple[ElementTree.Element, str, str, str]], bool]:
    """按常规系列 Linux 插件素材引用规则筛选需要下发/改写的 FileList 项。

    返回 ``(保留项, 是否忽略清单声明 md5 校验)``；对 Text/SingleLineText/DynamicData
    在无页图时按参考 ``ShowText`` 原生绘制分支回填 ShowText。
    """
    def key_of(item):
        return (item[2] or "").strip().lower()

    valid_items = [it for it in items if it[1] and key_of(it) != "volume"]
    if raw_type in ("HD_Controller_Plugin", "HD_OrdinaryScene_Plugin", "HD_Frame_Plugin"):
        return valid_items, False
    if raw_type == "HD_Photo_Plugin":
        kept = [it for it in valid_items if key_of(it) in ("", "photo", "photosource")]
        if not kept:
            raise ProtocolProgramError(
                "校验素材", f"{context}: 图片控件缺少 FileList(Photo) 源素材（参考 photo_node.cpp Generator）")
        return kept, False
    if raw_type == "HD_Video_Plugin":
        kept = [it for it in valid_items if key_of(it) in ("", "video")]
        if not kept:
            raise ProtocolProgramError(
                "校验素材", f"{context}: 视频控件缺少 FileList(Video) 源素材（参考 video_node.cpp Generator）")
        return kept, False
    if raw_type in ("HD_Text_Plugin", "HD_SingleLineText_Plugin", "HD_DynamicData_Plugin"):
        show_text = (attrs.get("ShowText") or "").strip()
        if show_text and _looks_like_html(show_text):
            plain = _strip_html_text(show_text)
            if plain:
                _set_or_add_attribute(node, "ShowText", plain)
            return [], False
        if show_text:
            return [], False
        page_items = [it for it in valid_items if key_of(it) in _TEXT_PAGE_KEYS]
        if page_items and all(
                _resolve_source(raw_name, boo_dir, declared)
                for _item, raw_name, _key, declared in page_items):
            return page_items, False
        # 无页图或页图缺失（制作机绝对路径）时，按参考 GetImage() 非 Windows 分支
        # 回填 ShowText，让 Linux BoxPlayer 用 QPainter 原生绘制文字
        plain = _linux_plain_text(attrs)
        if plain:
            _set_or_add_attribute(node, "ShowText", plain)
            return [], False
        if page_items:
            return page_items, False
        return [], False
    if raw_type in ("HD_Clock_Plugin", "HD_CALENDAR_Plugin", "HD_Time_Plugin",
                    "HD_WEATHER_Plugin", "HD_SENSOR_Plugin"):
        # Linux 常规系列运行时由这些插件读取 __FileList__ 中的源图（时钟/农历
        # AllFileExists 逐 key 校验文件存在；天气/传感器/计时渲染时按 key 取图），
        # 参考 X:\HDPlayer\{clock,Calendar,time,weather,sensor}_plugin Generator 在
        # Windows 端生成并写入 boo。必须随程序提供，不能当预览图丢弃。
        if not valid_items:
            raise ProtocolProgramError(
                "校验素材",
                f"{context}: 缺少 Linux 运行期源图素材（参考 "
                f"X:\\HDPlayer\\{raw_type.replace('HD_', '').replace('_Plugin', '').lower()}_plugin "
                f"Generator 生成并写入 __FileList__；源码未找到纯 Python 等价绘制方式，需真机确认）")
        return valid_items, False
    if raw_type == "HD_EWATCH_Plugin":
        return [], False
    if raw_type == "HD_Neon_Plugin":
        return [it for it in valid_items
                if key_of(it) in ("neonelepicpath", "neonmulipicpath", "imagepath")], False
    if raw_type == "HD_animationText_Plugin":
        kept = [it for it in valid_items
                if key_of(it) in ("pathdata", "descentvector", "fillimage", "neongifpath")]
        present_keys = {key_of(it) for it in kept}
        missing_keys = [key for key in REQUIRED_PLUGIN_ASSETS["HD_animationText_Plugin"]
                        if key not in present_keys]
        if missing_keys:
            raise ProtocolProgramError(
                "校验素材",
                f"{context}: 动画字缺少必需素材 {', '.join(missing_keys)}（参考 "
                f"X:\\HDPlayer\\animationText_plugin\\animationtext_node.cpp:698 Generator "
                f"在 Windows 端生成 PathData/DescentVector；本项目未实现该二进制生成，"
                f"需随工程提供，源码未找到纯 Python 等价生成方式，需真机确认）")
        return kept, False
    if raw_type == "HD_TABLE_Plugin":
        kept = [it for it in valid_items if key_of(it) == "table" or not key_of(it)]
        if not kept:
            raise ProtocolProgramError(
                "校验素材", f"{context}: 表格控件缺少 FileList(Table) 页面图素材（参考 table_node.cpp Generator）")
        return kept, True
    return valid_items, False


def _apply_device_model(root: ElementTree.Element, device_model: str) -> None:
    """按工厂 importProject 流程改写 boo 根节点 ``DeviceModel`` 为目标机型。"""
    model = (device_model or "").strip()
    if not model:
        return
    for child in root:
        if child.tag == "Attribute" and child.get("Name") == "DeviceModel":
            child.text = model
            return
    attr = ElementTree.Element("Attribute")
    attr.set("Name", "DeviceModel")
    attr.text = model
    root.insert(0, attr)


def _extract_archive(path: str, dest_dir: str) -> List[str]:
    """安全解压 Linux 节目包（仅普通文件；绝对路径/盘符/``..`` 直接拒绝）。"""
    extracted: List[str] = []
    try:
        archive = tarfile.open(path, "r:*")
    except (tarfile.TarError, OSError) as exc:
        raise ProtocolProgramError(
            "解析节目", f"{os.path.basename(path)} 不是有效 tar 包（{exc}）") from exc
    try:
        with archive:
            for member in archive.getmembers():
                if not is_safe_member_name(member.name):
                    raise ProtocolProgramError(
                        "解析节目", f"压缩包内路径非法（疑似目录穿越）: {member.name}")
                if not member.isfile():
                    continue
                try:
                    archive.extract(member, dest_dir)
                except (tarfile.TarError, OSError) as exc:
                    raise ProtocolProgramError(
                        "解析节目", f"解压 {member.name} 失败（{exc}）") from exc
                normalized = member.name.replace("\\", "/")
                extracted.append(os.path.join(dest_dir, *normalized.split("/")))
    except ProtocolProgramError:
        raise
    except (tarfile.TarError, OSError) as exc:
        raise ProtocolProgramError(
            "解析节目", f"读取压缩包 {os.path.basename(path)} 失败（{exc}）") from exc
    return extracted


def prepare_linux_program(path: str, *, device_model: str = "",
                          tile_sample: bool = True) -> PreparedLinuxProgram:
    """解析并校验 Linux 节目工程（``.boo`` 或 ``project.tar.gz``；素材存在性 + md5 一致）。

    ``device_model`` 非空时把 boo 根节点 ``DeviceModel`` 改写为目标机型（对齐工厂
    ``importProject.hcase`` 的 sed 步骤）；压缩包按设备约定只上传 ``__FileList__``
    引用的素材与工程本身，``temp/project`` 空目录/系统文件不随协议上传。
    ``tile_sample=False`` 保持原始素材字节（SSH 导入直接下发工厂包，不做平铺预渲染）。
    """
    if not _is_archive_file(path) and not is_boo_file(path):
        raise ProtocolProgramError(
            "解析节目",
            f"Linux 协议发送仅支持 .boo 或 .tar.gz 节目包: {os.path.basename(path)}")
    if not os.path.isfile(path):
        raise ProtocolProgramError("打开节目", f"节目文件不存在: {path}")

    temp_dir = tempfile.mkdtemp(prefix="linux_program_")
    try:
        if _is_archive_file(path):
            extract_dir = os.path.join(temp_dir, "input")
            os.makedirs(extract_dir, exist_ok=True)
            extracted_files = _extract_archive(path, extract_dir)
            boo_files = sorted(item for item in extracted_files
                               if item.lower().endswith(".boo"))
            if not boo_files:
                raise ProtocolProgramError(
                    "解析节目", f"压缩包内未找到 .boo 工程文件: {os.path.basename(path)}")
            if len(boo_files) > 1:
                names = "、".join(os.path.basename(item) for item in boo_files[:5])
                raise ProtocolProgramError(
                    "解析节目", f"压缩包内含多个 .boo 工程文件: {names}")
            boo_path = boo_files[0]
            out_dir = os.path.join(temp_dir, "output")
            os.makedirs(out_dir, exist_ok=True)
        else:
            boo_path = path
            out_dir = temp_dir

        try:
            tree = ElementTree.parse(boo_path)
            root = tree.getroot()
        except (ElementTree.ParseError, OSError) as exc:
            raise ProtocolProgramError("解析节目", f"boo XML 解析失败: {exc}") from exc
        if root.tag != "Node" or root.get("Type") != "HD_Controller_Plugin":
            raise ProtocolProgramError("解析节目", "boo 根节点不是 HD_Controller_Plugin")

        model = (device_model or "").strip()
        if model:
            _apply_device_model(root, model)

        root_attrs = _attr_map(root)
        screen_width = _int_attr(root_attrs, "Width")
        screen_height = _int_attr(root_attrs, "Height")
        if screen_width <= 0 or screen_height <= 0:
            raise ProtocolProgramError("解析节目", "boo 缺少屏幕分辨率（Width/Height）")

        program_nodes = [
            child for child in root
            if child.tag == "Node" and child.get("Type") == "HD_OrdinaryScene_Plugin"
        ]
        if not program_nodes:
            raise ProtocolProgramError("解析节目", "boo 内没有任何节目（HD_OrdinaryScene_Plugin）")
        program_names = []
        for index, program in enumerate(program_nodes, start=1):
            name = _attr_map(program).get("__NAME__", "") or f"节目{index}"
            program_names.append(name)
        validate_linux_plugins(root)

        boo_dir = os.path.dirname(os.path.abspath(boo_path))
        parents = _parent_map(root)
        contexts: Dict[int, str] = {}
        for prog_name, area_name, widget, raw_type in _iter_program_widgets(root):
            widget_name = _attr_map(widget).get("__NAME__", "") or "未命名控件"
            contexts[id(widget)] = (
                f"节目『{prog_name}』/ 区域『{area_name}』/ 控件『{widget_name}』({raw_type})")
        assets_by_name: Dict[str, ProgramFile] = {}
        asset_order: List[str] = []
        missing: List[str] = []
        mismatches: List[str] = []
        for node in root.iter("Node"):
            raw_type = (node.get("Type") or "").strip()
            is_structural = raw_type in STRUCTURAL_NODE_TYPES
            if not is_structural and id(node) not in contexts:
                continue
            items = _node_file_items(node)
            if not items:
                if not is_structural:
                    _select_linux_asset_items(
                        raw_type, _attr_map(node), items, node,
                        contexts[id(node)], boo_dir)
                continue
            node_attrs = _attr_map(node)
            widget_md5 = (node_attrs.get("FileMd5") or "").strip().lower()
            context = contexts.get(id(node), f"节目工程节点 {raw_type}")
            if is_structural:
                kept = [it for it in items
                        if it[1] and (it[2] or "").strip().lower() != "volume"]
                ignore_declared = False
            else:
                kept, ignore_declared = _select_linux_asset_items(
                    raw_type, node_attrs, items, node, context, boo_dir)
            for item, raw_name, file_key, item_md5 in kept:
                if not raw_name or _is_remote_reference(raw_name):
                    continue
                declared = item_md5 or widget_md5
                source = _resolve_source(raw_name, boo_dir, declared)
                if not source:
                    missing.append(
                        f"{context}: {os.path.basename(raw_name)} 不存在"
                        f"（boo 引用路径: {raw_name}）")
                    continue
                actual_md5 = _md5_file(source)
                actual_size = os.path.getsize(source)
                if declared and not ignore_declared and declared != actual_md5:
                    mismatches.append(
                        f"{context}: {os.path.basename(raw_name)} md5 与 boo 清单不一致："
                        f"清单 {declared}，本地 {actual_md5}（{raw_name}）")
                    continue

                out_md5 = actual_md5
                out_size = actual_size
                out_ext = _ext_of(source, raw_name)
                source_for_copy = source
                if tile_sample and is_sample_image_md5(actual_md5) and file_key.lower() == "photo":
                    width, height = _area_size(parents, node)
                    if width <= 0 or height <= 0:
                        raise ProtocolProgramError(
                            "校验素材",
                            f"{context}: 示例图 {os.path.basename(raw_name)} 无法确定所在区域尺寸")
                    try:
                        with open(source, "rb") as handle:
                            baked = tile_png_bytes(handle.read(), width, height)
                    except Exception as exc:  # pylint: disable=broad-except
                        raise ProtocolProgramError(
                            "校验素材",
                            f"{context}: 示例图 {os.path.basename(raw_name)} 平铺渲染失败: {exc}") from exc
                    out_md5 = _md5_bytes(baked)
                    out_size = len(baked)
                    out_ext = ".png"
                    source_for_copy = os.path.join(temp_dir, f"{out_md5}.png")
                    with open(source_for_copy, "wb") as handle:
                        handle.write(baked)

                out_name = f"{out_md5}{out_ext}"
                dest = os.path.join(out_dir, out_name)
                if not os.path.exists(dest):
                    shutil.copyfile(source_for_copy, dest)
                item.set("MD5", out_md5)
                item.set("FileName", out_name)
                item.set("FileSize", str(out_size))
                if widget_md5:
                    _set_widget_attribute(node, "FileMd5", out_md5)
                if out_name not in assets_by_name:
                    assets_by_name[out_name] = ProgramFile(
                        name=out_name, local_path=dest,
                        md5=out_md5, size=out_size)
                    asset_order.append(out_name)

        if missing:
            raise ProtocolProgramError(
                "校验素材",
                f"{len(missing)} 个素材在本地不存在: " + "；".join(missing[:5]))
        if mismatches:
            raise ProtocolProgramError("校验素材", "；".join(mismatches[:5]))

        boo_bytes = ElementTree.tostring(
            root, encoding="UTF-8", xml_declaration=True)
        boo_md5 = _md5_bytes(boo_bytes)
        boo_name = f"{boo_md5}.boo"
        boo_out_path = os.path.join(out_dir, boo_name)
        with open(boo_out_path, "wb") as handle:
            handle.write(boo_bytes)
        boo_file = ProgramFile(
            name=boo_name, local_path=boo_out_path,
            md5=boo_md5, size=len(boo_bytes))
        asset_files = [assets_by_name[name] for name in asset_order]
        return PreparedLinuxProgram(
            boo_source=path, boo_name=boo_name, boo_md5=boo_md5,
            screen_width=screen_width, screen_height=screen_height,
            program_names=program_names, asset_files=asset_files,
            files=asset_files + [boo_file], temp_dir=temp_dir,
            device_model=model)
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


def _parse_program_content(reply: str) -> Tuple[Optional[ElementTree.Element], str]:
    """从 ``GetAllProgram`` 响应解码 Base64 节目 XML；返回 ``(root, 错误说明)``。"""
    result, error = parse_out_result(reply, "GetAllProgram")
    if error:
        return None, error
    if result != "kSuccess":
        return None, f"设备读取当前节目失败（{describe_result(result)}）"
    try:
        xml_root = ElementTree.fromstring((reply or "").strip())
    except (ElementTree.ParseError, ValueError) as exc:
        return None, f"GetAllProgram 响应 XML 解析失败: {exc}"
    content = ""
    for node in xml_root.iter():
        tag = node.tag.rsplit("}", 1)[-1]
        if tag == "programs" and node.get("content"):
            content = node.get("content", "")
            break
    if not content:
        return None, "GetAllProgram 响应缺少 programs.content"
    try:
        decoded = base64.b64decode(content)
        program_root = ElementTree.fromstring(decoded)
    except (ValueError, ElementTree.ParseError) as exc:
        return None, f"当前节目内容解码/解析失败: {exc}"
    return program_root, ""


def _collect_device_file_entries(program_root: ElementTree.Element) -> List[Tuple[str, str]]:
    entries: List[Tuple[str, str]] = []
    for node in program_root.iter("Node"):
        for child in node:
            if child.tag != "List" or child.get("Name") != "__FileList__":
                continue
            for item in child:
                if item.tag != "ListItem":
                    continue
                md5 = (item.get("MD5") or "").strip().lower()
                path = (item.get("FileName") or "").strip().replace("\\", "/")
                if md5 and path:
                    entries.append((md5, path))
    return entries


def verify_linux_readback(ip: str, prepared: PreparedLinuxProgram,
                          progress=None) -> None:
    """协议回读当前节目/屏幕/播放态，校验节目结构、素材 md5、分辨率与播放状态。

    真机事实（2026-12-24 C08L）：0x1F 退出后设备重启 BoxPlayer，约 15~40s 内 9527
    可能超时，``GetScreenInfo`` 可能返回 ``index=-1`` / ``programName`` 为空；只有稳定后
    同时满足 ``index>=0`` 且 ``programName`` 与当前节目一致才判定为可播放。
    """
    last_error = ""
    for _attempt in range(READBACK_ATTEMPTS):
        try:
            with LinuxSdk1Session(ip, connect_timeout=3.0, recv_timeout=5.0) as session:
                reply = session.request_xml(build_xml_request("GetAllProgram"))
        except (LinuxProtocolError, OSError) as exc:
            last_error = f"回读 GetAllProgram 失败: {exc}"
            time.sleep(READBACK_RETRY_SECONDS)
            continue
        program_root, error = _parse_program_content(reply)
        if program_root is None:
            last_error = error
            time.sleep(READBACK_RETRY_SECONDS)
            continue
        attrs = _attr_map(program_root)
        width = _int_attr(attrs, "Width")
        height = _int_attr(attrs, "Height")
        if (width, height) != (prepared.screen_width, prepared.screen_height):
            last_error = (f"设备当前节目分辨率不一致：期望 "
                          f"{prepared.screen_width}×{prepared.screen_height}，实际 {width}×{height}")
            time.sleep(READBACK_RETRY_SECONDS)
            continue
        if prepared.device_model and (
                attrs.get("DeviceModel", "").strip() != prepared.device_model):
            last_error = (f"设备当前节目 DeviceModel 不一致：期望 {prepared.device_model}，"
                          f"实际 {attrs.get('DeviceModel', '') or '(空)'}")
            time.sleep(READBACK_RETRY_SECONDS)
            continue
        names = [
            _attr_map(child).get("__NAME__", "") or f"节目{index}"
            for index, child in enumerate(
                (c for c in program_root if c.tag == "Node"
                 and c.get("Type") in MARKER_NODE_TYPES), start=1)
        ]
        if names != prepared.program_names:
            last_error = f"设备当前节目列表不一致：期望 {prepared.program_names}，实际 {names}"
            time.sleep(READBACK_RETRY_SECONDS)
            continue
        entries = _collect_device_file_entries(program_root)
        missing: List[str] = []
        for asset in prepared.asset_files:
            expected_md5 = asset.md5.lower()
            matched = any(
                md5 == expected_md5 and posixpath.basename(path) == asset.name
                for md5, path in entries)
            if not matched:
                missing.append(f"{asset.name}（md5={asset.md5}）")
        if missing:
            last_error = "设备节目未引用预期素材: " + "、".join(missing[:5])
            time.sleep(READBACK_RETRY_SECONDS)
            continue

        try:
            with LinuxSdk1Session(ip, connect_timeout=3.0, recv_timeout=5.0) as session:
                screen_reply = session.request_xml(build_xml_request("GetScreenInfo"))
        except (LinuxProtocolError, OSError) as exc:
            last_error = f"回读 GetScreenInfo 失败: {exc}"
            time.sleep(READBACK_RETRY_SECONDS)
            continue
        screen_result, screen_error = parse_out_result(screen_reply, "GetScreenInfo")
        if screen_error:
            last_error = f"回读 GetScreenInfo 失败: {screen_error}"
            time.sleep(READBACK_RETRY_SECONDS)
            continue
        if screen_result != "kSuccess":
            last_error = f"回读 GetScreenInfo 失败: {describe_result(screen_result)}"
            time.sleep(READBACK_RETRY_SECONDS)
            continue
        state = _parse_screen_info(screen_reply)
        screen_width = int(state.get("width") or 0)
        screen_height = int(state.get("height") or 0)
        if (screen_width, screen_height) != (
                prepared.screen_width, prepared.screen_height):
            last_error = (f"设备屏幕尺寸不一致：期望 "
                          f"{prepared.screen_width}×{prepared.screen_height}，"
                          f"实际 {screen_width}×{screen_height}")
            time.sleep(READBACK_RETRY_SECONDS)
            continue
        count = state.get("size")
        if isinstance(count, int) and count != len(prepared.program_names):
            last_error = (f"设备节目总数不一致：期望 {len(prepared.program_names)}，"
                          f"实际 {count}")
            time.sleep(READBACK_RETRY_SECONDS)
            continue
        index = state.get("index")
        current_name = str(state.get("programName") or "")
        if not isinstance(index, int) or not (0 <= index < len(prepared.program_names)):
            last_error = (f"设备当前播放索引未就绪：index={index}，"
                          f"有效范围 0~{len(prepared.program_names) - 1}")
            time.sleep(READBACK_RETRY_SECONDS)
            continue
        expected_name = prepared.program_names[index]
        if not current_name or current_name != expected_name:
            last_error = (f"设备当前播放节目不一致：期望 {expected_name}，"
                          f"实际 {current_name or '(空)'}（index={index}）")
            time.sleep(READBACK_RETRY_SECONDS)
            continue

        play_status = _query_play_status(ip)
        evidence = (f"节目={current_name} index={index}/{len(prepared.program_names)}")
        if play_status is not None:
            evidence += f"，GetPlayStatus status={play_status}"
        if progress is not None:
            try:
                progress(f"节目回读一致（GetAllProgram + GetScreenInfo: {evidence}）")
            except Exception:  # pylint: disable=broad-except
                pass
        return
    raise ProtocolProgramError("校验回读", last_error or "设备回读节目信息不一致")


def _parse_screen_info(reply: str) -> Dict[str, object]:
    """解析 ``GetScreenInfo`` 的标量值（width/height/size/index/programName 等）。"""
    try:
        root = ElementTree.fromstring((reply or "").strip())
    except (ElementTree.ParseError, ValueError):
        return {}
    state: Dict[str, object] = {}
    for node in root.iter():
        tag = node.tag.rsplit("}", 1)[-1]
        value = node.get("value")
        if tag in ("width", "height", "size", "index"):
            try:
                state[tag] = int(value) if value is not None else 0
            except ValueError:
                pass
        elif tag == "programName":
            state[tag] = value or ""
    return state


def _parse_play_status(reply: str) -> Optional[int]:
    """解析 ``GetPlayStatus`` 的 ``<status value>``；不假定枚举值语义，仅作证据记录。"""
    result, error = parse_out_result(reply, "GetPlayStatus")
    if error or result != "kSuccess":
        return None
    try:
        root = ElementTree.fromstring((reply or "").strip())
    except (ElementTree.ParseError, ValueError):
        return None
    for node in root.iter():
        if node.tag.rsplit("}", 1)[-1] == "status":
            try:
                return int(node.get("value", ""))
            except ValueError:
                return None
    return None


def _query_play_status(ip: str) -> Optional[int]:
    try:
        with LinuxSdk1Session(ip, connect_timeout=3.0, recv_timeout=5.0) as session:
            reply = session.request_xml(build_xml_request("GetPlayStatus"))
    except (LinuxProtocolError, OSError):
        return None
    return _parse_play_status(reply)


def send_linux_program(device_id: str, ip: str, package_path: str,
                       progress=None, cancel_event=None, password: str = "",
                       allow_ssh_fallback: bool = True) -> OperationResult:
    """向一台 Linux（常规系列）设备发送节目（默认走 SDK1 协议；不可用时 SSH 兜底）。

    Args:
        package_path: ``.boo`` 工程文件或 ``project.tar.gz`` 节目包。
        password: 设备 SSH 密码；仅在协议通道不可用且 ``allow_ssh_fallback=True``
            时用于 SSH/SFTP(pscp) 兜底导入。
        allow_ssh_fallback: 协议通道（TCP 9527）握手失败时是否允许回落 SSH 导入。
    """
    def emit(text: str) -> None:
        if progress is not None:
            try:
                progress(f"[{device_id}] {text}")
            except Exception:  # pylint: disable=broad-except
                pass

    dev_type = device_id.split("-")[0] if "-" in device_id else device_id
    try:
        if not ssh_service.is_linux_device(device_id):
            raise ProtocolProgramError(
                "检查协议通道",
                f"设备 {device_id} 不是 Linux（常规系列）设备，不能走 SDK1 协议发送")
        if not probe_protocol(ip):
            if allow_ssh_fallback and password:
                emit("Linux 协议通道（TCP 9527）不可用，回落 SSH/SFTP 导入兜底 ...")
                fallback = import_linux_program_via_ssh(
                    device_id, ip, password, package_path,
                    progress=progress, cancel_event=cancel_event)
                if fallback.success:
                    return OperationResult(
                        True,
                        data=f"{fallback.data}（协议通道不可用，已回落 SSH 导入）")
                return OperationResult(
                    False,
                    error=(f"{device_id} 协议发送失败（检查协议通道）: 设备 {ip} Linux 协议通道"
                           f"不可用（TCP 9527 握手失败）；SSH 导入兜底失败: {fallback.error}"))
            raise ProtocolProgramError(
                "检查协议通道",
                f"设备 {ip} Linux 协议通道不可用（TCP 9527 握手失败）")

        emit("解析并校验 Linux 节目文件 ...")
        prepared = prepare_linux_program(package_path, device_model=dev_type)
        try:
            model_note = f"；DeviceModel→{prepared.device_model}" if prepared.device_model else ""
            emit(f"节目文件校验通过：{len(prepared.asset_files)} 个素材 / "
                 f"{len(prepared.program_names)} 个节目 / 分辨率 "
                 f"{prepared.screen_width}×{prepared.screen_height}，本地 md5 一致{model_note}")
            for asset in prepared.asset_files:
                emit(f"素材: {asset.name} md5={asset.md5} 大小={asset.size}")
            emit(f"节目文件: {prepared.boo_name} md5={prepared.boo_md5}")
            with host_lock(ip):
                with LinuxProgramSession(ip, connect_timeout=3.0,
                                         recv_timeout=5.0) as session:
                    session.connect(progress=emit)
                    summary = session.update_project(
                        prepared.files, progress=emit, cancel_event=cancel_event)
            emit(f"协议下发成功（清理旧文件 {summary['removed']} 个 / "
                 f"上传 {len(summary['uploaded'])} 个文件 / "
                 f"{summary['uploaded_bytes']} 字节），开始回读校验 ...")
            verify_linux_readback(ip, prepared, progress=emit)
            text = (f"{device_id} 协议发送节目成功（Linux SDK1）："
                    f"{len(prepared.asset_files)} 个素材 / 1 个节目文件"
                    f"（节目 {len(prepared.program_names)} 个，回读 md5 一致、播放态正常）")
            logger.info("%s", text)
            return OperationResult(True, data=text)
        finally:
            if prepared.temp_dir:
                shutil.rmtree(prepared.temp_dir, ignore_errors=True)
    except (LinuxProgramCancelled,):
        logger.info("%s 协议发送节目已取消", device_id)
        return OperationResult(
            False, error=f"{device_id} 协议发送已取消（已传出的部分素材可能残留在设备）")
    except ProtocolProgramError as exc:
        error = f"{device_id} 协议发送失败（{exc.stage}）: {exc.message}"
        logger.warning("%s", error)
        return OperationResult(False, error=error)
    except LinuxProgramError as exc:
        error = f"{device_id} 协议发送失败（{exc.stage}）: {exc.message}"
        logger.warning("%s", error)
        return OperationResult(False, error=error)
    except LinuxProtocolError as exc:
        error = f"{device_id} 协议发送失败（Linux协议）: {exc}"
        logger.warning("%s", error)
        return OperationResult(False, error=error)
    except Exception as exc:  # pylint: disable=broad-except
        logger.exception("[协议发送] %s Linux 异常", device_id)
        return OperationResult(False, error=f"{device_id} 协议发送失败（异常阶段）: {exc}")


# ---------------------------------------------------------------- SSH/SFTP 导入（协议不可用兜底）
# 流程依据工厂 E:/AppCache/HDDeviceFactory/works/configs/C08L/常规_512M+4/importProject.hcase：
#   hpush project.tar.gz /root/Box/project/temp/project.tar.gz
#   rm /root/Box/project/*.* ; cd /root/Box/project/temp/; tar -zxf project.tar.gz -C /root/Box/project/
#   sed -i 's/.*Name="DeviceModel".*/    <Attribute Name="DeviceModel">C08L<\/Attribute>/' /root/Box/project/*.boo ; sync

def _is_program_artifact(name: str) -> bool:
    """设备节目目录顶层文件是否旧节目产物：``*.boo`` 或 ``<32位md5>.<ext>``。"""
    base = os.path.basename((name or "").replace("\\", "/").strip())
    if not base or base.startswith("."):
        return False
    if base.lower().endswith(".boo"):
        return True
    stem = os.path.splitext(base)[0].lower()
    return len(stem) == 32 and all(ch in "0123456789abcdef" for ch in stem)


def build_ssh_import_commands(remote_dir: str, stale_names: List[str],
                              device_model: str) -> List[Tuple[str, str]]:
    """生成 importProject.hcase 的解压/清理/改写命令序列（返回 ``(阶段, 命令)``）。

    清理只删旧 ``*.boo`` 与 ``<32位md5>.*`` 节目产物，保留 ``temp/``、``sdk/`` 等子目录
    与非节目文件：与协议路径按 md5 名清理的口径一致，也避免工厂 ``rm *.*`` 误删计数文件。
    """
    remote = (remote_dir or "/root/Box/project").rstrip("/") or "/root/Box/project"
    temp_dir = f"{remote}/temp"
    steps: List[Tuple[str, str]] = []
    stale = [name for name in stale_names if _is_program_artifact(name)]
    if stale:
        quoted = " ".join(shlex.quote(name) for name in stale)
        steps.append(("清理旧节目文件", f"cd {shlex.quote(remote)} && rm -f {quoted}"))
    steps.append((
        "解压节目包",
        f"cd {shlex.quote(temp_dir)} && tar -zxf {SSH_IMPORT_ARCHIVE} "
        f"-C {shlex.quote(remote)}/",
    ))
    if device_model:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", device_model):
            raise ProtocolProgramError("改写 DeviceModel", f"机型名非法: {device_model!r}")
        sed_expr = (f's/.*Name="DeviceModel".*/    '
                    f'<Attribute Name="DeviceModel">{device_model}<\\/Attribute>/')
        steps.append((
            "改写 DeviceModel",
            f"sed -i '{sed_expr}' {shlex.quote(remote)}/*.boo && sync",
        ))
    else:
        steps.append(("同步落盘", "sync"))
    return steps


def _ssh_run(ip: str, password: str, command: str, stage: str,
             timeout: float = SSH_COMMAND_TIMEOUT) -> str:
    stdout, stderr, returncode = ssh_service.execute(ip, password, command, timeout=timeout)
    if returncode != 0:
        detail = (stderr or stdout or "").strip() or f"返回码 {returncode}"
        raise ProtocolProgramError(stage, f"SSH 执行失败: {detail}")
    return stdout or ""


def _ssh_import_verify(ip: str, password: str, remote_dir: str,
                       prepared: PreparedLinuxProgram, device_model: str) -> None:
    """SSH 回读设备端 boo + 素材 md5sum，校验解压/改写结果与本地包一致。"""
    remote = remote_dir.rstrip("/") or "/root/Box/project"
    out = _ssh_run(
        ip, password,
        f'for f in {shlex.quote(remote)}/*.boo; do [ -f "$f" ] && echo "$f"; done',
        "校验回读（SSH）")
    boo_paths = [line.strip() for line in out.splitlines() if line.strip()]
    if not boo_paths:
        raise ProtocolProgramError("校验回读（SSH）", f"设备端未找到 .boo 工程文件: {remote}")
    if len(boo_paths) > 1:
        raise ProtocolProgramError(
            "校验回读（SSH）",
            "设备端存在多个 .boo 工程文件: "
            + "、".join(os.path.basename(item) for item in boo_paths[:5]))
    boo_xml = _ssh_run(ip, password, f"cat {shlex.quote(boo_paths[0])}",
                       "校验回读（SSH）").strip()
    try:
        root = ElementTree.fromstring(boo_xml.encode("utf-8"))
    except (ElementTree.ParseError, ValueError) as exc:
        raise ProtocolProgramError(
            "校验回读（SSH）", f"设备端 boo XML 解析失败: {exc}") from exc
    if root.tag != "Node" or root.get("Type") != "HD_Controller_Plugin":
        raise ProtocolProgramError(
            "校验回读（SSH）", "设备端 boo 根节点不是 HD_Controller_Plugin")
    attrs = _attr_map(root)
    if device_model and (attrs.get("DeviceModel") or "").strip() != device_model:
        raise ProtocolProgramError(
            "校验回读（SSH）",
            f"设备端 DeviceModel 不一致：期望 {device_model}，"
            f"实际 {attrs.get('DeviceModel', '') or '(空)'}")
    if (_int_attr(attrs, "Width"), _int_attr(attrs, "Height")) != (
            prepared.screen_width, prepared.screen_height):
        raise ProtocolProgramError(
            "校验回读（SSH）",
            f"设备端节目分辨率不一致：期望 "
            f"{prepared.screen_width}×{prepared.screen_height}，实际 "
            f"{_int_attr(attrs, 'Width')}×{_int_attr(attrs, 'Height')}")
    names = [
        _attr_map(child).get("__NAME__", "") or f"节目{index}"
        for index, child in enumerate(
            (c for c in root if c.tag == "Node"
             and c.get("Type") in MARKER_NODE_TYPES), start=1)
    ]
    if names != prepared.program_names:
        raise ProtocolProgramError(
            "校验回读（SSH）",
            f"设备端节目列表不一致：期望 {prepared.program_names}，实际 {names}")
    entries = _collect_device_file_entries(root)
    missing: List[str] = []
    for asset in prepared.asset_files:
        expected_md5 = asset.md5.lower()
        matched = any(
            md5 == expected_md5 and posixpath.basename(path) == asset.name
            for md5, path in entries)
        if not matched:
            missing.append(f"{asset.name}（md5={asset.md5}）")
    if missing:
        raise ProtocolProgramError(
            "校验回读（SSH）", "设备端 boo 未引用预期素材: " + "、".join(missing[:5]))
    if not prepared.asset_files:
        return
    paths = [f"{remote}/{asset.name}" for asset in prepared.asset_files]
    md5_out = _ssh_run(
        ip, password,
        "md5sum " + " ".join(shlex.quote(path) for path in paths),
        "校验回读（SSH）")
    actual_by_path: Dict[str, str] = {}
    for line in md5_out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and len(parts[0]) == 32:
            actual_by_path[parts[1].strip().lstrip("*")] = parts[0].lower()
    for asset, path in zip(prepared.asset_files, paths):
        actual = actual_by_path.get(path)
        if actual is None:
            raise ProtocolProgramError("校验回读（SSH）", f"设备端缺少素材文件: {path}")
        if actual != asset.md5.lower():
            raise ProtocolProgramError(
                "校验回读（SSH）",
                f"{asset.name} 设备落盘 md5 不一致：期望 {asset.md5}，实际 {actual}")


def import_linux_program_via_ssh(device_id: str, ip: str, password: str,
                                 package_path: str, progress=None,
                                 cancel_event=None) -> OperationResult:
    """经 SSH/SFTP(pscp) 按工厂 importProject.hcase 流程导入 Linux 节目包。

    作为协议发送的兜底与导出包的逆向导入：``project.tar.gz`` 推至
    ``{remote_dir}/temp/project.tar.gz`` → 清理旧节目产物 → 解压到 ``{remote_dir}/`` →
    ``sed`` 改写 ``*.boo`` 的 ``DeviceModel`` → ``sync`` → SSH 回读校验。
    """
    def emit(text: str) -> None:
        if progress is not None:
            try:
                progress(f"[{device_id}] {text}")
            except Exception:  # pylint: disable=broad-except
                pass

    dev_type = device_id.split("-")[0] if "-" in device_id else device_id
    prepared: Optional[PreparedLinuxProgram] = None
    staging_dir = ""
    opened_ssh = False
    try:
        if not ssh_service.is_linux_device(device_id):
            raise ProtocolProgramError(
                "检查设备类型", f"设备 {device_id} 不是 Linux（常规系列）设备")
        if not password:
            raise ProtocolProgramError("检查 SSH 通道", "设备密码为空，无法走 SSH 导入")
        if not os.path.isfile(package_path):
            raise ProtocolProgramError("打开节目", f"节目文件不存在: {package_path}")
        if cancel_event is not None and cancel_event.is_set():
            raise LinuxProgramCancelled()

        emit("校验节目包（boo/素材 md5）...")
        # tile_sample=False：SSH 流程按原包下发，不做 sample 平铺重写，校验期望与包内字节一致
        prepared = prepare_linux_program(
            package_path, device_model=dev_type, tile_sample=False)
        if is_boo_file(package_path):
            staging_dir = tempfile.mkdtemp(prefix="linux_ssh_import_")
            archive_source = os.path.join(staging_dir, SSH_IMPORT_ARCHIVE)
            with tarfile.open(archive_source, "w:gz") as archive:
                for item in prepared.files:
                    archive.add(item.local_path, arcname=item.name)
        else:
            archive_source = package_path
        emit(f"节目包校验通过：{len(prepared.asset_files)} 个素材 / "
             f"{len(prepared.program_names)} 个节目 / "
             f"分辨率 {prepared.screen_width}×{prepared.screen_height}；准备 SSH 通道 ...")

        if not ssh_service.probe_ssh(ip):
            ok, message = ssh_service.ensure_ssh_available(ip, device_id)
            if not ok:
                raise ProtocolProgramError("SSH 通道", message)
            opened_ssh = True
        emit(f"SSH 通道可用（{ip}）")

        config = get_upgrade_config(dev_type) or {}
        remote_dir = (config.get("remote_dir") or "/root/Box/project").rstrip("/")
        remote_temp = f"{remote_dir}/temp"
        remote_archive = f"{remote_temp}/{SSH_IMPORT_ARCHIVE}"

        list_cmd = f"ls -1p {shlex.quote(remote_dir)}"
        stdout, _stderr, returncode = ssh_service.execute(ip, password, list_cmd)
        if returncode != 0:
            stdout, _stderr, returncode = ssh_service.execute(
                ip, password, f"ls -1 {shlex.quote(remote_dir)}")
        if returncode != 0:
            raise ProtocolProgramError(
                "读取设备节目目录", f"SSH 列出 {remote_dir} 失败（返回码 {returncode}）")
        stale_names = [line.strip().rstrip("/") for line in (stdout or "").splitlines()
                       if line.strip() and not line.strip().endswith("/")]

        _ssh_run(ip, password, f"mkdir -p {shlex.quote(remote_temp)}", "准备临时目录")
        emit(f"推送节目包到设备: {remote_archive}")
        upload_out, upload_err, upload_rc = ssh_service.put_file(
            ip, password, archive_source, remote_archive)
        if upload_rc != 0:
            detail = (upload_err or upload_out or f"返回码 {upload_rc}").strip()
            raise ProtocolProgramError("推送节目包", detail)
        local_md5 = _md5_file(archive_source)
        md5_out = _ssh_run(
            ip, password, f"md5sum {shlex.quote(remote_archive)}", "校验推送")
        remote_md5 = (md5_out.split() or [""])[0].lower()
        if remote_md5 != local_md5:
            raise ProtocolProgramError(
                "校验推送",
                f"设备端节目包 md5 不一致：本地 {local_md5}，设备 {remote_md5 or '(空)'}")
        emit(f"节目包已推送（md5={local_md5}），按 importProject 流程清理/解压/改写 DeviceModel ...")

        for stage, command in build_ssh_import_commands(remote_dir, stale_names, dev_type):
            if cancel_event is not None and cancel_event.is_set():
                raise LinuxProgramCancelled()
            emit(f"{stage} ...")
            _ssh_run(ip, password, command, stage)
        emit("设备端解压完成，开始 SSH 回读校验 ...")
        _ssh_import_verify(ip, password, remote_dir, prepared, dev_type)
        summary = (f"{device_id} SSH 导入节目成功（{len(prepared.asset_files)} 个素材 / "
                   f"{len(prepared.program_names)} 个节目，DeviceModel={dev_type}，"
                   f"回读 md5 一致）")
        if opened_ssh:
            summary += "（SSH 原不可用，已临时开启）"
        logger.info("%s", summary)
        return OperationResult(True, data=summary)
    except LinuxProgramCancelled:
        logger.info("%s SSH 导入节目已取消", device_id)
        return OperationResult(False, error=f"{device_id} SSH 导入已取消")
    except ProtocolProgramError as exc:
        error = f"{device_id} SSH 导入失败（{exc.stage}）: {exc.message}"
        logger.warning("%s", error)
        return OperationResult(False, error=error)
    except Exception as exc:  # pylint: disable=broad-except
        logger.exception("[SSH导入] %s 异常", device_id)
        return OperationResult(False, error=f"{device_id} SSH 导入失败（异常阶段）: {exc}")
    finally:
        if opened_ssh:
            try:
                ok, message = ssh_service.set_linux_ssh(ip, False, 0, device_id=device_id)
                if ok:
                    emit("已按传输前状态关闭 SSH")
                else:
                    logger.warning("%s 恢复 SSH 关闭失败: %s", device_id, message)
            except Exception as exc:  # pylint: disable=broad-except
                logger.warning("%s 恢复 SSH 关闭异常: %s", device_id, exc)
        if staging_dir:
            shutil.rmtree(staging_dir, ignore_errors=True)
        if prepared is not None and prepared.temp_dir:
            shutil.rmtree(prepared.temp_dir, ignore_errors=True)

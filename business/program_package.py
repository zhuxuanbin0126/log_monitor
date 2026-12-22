#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""节目包（``project.tar.gz``）解析：解压 → 定位节目 XML → 结构化节目/素材清单。

数据来源：设备端节目目录的打包产物（安卓 ``/data/media/0/MagicPlayer``，
Linux ``/root/Box/project``），包内是 ``PlayTask/``（节目 XML）+ ``Resource/``（素材）。

实现只用标准库（``tarfile`` + ``xml.etree``），不引入第三方依赖。
**只解压包内 XML**（节目结构与素材清单都在 XML 里），素材按 tar 成员表清点大小，
不解压几百 MB 的视频 —— 解析耗时与节目体积无关。

失败按阶段给出原因（:class:`ProgramPackageError.stage`）：打开节目包 / 解压节目包 /
定位节目 XML / 解析节目 XML / 解析素材清单，不静默吞掉。
"""

from __future__ import annotations

import os
import posixpath
import shutil
import tarfile
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional, Tuple
from xml.etree import ElementTree

PROGRAM_ARCHIVE = "project.tar.gz"
"""导出节目包的文件名（沿用手册既有做法，不按型号改名）。"""

_SCALAR_TAGS = frozenset({"int", "long", "float", "boolean", "String", "string"})
"""节目 XML 里的标量节点标签（属性以 ``name``/``value`` 成对出现）。"""

WIDGET_LABELS: Dict[str, str] = {
    "Text": "文本",
    "Image": "图片",
    "Video": "视频",
    "Clock": "时钟",
    "Html": "网页",
    "Weather": "天气",
    "QrCode": "二维码",
    "LiveStream": "直播流",
    "HdmiIn": "HDMI IN",
    "EWatch": "电子时钟",
    "Timer": "计时",
    "Office": "文档",
    "AnimationText": "动画字",
    "Neon": "霓虹",
    "Sensor": "传感器",
    "NetworkData": "网络数据",
    "Modbus": "Modbus",
}
"""17 类协议控件的中文名（与协议文档 §4 控件清单一致）；未列出的标签按原名展示。"""

_ASSET_FIELDS = {
    "Image": ("mImagePath",),
    "Video": ("mVideo", "mVideoPath"),
}
"""控件 → 素材引用字段（XML 里的 m 前缀属性名）。"""

_XML_MEMBER_MAX_BYTES = 8 * 1024 * 1024
"""单个 XML 成员的解压上限：节目 XML 实测几十 KB，超限视为异常包，避免解压炸弹。"""


class ProgramPackageError(Exception):
    """节目包解析失败：``stage`` 是失败阶段（便于界面直接告知卡在哪一步）。"""

    def __init__(self, stage: str, message: str):
        super().__init__(f"{stage}失败: {message}")
        self.stage = stage
        self.message = message


@dataclass
class WidgetInfo:
    """一个控件（插件）节点。"""

    type: str
    name: str = ""
    known: bool = True

    @property
    def label(self) -> str:
        return WIDGET_LABELS.get(self.type, self.type)


@dataclass
class AreaInfo:
    """节目内的区域（画布切分）。"""

    name: str = ""
    x: int = 0
    y: int = 0
    width: int = 0
    height: int = 0
    widgets: List[WidgetInfo] = field(default_factory=list)


@dataclass
class ProgramInfo:
    """一个节目（播放列表条目）。"""

    name: str = ""
    duration_ms: int = 0
    areas: List[AreaInfo] = field(default_factory=list)

    @property
    def widget_count(self) -> int:
        return sum(len(area.widgets) for area in self.areas)


@dataclass
class AssetRef:
    """控件对素材的引用（以及该素材是否真的在包里/本地）。"""

    widget_type: str
    device_path: str
    location: str = ""
    in_package: bool = False
    size_bytes: Optional[int] = None
    md5: str = ""
    """素材 md5（压缩包取 FileList 清单声明，boo 取本地文件实际校验值）。"""
    local_path: str = ""
    """本地素材路径（boo 为节目内记录的原始绝对路径，压缩包为空）。"""
    logical_name: str = ""
    """素材逻辑名（FileList.name / boo __FileList__ 的 basename）。"""

    @property
    def filename(self) -> str:
        return posixpath.basename(self.device_path.replace("\\", "/"))

    @property
    def kind(self) -> str:
        return WIDGET_LABELS.get(self.widget_type, self.widget_type)


@dataclass
class PackageInfo:
    """解析结果（界面直接消费）。"""

    path: str
    size_bytes: int = 0
    modified_at: str = ""
    source_device: str = ""
    program_xml: str = ""
    screen_width: int = 0
    screen_height: int = 0
    programs: List[ProgramInfo] = field(default_factory=list)
    assets: List[AssetRef] = field(default_factory=list)
    file_list: List[Dict[str, str]] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    program_xml_text: str = ""
    """节目 XML 原始文本（协议发送时转 PlayTask JSON 复用同一份解析定位结果）。"""
    source_kind: str = "package"
    """输入类型：``package``（压缩包节目文件）/ ``boo``（HDPlayer .boo 节目文件）。"""

    @property
    def size_text(self) -> str:
        return format_size(self.size_bytes)

    @property
    def area_count(self) -> int:
        return sum(len(program.areas) for program in self.programs)

    @property
    def widget_counts(self) -> Dict[str, int]:
        """控件类型 → 数量（界面「插件构成」）。"""
        counts: Dict[str, int] = {}
        for program in self.programs:
            for area in program.areas:
                for widget in area.widgets:
                    counts[widget.type] = counts.get(widget.type, 0) + 1
        return counts

    @property
    def missing_assets(self) -> List[AssetRef]:
        return [asset for asset in self.assets if not asset.in_package]


@dataclass
class PackageBasicInfo:
    """节目包基础信息（不解析内容，用于「发送节目」前的存在性与文件提示）。"""

    path: str
    exists: bool = False
    size_bytes: int = 0
    modified_at: str = ""
    source_device: str = ""

    @property
    def size_text(self) -> str:
        return format_size(self.size_bytes)


def format_size(size_bytes: int) -> str:
    """字节数 → 人类可读（``12.3 MB``）。"""
    size = float(size_bytes or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} GB"


def describe_package(path: str, source_device: str = "") -> PackageBasicInfo:
    """读取节目包基础信息（大小 / 修改时间 / 来源设备），文件不存在时 ``exists=False``。"""
    info = PackageBasicInfo(path=path, source_device=source_device)
    if not path or not os.path.isfile(path):
        return info
    info.exists = True
    info.size_bytes = os.path.getsize(path)
    info.modified_at = datetime.fromtimestamp(os.path.getmtime(path)).strftime("%Y-%m-%d %H:%M:%S")
    return info


def find_exported_package(export_base: str, model_prefix: str,
                          archive: str = PROGRAM_ARCHIVE) -> Optional[PackageBasicInfo]:
    """在导出目录里找该型号**最新**的 ``<设备ID>/project.tar.gz``；没有返回 ``None``。

    导出按设备ID建子目录（见 :mod:`business.program_export_service`），而「发送节目」
    按型号分组，故这里用设备ID前缀（型号）反查，多台同型号取修改时间最新的一个。
    """
    if not export_base or not os.path.isdir(export_base):
        return None
    best: Optional[PackageBasicInfo] = None
    for device_id in sorted(os.listdir(export_base)):
        device_dir = os.path.join(export_base, device_id)
        if not os.path.isdir(device_dir):
            continue
        prefix = device_id.split("-")[0] if "-" in device_id else device_id
        if prefix != model_prefix:
            continue
        info = describe_package(os.path.join(device_dir, archive), device_id)
        if not info.exists:
            continue
        if best is None or info.modified_at > best.modified_at:
            best = info
    return best


# ---------------------------------------------------------------- XML 取值


def _scalar(node, name: str, default: str = "") -> str:
    """取子标量节点的 ``value``（无此属性时返回 ``default``）。"""
    for child in node:
        if child.tag in _SCALAR_TAGS and child.get("name") == name:
            return child.get("value", default)
    return default


def _int_scalar(node, name: str, default: int = 0) -> int:
    raw = _scalar(node, name, "")
    if raw == "":
        return default
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return default


def _children(node) -> List:
    """取 ``<List name="children">`` 下的子节点（节目 / 区域 / 控件都挂在这里）。"""
    for child in node:
        if child.tag == "List" and child.get("name") == "children":
            return list(child)
    return []


def _collect_widgets(node, path: str, out: List[Tuple[object, WidgetInfo]]) -> None:
    """递归收集控件节点：``Effect`` 是控件的效果属性、标量是属性，不算控件。"""
    for child in node:
        if child.tag in _SCALAR_TAGS:
            continue
        if child.tag == "List":
            _collect_widgets(child, path, out)
            continue
        if child.tag == "Effect":
            continue
        name = _scalar(child, "mName", "")
        known = child.tag in WIDGET_LABELS
        info = WidgetInfo(type=child.tag, name=name or WIDGET_LABELS.get(child.tag, child.tag),
                          known=known)
        out.append((child, info))
        _collect_widgets(child, f"{path}/{info.name}", out)


def _read_program_xml(xml_path: str, member_size: int) -> Tuple[int, int, List[ProgramInfo], List[AssetRef],
                                                               List[str]]:
    """解析节目 XML → 分辨率 / 节目结构 / 素材引用。"""
    if member_size > _XML_MEMBER_MAX_BYTES:
        raise ProgramPackageError("解析节目 XML", f"XML 成员过大（{format_size(member_size)}）: {xml_path}")
    try:
        tree = ElementTree.parse(xml_path)
    except ElementTree.ParseError as exc:
        raise ProgramPackageError("解析节目 XML", f"{os.path.basename(xml_path)} 不是合法 XML（{exc}）") from exc
    root = tree.getroot()
    if root.tag != "PlayTask":
        raise ProgramPackageError("定位节目 XML", f"根节点不是 <PlayTask>（实际 {root.tag}）: {xml_path}")
    return describe_playtask_root(root)


def _asset_refs_of(elem, widget_type: str) -> List[str]:
    """控件引用的素材值（图片/视频路径、文本 mFile_*、时钟 mClockPic_*），同控件内去重。"""
    refs: List[str] = []

    def _push(value: str) -> None:
        if value and value not in refs:
            refs.append(value)

    for attr in _ASSET_FIELDS.get(widget_type, ()):
        _push(_scalar(elem, attr, ""))
    prefixes = ()
    if widget_type == "Text":
        prefixes = ("mFile_",)
    elif widget_type == "Clock":
        prefixes = ("mClockPic_",)
    if prefixes:
        for child in elem:
            if child.tag not in _SCALAR_TAGS:
                continue
            name = child.get("name") or ""
            if name.startswith(prefixes):
                _push(child.get("value", ""))
    return refs


def describe_playtask_root(root) -> Tuple[int, int, List[ProgramInfo], List[AssetRef], List[str]]:
    """从 ``<PlayTask>`` 根节点提取分辨率 / 节目结构 / 素材引用（压缩包与 boo 共用）。"""
    warnings: List[str] = []
    programs: List[ProgramInfo] = []
    assets: List[AssetRef] = []
    for prog_node in _children(root):
        if prog_node.tag != "Program":
            continue
        duration_ms = _int_scalar(prog_node, "mDuration") or _int_scalar(prog_node, "mFixedDuration")
        program = ProgramInfo(name=_scalar(prog_node, "mName", "") or "未命名节目",
                              duration_ms=duration_ms)
        for area_node in _children(prog_node):
            if area_node.tag != "Area":
                continue
            area = AreaInfo(name=_scalar(area_node, "mName", "") or "未命名区域",
                            x=_int_scalar(area_node, "mX"),
                            y=_int_scalar(area_node, "mY"),
                            width=_int_scalar(area_node, "mWidth"),
                            height=_int_scalar(area_node, "mHeight"))
            widgets: List[Tuple[object, WidgetInfo]] = []
            _collect_widgets(area_node, f"{program.name}/{area.name}", widgets)
            for elem, widget in widgets:
                area.widgets.append(widget)
                if not widget.known:
                    warnings.append(f"存在不在 17 类控件清单的类型: {widget.type}")
                for device_path in _asset_refs_of(elem, widget.type):
                    assets.append(AssetRef(widget_type=widget.type, device_path=device_path,
                                           location=f"{program.name}/{area.name}/{widget.name}"))
            program.areas.append(area)
        programs.append(program)

    return _int_scalar(root, "mWidth"), _int_scalar(root, "mHeight"), programs, assets, warnings


def _read_file_list(xml_path: str) -> List[Dict[str, str]]:
    """解析 ``Resource/FileList.xml``（设备端素材清单：name / md5 / path / size）。"""
    try:
        root = ElementTree.parse(xml_path).getroot()
    except ElementTree.ParseError as exc:
        raise ProgramPackageError("解析素材清单", f"{os.path.basename(xml_path)} 不是合法 XML（{exc}）") from exc
    infos: List[Dict[str, str]] = []
    for node in root:
        if node.tag != "FileInfo":
            continue
        info: Dict[str, str] = {}
        for child in node:
            key = child.get("name")
            if key:
                info[key] = child.get("value", "")
        if info:
            infos.append(info)
    return infos


# ---------------------------------------------------------------- 主入口


def _safe_member_name(name: str) -> bool:
    """成员路径安全校验：拒绝绝对路径、盘符、``..``（防目录穿越）。"""
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or ":" in normalized.split("/")[0]:
        return False
    return ".." not in normalized.split("/")


def parse_package(path: str, source_device: str = "") -> PackageInfo:
    """解析节目包，失败抛 :class:`ProgramPackageError`（带阶段）。"""
    basic = describe_package(path, source_device)
    if not basic.exists:
        raise ProgramPackageError("打开节目包", f"文件不存在: {path}")
    if basic.size_bytes == 0:
        raise ProgramPackageError("打开节目包", f"文件为空: {path}")

    info = PackageInfo(path=path, size_bytes=basic.size_bytes, modified_at=basic.modified_at,
                       source_device=source_device)
    try:
        archive = tarfile.open(path, "r:*")
    except (tarfile.TarError, OSError) as exc:
        raise ProgramPackageError("打开节目包", f"{os.path.basename(path)} 不是有效 tar.gz（{exc}）") from exc

    temp_dir = tempfile.mkdtemp(prefix="program_pkg_")
    try:
        with archive:
            try:
                members = archive.getmembers()
            except (tarfile.TarError, OSError) as exc:
                raise ProgramPackageError("解压节目包", f"读取包内容失败（{exc}）") from exc
            sizes = {}
            xml_members = []
            for member in members:
                if not member.isfile():
                    continue
                if not _safe_member_name(member.name):
                    raise ProgramPackageError("解压节目包", f"包内路径非法（疑似目录穿越）: {member.name}")
                sizes[posixpath.basename(member.name)] = member.size
                if member.name.lower().endswith(".xml"):
                    xml_members.append(member)
            if not xml_members:
                raise ProgramPackageError("定位节目 XML", "包内没有 XML（节目结构与素材清单都应在 XML 里）")

            # 只落盘 XML：素材按成员表清点大小，不解压大文件
            extracted: List[str] = []
            for member in xml_members:
                try:
                    archive.extract(member, temp_dir)
                except (tarfile.TarError, OSError) as exc:
                    raise ProgramPackageError("解压节目包", f"解压 {member.name} 失败（{exc}）") from exc
                # 3.11 的 extract() 不返回落盘路径，按成员名自己拼
                extracted.append(os.path.join(temp_dir, *member.name.replace("\\", "/").split("/")))

        program_xml = _pick_program_xml(extracted)
        if program_xml is None:
            raise ProgramPackageError("定位节目 XML", "包内 XML 均不是节目（PlayTask）结构")
        try:
            with open(program_xml, "r", encoding="utf-8-sig") as xml_handle:
                info.program_xml_text = xml_handle.read()
        except OSError as exc:
            raise ProgramPackageError("解析节目 XML", f"读取节目 XML 失败（{exc}）") from exc

        width, height, programs, assets, warnings = _read_program_xml(program_xml, sizes.get(
            posixpath.basename(program_xml), 0))
        info.program_xml = os.path.basename(program_xml)
        info.screen_width, info.screen_height = width, height
        info.programs = programs
        info.warnings.extend(warnings)
        if not programs:
            info.warnings.append("节目 XML 内没有任何节目（Program）节点")
        if not width or not height:
            info.warnings.append("节目 XML 缺少分辨率（mWidth/mHeight）")

        for asset in assets:
            member_name = asset.filename
            asset.in_package = member_name in sizes
            asset.size_bytes = sizes.get(member_name)
        info.assets = assets
        if info.missing_assets:
            info.warnings.append(f"{len(info.missing_assets)} 个素材在包内不存在（控件引用了未打包的文件）")

        file_list_xml = _pick_file_list_xml(extracted)
        if file_list_xml is None:
            info.warnings.append("包内未找到 Resource/FileList.xml（素材 md5 清单缺失）")
        else:
            info.file_list = _read_file_list(file_list_xml)
            _enrich_assets_from_file_list(info.assets, info.file_list)
        return info
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _enrich_assets_from_file_list(assets: List[AssetRef],
                                  file_list: List[Dict[str, str]]) -> None:
    """把 FileList 的 md5 / 逻辑名回填到控件素材引用（供界面展示与核对）。"""
    by_key: Dict[str, Dict[str, str]] = {}
    for entry in file_list:
        path = (entry.get("path") or "").replace("\\", "/")
        name = (entry.get("name") or "").replace("\\", "/")
        for key in (path, name, posixpath.basename(path), posixpath.basename(name)):
            if key:
                by_key.setdefault(key.lower(), entry)
    for asset in assets:
        device = asset.device_path.replace("\\", "/")
        entry = by_key.get(device.lower()) or by_key.get(posixpath.basename(device).lower())
        if not entry:
            continue
        asset.md5 = (entry.get("md5") or "").strip()
        if not asset.logical_name:
            asset.logical_name = entry.get("name") or ""


def _pick_program_xml(paths: List[str]) -> Optional[str]:
    """挑选节目 XML：优先 ``PlayTask/PlayTask.xml``，否则取根节点为 ``PlayTask`` 的第一个。"""
    candidates = sorted(paths, key=lambda p: (0 if os.path.basename(p).lower() == "playtask.xml" else 1, p))
    for candidate in candidates:
        try:
            if ElementTree.parse(candidate).getroot().tag == "PlayTask":
                return candidate
        except (ElementTree.ParseError, OSError):
            continue
    return None


def _pick_file_list_xml(paths: List[str]) -> Optional[str]:
    for candidate in paths:
        if os.path.basename(candidate).lower() == "filelist.xml":
            return candidate
    return None


def extract_resources(path: str, dest_dir: str) -> Dict[str, str]:
    """把节目包内 ``Resource/`` 下的素材文件解压到 ``dest_dir``。

    Returns:
        ``{包内相对路径（正斜杠）: 本地绝对路径}``；只含文件成员（目录跳过）。
        路径同样做目录穿越校验，失败按 ``解压节目包`` 阶段报错。
    """
    extracted: Dict[str, str] = {}
    try:
        archive = tarfile.open(path, "r:*")
    except (tarfile.TarError, OSError) as exc:
        raise ProgramPackageError("打开节目包", f"{os.path.basename(path)} 不是有效 tar.gz（{exc}）") from exc
    try:
        with archive:
            for member in archive.getmembers():
                if not member.isfile():
                    continue
                normalized = member.name.replace("\\", "/")
                if not _safe_member_name(normalized):
                    raise ProgramPackageError("解压节目包", f"包内路径非法（疑似目录穿越）: {member.name}")
                if not normalized.lower().startswith("resource/"):
                    continue
                try:
                    archive.extract(member, dest_dir)
                except (tarfile.TarError, OSError) as exc:
                    raise ProgramPackageError(
                        "解压节目包", f"解压素材 {member.name} 失败（{exc}）") from exc
                local_path = os.path.join(dest_dir, *normalized.split("/"))
                extracted[normalized] = local_path
    except ProgramPackageError:
        raise
    except (tarfile.TarError, OSError) as exc:
        raise ProgramPackageError("解压节目包", f"读取包内素材失败（{exc}）") from exc
    return extracted

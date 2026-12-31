#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""协议发送节目服务（「协议发送节目」按钮的后端）。

流程：复用 :mod:`business.program_package` 解析节目包（分辨率/节目结构/插件构成/
素材清单与 md5）→ 转成协议 PlayTask JSON → Socket 分片上传素材（逐文件校验
md5/大小）→ 等设备最终业务结果 → 回读设备 PlayTaskInfo 与 Resource/FileList.xml
（并用 ``md5sum`` 核对落盘文件）做一致性校验。

与旧「发送节目」（推 tar.gz + tar -zxf + am start -S）不同：本路径完全走
MagicPlayer 协议（TCP 10001）的 PlayTask 会话，协议成功后设备自行激活节目，
**不执行**任何 ``am start -S``/重启播放器命令。

失败按阶段抛出/返回（:class:`ProtocolProgramError.stage`），不做静默降级。
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import shlex
import shutil
import tempfile
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple
from xml.etree import ElementTree

from business.boo_program import BooProgramError, is_boo_file, load_boo
from business.playtask_codec import build_playtask, file_type_of
from business.program_package import (
    PackageInfo, ProgramPackageError, extract_resources, parse_package,
)
from business.sample_image import is_sample_image_md5, tile_png_bytes
from data_models import OperationResult
from device_config import get_upgrade_config
from service.device_utils import is_android_device
from service.logging_service import get_logger
from service.protocol.command_query import exec_command_triple, is_protocol_supported
from service.protocol.get_query import extract_reply_data, query_keys
from service.protocol.playtask import (
    PlayTaskCancelled, PlayTaskError, PlayTaskFile, PlayTaskSession,
)

logger = get_logger(__name__)

DEFAULT_ANDROID_PROGRAM_DIR = "/data/media/0/MagicPlayer"
STORAGE_ALIAS_PREFIX = ("/data/media/0", "/storage/emulated/0")
"""设备侧同一目录的两个挂载视角：/data/media/0 普通 shell 不可读，
实测协议 exec（sh）可通过 /storage/emulated/0 读取同一份 MagicPlayer 目录。"""

READBACK_ATTEMPTS = 45
"""回读校验等待设备回来/落盘同步的总尝试次数。

H8 等 Android 机型协议下发 kSuccess 后会自行重启播放器/系统，实测不可达窗口约
20~40 秒（与常规系列 Linux 重启窗口一致）；过短的 3×0.4s 会把已成功下发的节目
误报为「回读失败」。"""

READBACK_RETRY_SECONDS = 1.0

READBACK_MISMATCH_ATTEMPTS = 3
"""设备已在线并返回了内容但校验不一致时的快速失败次数（不空等重启窗口）。"""


class ProtocolProgramError(Exception):
    """协议发送失败（带阶段，供界面直接告知卡在哪一步）。"""

    def __init__(self, stage: str, message: str):
        super().__init__(f"{stage}失败: {message}")
        self.stage = stage
        self.message = message


@dataclass
class PreparedProgram:
    """已通过本地校验、可直接下发的节目。"""

    info: PackageInfo
    play_task: dict
    files: List[PlayTaskFile]
    temp_dir: str

    @property
    def expected_md5(self) -> Dict[str, str]:
        return {f.name: f.md5.lower() for f in self.files}


ProgressCb = Callable[[str], None]


def _md5_file(path: str) -> str:
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _widget_counts(play_task: dict) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for program in play_task.get("programs", []):
        for area in program.get("areas", []):
            for widget in area.get("widgets", []):
                wtype = widget.get("type", "")
                counts[wtype] = counts.get(wtype, 0) + 1
    return counts


def _resource_relative_path(device_path: str) -> str:
    normalized = (device_path or "").replace("\\", "/")
    index = normalized.lower().find("resource/")
    return normalized[index:] if index >= 0 else ""


def _find_extracted_resource(file_info: Dict[str, str],
                             extracted: Dict[str, str]) -> Optional[str]:
    """按 FileList 的 path（优先）与 name 在已解压的 Resource 文件里定位。"""
    by_lower = {key.lower(): value for key, value in extracted.items()}
    device_path = file_info.get("path", "") or ""
    rel_path = _resource_relative_path(device_path)
    if rel_path and rel_path.lower() in by_lower:
        return by_lower[rel_path.lower()]
    name = (file_info.get("name") or "").replace("\\", "/")
    candidates = [value for key, value in by_lower.items()
                  if posixpath.basename(key) in {posixpath.basename(name).lower(),
                                                 posixpath.basename(device_path.replace("\\", "/")).lower()}]
    if len(candidates) == 1:
        return candidates[0]
    if candidates:
        for key, value in by_lower.items():
            if key.startswith("resource/") and value in candidates:
                return value
    return None


def _device_path_with_md5(old_path: str, md5: str, name: str) -> str:
    """设备端素材路径按设备约定归一为 ``<目录>/<md5><扩展名>``。"""
    ext = posixpath.splitext(name)[1] or ".png"
    normalized = (old_path or "").replace("\\", "/")
    if normalized and "/" in normalized:
        directory = posixpath.dirname(normalized)
    else:
        directory = f"{DEFAULT_ANDROID_PROGRAM_DIR}/Resource/Image"
    return f"{directory}/{md5}{ext}"


def _bake_sample_images(play_task: dict, files: List[PlayTaskFile], temp_dir: str) -> str:
    """示例图 sample.png 的平铺预渲染：设备端静态图不认 content.fit（实测），
    按参考项目 ``convert_image_fill(mode="tile")`` 把素材按区域尺寸烘焙成位图，
    沿用原逻辑名上传并回填 FileInfo 的 md5 / size。其它素材不受影响。
    """
    entries = {entry.get("name"): entry for entry in play_task.get("files", [])}
    uploads = {upload.name: upload for upload in files}
    tasks: List[Tuple[dict, str, int, int]] = []
    for program in play_task.get("programs", []):
        for area in program.get("areas", []):
            frame = area.get("frame") or {}
            width = int(frame.get("width") or 0)
            height = int(frame.get("height") or 0)
            for widget in area.get("widgets", []):
                if widget.get("type") != "Image":
                    continue
                content = widget.get("content") or {}
                if content.get("fit") != "tile":
                    continue
                image_name = content.get("image") or ""
                upload = uploads.get(image_name)
                entry = entries.get(image_name)
                md5 = (upload.md5 if upload else (entry or {}).get("md5", "")).strip().lower()
                if not is_sample_image_md5(md5):
                    continue
                if width <= 0 or height <= 0:
                    raise ProtocolProgramError(
                        "校验素材",
                        f"图片控件 {widget.get('name', '')} 所在区域尺寸非法: {width}×{height}")
                tasks.append((content, image_name, width, height))
    if not tasks:
        return temp_dir

    sizes_by_name: Dict[str, set] = {}
    for _content, name, width, height in tasks:
        sizes_by_name.setdefault(name, set()).add((width, height))
    multi = {name for name, sizes in sizes_by_name.items() if len(sizes) > 1}
    out_names: Dict[Tuple[str, int, int], str] = {}
    used = set(entries) | set(uploads)
    for name, sizes in sizes_by_name.items():
        for width, height in sorted(sizes):
            if name in multi:
                stem, ext = posixpath.splitext(name)
                out_name = f"{stem}_{width}x{height}{ext or '.png'}"
                while out_name in used:
                    out_name = f"_{out_name}"
                used.add(out_name)
            else:
                out_name = name
            out_names[(name, width, height)] = out_name

    created = False
    if not temp_dir:
        temp_dir = tempfile.mkdtemp(prefix="protocol_program_tile_")
        created = True
    baked: Dict[str, Tuple[str, str, int, str]] = {}
    try:
        for content, orig_name, width, height in tasks:
            out_name = out_names[(orig_name, width, height)]
            content["image"] = out_name
            if out_name in baked:
                continue
            source = uploads.get(orig_name)
            if source is None or not os.path.isfile(source.local_path):
                raise ProtocolProgramError("校验素材", f"示例图素材文件不存在: {orig_name}")
            with open(source.local_path, "rb") as handle:
                png = tile_png_bytes(handle.read(), width, height)
            new_md5 = hashlib.md5(png).hexdigest()
            out_path = os.path.join(temp_dir, f"tile_{new_md5}.png")
            with open(out_path, "wb") as handle:
                handle.write(png)
            baked[out_name] = (out_path, new_md5, len(png), orig_name)
    except Exception:
        if created:
            shutil.rmtree(temp_dir, ignore_errors=True)
        raise

    entries_list = play_task.setdefault("files", [])
    replaced_origins = set()
    for out_name, (out_path, new_md5, new_size, orig_name) in baked.items():
        if out_name == orig_name:
            upload = uploads[orig_name]
            upload.local_path = out_path
            upload.md5 = new_md5
            upload.size = new_size
            entry = entries.get(orig_name)
            if entry is not None:
                entry["md5"] = new_md5
                entry["size"] = new_size
                entry["path"] = _device_path_with_md5(entry.get("path", ""), new_md5, out_name)
            continue
        replaced_origins.add(orig_name)
        old_entry = entries.get(orig_name) or {}
        new_entry = {
            "fileType": "Image",
            "name": out_name,
            "path": _device_path_with_md5(old_entry.get("path", ""), new_md5, out_name),
            "md5": new_md5,
            "size": new_size,
        }
        entries_list.append(new_entry)
        entries[out_name] = new_entry
        files.append(PlayTaskFile(local_path=out_path, name=out_name, md5=new_md5,
                                  size=new_size, file_type="Image"))
    for orig_name in replaced_origins:
        entries_list[:] = [e for e in entries_list if e.get("name") != orig_name]
        files[:] = [f for f in files if f.name != orig_name]
    return temp_dir


class ProtocolProgramService:
    """协议发送节目（Parse → PlayTask JSON → Socket 素材上传 → 回读校验）。"""

    @staticmethod
    def prepare_package(path: str) -> PreparedProgram:
        """解析并校验节目包（含本地素材 md5 校验），失败抛 :class:`ProtocolProgramError`。"""
        try:
            info = parse_package(path)
        except ProgramPackageError as exc:
            raise ProtocolProgramError(exc.stage, exc.message) from exc

        if not info.programs:
            raise ProtocolProgramError("校验节目包", "节目包内没有任何节目（Program）节点")
        if not info.screen_width or not info.screen_height:
            raise ProtocolProgramError("校验节目包", "节目 XML 缺少屏幕分辨率（mWidth/mHeight）")
        unknown = sorted({widget.type for program in info.programs for area in program.areas
                          for widget in area.widgets if not widget.known})
        if unknown:
            raise ProtocolProgramError("校验节目包", f"包含不支持的控件类型: {', '.join(unknown)}")
        if info.missing_assets:
            names = "、".join(asset.filename for asset in info.missing_assets[:5])
            raise ProtocolProgramError(
                "校验素材", f"{len(info.missing_assets)} 个素材在包内不存在: {names}")

        for entry in info.file_list:
            name = (entry.get("name") or "").strip()
            if not name:
                raise ProtocolProgramError("解析素材清单", "FileList 条目缺少 name")
            if not (entry.get("md5") or "").strip():
                raise ProtocolProgramError("解析素材清单", f"FileList 条目缺少 md5: {name}")
        if info.assets and not info.file_list:
            raise ProtocolProgramError("解析素材清单",
                                       "节目引用了素材但包内缺少 Resource/FileList.xml（无 md5 清单）")
        if not info.program_xml_text:
            raise ProtocolProgramError("解析节目 XML", "缺少节目 XML 原始文本")

        try:
            converted = build_playtask(info.program_xml_text, info.file_list)
        except ValueError as exc:
            raise ProtocolProgramError("解析节目 XML", str(exc)) from exc
        if converted.unknown_widgets:
            kinds = "、".join(sorted(set(converted.unknown_widgets)))
            raise ProtocolProgramError("校验节目包", f"包含不支持的控件类型: {kinds}")
        if converted.missing_assets:
            raise ProtocolProgramError(
                "校验素材",
                "控件引用的素材未在 FileList 中找到: " + "、".join(converted.missing_assets[:5]))
        play_task = converted.playtask
        if not play_task.get("programs"):
            raise ProtocolProgramError("校验节目包", "转换后的 PlayTask 没有节目")
        # 与 program_package 解析结果交叉核对（分辨率 / 节目数 / 插件构成）
        if (play_task["screenSize"]["width"], play_task["screenSize"]["height"]) != (
                info.screen_width, info.screen_height):
            raise ProtocolProgramError("解析节目 XML", "转换后的分辨率与解析结果不一致")
        if len(play_task["programs"]) != len(info.programs):
            raise ProtocolProgramError("解析节目 XML", "转换后的节目数量与解析结果不一致")
        if _widget_counts(play_task) != info.widget_counts:
            raise ProtocolProgramError("解析节目 XML", "转换后的插件构成与解析结果不一致")
        if [p.get("name", "") for p in play_task["programs"]] != [p.name for p in info.programs]:
            raise ProtocolProgramError("解析节目 XML", "转换后的节目名称与解析结果不一致")

        temp_dir = tempfile.mkdtemp(prefix="protocol_program_")
        try:
            try:
                extracted = extract_resources(path, temp_dir)
            except ProgramPackageError as exc:
                raise ProtocolProgramError(exc.stage, exc.message) from exc
            files: List[PlayTaskFile] = []
            for entry in info.file_list:
                name = entry["name"].strip()
                local_path = _find_extracted_resource(entry, extracted)
                if not local_path or not os.path.isfile(local_path):
                    raise ProtocolProgramError("校验素材", f"包内缺少素材文件: {name}")
                actual_size = os.path.getsize(local_path)
                try:
                    declared_size = int(float(entry.get("size") or 0))
                except (TypeError, ValueError):
                    declared_size = 0
                if declared_size and actual_size != declared_size:
                    raise ProtocolProgramError(
                        "校验素材",
                        f"{name} 大小与 FileList 不一致：清单 {declared_size}，实际 {actual_size}")
                declared_md5 = entry["md5"].strip().lower()
                actual_md5 = _md5_file(local_path)
                if actual_md5 != declared_md5:
                    raise ProtocolProgramError(
                        "校验素材",
                        f"{name} md5 与 FileList 不一致：清单 {declared_md5}，实际 {actual_md5}")
                files.append(PlayTaskFile(
                    local_path=local_path, name=name, md5=declared_md5,
                    size=actual_size, file_type=file_type_of(name)))
            temp_dir = _bake_sample_images(play_task, files, temp_dir)
            return PreparedProgram(info=info, play_task=play_task,
                                   files=files, temp_dir=temp_dir)
        except Exception:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise

    @staticmethod
    def prepare_boo(path: str) -> PreparedProgram:
        """解析并校验 ``.boo`` 节目文件（素材按原路径加载，核对 md5/大小）。"""
        try:
            boo = load_boo(path)
        except BooProgramError as exc:
            raise ProtocolProgramError(exc.stage, exc.message) from exc

        info = boo.info
        if not info.programs:
            raise ProtocolProgramError("校验节目", "boo 内没有任何节目（HD_OrdinaryScene_Plugin）")
        if not info.screen_width or not info.screen_height:
            raise ProtocolProgramError("校验节目", "boo 缺少屏幕分辨率（Width/Height）")
        if boo.unknown_widgets:
            kinds = "、".join(sorted(set(boo.unknown_widgets)))
            raise ProtocolProgramError("转换节目", f"包含暂不支持的 boo 控件类型: {kinds}")
        if boo.missing_refs:
            raise ProtocolProgramError("转换节目", "；".join(boo.missing_refs))
        if boo.conflicts:
            raise ProtocolProgramError("校验素材", "；".join(boo.conflicts))
        if boo.missing_assets:
            raise ProtocolProgramError(
                "校验素材",
                f"{len(boo.missing_assets)} 个素材在本地不存在（boo 引用的是制作机绝对路径）: "
                + "；".join(boo.missing_assets))
        if boo.md5_mismatches:
            raise ProtocolProgramError("校验素材", "；".join(boo.md5_mismatches))

        play_task = boo.play_task
        if not play_task.get("programs"):
            raise ProtocolProgramError("转换节目", "转换后的 PlayTask 没有节目")
        if (play_task["screenSize"]["width"], play_task["screenSize"]["height"]) != (
                info.screen_width, info.screen_height):
            raise ProtocolProgramError("转换节目", "转换后的分辨率与解析结果不一致")
        if len(play_task["programs"]) != len(info.programs):
            raise ProtocolProgramError("转换节目", "转换后的节目数量与解析结果不一致")
        if _widget_counts(play_task) != info.widget_counts:
            raise ProtocolProgramError("转换节目", "转换后的插件构成与解析结果不一致")
        if [p.get("name", "") for p in play_task["programs"]] != [p.name for p in info.programs]:
            raise ProtocolProgramError("转换节目", "转换后的节目名称与解析结果不一致")

        files: List[PlayTaskFile] = []
        for item in boo.resolved_files:
            if not os.path.isfile(item.local_path):
                raise ProtocolProgramError(
                    "校验素材", f"素材文件不存在: {item.name}（{item.local_path}）")
            files.append(PlayTaskFile(
                local_path=item.local_path, name=item.name, md5=item.md5,
                size=item.size, file_type=file_type_of(item.name)))
        expected_names = [entry.get("name", "") for entry in play_task.get("files", [])]
        if expected_names != [upload.name for upload in files]:
            raise ProtocolProgramError("校验素材", "PlayTask 文件清单与 boo 素材解析结果不一致")
        temp_dir = _bake_sample_images(play_task, files, "")
        return PreparedProgram(info=info, play_task=play_task, files=files, temp_dir=temp_dir)

    @staticmethod
    def prepare_program(path: str) -> PreparedProgram:
        """按扩展名分流：``.boo`` 走 boo 解析，其余按压缩包节目包解析。"""
        if is_boo_file(path):
            return ProtocolProgramService.prepare_boo(path)
        return ProtocolProgramService.prepare_package(path)

    @staticmethod
    def send_program(device_id: str, ip: str, password: str, package_path: str,
                     progress: Optional[ProgressCb] = None,
                     cancel_event=None) -> OperationResult:
        """按设备类型自动选择协议链路下发节目（Android PlayTask / Linux SDK1）。

        Linux 主线仍为 SDK1 协议；协议通道不可用时由 :func:`send_linux_program` 用
        ``password`` 按工厂 importProject 流程回落 SSH 导入（结果文案显式标注）。
        """
        def emit(text: str) -> None:
            if progress is not None:
                try:
                    progress(f"[{device_id}] {text}")
                except Exception:  # pylint: disable=broad-except
                    pass

        kind_label = "boo 节目文件" if is_boo_file(package_path) else "压缩包节目包"
        try:
            from service.ssh_service import is_linux_device
            if is_linux_device(device_id):
                from business.linux_program_service import send_linux_program
                return send_linux_program(
                    device_id, ip, package_path,
                    progress=progress, cancel_event=cancel_event, password=password)
            if not is_android_device(device_id):
                raise ProtocolProgramError(
                    "检查协议通道",
                    f"协议发送仅支持 Android（MagicPlayer）与 Linux 常规系列（SDK1）设备: {device_id}")
            if not is_protocol_supported(ip):
                raise ProtocolProgramError(
                    "检查协议通道", f"设备 {ip} 协议通道不可用（Get 探测失败或设备不支持协议）")

            emit(f"解析并校验{kind_label} ...")
            prepared = ProtocolProgramService.prepare_program(package_path)
            try:
                play_task = dict(prepared.play_task)
                play_task["clearOld"] = True  # 与旧「发送节目」覆盖语义一致
                emit(f"{kind_label}校验通过：{len(play_task['programs'])} 个节目 / "
                     f"{len(prepared.files)} 个素材，本地 md5 一致")
                for upload in prepared.files:
                    emit(f"素材: {upload.name} md5={upload.md5} 大小={upload.size}")
                with PlayTaskSession(ip) as session:
                    session.connect(on_progress=emit)
                    result = session.send_play_task(
                        play_task, prepared.files, on_progress=emit,
                        cancel_event=cancel_event)
                if not result.ok:
                    raise ProtocolProgramError(
                        result.stage or "下发节目",
                        result.error or result.final_result or "设备未返回成功结果")
                emit(f"协议下发成功（{result.final_result}，传输 {result.uploaded_bytes} 字节），"
                     "开始回读校验 ...")
                ProtocolProgramService.verify_readback(device_id, ip, prepared, progress=emit)
                summary = (f"{device_id} 协议发送节目成功（{kind_label}）："
                           f"{len(play_task['programs'])} 个节目 / "
                           f"{len(prepared.files)} 个素材（回读 md5 一致）")
                logger.info("%s", summary)
                return OperationResult(True, data=summary)
            finally:
                if prepared.temp_dir:
                    shutil.rmtree(prepared.temp_dir, ignore_errors=True)
        except PlayTaskCancelled:
            logger.info("%s 协议发送节目已取消", device_id)
            return OperationResult(
                False, error=f"{device_id} 协议发送已取消（已传出的部分素材可能残留在设备）")
        except ProtocolProgramError as exc:
            error = f"{device_id} 协议发送失败（{exc.stage}）: {exc.message}"
            logger.warning("%s", error)
            return OperationResult(False, error=error)
        except PlayTaskError as exc:
            error = f"{device_id} 协议发送失败（{exc.stage}）: {exc.message}"
            logger.warning("%s", error)
            return OperationResult(False, error=error)
        except Exception as exc:  # pylint: disable=broad-except
            logger.exception("[协议发送] %s 异常", device_id)
            return OperationResult(False, error=f"{device_id} 协议发送失败（异常阶段）: {exc}")

    # ---------------------------------------------------------------- 回读校验

    @staticmethod
    def verify_readback(device_id: str, ip: str, prepared: PreparedProgram,
                        progress: Optional[ProgressCb] = None) -> None:
        """回读 PlayTaskInfo 与设备 Resource/FileList.xml + md5sum，比对包内 md5。"""
        ProtocolProgramService._verify_program_info(ip, prepared)
        if progress is not None:
            progress(f"[{device_id}] 节目回读一致（PlayTaskInfo）")
        if not prepared.files:
            return
        ProtocolProgramService._verify_device_files(device_id, ip, prepared)
        if progress is not None:
            progress(f"[{device_id}] 素材回读一致（{len(prepared.files)} 个文件 md5 匹配）")

    @staticmethod
    def _verify_program_info(ip: str, prepared: PreparedProgram) -> None:
        expected_names = [p.get("name", "") for p in prepared.play_task.get("programs", [])]
        expected_uuids = [p.get("uuid", "") for p in prepared.play_task.get("programs", [])]
        last_error = ""
        mismatch_count = 0
        for _attempt in range(READBACK_ATTEMPTS):
            parsed = query_keys(ip, ["Player", "PlayTaskInfo"],
                                connect_timeout=3.0, recv_timeout=5.0)
            data = extract_reply_data(parsed)
            if data is None:
                last_error = "回读 Player/PlayTaskInfo 失败（协议无响应或返回非成功）"
                time.sleep(READBACK_RETRY_SECONDS)
                continue
            info = data.get("PlayTaskInfo") if isinstance(data.get("PlayTaskInfo"), dict) else {}
            programs = info.get("programs") if isinstance(info.get("programs"), list) else []
            names = [str(p.get("name", "")) for p in programs if isinstance(p, dict)]
            uuids = [str(p.get("uuid", "")) for p in programs if isinstance(p, dict)]
            player = data.get("Player") if isinstance(data.get("Player"), dict) else {}
            count = player.get("programCount")
            if names == expected_names and count in (None, len(expected_names)):
                if expected_uuids and any(
                        exp and got and exp != got for exp, got in zip(expected_uuids, uuids)):
                    last_error = f"设备回读节目 uuid 不一致：期望 {expected_uuids}，实际 {uuids}"
                else:
                    return
            else:
                last_error = (f"设备回读节目不一致：期望 {expected_names}"
                              f"（共 {len(expected_names)} 个），实际 {names}"
                              f"（programCount={count}）")
            mismatch_count += 1
            if mismatch_count >= READBACK_MISMATCH_ATTEMPTS:
                break
            time.sleep(READBACK_RETRY_SECONDS)
        raise ProtocolProgramError("校验回读", last_error or "设备回读节目信息不一致")

    @staticmethod
    def _readable_device_path(path: str) -> str:
        """把 /data/media/0/... 换成普通 shell 可读的 /storage/emulated/0/...。"""
        normalized = (path or "").replace("\\", "/")
        old, new = STORAGE_ALIAS_PREFIX
        if normalized.startswith(old):
            return new + normalized[len(old):]
        return normalized

    @staticmethod
    def _storage_dir(device_id: str) -> str:
        dev_type = device_id.split("-")[0] if "-" in device_id else device_id
        config = get_upgrade_config(dev_type) or {}
        remote_dir = config.get("remote_dir") or DEFAULT_ANDROID_PROGRAM_DIR
        return ProtocolProgramService._readable_device_path(remote_dir)

    @staticmethod
    def _verify_device_files(device_id: str, ip: str, prepared: PreparedProgram) -> None:
        storage_dir = ProtocolProgramService._storage_dir(device_id)
        file_list_cmd = f"cat {shlex.quote(storage_dir + '/Resource/FileList.xml')}"
        expected = {fi["name"]: fi for fi in prepared.play_task.get("files", [])}
        last_error = ""
        device_entries: Dict[str, Dict[str, str]] = {}
        mismatch_count = 0
        for _attempt in range(READBACK_ATTEMPTS):
            triple = exec_command_triple(ip, file_list_cmd, recv_timeout=30.0)
            if triple is None:
                last_error = "读取设备 Resource/FileList.xml 失败（协议 exec 通道无响应）"
                time.sleep(READBACK_RETRY_SECONDS)
                continue
            stdout, stderr, code = triple
            if code != 0 or not (stdout or "").strip():
                last_error = (f"读取设备 Resource/FileList.xml 失败："
                              f"{stderr or f'返回码 {code}'}")
                time.sleep(READBACK_RETRY_SECONDS)
                continue
            try:
                root = ElementTree.fromstring((stdout or "").strip().encode("utf-8"))
            except ElementTree.ParseError as exc:
                last_error = f"设备 Resource/FileList.xml 不是合法 XML（{exc}）"
                time.sleep(READBACK_RETRY_SECONDS)
                continue
            device_entries = {}
            for node in root:
                if node.tag != "FileInfo":
                    continue
                entry: Dict[str, str] = {}
                for child in node:
                    key = child.get("name")
                    if key:
                        entry[key] = child.get("value", "")
                if entry.get("name"):
                    device_entries[entry["name"]] = entry
            missing = [name for name in expected if name not in device_entries]
            mismatch = [name for name, fi in expected.items()
                        if name in device_entries
                        and device_entries[name].get("md5", "").lower() != fi["md5"].lower()]
            if not missing and not mismatch:
                break
            parts = []
            if missing:
                parts.append("缺少: " + "、".join(missing[:5]))
            if mismatch:
                detail = "、".join(
                    f"{name}（包 {expected[name]['md5']} / 设备 {device_entries[name].get('md5', '')}）"
                    for name in mismatch[:5])
                parts.append("md5 不一致: " + detail)
            last_error = "设备 FileList.xml 与包内清单不一致：" + "；".join(parts)
            mismatch_count += 1
            if mismatch_count >= READBACK_MISMATCH_ATTEMPTS:
                break
            time.sleep(READBACK_RETRY_SECONDS)
        else:
            raise ProtocolProgramError("校验回读", last_error or "设备 FileList.xml 校验失败")
        if not device_entries or last_error.startswith("设备 FileList.xml 与包内清单不一致"):
            raise ProtocolProgramError("校验回读", last_error or "设备 FileList.xml 校验失败")

        # 再对落盘文件本身做 md5sum，防止清单正确但文件内容损坏/缺失
        paths: List[Tuple[str, str, str]] = []
        for name, fi in expected.items():
            entry = device_entries[name]
            device_path = ProtocolProgramService._readable_device_path(entry.get("path", ""))
            if not device_path:
                raise ProtocolProgramError("校验回读", f"设备 FileList.xml 缺少 {name} 的 path")
            paths.append((name, fi["md5"].lower(), device_path))
        md5_cmd = "md5sum " + " ".join(shlex.quote(path) for _, _, path in paths)
        triple = exec_command_triple(ip, md5_cmd, recv_timeout=60.0)
        if triple is None:
            raise ProtocolProgramError("校验回读", "设备执行 md5sum 失败（协议 exec 通道无响应）")
        stdout, stderr, code = triple
        if code != 0:
            raise ProtocolProgramError(
                "校验回读", f"设备执行 md5sum 失败：{stderr or f'返回码 {code}'}")
        actual_by_path: Dict[str, str] = {}
        for line in (stdout or "").splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2 and len(parts[0]) == 32:
                actual_by_path[parts[1].strip().lstrip("*")] = parts[0].lower()
        for name, expected_md5, device_path in paths:
            actual = actual_by_path.get(device_path)
            if actual is None:
                raise ProtocolProgramError(
                    "校验回读", f"设备 md5sum 未返回 {name}（{device_path}）的结果")
            if actual != expected_md5:
                raise ProtocolProgramError(
                    "校验回读",
                    f"{name} 设备落盘 md5 不一致：包内 {expected_md5}，设备 {actual}")

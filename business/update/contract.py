"""log_monitor 客户端在线/增量更新契约（零 Qt、零网络、零 I/O）。

与服务端 deploy/server/manifest_gen.py 的 schema 对齐：
manifest.json / changes_<version>.json / releases/<version>/<path> / patches/<base>__<version>.zip。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import ManifestError, VersionError

DEFAULT_FEED_BASE_URL = "http://192.168.1.23:8082"
FEED_MANIFEST_REL = "feed/manifest.json"
CHANGES_REL_TEMPLATE = "feed/changes_{version}.json"
RELEASES_REL = "releases"
PATCH_REL_TEMPLATE = "patches/{base}__{version}.zip"

LOCAL_STATE_DIR = ".update_state"
LOCAL_STATE_REL = f"{LOCAL_STATE_DIR}/state.json"
LOCAL_JOURNAL_REL = f"{LOCAL_STATE_DIR}/journal.json"
LOCAL_STAGE_DIR = f"{LOCAL_STATE_DIR}/stage"
LOCAL_BACKUP_DIR = f"{LOCAL_STATE_DIR}/backup"
LOCAL_SETTINGS_REL = f"{LOCAL_STATE_DIR}/update-settings.json"

#: 禁覆盖层：运行数据、日志、更新器自身状态、打包/安装工具。
FORBIDDEN_TOP_DIRS = frozenset({
    "output", "screenshot", "switch_log", "__pycache__",
    LOCAL_STATE_DIR, "deploy", "installer", ".pytest_cache", ".pytest_tmp", ".venv", "venv",
})
FORBIDDEN_ROOT_FILES = frozenset({
    "device_monitoring_data.json", "device_error.txt", "device_info_cache.json", "task_checkpoint.json",
})

_VERSION_RE = re.compile(r"^\d+(?:\.\d+){2,3}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class FileEntry:
    path: str
    size: int
    sha256: str

    @classmethod
    def from_dict(cls, raw: Any) -> "FileEntry":
        if not isinstance(raw, dict):
            raise ManifestError("file entry must be an object")
        path = raw.get("path")
        size = raw.get("size")
        digest = raw.get("sha256")
        if not isinstance(path, str) or not path or path.startswith("/") or ".." in Path(path).parts:
            raise ManifestError(f"illegal file path: {path!r}")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise ManifestError(f"illegal size for {path!r}: {size!r}")
        if not isinstance(digest, str) or not _SHA256_RE.match(digest):
            raise ManifestError(f"illegal sha256 for {path!r}: {digest!r}")
        return cls(path=path.replace("\\", "/"), size=size, sha256=digest.lower())

    def as_dict(self) -> dict[str, Any]:
        return {"path": self.path, "size": self.size, "sha256": self.sha256}


@dataclass(frozen=True)
class PatchInfo:
    path: str
    size: int
    sha256: str

    @classmethod
    def from_dict(cls, raw: Any) -> "PatchInfo | None":
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise ManifestError("patch must be an object")
        return cls(path=str(raw.get("path", "")), size=int(raw.get("size", -1)), sha256=str(raw.get("sha256", "")))

    def as_dict(self) -> dict[str, Any]:
        return {"path": self.path, "size": self.size, "sha256": self.sha256}


@dataclass(frozen=True)
class ReleaseManifest:
    version: str
    files: tuple[FileEntry, ...]
    app: str = "log_monitor"
    schema: int = 1
    generated_at: str = ""
    patch: PatchInfo | None = None

    @classmethod
    def from_json(cls, text: str) -> "ReleaseManifest":
        try:
            raw = json.loads(text)
        except (ValueError, TypeError) as exc:
            raise ManifestError("manifest is not valid JSON", detail=str(exc)) from exc
        if not isinstance(raw, dict) or raw.get("schema") != 1:
            raise ManifestError(f"unsupported manifest schema: {raw.get('schema') if isinstance(raw, dict) else None!r}")
        version = raw.get("version")
        if not isinstance(version, str) or not _VERSION_RE.match(version):
            raise ManifestError(f"illegal version: {version!r}")
        if raw.get("app") != "log_monitor":
            raise ManifestError(f"unexpected manifest app: {raw.get('app')!r}")
        raw_files = raw.get("files")
        if not isinstance(raw_files, list):
            raise ManifestError("manifest.files must be a list")
        files = tuple(FileEntry.from_dict(item) for item in raw_files)
        paths = [item.path for item in files]
        if len(set(paths)) != len(paths):
            raise ManifestError("manifest contains duplicate paths")
        return cls(
            version=version, files=files, app=str(raw["app"]),
            generated_at=str(raw.get("generated_at", "")),
            patch=PatchInfo.from_dict(raw.get("patch")),
        )

    def to_json(self) -> str:
        payload: dict[str, Any] = {
            "schema": self.schema, "app": self.app, "version": self.version,
            "generated_at": self.generated_at, "file_count": len(self.files),
            "files": [item.as_dict() for item in self.files],
        }
        if self.patch is not None:
            payload["patch"] = self.patch.as_dict()
        return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"

    @property
    def file_map(self) -> dict[str, FileEntry]:
        return {item.path: item for item in self.files}


@dataclass(frozen=True)
class ChangeSet:
    version: str
    base: str
    added: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    patch: PatchInfo | None = None

    @classmethod
    def from_json(cls, text: str) -> "ChangeSet":
        try:
            raw = json.loads(text)
        except (ValueError, TypeError) as exc:
            raise ManifestError("changes file is not valid JSON", detail=str(exc)) from exc
        if not isinstance(raw, dict) or raw.get("schema") != 1:
            raise ManifestError("unsupported changes schema")
        version = raw.get("version")
        if not isinstance(version, str) or not _VERSION_RE.match(version):
            raise ManifestError(f"illegal version: {version!r}")
        return cls(
            version=version, base=str(raw.get("base") or ""),
            added=tuple(str(p) for p in raw.get("added", [])),
            changed=tuple(str(p) for p in raw.get("changed", [])),
            removed=tuple(str(p) for p in raw.get("removed", [])),
            patch=PatchInfo.from_dict(raw.get("patch")),
        )

    @property
    def download_paths(self) -> tuple[str, ...]:
        return self.added + self.changed


def parse_version(text: str) -> tuple[int, ...]:
    if not isinstance(text, str) or not _VERSION_RE.match(text):
        raise VersionError(f"illegal version: {text!r}")
    return tuple(int(part) for part in text.split("."))


def compare_versions(left: str, right: str) -> int:
    """返回 -1/0/1；禁止字符串比较（1.0.7.10 < 1.0.7.9 会错）。"""
    a = parse_version(left)
    b = parse_version(right)
    width = max(len(a), len(b))
    a += (0,) * (width - len(a))
    b += (0,) * (width - len(b))
    return (a > b) - (a < b)


def is_user_data_path(relative_path: str) -> bool:
    normalized = relative_path.replace("\\", "/").strip("/")
    parts = Path(normalized).parts
    if not parts:
        return True
    return parts[0] in FORBIDDEN_TOP_DIRS or normalized in FORBIDDEN_ROOT_FILES


@dataclass
class LocalState:
    version: str = ""
    files: dict[str, str] = field(default_factory=dict)
    updated_at: str = ""

    @classmethod
    def from_json(cls, text: str) -> "LocalState":
        try:
            raw = json.loads(text)
        except (ValueError, TypeError) as exc:
            raise ManifestError("local state is not valid JSON", detail=str(exc)) from exc
        if not isinstance(raw, dict):
            raise ManifestError("local state root must be an object")
        return cls(
            version=str(raw.get("version", "")),
            files={str(k): str(v) for k, v in dict(raw.get("files", {})).items()},
            updated_at=str(raw.get("updated_at", "")),
        )

    def to_json(self) -> str:
        return json.dumps(
            {"version": self.version, "files": self.files, "updated_at": self.updated_at},
            ensure_ascii=False, indent=2, sort_keys=True,
        ) + "\n"

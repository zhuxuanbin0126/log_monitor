"""更新应用：暂存 → journal → 原子替换 → 失败回滚 + 异常中断恢复。

Windows 上运行中的 log_monitor.exe 无法被 os.replace 覆盖，但同卷 rename 可行：
先把运行中的 exe 改名为 *.update_old，再放入新 exe；失败时反向换回。
"""

from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .contract import (
    LOCAL_BACKUP_DIR, LOCAL_JOURNAL_REL, LOCAL_STATE_REL,
    FileEntry, LocalState, is_user_data_path,
)
from .errors import ApplyError, IntegrityError, RollbackError
from .verifier import verify_file

REPLACE_RETRIES = 15
REPLACE_DELAY_SECONDS = 1.0
OLD_EXE_SUFFIX = ".update_old"
FAILED_EXE_SUFFIX = ".update_failed"


@dataclass
class Journal:
    target_version: str
    base_version: str
    files: list[str] = field(default_factory=list)
    phase: str = "prepared"

    def to_json(self) -> str:
        return json.dumps(
            {"target_version": self.target_version, "base_version": self.base_version,
             "files": self.files, "phase": self.phase,
             "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")},
            ensure_ascii=False, indent=2, sort_keys=True,
        ) + "\n"

    @classmethod
    def from_json(cls, text: str) -> "Journal":
        raw = json.loads(text)
        return cls(
            target_version=str(raw["target_version"]), base_version=str(raw.get("base_version", "")),
            files=[str(p) for p in raw.get("files", [])], phase=str(raw.get("phase", "prepared")),
        )


def _state_path(project_root: Path) -> Path:
    return project_root / LOCAL_STATE_REL


def _journal_path(project_root: Path) -> Path:
    return project_root / LOCAL_JOURNAL_REL


def load_state(project_root: Path) -> LocalState:
    path = _state_path(project_root)
    return LocalState.from_json(path.read_text(encoding="utf-8")) if path.is_file() else LocalState()


def save_state(project_root: Path, state: LocalState) -> None:
    path = _state_path(project_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(state.to_json(), encoding="utf-8")
    os.replace(temp, path)


def has_pending_journal(project_root: Path) -> bool:
    return _journal_path(project_root).is_file()


def _is_running_executable(dst: Path) -> bool:
    if os.name != "nt":
        return False
    try:
        return dst.resolve() == Path(sys.executable).resolve()
    except OSError:
        return False


def _atomic_replace(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(1, REPLACE_RETRIES + 1):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            if attempt == REPLACE_RETRIES:
                raise ApplyError(f"替换失败（占用或权限）: {dst}", detail=str(exc)) from exc
            time.sleep(REPLACE_DELAY_SECONDS)


def _backup_path(project_root: Path, version: str, relative: str) -> Path:
    return project_root / LOCAL_BACKUP_DIR / version / relative


def _swap_running_exe(dst: Path) -> Path:
    old = dst.with_name(dst.name + OLD_EXE_SUFFIX)
    if old.exists():
        old.unlink()
    try:
        dst.rename(old)
    except OSError as exc:
        raise ApplyError(f"无法改名运行中的程序: {dst.name}", detail=str(exc)) from exc
    return old


def _restore_running_exe(dst: Path, old: Path) -> None:
    if not old.is_file():
        raise ApplyError(f"运行中程序的旧副本缺失: {old}")
    failed = dst.with_name(dst.name + FAILED_EXE_SUFFIX)
    if failed.exists():
        failed.unlink()
    if dst.exists():
        dst.rename(failed)
    old.rename(dst)


def cleanup_stale_executables(project_root: Path) -> None:
    """启动成功后清理上一次替换留下的 *.update_old / *.update_failed。"""
    for suffix in (OLD_EXE_SUFFIX, FAILED_EXE_SUFFIX):
        stale = project_root / ("log_monitor.exe" + suffix)
        if stale.is_file():
            try:
                stale.unlink()
            except OSError:
                pass  # 仍被占用则留到下次启动


def apply_update(
    project_root: Path,
    stage_root: Path,
    target_version: str,
    entries: list[FileEntry],
    *,
    on_step: Callable[[str], None] | None = None,
) -> LocalState:
    """把 stage 中已校验文件原子应用到项目根，返回新 state；失败自动回滚。"""
    old_state = load_state(project_root)
    base_version = old_state.version
    journal_path = _journal_path(project_root)
    journal = Journal(target_version, base_version, [e.path for e in entries], "prepared")
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    journal_path.write_text(journal.to_json(), encoding="utf-8")

    applied: list[tuple[str, Path, bool]] = []  # (relative, backup_or_old, was_running_exe)
    try:
        journal.phase = "applying"
        journal_path.write_text(journal.to_json(), encoding="utf-8")
        for entry in entries:
            if is_user_data_path(entry.path):
                raise ApplyError(f"拒绝写入禁覆盖路径: {entry.path}")
            staged = stage_root / entry.path
            verify_file(staged, entry)
            dst = project_root / entry.path
            if dst.is_file() and _is_running_executable(dst):
                old = _swap_running_exe(dst)
                applied.append((entry.path, old, True))
            else:
                backup = _backup_path(project_root, base_version or "base", entry.path)
                if dst.is_file():
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(dst, backup)
                applied.append((entry.path, backup, False))
            _atomic_replace(staged, dst)
            if on_step:
                on_step(entry.path)
        new_state = LocalState(
            version=target_version,
            files={**old_state.files, **{e.path: e.sha256 for e in entries}},
            updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        save_state(project_root, new_state)
        journal_path.unlink()
        return new_state
    except Exception as exc:  # noqa: BLE001 - 应用期任何异常都必须触发回滚
        try:
            rollback_apply(project_root, journal, applied)
        except RollbackError as rb_exc:
            raise RollbackError(
                "应用失败且回滚失败，需人工介入",
                detail=f"原错误: {exc}; 回滚错误: {rb_exc}",
            ) from exc
        if isinstance(exc, (ApplyError, IntegrityError)):
            raise
        raise ApplyError("应用更新失败（已回滚）", detail=str(exc)) from exc


def rollback_apply(project_root: Path, journal: Journal, applied: list[tuple[str, Path, bool]]) -> None:
    journal.phase = "rolling_back"
    _journal_path(project_root).write_text(journal.to_json(), encoding="utf-8")
    failures: list[str] = []
    for relative, backup, was_running_exe in reversed(applied):
        dst = project_root / relative
        try:
            if was_running_exe:
                _restore_running_exe(dst, backup)
            elif backup.is_file():
                _atomic_replace(backup, dst)
            elif dst.exists():
                dst.unlink()
        except OSError as exc:
            failures.append(f"{relative}: {exc}")
    save_state(
        project_root,
        LocalState(version=journal.base_version, files={},
                   updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds")),
    )
    if failures:
        raise RollbackError("部分文件回滚失败", detail="; ".join(failures))
    _journal_path(project_root).unlink()


def recover_if_interrupted(project_root: Path) -> bool:
    if not has_pending_journal(project_root):
        return False
    journal = Journal.from_json(_journal_path(project_root).read_text(encoding="utf-8"))
    applied = [
        (path, _backup_path(project_root, journal.base_version or "base", path), False)
        for path in journal.files
    ]
    rollback_apply(project_root, journal, applied)
    return True

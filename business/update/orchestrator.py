"""更新流程编排：检查 → 验签 → 比对 → 下载校验 → 暂存待重启应用。"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from pathlib import Path

from . import applier, downloader
from .contract import (
    LOCAL_STAGE_DIR, RELEASES_REL, ChangeSet, FileEntry, ReleaseManifest,
    compare_versions, is_user_data_path,
)
from .errors import UpdateError, VersionError
from .fetcher import fetch_changes, fetch_manifest, load_public_key
from .settings import UpdateSettings
from .state import UpdatePhase, UpdateStateMachine
from .verifier import verify_manifest_files


@dataclass(frozen=True)
class CheckResult:
    current: str
    latest: str
    available: bool
    manifest: ReleaseManifest
    download_count: int


@dataclass(frozen=True)
class UpdateResult:
    check: CheckResult
    applied: bool
    downloaded: tuple[str, ...]


def stage_manifest_path(project_root: Path, version: str) -> Path:
    return project_root / LOCAL_STAGE_DIR / f"{version}.manifest.json"


def _entries_to_download(
    manifest: ReleaseManifest,
    changes: ChangeSet | None,
    state_files: dict[str, str],
) -> list[FileEntry]:
    manifest_map = manifest.file_map
    if changes is not None:
        paths = set(changes.added) | set(changes.changed)
        selected = [manifest_map[p] for p in sorted(paths) if p in manifest_map]
    else:
        selected = [entry for entry in manifest.files if state_files.get(entry.path) != entry.sha256]
    return [entry for entry in selected if not is_user_data_path(entry.path)]


class UpdateManager:
    def __init__(
        self,
        project_root: Path,
        settings: UpdateSettings,
        *,
        current_version: str,
        state_machine: UpdateStateMachine | None = None,
    ) -> None:
        self.root = Path(project_root).resolve()
        self.settings = settings
        self.current_version = current_version
        self.machine = state_machine or UpdateStateMachine()

    def check(self) -> CheckResult:
        self.machine.set(UpdatePhase.CHECKING, version=self.current_version)
        try:
            public_key = load_public_key(self.settings.public_key_path)
            manifest = fetch_manifest(self.settings.feed_base_url, self.settings, public_key=public_key)
            cmp = compare_versions(manifest.version, self.current_version)
            if cmp < 0 and not self.settings.allow_downgrade:
                raise VersionError(
                    "远端版本低于本地且禁止降级",
                    detail=f"本地 {self.current_version} / 远端 {manifest.version}",
                )
            available = cmp > 0
            self.machine.set(UpdatePhase.AVAILABLE if available else UpdatePhase.LATEST,
                             version=manifest.version if available else self.current_version)
            return CheckResult(self.current_version, manifest.version, available, manifest, len(manifest.files))
        except UpdateError as exc:
            self.machine.fail(exc)
            raise

    def run(self, *, do_apply: bool = False) -> UpdateResult:
        """do_apply=False 时只下载到 stage 并写待安装清单（默认，重启时由 pending_apply 应用）。"""
        if not self.machine.try_acquire():
            raise RuntimeError("更新流程已在运行（single-flight）")
        try:
            check = self.check()
            if not check.available:
                return UpdateResult(check=check, applied=False, downloaded=())
            state = applier.load_state(self.root)
            changes = fetch_changes(self.settings.feed_base_url, check.latest, self.settings)
            entries = _entries_to_download(check.manifest, changes, state.files)

            stage = self.root / LOCAL_STAGE_DIR / check.latest
            stage.mkdir(parents=True, exist_ok=True)  # 保留 .part 以支持 Range 断点续传
            self.machine.set(UpdatePhase.DOWNLOADING, version=check.latest)

            def on_progress(done: int, total: int, path: str) -> None:
                self.machine.set(UpdatePhase.DOWNLOADING, version=check.latest,
                                 progress=done / total if total else 0.0, message=path)

            if entries:
                base_url = f"{self.settings.feed_base_url.rstrip('/')}/{RELEASES_REL}/{check.latest}"
                downloader.download_entries(entries, stage, base_url, self.settings, on_progress)
                verify_manifest_files(check.manifest, stage, entries)

            # 待安装清单写在 stage 外 siblings，避免被当作程序文件应用。
            manifest_out = stage_manifest_path(self.root, check.latest)
            manifest_out.parent.mkdir(parents=True, exist_ok=True)
            temp = manifest_out.with_name(manifest_out.name + ".tmp")
            temp.write_text(json.dumps(
                {"schema": 1, "version": check.latest, "files": [e.as_dict() for e in entries]},
                ensure_ascii=False, indent=2, sort_keys=True,
            ) + "\n", encoding="utf-8")
            temp.replace(manifest_out)

            applied = False
            if do_apply and not self.settings.check_only:
                self.machine.set(UpdatePhase.APPLYING, version=check.latest)
                applier.apply_update(self.root, stage, check.latest, entries)
                shutil.rmtree(stage, ignore_errors=True)
                manifest_out.unlink(missing_ok=True)
                applied = True
            self.machine.set(UpdatePhase.READY, version=check.latest, progress=1.0,
                             message="已下载，重启软件即生效" if not applied else "更新已应用")
            return UpdateResult(check=check, applied=applied, downloaded=tuple(e.path for e in entries))
        except UpdateError as exc:
            self.machine.fail(exc)
            raise
        finally:
            self.machine.release()

    def recover(self) -> bool:
        return applier.recover_if_interrupted(self.root)

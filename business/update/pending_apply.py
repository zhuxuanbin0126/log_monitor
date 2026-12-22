"""启动最早处应用已下载完成的更新（零 Qt，失败不阻断启动）。"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from . import applier
from .contract import LOCAL_STAGE_DIR, FileEntry, ReleaseManifest, compare_versions, is_user_data_path
from .errors import UpdateError
from .orchestrator import stage_manifest_path
from .verifier import verify_manifest_files


def apply_pending_update(project_root: Path, current_version: str) -> str | None:
    root = Path(project_root)
    try:
        if applier.recover_if_interrupted(root):
            pass
    except Exception:  # noqa: BLE001 - 自愈失败仍继续尝试正常启动
        pass
    try:
        applier.cleanup_stale_executables(root)
    except Exception:  # noqa: BLE001
        pass

    candidates = sorted(stage_manifest_path(root, v) for v in _stage_versions(root))
    for manifest_out in reversed(candidates):
        version = manifest_out.name[:-len(".manifest.json")]
        stage = root / LOCAL_STAGE_DIR / version
        if compare_versions(version, current_version) <= 0:
            shutil.rmtree(stage, ignore_errors=True)
            manifest_out.unlink(missing_ok=True)
            continue
        try:
            raw = json.loads(manifest_out.read_text(encoding="utf-8"))
            entries = [FileEntry.from_dict(item) for item in raw["files"]]
            manifest = ReleaseManifest(version=version, files=tuple(entries))
        except (OSError, ValueError, KeyError, UpdateError):
            shutil.rmtree(stage, ignore_errors=True)
            manifest_out.unlink(missing_ok=True)
            continue
        entries = [e for e in manifest.files if not is_user_data_path(e.path)]
        if not entries:
            shutil.rmtree(stage, ignore_errors=True)
            manifest_out.unlink(missing_ok=True)
            continue
        try:
            verify_manifest_files(manifest, stage, entries)
            applier.apply_update(root, stage, version, entries)
        except Exception:  # noqa: BLE001 - 更新失败绝不能阻止启动
            continue
        shutil.rmtree(stage, ignore_errors=True)
        manifest_out.unlink(missing_ok=True)
        return version
    return None


def _stage_versions(root: Path) -> list[str]:
    stage_root = root / LOCAL_STAGE_DIR
    if not stage_root.is_dir():
        return []
    return [p.name[:-len(".manifest.json")] for p in stage_root.glob("*.manifest.json")]

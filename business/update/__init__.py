"""log_monitor 客户端在线/增量更新器（与设备固件升级无关，零 Qt）。"""

from .contract import (
    ChangeSet, FileEntry, LocalState, PatchInfo, ReleaseManifest,
    compare_versions, is_user_data_path, parse_version,
)
from .errors import (
    ApplyError, DownloadError, IntegrityError, InsufficientDiskError,
    ManifestError, RollbackError, SignatureError, UpdateError, VersionError,
)
from .pending_apply import apply_pending_update
from .startup import startup_check

__all__ = [
    "ChangeSet", "FileEntry", "LocalState", "PatchInfo", "ReleaseManifest",
    "compare_versions", "is_user_data_path", "parse_version",
    "UpdateError", "ManifestError", "SignatureError", "VersionError",
    "DownloadError", "IntegrityError", "InsufficientDiskError", "ApplyError", "RollbackError",
    "apply_pending_update", "startup_check",
]

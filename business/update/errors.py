"""更新器异常层级（稳定 code，便于日志检索与分类处置）。"""

from __future__ import annotations


class UpdateError(Exception):
    code = "E_UPDATE"

    def __init__(self, message: str, *, detail: str = "") -> None:
        super().__init__(message)
        self.detail = detail

    def __str__(self) -> str:
        return f"[{self.code}] {super().__str__()}" + (f" ({self.detail})" if self.detail else "")


class ManifestError(UpdateError):
    code = "E_MANIFEST"


class SignatureError(UpdateError):
    code = "E_SIGNATURE"


class VersionError(UpdateError):
    code = "E_VERSION"


class DownloadError(UpdateError):
    code = "E_DOWNLOAD"


class IntegrityError(UpdateError):
    code = "E_INTEGRITY"


class InsufficientDiskError(UpdateError):
    code = "E_DISK"


class ApplyError(UpdateError):
    code = "E_APPLY"


class RollbackError(UpdateError):
    code = "E_ROLLBACK"

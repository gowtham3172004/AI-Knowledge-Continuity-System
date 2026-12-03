"""Upload validation: names, size, extension allow-list and content signatures."""
from __future__ import annotations

import re
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath

from app.core.errors import ValidationFailed

DOCUMENT_EXTS = {".pdf", ".docx", ".txt", ".md", ".json", ".yaml", ".yml", ".html", ".htm",
                 ".log", ".rst"}
TABULAR_EXTS = {".csv", ".xlsx", ".xls", ".xlsm"}
ALLOWED_EXTS = DOCUMENT_EXTS | TABULAR_EXTS

_ZIP = b"PK\x03\x04"
_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_SIGNATURES: dict[str, tuple[bytes, ...]] = {
    ".pdf": (b"%PDF-",),
    ".docx": (_ZIP,),
    ".xlsx": (_ZIP,),
    ".xlsm": (_ZIP,),
    ".xls": (_OLE,),
}
_TEXT_LIKE = (DOCUMENT_EXTS - {".pdf", ".docx"}) | {".csv"}


@dataclass(frozen=True)
class ValidatedUpload:
    original_name: str
    extension: str
    size: int
    storage_name: str
    is_tabular: bool


def sanitize_filename(name: str) -> str:
    # strip any directory part regardless of separator style (defeats ../ and C:\ tricks)
    base = PureWindowsPath(PurePosixPath(name or "").name).name
    base = unicodedata.normalize("NFKC", base)
    base = re.sub(r"[^\w.\- ()]", "_", base).strip(" .")
    return base[:150] or "unnamed"


def validate_upload(filename: str, data: bytes, *, max_bytes: int,
                    allowed: set[str] | None = None) -> ValidatedUpload:
    allowed = allowed or ALLOWED_EXTS
    name = sanitize_filename(filename)
    ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
    if ext not in allowed:
        raise ValidationFailed(f"File type '{ext or 'none'}' is not allowed.",
                               details={"allowed": sorted(allowed)})
    if not data:
        raise ValidationFailed("The uploaded file is empty.")
    if len(data) > max_bytes:
        raise ValidationFailed(f"File is larger than the {max_bytes // (1024 * 1024)} MB limit.")
    sigs = _SIGNATURES.get(ext)
    if sigs and not data.startswith(sigs):
        raise ValidationFailed(f"File content does not look like a valid {ext} file.")
    if ext in _TEXT_LIKE and b"\x00" in data[:4096]:
        raise ValidationFailed("File looks binary but has a text extension.")
    return ValidatedUpload(name, ext, len(data), f"{uuid.uuid4().hex}{ext}", ext in TABULAR_EXTS)

"""Shared path validation, date normalization, sanitization, and atomic file I/O."""

from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
import tempfile
from pathlib import Path
from typing import Any

SAFE_EXTENSIONS = frozenset({"pdf", "png", "jpg", "jpeg", "txt", "csv", "json"})
_STRICT_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:$|[T\s])")
_NEG_NUMBER_RE = re.compile(r"^-\d+(?:\.\d+)?(?:\s|$)")


class DateNotFoundError(Exception):
    """Raised when a requested draw date is missing or invalid in a dataset."""


def ensure_profile_dir(path: Path) -> Path:
    """Ensure the dedicated browser profile directory exists with owner-only (0700) permissions.

    Normalizes lexical `..` segments before inspecting ancestors and preserves permissions
    of all pre-existing parent directories (e.g. `.` or `/tmp`), only applying 0700 to
    newly created parent directories and to the profile directory itself.
    """
    raw_path = Path(path).expanduser()
    if raw_path.is_symlink():
        raise ValueError(f"Refusing symlink profile directory: {raw_path}")
    # Normalize lexical `..` components without following symlinks so `existing/missing/../profile`
    # resolves to `existing/profile` and cannot mutate `existing`.
    path = Path(os.path.abspath(os.path.normpath(str(raw_path))))
    if path.is_symlink():
        raise ValueError(f"Refusing symlink profile directory: {path}")

    # Create only missing ancestor directories with 0700, never modifying pre-existing ones.
    missing_parents: list[Path] = []
    cur = path.parent
    while cur != cur.parent and not cur.exists():
        if cur.is_symlink():
            raise ValueError(f"Refusing symlink parent directory: {cur}")
        missing_parents.append(cur)
        cur = cur.parent
    if cur.is_symlink():
        raise ValueError(f"Refusing symlink parent directory: {cur}")

    for parent in reversed(missing_parents):
        parent.mkdir(mode=0o700, exist_ok=True)
        if hasattr(os, "chmod"):
            os.chmod(parent, 0o700)

    if not path.exists():
        path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise ValueError(f"Profile path is not a regular directory: {path}")
    if hasattr(os, "getuid"):
        st = path.lstat()
        if st.st_uid != os.getuid():
            raise PermissionError(f"Profile directory not owned by current user: {path}")
        os.chmod(path, 0o700)
    return path


def ensure_output_dir(path: Path) -> Path:
    """Ensure output directory exists without mutating permissions of pre-existing directories."""
    raw_path = Path(path).expanduser()
    if raw_path.is_symlink():
        raise ValueError(f"Refusing symlink output directory: {raw_path}")
    norm_path = Path(os.path.abspath(os.path.normpath(str(raw_path))))
    if norm_path.is_symlink():
        raise ValueError(f"Refusing symlink output directory: {norm_path}")

    missing: list[Path] = []
    cur = norm_path
    while cur != cur.parent and not cur.exists():
        if cur.is_symlink():
            raise ValueError(f"Refusing symlink output directory component: {cur}")
        missing.append(cur)
        cur = cur.parent
    if cur.is_symlink():
        raise ValueError(f"Refusing symlink output directory component: {cur}")

    for d in reversed(missing):
        d.mkdir(mode=0o700, exist_ok=True)
        if hasattr(os, "chmod"):
            os.chmod(d, 0o700)

    if norm_path.is_symlink() or not norm_path.is_dir():
        raise ValueError(f"Output path is not a regular directory: {norm_path}")
    return norm_path


def parse_cli_date(raw: Any) -> str | None:
    """Strictly validate a CLI YYYY-MM-DD date string (no surrounding whitespace or suffixes)."""
    if not isinstance(raw, str):
        return None
    if not _STRICT_DATE_RE.match(raw):
        return None
    try:
        dt.date.fromisoformat(raw)
        return raw
    except ValueError:
        return None


def normalize_date(raw: Any) -> str | None:
    """Normalize an API ISO date or timestamp string to YYYY-MM-DD."""
    if not isinstance(raw, str):
        return None
    m = _ISO_DATE_PREFIX_RE.match(raw.strip())
    if not m:
        return None
    candidate = m.group(1)
    try:
        dt.date.fromisoformat(candidate)
        return candidate
    except ValueError:
        return None


def first_valid_date(*candidates: Any) -> str | None:
    """Return the first candidate that normalizes to a valid YYYY-MM-DD date."""
    for value in candidates:
        d = normalize_date(value)
        if d is not None:
            return d
    return None


def safe_filename(text: Any, default: str = "document", max_len: int = 80) -> str:
    """Sanitize an API-derived label into a safe single filename component."""
    if not isinstance(text, str):
        text = ""
    text = text.replace("/", "_").replace("\\", "_")
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", text)
    cleaned = re.sub(r"_+", "_", cleaned).strip("._-")
    if not cleaned or cleaned in {".", ".."}:
        cleaned = default
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip("._-") or default
    return cleaned


def safe_extension(location: str, default: str = "pdf") -> str:
    """Extract an allowlisted lowercase extension from a storage path or URL."""
    if not isinstance(location, str):
        return default
    path_part = location.split("?", 1)[0].split("#", 1)[0]
    basename = path_part.rsplit("/", 1)[-1]
    if "." not in basename:
        return default
    ext = basename.rsplit(".", 1)[-1].lower()
    return ext if ext in SAFE_EXTENSIONS else default


def short_hash(value: str, length: int = 8) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


def _check_containment(path: Path, base_dir: Path) -> None:
    base_resolved = base_dir.resolve()
    parent_resolved = path.parent.resolve()
    if not parent_resolved.is_relative_to(base_resolved):
        raise ValueError(f"Refusing write outside output directory: {path}")
    cur = path
    while True:
        if cur.exists() and cur.is_symlink():
            raise ValueError(f"Refusing symlink path component: {cur}")
        if cur.resolve() == base_resolved or cur.parent == cur:
            break
        cur = cur.parent


def atomic_write_bytes(path: Path, data: bytes, base_dir: Path) -> int:
    """Atomically write bytes with owner-only POSIX permissions (0600) inside base_dir."""
    ensure_output_dir(base_dir)
    if path.parent != base_dir:
        ensure_output_dir(path.parent)
    _check_containment(path, base_dir)
    if path.exists() and path.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink: {path}")

    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        if hasattr(os, "chmod"):
            os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if hasattr(os, "chmod"):
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return len(data)


def atomic_write_text(path: Path, text: str, base_dir: Path) -> int:
    return atomic_write_bytes(path, text.encode("utf-8"), base_dir)


def csv_safe(value: Any) -> str:
    """Prefix common spreadsheet formula triggers while preserving plain negative numbers."""
    if value is None:
        return ""
    s = str(value)
    if not s:
        return ""
    first = s[0]
    if first in ("=", "+", "@", "\t", "\r"):
        return "'" + s
    if first == "-" and not _NEG_NUMBER_RE.match(s):
        return "'" + s
    return s


def escape_html_brackets(text: str) -> str:
    """Escape raw angle brackets in plain clinician note text for Markdown output."""
    return text.replace("<", "&lt;").replace(">", "&gt;")

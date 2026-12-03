"""
Keeps each scan's extracted source until its findings are fixed and verified.

The AI fix and verify steps need the full files, so the source is not deleted
when Semgrep finishes. It is deleted as soon as one of these happens:

1. the scan has no pending findings left (every finding is verified or a false positive),
2. the scan failed or found nothing,
3. it is older than SOURCE_RETENTION_HOURS (purge_expired, run every hour).

Layout, one folder per scan:
    <scans_dir>/<scan_id>/src          the extracted source
    <scans_dir>/<scan_id>/expires_at   ISO time after which it is deleted
"""

import logging
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from app.core.config import settings
from app.services import db

log = logging.getLogger(__name__)

BACKEND_ROOT = Path(__file__).resolve().parents[2]
EXPIRES_FILE = "expires_at"
# Findings that still need the source: not fixed yet, or fixed but not verified
PENDING_STATUSES = ("open", "fixed")


def scans_dir() -> Path:
    if not settings.SCANS_DIR:
        return Path(tempfile.gettempdir()) / "securefix-scans"
    path = Path(settings.SCANS_DIR)
    return path if path.is_absolute() else BACKEND_ROOT / path


def scan_root(scan_id: str) -> Path:
    return scans_dir() / scan_id


def source_dir(scan_id: str) -> Path:
    return scan_root(scan_id) / "src"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def store(scan_id: str, extracted: Path) -> Path:
    """Move freshly extracted source into the scan's folder and set its expiry."""
    root = scan_root(scan_id)
    root.mkdir(parents=True, exist_ok=True)
    target = root / "src"
    shutil.move(str(extracted), str(target))
    expires = _now() + timedelta(hours=settings.SOURCE_RETENTION_HOURS)
    (root / EXPIRES_FILE).write_text(expires.isoformat(), encoding="utf-8")
    return target


def expires_at(scan_id: str) -> Optional[datetime]:
    root = scan_root(scan_id)
    try:
        return datetime.fromisoformat((root / EXPIRES_FILE).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        if not root.exists():
            return None
        # No readable expiry: count from when the folder was last changed
        modified = datetime.fromtimestamp(root.stat().st_mtime, timezone.utc)
        return modified + timedelta(hours=settings.SOURCE_RETENTION_HOURS)


def delete(scan_id: str) -> None:
    shutil.rmtree(scan_root(scan_id), ignore_errors=True)


def release_if_done(scan_id: str) -> bool:
    """Delete the source when no finding of the scan still needs it. Returns True if deleted."""
    if not scan_root(scan_id).exists():
        return False
    try:
        pending = db.exists("findings", scan_id=f"eq.{scan_id}", status=f"in.({','.join(PENDING_STATUSES)})")
    except db.DatabaseError:
        log.warning("Could not check findings of scan %s; keeping its source until it expires", scan_id)
        return False
    if pending:
        return False
    delete(scan_id)
    return True


def purge_expired() -> int:
    """Delete every scan folder past its expiry. Returns how many were deleted."""
    base = scans_dir()
    if not base.is_dir():
        return 0
    now = _now()
    deleted = 0
    for root in base.iterdir():
        if not root.is_dir():
            continue
        expiry = expires_at(root.name)
        if expiry is None or expiry <= now:
            delete(root.name)
            deleted += 1
    return deleted

"""
Background scan job: Semgrep -> save findings -> mark the scan done.

Runs after POST /scans has responded. The scan row is updated as it goes, so
the Scan progress page can show live status. The extracted source is kept for
the AI fix and verify steps when there are findings, and deleted right away
when the scan fails or finds nothing (see source_store).
"""

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import List

from app.services import db, source_store
from app.services.semgrep import SemgrepError, count_by_severity, run_semgrep, to_findings

log = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def run_scan(scan_id: str, project_id: str, user_id: str, language: str, folder: Path, log_lines: List[str]) -> None:
    lines = list(log_lines)
    keep_source = False

    def progress(**fields):
        db.update("scans", scan_id, {**fields, "log": lines})

    try:
        lines.append("Running Semgrep rule packs")
        progress(status="running", stage="semgrep", progress=35)

        output = run_semgrep(folder, language)
        findings = to_findings(output, folder)
        errors = output.get("errors") or []
        lines.append(f"Semgrep found {len(findings)} issue(s)")
        if errors:
            lines.append(f"Semgrep skipped {len(errors)} file(s) it could not parse")

        progress(stage="semgrep", progress=80)
        db.insert_many("findings", [
            {**f, "user_id": user_id, "project_id": project_id, "scan_id": scan_id, "status": "open"}
            for f in findings
        ])

        if findings:
            expiry = source_store.expires_at(scan_id)
            until = f" until {expiry:%Y-%m-%d %H:%M} UTC" if expiry else ""
            lines.append(f"Findings saved. Source kept for AI fixes and verification{until}.")
        else:
            lines.append("No findings. Source deleted.")
        progress(
            status="done", stage="verify", progress=100,
            counts=count_by_severity(findings), finished_at=_now(),
        )
        keep_source = bool(findings)
    except Exception as exc:  # the job must never die silently
        log.exception("Scan %s failed", scan_id)
        message = str(exc) if isinstance(exc, (SemgrepError, db.DatabaseError)) else "Unexpected error during the scan"
        lines.append(f"Failed: {message}")
        try:
            progress(status="failed", error=message, finished_at=_now())
        except Exception:
            log.exception("Could not mark scan %s as failed", scan_id)
    finally:
        if not keep_source:
            source_store.delete(scan_id)

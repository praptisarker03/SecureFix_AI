"""
Scan endpoints.

POST  /scans          upload a .zip, extract it safely, start the Semgrep job
PATCH /findings/{id}  mark a finding as a false positive, or reopen it

Reading projects, scans and findings needs no endpoint: the frontend reads them
straight from Supabase, where Row Level Security returns only the user's rows.
"""

import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, UploadFile, status
from pydantic import BaseModel

from app.api.deps import CurrentUser, get_verified_user
from app.core.config import settings
from app.services import db
from app.services.archive import LANGUAGE_EXTENSIONS, ArchiveError, safe_extract
from app.services.scanner import run_scan

router = APIRouter()

BACKEND_ROOT = Path(__file__).resolve().parents[3]
MB = 1024 * 1024


def scans_dir() -> Path:
    if not settings.SCANS_DIR:
        return Path(tempfile.gettempdir()) / "securefix-scans"
    path = Path(settings.SCANS_DIR)
    return path if path.is_absolute() else BACKEND_ROOT / path


def _bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


def _db_unavailable() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Could not reach the database. Please try again later.",
    )


def _save_upload(upload: UploadFile, target: Path) -> None:
    """Copy the upload to disk, stopping as soon as it passes the size limit."""
    limit = settings.MAX_UPLOAD_MB * MB
    size = 0
    with open(target, "wb") as out:
        while chunk := upload.file.read(MB):
            size += len(chunk)
            if size > limit:
                raise HTTPException(
                    status_code=413,  # Content Too Large
                    detail=f"Upload is larger than {settings.MAX_UPLOAD_MB} MB",
                )
            out.write(chunk)


@router.post("/scans", status_code=status.HTTP_201_CREATED, summary="Upload a project and start a scan")
def create_scan(
    background: BackgroundTasks,
    file: UploadFile = File(..., description="Project source code as a .zip"),
    project_name: str = Form(..., min_length=1, max_length=120),
    language: str = Form(...),
    user: CurrentUser = Depends(get_verified_user),
):
    project_name = project_name.strip()
    if not project_name:
        raise _bad_request("Project name is required")
    if language not in LANGUAGE_EXTENSIONS:
        raise _bad_request(f"Language must be one of: {', '.join(LANGUAGE_EXTENSIONS)}")
    if not (file.filename or "").lower().endswith(".zip"):
        raise _bad_request("Please upload a .zip file")

    # 1. Save and extract in a private temp folder first, so a bad upload
    #    never creates database rows.
    work = Path(tempfile.mkdtemp(prefix="securefix-"))
    try:
        zip_path = work / "upload.zip"
        _save_upload(file, zip_path)
        try:
            extracted = safe_extract(
                zip_path,
                work / "src",
                language,
                max_total_bytes=settings.MAX_EXTRACTED_MB * MB,
                max_files=settings.MAX_FILES,
            )
        except ArchiveError as exc:
            raise _bad_request(str(exc)) from exc

        # 2. Reuse the project when the same name and language are uploaded again,
        #    so History can compare scans. user_id always comes from the token.
        now = datetime.now(timezone.utc).isoformat()
        log_lines = [
            f"Extracted {len(extracted.files)} {language} files ({extracted.skipped} other files skipped)",
        ]
        try:
            project = db.select_one("projects", user_id=user.id, name=project_name, language=language)
            if project:
                project = db.update("projects", project["id"], {"last_scan_at": now}, user_id=user.id)
            else:
                project = db.insert("projects", {
                    "user_id": user.id,
                    "name": project_name,
                    "language": language,
                    "source": "zip upload",
                    "last_scan_at": now,
                })
            scan = db.insert("scans", {
                "user_id": user.id,
                "project_id": project["id"],
                "status": "queued",
                "stage": "semgrep",
                "progress": 25,
                "log": log_lines,
            })
        except db.DatabaseError as exc:
            raise _db_unavailable() from exc

        # 3. Move the source into the scan's own folder for the Semgrep job.
        target = scans_dir() / scan["id"]
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(work / "src"), str(target))
    finally:
        shutil.rmtree(work, ignore_errors=True)

    # 4. Scan after the response is sent; the frontend polls the scan row.
    background.add_task(run_scan, scan["id"], project["id"], user.id, language, target, log_lines)

    return {
        "scan_id": scan["id"],
        "project_id": project["id"],
        "status": scan["status"],
        "files": len(extracted.files),
        "skipped": extracted.skipped,
    }


class FindingStatusUpdate(BaseModel):
    # 'fixed' and 'verified' are set by the fix/verify steps, never by hand
    status: Literal["open", "false_positive"]


@router.patch("/findings/{finding_id}", summary="Mark a finding as false positive or reopen it")
def update_finding_status(
    finding_id: UUID,
    body: FindingStatusUpdate,
    user: CurrentUser = Depends(get_verified_user),
):
    try:
        if not db.select_one("findings", id=str(finding_id), user_id=user.id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Finding not found")
        finding = db.update("findings", str(finding_id), {"status": body.status}, user_id=user.id)
    except db.DatabaseError as exc:
        raise _db_unavailable() from exc
    return {"id": finding["id"], "status": finding["status"]}

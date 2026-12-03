"""
Scan endpoints.

POST  /scans          upload a .zip, extract it safely, start the Semgrep job
PATCH /findings/{id}  mark a finding as a false positive, or reopen it
POST  /findings/{id}/fix  ask Gemini for a fix and save it on the finding
POST  /findings/{id}/verify  apply the fix to a copy, re-scan and syntax-check it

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
from app.services import ai_fix, db, source_store, verify
from app.services.rate_limit import RateLimiter, wait_text
from app.services.archive import LANGUAGE_EXTENSIONS, ArchiveError, safe_extract
from app.services.scanner import run_scan

router = APIRouter()

fix_limiter = RateLimiter(lambda: [(settings.AI_FIX_PER_MINUTE, 60), (settings.AI_FIX_PER_DAY, 24 * 60 * 60)])
verify_limiter = RateLimiter(lambda: [(settings.VERIFY_PER_MINUTE, 60)])


def _check_limit(limiter: RateLimiter, user: CurrentUser, action: str) -> None:
    wait = limiter.hit(user.id)
    if wait is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many {action} requests. Please try again in {wait_text(wait)}.",
            headers={"Retry-After": str(wait)},
        )

MB = 1024 * 1024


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

        # 3. Move the source into the scan's own folder. It stays there for the
        #    AI fix and verify steps (source_store decides when it is deleted).
        target = source_store.store(scan["id"], work / "src")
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

    # The last pending finding was dismissed: the source is no longer needed
    if body.status == "false_positive" and finding.get("scan_id"):
        source_store.release_if_done(finding["scan_id"])
    return {"id": finding["id"], "status": finding["status"]}


def _fixable_finding(finding_id: UUID, user: CurrentUser):
    """The user's finding, its project's language and its stored source, or an HTTP error."""
    try:
        finding = db.select_one("findings", id=str(finding_id), user_id=user.id)
        if not finding:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Finding not found")
        project = db.select_one("projects", id=finding["project_id"], user_id=user.id)
    except db.DatabaseError as exc:
        raise _db_unavailable() from exc

    if finding["status"] not in ("open", "fixed"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only open findings can be fixed. Reopen it first.",
        )
    source = source_store.source_dir(finding["scan_id"])
    if not source.is_dir():
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail=f"The uploaded code for this scan was deleted (it is kept for "
                   f"{settings.SOURCE_RETENTION_HOURS} hours). Run a new scan to get AI fixes.",
        )
    return finding, (project["language"] if project else ""), source


@router.post("/findings/{finding_id}/fix", summary="Generate an AI fix for a finding")
def create_fix(finding_id: UUID, user: CurrentUser = Depends(get_verified_user)):
    finding, language, source = _fixable_finding(finding_id, user)
    _check_limit(fix_limiter, user, "AI fix")
    try:
        fix = ai_fix.generate_fix(finding, language, source)
    except ai_fix.FixNotConfigured as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except ai_fix.FixRateLimited as exc:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)) from exc
    except ai_fix.FixError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    fields = {
        "explanation": fix.explanation,
        "attack": fix.attack,
        "fix_before": fix.before,
        "fix_after": fix.after,
        "confidence": fix.confidence,
        # A new fix has not been checked yet: clear any old result and wait for verify
        "verification": None,
        "status": "open",
    }
    try:
        db.update("findings", str(finding_id), fields, user_id=user.id)
    except db.DatabaseError as exc:
        raise _db_unavailable() from exc
    return {"id": str(finding_id), **fields, "start_line": fix.start_line, "end_line": fix.end_line}


@router.post("/findings/{finding_id}/verify", summary="Verify a finding's AI fix")
def verify_fix(finding_id: UUID, user: CurrentUser = Depends(get_verified_user)):
    finding, language, source = _fixable_finding(finding_id, user)
    if finding.get("fix_after") is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Generate an AI fix before verifying it.")
    _check_limit(verify_limiter, user, "verification")

    try:
        result = verify.verify_fix(finding, language, source)
    except verify.VerifyError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc

    # A failed fix leaves the finding open, so it can be regenerated and verified again
    new_status = "verified" if result["status"] == "passed" else "open"
    also_verified = []
    try:
        db.update("findings", str(finding_id), {"verification": result, "status": new_status}, user_id=user.id)
        if new_status == "verified":
            also_verified = _verify_siblings(finding, result, user)
    except db.DatabaseError as exc:
        raise _db_unavailable() from exc

    if new_status == "verified":
        source_store.release_if_done(finding["scan_id"])
    return {"id": str(finding_id), "status": new_status, "verification": result, "also_verified": also_verified}


def _verify_siblings(finding: dict, result: dict, user: CurrentUser) -> list:
    """Mark other findings fixed by the same patch as verified.

    Semgrep often reports one line under several rules (for example
    subprocess-injection and subprocess-shell-true). When the verified patch
    covers such a finding's line and its rule no longer matches as often, the
    same patch fixed it too.
    """
    first, last = result["patchedLines"]
    resolved = set(result["resolvedRules"])
    siblings = [
        f for f in db.select_all("findings", scan_id=finding["scan_id"], file=finding["file"], user_id=user.id)
        if f["id"] != finding["id"]
        and f["status"] in ("open", "fixed")
        and f["rule"] in resolved
        and first <= int(f["line"]) <= last
    ]
    for sibling in siblings:
        db.update("findings", sibling["id"], {
            "status": "verified",
            "fix_before": finding["fix_before"],
            "fix_after": finding["fix_after"],
            "confidence": finding.get("confidence"),
            "verification": {**result, "resolvedBy": finding["id"]},
        }, user_id=user.id)
    return [s["id"] for s in siblings]

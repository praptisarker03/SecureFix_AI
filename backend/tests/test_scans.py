import io
import time
import zipfile

import jwt
import pytest
from fastapi.testclient import TestClient

from app.api import deps
from app.api.v1 import scans
from app.core.config import settings
from app.main import app
from app.services import archive
from app.services.archive import ArchiveError, safe_extract

SUPABASE_URL = "https://test-project.supabase.co"
SECRET = "test-secret-at-least-32-bytes-long-000"

client = TestClient(app)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def make_zip(files):
    """files: {name: bytes or str}. Returns the zip as bytes."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, content in files.items():
            z.writestr(name, content)
    return buf.getvalue()


def write_zip(tmp_path, files):
    path = tmp_path / "upload.zip"
    path.write_bytes(make_zip(files))
    return path


def extract(tmp_path, files, language="python", max_total=10_000_000, max_files=100):
    return safe_extract(write_zip(tmp_path, files), tmp_path / "out", language, max_total, max_files)


def token(sub="user-123"):
    claims = {
        "sub": sub,
        "email": "dev@example.com",
        "aud": "authenticated",
        "iss": f"{SUPABASE_URL}/auth/v1",
        "role": "authenticated",
        "exp": int(time.time()) + 3600,
    }
    return jwt.encode(claims, SECRET, algorithm="HS256")


# ---------------------------------------------------------------------------
# Safe extraction
# ---------------------------------------------------------------------------
def test_extract_keeps_only_source_files(tmp_path):
    result = extract(tmp_path, {
        "app/main.py": "print('hi')",
        "README.md": "docs",
        "venv/lib/x.py": "dependency",
        "node_modules/a/b.py": "dependency",
    })
    assert result.files == ["app/main.py"]
    assert result.skipped == 3
    assert (tmp_path / "out" / "app" / "main.py").read_text() == "print('hi')"


@pytest.mark.parametrize("name", ["../evil.py", "a/../../evil.py", "/etc/evil.py", "C:/evil.py", "..\\evil.py"])
def test_extract_blocks_zip_slip(tmp_path, name):
    with pytest.raises(ArchiveError, match="Unsafe path"):
        extract(tmp_path, {name: "x"})
    assert not (tmp_path / "evil.py").exists()


def test_extract_blocks_zip_bomb(tmp_path):
    with pytest.raises(ArchiveError, match="too large"):
        extract(tmp_path, {"a.py": "#" * 200_000, "b.py": "#" * 200_000}, max_total=300_000)


def test_extract_skips_symlinks(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        link = zipfile.ZipInfo("link.py")
        link.external_attr = (0o120777 << 16)  # symlink
        z.writestr(link, "/etc/passwd")
        z.writestr("real.py", "x = 1")
    path = tmp_path / "upload.zip"
    path.write_bytes(buf.getvalue())

    result = safe_extract(path, tmp_path / "out", "python", 10_000_000, 100)
    assert result.files == ["real.py"]


def test_extract_limits_file_count(tmp_path):
    with pytest.raises(ArchiveError, match="Too many"):
        extract(tmp_path, {f"f{i}.py": "x" for i in range(5)}, max_files=3)


def test_extract_rejects_non_zip(tmp_path):
    path = tmp_path / "upload.zip"
    path.write_bytes(b"not a zip")
    with pytest.raises(ArchiveError, match="not a valid"):
        safe_extract(path, tmp_path / "out", "python", 10_000_000, 100)


def test_extract_needs_matching_language(tmp_path):
    with pytest.raises(ArchiveError, match="No python source files"):
        extract(tmp_path, {"index.js": "x"})


def test_skipped_dirs_cover_dependencies():
    assert {"node_modules", "venv", ".git"} <= archive.SKIPPED_DIRS


# ---------------------------------------------------------------------------
# POST /scans and PATCH /findings/{id}
# ---------------------------------------------------------------------------
class FakeDB:
    """In-memory stand-in for app.services.db."""

    def __init__(self):
        self.inserted = []       # (table, row)
        self.updated = []        # (table, id, fields, user_id)
        self.existing = {}       # table -> row returned by select_one
        self.jobs = []           # run_scan calls

    def insert(self, table, row):
        saved = {"id": f"{table}-id", "status": row.get("status"), **row}
        self.inserted.append((table, saved))
        return saved

    def select_one(self, table, **eq):
        row = self.existing.get(table)
        if row and all(row.get(k) == v for k, v in eq.items()):
            return row
        return None

    def update(self, table, row_id, fields, user_id=None):
        self.updated.append((table, row_id, fields, user_id))
        return {**self.existing.get(table, {}), "id": row_id, **fields}


@pytest.fixture
def fake_db(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "SUPABASE_URL", SUPABASE_URL)
    monkeypatch.setattr(settings, "SUPABASE_JWT_SECRET", SECRET)
    monkeypatch.setattr(settings, "SCANS_DIR", str(tmp_path / "scans"))
    monkeypatch.setattr(deps, "fetch_email_confirmed_at", lambda t: "2026-01-01T00:00:00Z")

    fake = FakeDB()
    for name in ("insert", "select_one", "update"):
        monkeypatch.setattr(scans.db, name, getattr(fake, name))
    # Do not run Semgrep in API tests; just record that the job was queued
    monkeypatch.setattr(scans, "run_scan", lambda *args: fake.jobs.append(args))
    return fake


def auth_headers(sub="user-123"):
    return {"Authorization": f"Bearer {token(sub)}"}


def upload(zip_bytes, auth=True, filename="project.zip", **form):
    data = {"project_name": "Demo app", "language": "python", **form}
    return client.post(
        "/api/v1/scans",
        data=data,
        files={"file": (filename, zip_bytes, "application/zip")},
        headers=auth_headers() if auth else {},
    )


def test_upload_requires_login(fake_db):
    assert upload(make_zip({"a.py": "x"}), auth=False).status_code == 401
    assert fake_db.inserted == [] and fake_db.jobs == []


def test_upload_creates_project_and_scan_and_queues_job(fake_db, tmp_path):
    resp = upload(make_zip({"app/main.py": "import os", "notes.txt": "x"}))
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body == {"scan_id": "scans-id", "project_id": "projects-id", "status": "queued", "files": 1, "skipped": 1}

    (_, project), (_, scan) = fake_db.inserted
    assert project["user_id"] == "user-123"  # from the token, not the request
    assert scan["project_id"] == "projects-id"

    folder = tmp_path / "scans" / "scans-id"
    assert (folder / "app" / "main.py").exists()
    scan_id, project_id, user_id, language, job_folder, _log = fake_db.jobs[0]
    assert (scan_id, project_id, user_id, language, job_folder) == ("scans-id", "projects-id", "user-123", "python", folder)


def test_upload_reuses_existing_project(fake_db):
    fake_db.existing["projects"] = {"id": "old-project", "user_id": "user-123", "name": "Demo app", "language": "python"}
    resp = upload(make_zip({"a.py": "x"}))
    assert resp.json()["project_id"] == "old-project"
    assert [t for t, _ in fake_db.inserted] == ["scans"]  # no second project
    assert fake_db.updated[0][0] == "projects" and fake_db.updated[0][3] == "user-123"


def test_upload_ignores_user_id_in_form(fake_db):
    upload(make_zip({"a.py": "x"}), user_id="someone-else")
    assert all(row["user_id"] == "user-123" for _, row in fake_db.inserted)


@pytest.mark.parametrize(
    "zip_bytes, form, filename, message",
    [
        (make_zip({"a.py": "x"}), {"language": "ruby"}, "project.zip", "Language must be"),
        (make_zip({"a.py": "x"}), {}, "project.tar", ".zip file"),
        (make_zip({"../a.py": "x"}), {}, "project.zip", "Unsafe path"),
        (b"garbage", {}, "project.zip", "not a valid"),
    ],
)
def test_bad_uploads_are_rejected_without_db_rows(fake_db, zip_bytes, form, filename, message):
    resp = upload(zip_bytes, filename=filename, **form)
    assert resp.status_code == 400
    assert message in resp.json()["detail"]
    assert fake_db.inserted == [] and fake_db.jobs == []


def test_upload_size_limit(fake_db, monkeypatch):
    monkeypatch.setattr(settings, "MAX_UPLOAD_MB", 0)
    assert upload(make_zip({"a.py": "x"})).status_code == 413
    assert fake_db.inserted == []


FINDING_ID = "11111111-1111-1111-1111-111111111111"


def patch_finding(status, sub="user-123", finding_id=FINDING_ID):
    return client.patch(f"/api/v1/findings/{finding_id}", json={"status": status}, headers=auth_headers(sub))


def test_mark_false_positive(fake_db):
    fake_db.existing["findings"] = {"id": FINDING_ID, "user_id": "user-123", "status": "open"}
    resp = patch_finding("false_positive")
    assert resp.status_code == 200
    assert resp.json() == {"id": FINDING_ID, "status": "false_positive"}
    assert fake_db.updated == [("findings", FINDING_ID, {"status": "false_positive"}, "user-123")]


def test_cannot_change_someone_elses_finding(fake_db):
    fake_db.existing["findings"] = {"id": FINDING_ID, "user_id": "owner", "status": "open"}
    assert patch_finding("false_positive", sub="attacker").status_code == 404
    assert fake_db.updated == []


@pytest.mark.parametrize("status", ["verified", "fixed", "deleted"])
def test_cannot_set_pipeline_statuses_by_hand(fake_db, status):
    fake_db.existing["findings"] = {"id": FINDING_ID, "user_id": "user-123", "status": "open"}
    assert patch_finding(status).status_code == 422


def test_finding_id_must_be_uuid(fake_db):
    assert patch_finding("open", finding_id="not-a-uuid").status_code == 422

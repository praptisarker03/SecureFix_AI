from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import settings
from app.services import db, source_store


@pytest.fixture
def scans(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SCANS_DIR", str(tmp_path / "scans"))
    return tmp_path / "scans"


def extracted(tmp_path, name="work"):
    src = tmp_path / name / "src"
    src.mkdir(parents=True)
    (src / "a.py").write_text("x = 1\n")
    return src


def test_store_moves_source_and_sets_expiry(scans, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SOURCE_RETENTION_HOURS", 24)
    target = source_store.store("scan-1", extracted(tmp_path))
    assert target == scans / "scan-1" / "src"
    assert (target / "a.py").exists()
    left = source_store.expires_at("scan-1") - datetime.now(timezone.utc)
    assert timedelta(hours=23) < left <= timedelta(hours=24)


def test_purge_deletes_only_expired(scans, tmp_path, monkeypatch):
    source_store.store("fresh", extracted(tmp_path, "w1"))
    source_store.store("old", extracted(tmp_path, "w2"))
    past = datetime.now(timezone.utc) - timedelta(minutes=1)
    (scans / "old" / "expires_at").write_text(past.isoformat())

    assert source_store.purge_expired() == 1
    assert (scans / "fresh").exists() and not (scans / "old").exists()


def test_purge_handles_missing_expiry_file(scans, monkeypatch):
    (scans / "legacy").mkdir(parents=True)
    monkeypatch.setattr(settings, "SOURCE_RETENTION_HOURS", 0)
    assert source_store.purge_expired() == 1


def test_release_keeps_source_when_database_is_down(scans, tmp_path, monkeypatch):
    source_store.store("scan-1", extracted(tmp_path))

    def down(table, **filters):
        raise db.DatabaseError("offline")

    monkeypatch.setattr(source_store.db, "exists", down)
    assert source_store.release_if_done("scan-1") is False
    assert (scans / "scan-1").exists()


def test_release_asks_for_pending_findings_of_that_scan(scans, tmp_path, monkeypatch):
    source_store.store("scan-1", extracted(tmp_path))
    seen = {}

    def exists(table, **filters):
        seen.update(table=table, **filters)
        return False

    monkeypatch.setattr(source_store.db, "exists", exists)
    assert source_store.release_if_done("scan-1") is True
    assert seen == {"table": "findings", "scan_id": "eq.scan-1", "status": "in.(open,fixed)"}
    assert not (scans / "scan-1").exists()

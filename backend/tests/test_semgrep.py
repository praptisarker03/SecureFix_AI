import pytest

from app.services import scanner
from app.services.semgrep import (
    SemgrepError,
    count_by_severity,
    latest_owasp,
    map_severity,
    split_cwe,
    title_from_rule,
    to_findings,
)


def semgrep_result(check_id="python.lang.security.audit.subprocess-shell-true", path="app/views.py",
                   line=2, severity="ERROR", **meta):
    return {
        "check_id": check_id,
        "path": path,
        "start": {"line": line},
        "end": {"line": line},
        "extra": {"message": "Found shell=True. ", "severity": severity, "metadata": meta},
    }


@pytest.fixture
def project(tmp_path, monkeypatch):
    """Source stored the way POST /scans stores it: <SCANS_DIR>/<scan_id>/src"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "SCANS_DIR", str(tmp_path / "scans"))
    src = tmp_path / "scans" / "scan-1" / "src"
    (src / "app").mkdir(parents=True)
    (src / "app" / "views.py").write_text("import subprocess\nsubprocess.call(cmd, shell=True)\n")
    return src


# ---------------------------------------------------------------------------
# Converting Semgrep output
# ---------------------------------------------------------------------------
def test_to_findings_builds_rows(project):
    output = {"results": [semgrep_result(
        cwe=["CWE-78: Improper Neutralization of Special Elements used in an OS Command"],
        owasp=["A01:2017 - Injection", "A03:2021 - Injection"],
    )]}
    [finding] = to_findings(output, project)
    assert finding == {
        "rule": "python.lang.security.audit.subprocess-shell-true",
        "title": "Subprocess shell true",
        "severity": "high",
        "file": "app/views.py",
        "line": 2,
        "snippet": "subprocess.call(cmd, shell=True)",
        "cwe": "CWE-78",
        "cwe_name": "Improper Neutralization of Special Elements used in an OS Command",
        "owasp": "A03:2021 - Injection",
        "explanation": "Found shell=True.",
    }


def test_to_findings_removes_exact_duplicates(project):
    output = {"results": [semgrep_result(), semgrep_result()]}
    assert len(to_findings(output, project)) == 1


def test_to_findings_handles_missing_metadata_and_file(project):
    result = semgrep_result(path="gone.py", severity="INFO")
    result["extra"].pop("metadata")
    [finding] = to_findings({"results": [result]}, project)
    assert finding["severity"] == "low"
    assert finding["snippet"] is None and finding["cwe"] is None and finding["owasp"] is None


def test_snippet_never_reads_outside_project(project, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "secret.py"
    outside.write_text("SECRET = 1")
    [finding] = to_findings({"results": [semgrep_result(path=str(outside), line=1)]}, project)
    assert finding["snippet"] is None


@pytest.mark.parametrize(
    "severity, meta, expected",
    [
        ("ERROR", {"impact": "HIGH", "likelihood": "HIGH"}, "critical"),
        ("CRITICAL", {}, "critical"),
        ("ERROR", {"impact": "HIGH", "likelihood": "LOW"}, "high"),
        ("WARNING", {}, "medium"),
        ("INFO", {}, "low"),
        ("", {}, "low"),
    ],
)
def test_map_severity(severity, meta, expected):
    assert map_severity({"severity": severity, "metadata": meta}) == expected


def test_small_helpers():
    assert split_cwe("CWE-89: SQL Injection") == ("CWE-89", "SQL Injection")
    assert split_cwe(None) == (None, None)
    assert latest_owasp("A03:2021 - Injection") == "A03:2021 - Injection"
    assert latest_owasp([]) is None
    assert title_from_rule("python.flask.eval-injection") == "Eval injection"
    assert count_by_severity([{"severity": "high"}, {"severity": "high"}, {"severity": "low"}]) == {
        "critical": 0, "high": 2, "medium": 0, "low": 1,
    }


# ---------------------------------------------------------------------------
# Background scan job
# ---------------------------------------------------------------------------
@pytest.fixture
def job_db(monkeypatch):
    calls = {"updates": [], "findings": []}
    monkeypatch.setattr(scanner.db, "update", lambda table, row_id, fields, user_id=None: calls["updates"].append(fields))
    monkeypatch.setattr(scanner.db, "insert_many", lambda table, rows: calls["findings"].extend(rows))
    return calls


def test_run_scan_saves_findings_and_finishes(project, job_db, monkeypatch):
    monkeypatch.setattr(scanner, "run_semgrep", lambda folder, language: {"results": [semgrep_result()]})
    scanner.run_scan("scan-1", "proj-1", "user-1", "python", project, ["Extracted 1 file"])

    [finding] = job_db["findings"]
    assert (finding["user_id"], finding["project_id"], finding["scan_id"], finding["status"]) == (
        "user-1", "proj-1", "scan-1", "open")

    final = job_db["updates"][-1]
    assert final["status"] == "done" and final["progress"] == 100
    assert final["counts"] == {"critical": 0, "high": 1, "medium": 0, "low": 0}
    assert final["log"][0] == "Extracted 1 file"
    assert project.exists()  # kept for the AI fix and verify steps


def test_run_scan_without_findings_deletes_source(project, job_db, monkeypatch):
    monkeypatch.setattr(scanner, "run_semgrep", lambda folder, language: {"results": []})
    scanner.run_scan("scan-1", "proj-1", "user-1", "python", project, [])
    assert job_db["updates"][-1]["status"] == "done"
    assert not project.parent.exists()


def test_run_scan_marks_failure(project, job_db, monkeypatch):
    def broken(folder, language):
        raise SemgrepError("Semgrep is not installed")

    monkeypatch.setattr(scanner, "run_semgrep", broken)
    scanner.run_scan("scan-1", "proj-1", "user-1", "python", project, [])

    final = job_db["updates"][-1]
    assert final["status"] == "failed"
    assert final["error"] == "Semgrep is not installed"
    assert job_db["findings"] == []
    assert not project.parent.exists()  # failed scans keep nothing


def test_run_scan_hides_unexpected_error_details(project, job_db, monkeypatch):
    def broken(folder, language):
        raise RuntimeError("internal path C:/secret")

    monkeypatch.setattr(scanner, "run_semgrep", broken)
    scanner.run_scan("scan-1", "proj-1", "user-1", "python", project, [])
    assert job_db["updates"][-1]["error"] == "Unexpected error during the scan"


def test_semgrep_does_not_skip_gitignored_files(monkeypatch, tmp_path):
    """Regression: scans inside a git repo returned 0 findings without --no-git-ignore."""
    from app.services import semgrep as sg

    seen = {}

    class Done:
        returncode = 0
        stdout = '{"results": []}'
        stderr = ""

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return Done()

    monkeypatch.setattr(sg.subprocess, "run", fake_run)
    sg.run_semgrep(tmp_path, "python")
    assert "--no-git-ignore" in seen["cmd"]


def test_default_scans_dir_is_outside_backend(monkeypatch):
    from app.core.config import settings
    from app.services import source_store

    monkeypatch.setattr(settings, "SCANS_DIR", "")
    assert not source_store.scans_dir().resolve().is_relative_to(source_store.BACKEND_ROOT)


def _fake_semgrep_output(monkeypatch, stdout):
    from app.services import semgrep as sg

    class Done:
        returncode = 7
        stderr = ""

    Done.stdout = stdout
    monkeypatch.setattr(sg.subprocess, "run", lambda cmd, **kwargs: Done())
    return sg


def test_missing_rule_pack_fails_the_scan(monkeypatch, tmp_path):
    """Regression: a 404 rule pack made every JavaScript scan report 0 findings."""
    out = '{"results": [], "errors": [{"type": "SemgrepError", "message": "Failed to download configuration from https://semgrep.dev/c/p/express HTTP 404."}]}'
    sg = _fake_semgrep_output(monkeypatch, out)
    with pytest.raises(SemgrepError, match="could not load its rules"):
        sg.run_semgrep(tmp_path, "javascript")


def test_parse_errors_in_user_files_do_not_fail_the_scan(monkeypatch, tmp_path):
    out = '{"results": [], "errors": [{"type": ["PartialParsing", []], "message": "Syntax error at line app.py:3"}]}'
    sg = _fake_semgrep_output(monkeypatch, out)
    assert sg.run_semgrep(tmp_path, "python")["errors"]


def test_rulesets_match_frontend():
    import re
    from pathlib import Path

    from app.services.semgrep import RULESETS

    constants = (Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "constants.js").read_text()
    for language, packs in RULESETS.items():
        line = next(l for l in constants.splitlines() if f"id: '{language}'" in l)
        shown = re.search(r"rules: '([^']*)'", line).group(1)
        assert set(shown.split(", ")) <= set(packs), (language, shown)

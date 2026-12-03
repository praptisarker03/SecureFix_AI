"""
Runs Semgrep on an extracted project and turns its JSON into finding rows.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Rule packs per language (kept in sync with LANGUAGES in frontend/src/lib/constants.js).
# p/security-audit adds broader checks such as eval() on user input.
# Pack names are checked at https://semgrep.dev/c/p/<name>: one missing pack makes
# Semgrep scan nothing, which run_semgrep reports as an error (see _config_errors).
RULESETS = {
    "python": ["p/python", "p/flask", "p/django"],
    "javascript": ["p/javascript", "p/nodejs", "p/expressjs"],
    "typescript": ["p/typescript", "p/javascript"],
    "php": ["p/php"],
    "java": ["p/java", "p/findsecbugs"],
}
COMMON_RULESETS = ["p/security-audit"]

SEMGREP_TIMEOUT_SECONDS = 600
SNIPPET_MAX_LINES = 15


class SemgrepError(Exception):
    """Semgrep could not run or returned unusable output."""


def semgrep_executable() -> str:
    """Prefer the semgrep installed next to this Python (the backend's venv)."""
    scripts = Path(sys.executable).parent
    for name in ("semgrep.exe", "semgrep"):
        candidate = scripts / name
        if candidate.exists():
            return str(candidate)
    found = shutil.which("semgrep")
    if not found:
        raise SemgrepError("Semgrep is not installed. Run: pip install -r requirements.txt")
    return found


def run_semgrep(folder: Path, language: str) -> Dict[str, Any]:
    """Scan `folder` and return Semgrep's parsed JSON output."""
    configs = RULESETS[language] + COMMON_RULESETS
    # --no-git-ignore: without it Semgrep skips every file that git ignores, which
    # silently returned 0 findings when the scan folder sat inside a git repository.
    cmd = [semgrep_executable(), "scan", "--json", "--quiet", "--metrics=off", "--disable-version-check",
           "--no-git-ignore", "--timeout", "30"]
    for config in configs:
        cmd += ["--config", config]
    cmd.append(".")

    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "SEMGREP_SEND_METRICS": "off"}
    try:
        proc = subprocess.run(
            cmd, cwd=folder, env=env, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=SEMGREP_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise SemgrepError(f"Semgrep took longer than {SEMGREP_TIMEOUT_SECONDS // 60} minutes") from exc
    except OSError as exc:
        raise SemgrepError(f"Could not start Semgrep: {exc}") from exc

    try:
        output = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        detail = (proc.stderr or proc.stdout or "no output").strip()[-300:]
        raise SemgrepError(f"Semgrep failed (exit {proc.returncode}): {detail}") from exc

    problems = _config_errors(output)
    if problems:
        raise SemgrepError(f"Semgrep could not load its rules: {problems[0][:200]}")
    return output


def _config_errors(output: Dict[str, Any]) -> List[str]:
    """Errors that stop the whole scan (a missing rule pack, an invalid rule).

    Semgrep still prints JSON then, with no results, so without this check a
    broken configuration looks like a clean scan.
    """
    problems = []
    for error in output.get("errors") or []:
        message = str(error.get("message", ""))
        if error.get("type") in ("SemgrepError", "InvalidRuleSchemaError", "RuleParseError") or "configuration" in message.lower():
            problems.append(message.strip() or str(error.get("type")))
    return problems


# ---------------------------------------------------------------------------
# Converting results
# ---------------------------------------------------------------------------
def _first(value: Any) -> Optional[str]:
    if isinstance(value, list):
        return str(value[0]) if value else None
    return str(value) if value else None


def latest_owasp(value: Any) -> Optional[str]:
    """Rules often list 'A01:2017 - ...' and 'A03:2021 - ...'; keep the newest edition."""
    entries = [str(v) for v in value] if isinstance(value, list) else ([str(value)] if value else [])
    if not entries:
        return None

    def year(entry: str) -> int:
        _, _, rest = entry.partition(":")
        return int(rest[:4]) if rest[:4].isdigit() else 0

    return max(entries, key=year)


def map_severity(extra: Dict[str, Any]) -> str:
    """Semgrep severity (ERROR/WARNING/INFO, or CRITICAL/HIGH/MEDIUM/LOW) -> ours."""
    raw = str(extra.get("severity", "")).upper()
    meta = extra.get("metadata") or {}
    impact = str(meta.get("impact", "")).upper()
    likelihood = str(meta.get("likelihood", "")).upper()

    if raw == "CRITICAL" or (raw in ("ERROR", "HIGH") and impact == "HIGH" and likelihood == "HIGH"):
        return "critical"
    if raw in ("ERROR", "HIGH"):
        return "high"
    if raw in ("WARNING", "MEDIUM"):
        return "medium"
    return "low"


def split_cwe(value: Any) -> Tuple[Optional[str], Optional[str]]:
    """'CWE-78: Improper Neutralization...' -> ('CWE-78', 'Improper Neutralization...')"""
    text = _first(value)
    if not text:
        return None, None
    code, _, name = text.partition(":")
    return code.strip(), (name.strip() or None)


def title_from_rule(check_id: str) -> str:
    """'python.lang.security.audit.subprocess-shell-true' -> 'Subprocess shell true'"""
    words = check_id.rsplit(".", 1)[-1].replace("-", " ").replace("_", " ").strip()
    return words[:1].upper() + words[1:] if words else check_id


def read_snippet(folder: Path, rel_path: str, start: int, end: int) -> Optional[str]:
    """Read the flagged lines from disk (Semgrep's own `lines` field needs a login)."""
    path = (folder / rel_path).resolve()
    if not path.is_relative_to(folder.resolve()) or not path.is_file():
        return None
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    end = min(max(end, start), start + SNIPPET_MAX_LINES - 1)
    return "\n".join(lines[start - 1:end]) or None


def to_findings(output: Dict[str, Any], folder: Path) -> List[Dict[str, Any]]:
    """Semgrep JSON -> finding rows (without user/project/scan ids)."""
    findings = []
    seen = set()
    for result in output.get("results", []):
        extra = result.get("extra") or {}
        meta = extra.get("metadata") or {}
        rel_path = Path(result["path"]).as_posix().removeprefix("./")
        start = int(result.get("start", {}).get("line") or 1)
        end = int(result.get("end", {}).get("line") or start)

        key = (result["check_id"], rel_path, start)  # same rule from two packs
        if key in seen:
            continue
        seen.add(key)

        cwe, cwe_name = split_cwe(meta.get("cwe"))
        findings.append({
            "rule": result["check_id"],
            "title": title_from_rule(result["check_id"]),
            "severity": map_severity(extra),
            "file": rel_path,
            "line": max(start, 1),
            "snippet": read_snippet(folder, rel_path, start, end),
            "cwe": cwe,
            "cwe_name": cwe_name,
            "owasp": latest_owasp(meta.get("owasp")),
            # Semgrep's message until the AI step writes a better explanation
            "explanation": (extra.get("message") or "").strip() or None,
        })
    return findings


def count_by_severity(findings: List[Dict[str, Any]]) -> Dict[str, int]:
    counts = {"critical": 0, "high": 0, "medium": 0, "low": 0}
    for finding in findings:
        counts[finding["severity"]] += 1
    return counts

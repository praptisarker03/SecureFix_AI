"""
Verifies an AI fix: apply it to a copy of the file, re-scan, syntax-check.

Three checks, as shown on the Verification page:
1. findingGone  - the rule that flagged the finding matches fewer times in the patched file
2. noNewIssues  - the patch does not add findings from any other rule
3. syntaxValid  - the patched file still parses / compiles

The stored source is never changed: the original and patched files are copied
side by side into a temp folder (before/<path>, after/<path>) and scanned in one
Semgrep run. Syntax checkers only parse or compile, they never run the code.
"""

import ast
import json
import re
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from pyflakes import checker as pyflakes_checker
from pyflakes import messages as pyflakes_messages

from app.services.semgrep import SemgrepError, count_by_severity, run_semgrep, to_findings

CHECK_TIMEOUT_SECONDS = 60


class VerifyError(Exception):
    """Verification could not run. The message is safe to show to the user."""


# ---------------------------------------------------------------------------
# Applying the patch
# ---------------------------------------------------------------------------
@dataclass
class Patched:
    original: str
    patched: str
    start_line: int     # first replaced line in the original (1-based)
    end_line: int       # last replaced line in the original


def apply_fix(text: str, before: str, after: str, near_line: int) -> Patched:
    """Replace the `before` lines with `after`, choosing the match closest to `near_line`."""
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    before_lines = before.split("\n")
    n = len(before_lines)
    matches = [i for i in range(len(lines) - n + 1) if lines[i:i + n] == before_lines]
    if not matches:
        raise VerifyError("The fix no longer matches the file. Generate the fix again.")
    start = min(matches, key=lambda i: abs(i + 1 - near_line))
    after_lines = after.split("\n") if after else []
    new_lines = lines[:start] + after_lines + lines[start + n:]
    trailing = newline if text.endswith(("\n", "\r")) else ""
    return Patched(text, newline.join(new_lines) + (trailing if new_lines else ""), start + 1, start + n)


# ---------------------------------------------------------------------------
# Syntax check
# ---------------------------------------------------------------------------
@dataclass
class CheckResult:
    ok: Optional[bool]          # None = could not check
    errors: int
    message: str


def _first_error(output: str) -> str:
    for line in output.splitlines():
        line = line.strip()
        if line and not line.startswith(("at ", "Node.js")):
            return line[:300]
    return "Syntax error"


def _run_checker(cmd: List[str], cwd: Path) -> Tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=CHECK_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise VerifyError("The syntax check took too long") from exc
    return proc.returncode, (proc.stderr or "") + (proc.stdout or "")


def _check_python(path: Path, work: Path) -> CheckResult:
    try:
        # Parses and compiles only; nothing is executed
        compile(path.read_text(encoding="utf-8", errors="replace"), path.name, "exec")
    except SyntaxError as exc:
        return CheckResult(False, 1, f"{exc.msg} (line {exc.lineno})")
    return CheckResult(True, 0, "")


def _check_with(tool: str, args: List[str], error_pattern: str):
    def check(path: Path, work: Path) -> CheckResult:
        exe = shutil.which(tool)
        if not exe:
            return CheckResult(None, 0, f"{tool} is not installed on the server")
        code, output = _run_checker([exe, *[a.format(file=path, out=work) for a in args]], path.parent)
        if code == 0:
            return CheckResult(True, 0, "")
        errors = len(re.findall(error_pattern, output, flags=re.MULTILINE)) or 1
        return CheckResult(False, errors, _first_error(output))
    return check


CHECKERS = {
    ".py": ("python compile", _check_python),
    ".js": ("node --check", _check_with("node", ["--check", "{file}"], r"SyntaxError")),
    ".mjs": ("node --check", _check_with("node", ["--check", "{file}"], r"SyntaxError")),
    ".cjs": ("node --check", _check_with("node", ["--check", "{file}"], r"SyntaxError")),
    ".ts": ("tsc --noEmit", _check_with("tsc", ["--noEmit", "--skipLibCheck", "--jsx", "preserve", "{file}"], r"error TS\d+")),
    ".tsx": ("tsc --noEmit", _check_with("tsc", ["--noEmit", "--skipLibCheck", "--jsx", "preserve", "{file}"], r"error TS\d+")),
    ".jsx": ("tsc --noEmit", _check_with("tsc", ["--noEmit", "--allowJs", "--checkJs", "false", "--skipLibCheck",
                                                 "--jsx", "preserve", "{file}"], r"error TS\d+")),
    ".php": ("php -l", _check_with("php", ["-l", "{file}"], r"(Parse|Fatal) error")),
    # -proc:none: no annotation processors, so compiling never runs project code
    ".java": ("javac", _check_with("javac", ["-proc:none", "-d", "{out}", "{file}"], r": error:")),
}


def python_undefined_names(path: Path) -> Optional[Counter]:
    """Names used but never defined or imported (pyflakes; reads the code, never runs it)."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), path.name)
    except SyntaxError:
        return None
    found = pyflakes_checker.Checker(tree, filename=path.name).messages
    return Counter(m.message_args[0] for m in found if isinstance(m, pyflakes_messages.UndefinedName))


JS_CHECK_DIR = Path(__file__).resolve().parents[2] / "tools" / "js-check"
JS_SUFFIXES = {".js", ".mjs", ".cjs", ".jsx"}


def js_undefined_names(before: Path, after: Path) -> Tuple[Optional[Counter], Optional[Counter], str]:
    """ESLint no-undef on both files (tools/js-check). Returns (before, after, why_not_checked)."""
    node = shutil.which("node")
    if not node:
        return None, None, "node is not installed on the server"
    if not (JS_CHECK_DIR / "node_modules" / "eslint").is_dir():
        return None, None, "run npm install in backend/tools/js-check"
    code, output = _run_checker([node, str(JS_CHECK_DIR / "check.mjs"), str(before), str(after)], JS_CHECK_DIR)
    try:
        names = json.loads(output) if code == 0 else {}
    except ValueError:
        names = {}
    found = [names.get(str(path)) for path in (before, after)]
    if any(n is None for n in found):
        return None, None, "ESLint could not read the file"
    return Counter(found[0]), Counter(found[1]), ""


def undefined_names(before: Path, after: Path) -> Tuple[Optional[Counter], Optional[Counter], str]:
    suffix = after.suffix.lower()
    if suffix == ".py":
        return python_undefined_names(before), python_undefined_names(after), ""
    if suffix in JS_SUFFIXES:
        return js_undefined_names(before, after)
    return None, None, ""


def syntax_check(before_path: Path, after_path: Path, work: Path) -> Dict[str, Any]:
    result = _compile_check(before_path, after_path, work)
    if not result["ok"]:
        return result

    # Compiling does not notice a missing import (json.loads without import json),
    # which would crash at runtime. Only names the patch added count: names that
    # were already undefined (defined in another file, for example) are fine.
    before, after, why_not = undefined_names(before_path, after_path)
    if after is not None:
        added = after - (before or Counter())
        if added:
            names = ", ".join(f"'{n}'" for n in sorted(added))
            return {"ok": False, "detail": f"The patch uses {names}, which is not defined or imported in the file."}
        if not result.get("skipped"):
            return {**result, "detail": result["detail"].rstrip(".") + " and uses no undefined names."}
        return {**result, "detail": result["detail"] + " The patch adds no undefined names."}
    if why_not:
        return {**result, "detail": result["detail"] + f" Undefined names not checked: {why_not}."}
    return result


def _compile_check(before_path: Path, after_path: Path, work: Path) -> Dict[str, Any]:
    name, check = CHECKERS.get(after_path.suffix.lower(), (None, None))
    if not check:
        return {"ok": True, "skipped": True, "detail": f"No syntax checker for {after_path.suffix} files."}

    after = check(after_path, work / "out-after")
    if after.ok is None:
        return {"ok": True, "skipped": True, "detail": f"Not checked: {after.message}."}
    if after.ok:
        return {"ok": True, "detail": f"The patched file passes {name}."}

    # The file alone may not compile (imports of other project files, missing
    # libraries). Only errors the patch added count against it.
    before = check(before_path, work / "out-before")
    if before.ok:
        return {"ok": False, "detail": f"The patch breaks {name}: {after.message}"}
    if after.errors > before.errors:
        return {"ok": False, "detail": f"The patch adds {after.errors - before.errors} error(s) in {name}: {after.message}"}
    return {
        "ok": True,
        "skipped": True,
        "detail": f"The original file does not pass {name} on its own either (for example missing project "
                  f"dependencies); the patch adds no new errors.",
    }


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------
def _rule_counts(findings: List[Dict[str, Any]]) -> Counter:
    return Counter(f["rule"] for f in findings)


def verify_fix(finding: Dict[str, Any], language: str, source_root: Path) -> Dict[str, Any]:
    """Run the three checks and return the verification result to store on the finding."""
    started = time.monotonic()
    rel = finding["file"]
    path = (source_root / rel).resolve()
    if not path.is_relative_to(source_root.resolve()) or not path.is_file():
        raise VerifyError("The flagged file is not in the uploaded code")
    if finding.get("fix_before") is None or finding.get("fix_after") is None:
        raise VerifyError("Generate an AI fix before verifying it")

    text = path.read_text(encoding="utf-8", errors="replace")
    patch = apply_fix(text, finding["fix_before"], finding["fix_after"], int(finding["line"]))

    with tempfile.TemporaryDirectory(prefix="securefix-verify-") as tmp:
        work = Path(tmp)
        before_path, after_path = work / "scan" / "before" / rel, work / "scan" / "after" / rel
        for target, content in ((before_path, patch.original), (after_path, patch.patched)):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="")

        try:
            output = run_semgrep(work / "scan", language)
        except SemgrepError as exc:
            raise VerifyError(str(exc)) from exc
        results = to_findings(output, work / "scan")
        before = [f for f in results if f["file"].startswith("before/")]
        after = [f for f in results if f["file"].startswith("after/")]
        syntax = syntax_check(before_path, after_path, work)

    rule = finding["rule"]
    before_rules, after_rules = _rule_counts(before), _rule_counts(after)
    if before_rules[rule] == 0:
        gone = {"ok": after_rules[rule] == 0,
                "detail": f"Rule {rule} does not match this file when it is scanned on its own, so its "
                          f"removal cannot be confirmed by a re-scan." if after_rules[rule] == 0
                          else f"Rule {rule} still matches the patched file."}
    elif after_rules[rule] < before_rules[rule]:
        gone = {"ok": True, "detail": f"Rule {rule} no longer matches the patched code "
                                      f"({before_rules[rule]} match(es) before, {after_rules[rule]} after)."}
    else:
        gone = {"ok": False, "detail": f"Rule {rule} still matches the patched file "
                                       f"({after_rules[rule]} match(es), same as before)."}

    added = after_rules - before_rules
    added.pop(rule, None)
    if added:
        names = ", ".join(sorted(r.rsplit(".", 1)[-1] for r in added))
        new_issues = {"ok": False, "detail": f"The patch introduces {sum(added.values())} new finding(s): {names}."}
    else:
        new_issues = {"ok": True, "detail": "No other rule matches more often after the patch."}

    passed = gone["ok"] and new_issues["ok"] and syntax["ok"]
    return {
        "status": "passed" if passed else "failed",
        "findingGone": gone,
        "noNewIssues": new_issues,
        "syntaxValid": syntax,
        "before": count_by_severity(before),
        "after": count_by_severity(after),
        "durationSec": round(time.monotonic() - started, 1),
        "patchedLines": [patch.start_line, patch.end_line],
        # Every rule that matches less often after the patch. Other findings on the
        # patched lines with one of these rules are fixed by the same patch.
        "resolvedRules": sorted(before_rules - after_rules),
        "checkedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }

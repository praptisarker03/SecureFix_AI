import shutil

import pytest

from app.services import verify
from app.services.verify import VerifyError, apply_fix, syntax_check

RULE = "python.lang.security.audit.subprocess-shell-true"
OTHER = "python.lang.security.audit.eval-detected"


# ---------------------------------------------------------------------------
# Applying the patch
# ---------------------------------------------------------------------------
def test_apply_replaces_lines():
    text = "a\nbad()\nc\n"
    assert apply_fix(text, "bad()", "good()", 2).patched == "a\ngood()\nc\n"


def test_apply_keeps_windows_line_endings():
    text = "a\r\nbad()\r\nc\r\n"
    assert apply_fix(text, "bad()", "good()\nmore()", 2).patched == "a\r\ngood()\r\nmore()\r\nc\r\n"


def test_apply_picks_the_match_nearest_the_finding():
    text = "bad()\nx\nx\nx\nbad()\n"
    patch = apply_fix(text, "bad()", "good()", 5)
    assert patch.patched == "bad()\nx\nx\nx\ngood()\n" and (patch.start_line, patch.end_line) == (5, 5)


def test_apply_empty_fix_deletes_lines():
    assert apply_fix("a\nbad()\nc\n", "bad()", "", 2).patched == "a\nc\n"


def test_apply_fails_when_code_changed():
    with pytest.raises(VerifyError, match="no longer matches"):
        apply_fix("a\nb\n", "bad()", "good()", 1)


# ---------------------------------------------------------------------------
# Syntax check (real checkers)
# ---------------------------------------------------------------------------
def files(tmp_path, name, before, after):
    b, a = tmp_path / "before" / name, tmp_path / "after" / name
    for path, text in ((b, before), (a, after)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return b, a


def test_python_syntax(tmp_path):
    b, a = files(tmp_path, "x.py", "x = 1\n", "x = (\n")
    result = syntax_check(b, a, tmp_path)
    assert result["ok"] is False and "breaks" in result["detail"]
    b, a = files(tmp_path, "y.py", "x = 1\n", "x = 2\n")
    assert syntax_check(b, a, tmp_path)["ok"] is True


def test_python_missing_import_fails(tmp_path):
    """Regression: Gemini returned json.loads(...) without import json and it passed."""
    b, a = files(tmp_path, "x.py", "import pickle\ndef f(d):\n    return pickle.loads(d)\n",
                 "import pickle\ndef f(d):\n    return json.loads(d)\n")
    result = syntax_check(b, a, tmp_path)
    assert result["ok"] is False and "'json'" in result["detail"]


def test_python_local_import_is_fine(tmp_path):
    b, a = files(tmp_path, "x.py", "def f(d):\n    return d\n", "def f(d):\n    import json\n    return json.loads(d)\n")
    assert syntax_check(b, a, tmp_path)["ok"] is True


def test_python_names_undefined_before_the_patch_are_not_blamed(tmp_path):
    # app is defined in another file of the project; only names the patch adds count
    b, a = files(tmp_path, "x.py", "@app.route('/')\ndef f():\n    return md5(1)\n",
                 "@app.route('/')\ndef f():\n    return sha256(1)\n")
    result = syntax_check(b, a, tmp_path)
    assert result["ok"] is False and "'sha256'" in result["detail"] and "'app'" not in result["detail"]
    b, a = files(tmp_path, "y.py", "@app.route('/')\ndef f():\n    return 1\n", "@app.route('/')\ndef f():\n    return 2\n")
    assert syntax_check(b, a, tmp_path)["ok"] is True



def test_python_check_does_not_run_code(tmp_path):
    marker = tmp_path / "ran"
    b, a = files(tmp_path, "x.py", "", f"open({str(marker)!r}, 'w')\n")
    assert syntax_check(b, a, tmp_path)["ok"] is True
    assert not marker.exists()


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_javascript_syntax(tmp_path):
    b, a = files(tmp_path, "x.js", "const a = 1\n", "const a = \n")
    assert syntax_check(b, a, tmp_path)["ok"] is False
    b, a = files(tmp_path, "y.js", "const a = 1\n", "const a = 2\n")
    assert syntax_check(b, a, tmp_path)["ok"] is True


@pytest.mark.skipif(not shutil.which("javac"), reason="javac not installed")
def test_java_missing_dependencies_are_not_blamed_on_the_patch(tmp_path):
    before = "import com.example.Missing;\nclass A { void f() { Missing.run(\"x\"); } }\n"
    after = "import com.example.Missing;\nclass A { void f() { Missing.run(\"y\"); } }\n"
    b, a = files(tmp_path, "A.java", before, after)
    result = syntax_check(b, a, tmp_path)
    assert result["ok"] is True and result["skipped"] is True


@pytest.mark.skipif(not shutil.which("javac"), reason="javac not installed")
def test_java_patch_that_adds_errors_fails(tmp_path):
    b, a = files(tmp_path, "A.java", "class A { void f() { } }\n", "class A { void f() { int x = ; } }\n")
    assert syntax_check(b, a, tmp_path)["ok"] is False


def test_missing_checker_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(verify.shutil, "which", lambda name: None)
    b, a = files(tmp_path, "x.php", "<?php echo 1;", "<?php echo 2;")
    result = syntax_check(b, a, tmp_path)
    assert result == {"ok": True, "skipped": True, "detail": "Not checked: php is not installed on the server."}


# ---------------------------------------------------------------------------
# Full verification (Semgrep mocked)
# ---------------------------------------------------------------------------
@pytest.fixture
def source(tmp_path):
    root = tmp_path / "src"
    (root / "app").mkdir(parents=True)
    (root / "app" / "views.py").write_text("import subprocess\nsubprocess.call(cmd, shell=True)\n")
    return root


def finding(**extra):
    return {"file": "app/views.py", "line": 2, "rule": RULE,
            "fix_before": "subprocess.call(cmd, shell=True)", "fix_after": "subprocess.call([cmd])", **extra}


def hit(side, rule=RULE, line=2, severity="ERROR"):
    return {"check_id": rule, "path": f"{side}/app/views.py", "start": {"line": line}, "end": {"line": line},
            "extra": {"severity": severity, "message": "m", "metadata": {}}}


@pytest.fixture
def semgrep(monkeypatch):
    seen = {}

    def fake(folder, language):
        seen["after"] = (folder / "after" / "app" / "views.py").read_text()
        seen["before"] = (folder / "before" / "app" / "views.py").read_text()
        return {"results": seen.get("results", [])}

    monkeypatch.setattr(verify, "run_semgrep", fake)
    return seen


def test_passes_when_rule_gone(source, semgrep):
    semgrep["results"] = [hit("before")]
    result = verify.verify_fix(finding(), "python", source)
    assert result["status"] == "passed"
    assert semgrep["after"] == "import subprocess\nsubprocess.call([cmd])\n"
    assert result["before"]["high"] == 1 and sum(result["after"].values()) == 0
    assert (source / "app" / "views.py").read_text().endswith("shell=True)\n")  # stored source untouched
    assert result["patchedLines"] == [2, 2] and result["resolvedRules"] == [RULE]


def test_reports_every_rule_the_patch_resolved(source, semgrep):
    semgrep["results"] = [hit("before"), hit("before", rule=OTHER), hit("after", rule=OTHER)]
    assert verify.verify_fix(finding(), "python", source)["resolvedRules"] == [RULE]
    semgrep["results"] = [hit("before"), hit("before", rule=OTHER)]
    assert verify.verify_fix(finding(), "python", source)["resolvedRules"] == sorted([RULE, OTHER])


def test_fails_when_rule_still_matches(source, semgrep):
    semgrep["results"] = [hit("before"), hit("after")]
    result = verify.verify_fix(finding(), "python", source)
    assert result["status"] == "failed" and result["findingGone"]["ok"] is False


def test_fails_when_patch_adds_a_finding(source, semgrep):
    semgrep["results"] = [hit("before"), hit("after", rule=OTHER)]
    result = verify.verify_fix(finding(), "python", source)
    assert result["status"] == "failed"
    assert result["noNewIssues"]["ok"] is False and "eval-detected" in result["noNewIssues"]["detail"]


def test_fails_when_patch_breaks_syntax(source, semgrep):
    semgrep["results"] = [hit("before")]
    result = verify.verify_fix(finding(fix_after="subprocess.call([cmd]"), "python", source)
    assert result["status"] == "failed" and result["syntaxValid"]["ok"] is False


def test_needs_a_fix(source, semgrep):
    with pytest.raises(VerifyError, match="Generate an AI fix"):
        verify.verify_fix(finding(fix_after=None), "python", source)


def test_refuses_paths_outside_source(source, semgrep):
    with pytest.raises(VerifyError, match="not in the uploaded code"):
        verify.verify_fix(finding(file="../x.py"), "python", source)


# ---------------------------------------------------------------------------
# Undefined names in JavaScript (real ESLint in tools/js-check)
# ---------------------------------------------------------------------------
needs_js_check = pytest.mark.skipif(
    not shutil.which("node") or not (verify.JS_CHECK_DIR / "node_modules" / "eslint").is_dir(),
    reason="run npm install in backend/tools/js-check",
)

JS_BEFORE = 'const crypto = require("crypto")\napp.get("/", () => crypto.createHash("md5"))\n'


@needs_js_check
def test_javascript_missing_import_fails(tmp_path):
    b, a = files(tmp_path, "s.js", JS_BEFORE, JS_BEFORE.replace('crypto.createHash("md5")', 'createHash("sha256")'))
    result = syntax_check(b, a, tmp_path)
    assert result["ok"] is False and "'createHash'" in result["detail"] and "'app'" not in result["detail"]


@needs_js_check
def test_javascript_names_already_undefined_are_fine(tmp_path):
    b, a = files(tmp_path, "s.js", JS_BEFORE, JS_BEFORE.replace("md5", "sha256"))
    result = syntax_check(b, a, tmp_path)
    assert result["ok"] is True and "no undefined names" in result["detail"]


@needs_js_check
def test_javascript_modules_and_globals(tmp_path):
    before = 'import express from "express"\nexport const app = express()\n'
    after = before + 'app.get("/", (req, res) => res.send(JSON.stringify(process.env.X) + window.name))\n'
    b, a = files(tmp_path, "m.mjs", before, after)
    assert syntax_check(b, a, tmp_path)["ok"] is True


@needs_js_check
def test_jsx_undefined_component_value(tmp_path):
    b, a = files(tmp_path, "c.jsx", "export const A = () => <div>{1}</div>\n", "export const A = () => <div>{escape(x)}</div>\n")
    detail = syntax_check(b, a, tmp_path)["detail"]
    assert "'x'" in detail


def test_javascript_without_eslint_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "JS_CHECK_DIR", tmp_path / "missing")
    b, a = files(tmp_path, "s.js", "const a = 1\n", "const a = b\n")
    result = syntax_check(b, a, tmp_path)
    if shutil.which("node"):
        assert result["ok"] is True and "npm install in backend/tools/js-check" in result["detail"]

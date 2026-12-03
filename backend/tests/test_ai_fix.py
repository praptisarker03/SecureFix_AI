import json

import httpx
import pytest

from app.core.config import settings
from app.services import ai_fix
from app.services.ai_fix import FixError, FixNotConfigured, FixRateLimited

CODE = "\n".join(
    ["import subprocess", ""]
    + [f"x{i} = {i}" for i in range(20)]
    + ["def run(cmd):", "    return subprocess.call(cmd, shell=True)", ""]
    + [f"y{i} = {i}" for i in range(20)]
) + "\n"
FLAGGED = 24  # "    return subprocess.call(cmd, shell=True)"


@pytest.fixture
def source(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "views.py").write_text(CODE)
    return tmp_path


def finding(**extra):
    return {"file": "app/views.py", "line": FLAGGED, "rule": "python.lang.security.audit.subprocess-shell-true",
            "snippet": "    return subprocess.call(cmd, shell=True)", "cwe": "CWE-78", "cwe_name": "OS Command Injection",
            "owasp": "A03:2021 - Injection", "explanation": "Found shell=True.", **extra}


def answer(**extra):
    return {"explanation": "shell=True runs the input through a shell.", "attack": "cmd='; rm -rf /'",
            "start_line": FLAGGED, "end_line": FLAGGED,
            "replacement": "    return subprocess.call(shlex.split(cmd))", "confidence": 0.9, **extra}


def gemini_reply(payload, status=200):
    body = {"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]}
    return httpx.Response(status, json=body)


@pytest.fixture
def gemini(monkeypatch):
    """Fake Gemini endpoint. Set calls['reply'] to change what it answers."""
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(settings, "GEMINI_MODEL", "main-model")
    monkeypatch.setattr(settings, "GEMINI_FALLBACK_MODEL", "")
    monkeypatch.setattr(ai_fix.time, "sleep", lambda seconds: None)
    # reply: one response for every call, or a list answered in order (an exception is raised)
    calls = {"reply": gemini_reply(answer()), "requests": []}

    def post(url, headers, json, timeout):
        calls["requests"].append({"url": url, "headers": headers, "json": json})
        reply = calls["reply"]
        if isinstance(reply, list):
            reply = reply[len(calls["requests"]) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(ai_fix.httpx, "post", post)
    return calls


def sent_prompt(calls):
    return calls["requests"][0]["json"]["contents"][0]["parts"][0]["text"]


def test_generates_fix_from_flagged_lines(source, gemini):
    fix = ai_fix.generate_fix(finding(), "python", source)
    assert fix.before == "    return subprocess.call(cmd, shell=True)"
    assert fix.after == "    return subprocess.call(shlex.split(cmd))"
    assert (fix.start_line, fix.end_line, fix.confidence) == (FLAGGED, FLAGGED, 0.9)

    request = gemini["requests"][0]
    assert request["headers"] == {"x-goog-api-key": "test-key"}  # key in a header, never in the URL
    assert "test-key" not in request["url"]
    assert request["json"]["generationConfig"]["responseMimeType"] == "application/json"


def test_sends_only_lines_around_the_finding(source, gemini):
    ai_fix.generate_fix(finding(), "python", source)
    prompt = sent_prompt(gemini)
    sent_lines = [line for line in prompt.splitlines() if " | " in line]
    assert len(sent_lines) == 2 * ai_fix.CONTEXT_LINES + 1
    assert "import subprocess" not in prompt and "y19" not in prompt  # rest of the file stays private
    assert "CWE-78: OS Command Injection" in prompt


def test_not_configured(source, gemini, monkeypatch):
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    with pytest.raises(FixNotConfigured):
        ai_fix.generate_fix(finding(), "python", source)


def test_rate_limited(source, gemini):
    gemini["reply"] = httpx.Response(429, json={})
    with pytest.raises(FixRateLimited):
        ai_fix.generate_fix(finding(), "python", source)


@pytest.mark.parametrize("reply", [
    httpx.Response(500, json={}),
    httpx.Response(200, json={"candidates": []}),
    httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "not json"}]}}]}),
    httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "[1, 2]"}]}}]}),
])
def test_bad_gemini_responses(source, gemini, reply):
    gemini["reply"] = reply
    with pytest.raises(FixError):
        ai_fix.generate_fix(finding(), "python", source)


@pytest.mark.parametrize("bad, message", [
    ({"start_line": 1, "end_line": 1}, "outside"),                        # line not sent to Gemini
    ({"start_line": FLAGGED - 1, "end_line": FLAGGED + 20}, "outside"),
    ({"start_line": FLAGGED - 3, "end_line": FLAGGED - 2}, "flagged"),    # does not touch the finding
    ({"replacement": "    return subprocess.call(cmd, shell=True)\n"}, "unchanged"),
    ({"replacement": "\n".join(["pass"] * 100)}, "too large"),
    ({"start_line": "x"}, "usable"),
    ({"explanation": ""}, "usable"),
    ({"replacement": None}, "usable"),
])
def test_rejects_unsafe_or_broken_answers(source, gemini, bad, message):
    gemini["reply"] = gemini_reply(answer(**bad))
    with pytest.raises(FixError, match=message):
        ai_fix.generate_fix(finding(), "python", source)


def test_confidence_is_clamped(source, gemini):
    gemini["reply"] = gemini_reply(answer(confidence=7))
    assert ai_fix.generate_fix(finding(), "python", source).confidence == 1.0


def test_file_outside_source_is_refused(source, gemini):
    with pytest.raises(FixError, match="not in the uploaded code"):
        ai_fix.generate_fix(finding(file="../secret.py"), "python", source)
    assert gemini["requests"] == []


def test_minified_code_is_not_sent(source, gemini):
    (source / "app" / "views.py").write_text("x = 1\n" * 5 + "a" * 5000 + "\n")
    with pytest.raises(FixError, match="minified"):
        ai_fix.generate_fix(finding(line=6), "python", source)
    assert gemini["requests"] == []


def test_retries_same_model_once_when_busy(source, gemini):
    gemini["reply"] = [httpx.Response(503, json={}), gemini_reply(answer())]
    ai_fix.generate_fix(finding(), "python", source)
    assert ["main-model" in r["url"] for r in gemini["requests"]] == [True, True]


@pytest.mark.parametrize("main_replies", [
    [httpx.Response(503, json={}), httpx.Response(503, json={})],  # busy twice
    [httpx.ReadTimeout("slow")],                                    # timeout: no retry
])
def test_falls_back_when_main_model_is_busy(source, gemini, monkeypatch, main_replies):
    monkeypatch.setattr(settings, "GEMINI_FALLBACK_MODEL", "backup-model")
    gemini["reply"] = main_replies + [gemini_reply(answer())]
    fix = ai_fix.generate_fix(finding(), "python", source)
    assert fix.after.strip() == "return subprocess.call(shlex.split(cmd))"
    assert ["main-model" in r["url"] for r in gemini["requests"]] == [True] * len(main_replies) + [False]
    assert "backup-model" in gemini["requests"][-1]["url"]


def test_no_fallback_for_bad_requests(source, gemini, monkeypatch):
    monkeypatch.setattr(settings, "GEMINI_FALLBACK_MODEL", "backup-model")
    gemini["reply"] = [httpx.Response(400, json={})]
    with pytest.raises(FixError):
        ai_fix.generate_fix(finding(), "python", source)
    assert len(gemini["requests"]) == 1


def test_busy_message_when_every_model_is_busy(source, gemini, monkeypatch):
    monkeypatch.setattr(settings, "GEMINI_FALLBACK_MODEL", "backup-model")
    gemini["reply"] = httpx.Response(503, json={})
    with pytest.raises(FixError, match="busy"):
        ai_fix.generate_fix(finding(), "python", source)
    assert len(gemini["requests"]) == 4  # two tries on each model

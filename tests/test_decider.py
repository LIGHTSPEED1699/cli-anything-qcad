#!/usr/bin/env python3
"""Test the cheap structured-output decider: routing rule, parsing, escalation.

All HTTP behaviour is tested against a local fake Ollama server (the same
hermetic pattern as test_qcad_mcp.py); no real model is called.
"""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_anything.qcad.utils.decider import (  # noqa: E402
    DeciderVerdict, StructuredDecider, _extract_json, decide_check,
    decider_enabled, decider_question_for_check, is_bounded_check,
)
from cli_anything.qcad.utils.vlm_verify_loop import VerificationCheck  # noqa: E402


class _FakeOllama:
    """Local server returning canned /api/chat replies, one per request."""

    def __init__(self, responses):
        self.responses = list(responses)  # ("json", obj) | ("status", code)
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    body = {}
                outer.requests.append(body)
                if not outer.responses:
                    self.send_response(500)
                    self.end_headers()
                    self.wfile.write(b"{}")
                    return
                kind, payload = outer.responses.pop(0)
                if kind == "status":
                    self.send_response(payload)
                    self.end_headers()
                    self.wfile.write(b"{}")
                    return
                data = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()


def _reply(content):
    return ("json", {"message": {"content": content}})


def _crop(tmp_path):
    from PIL import Image
    p = tmp_path / "crop.png"
    Image.new("RGB", (32, 32), "white").save(p)
    return str(p)


# ── Routing rule ──────────────────────────────────────────────

def test_is_bounded_check():
    bounded = VerificationCheck(
        task_id="t1", task_type="delete_clouded_entities",
        question="q", crop_center=(0.0, 0.0),
        expect_absent=["OLD TAG"],
    )
    assert is_bounded_check(bounded) is True

    unbounded = VerificationCheck(
        task_id="t2", task_type="overlap_check",
        question="list all text you see", crop_center=(0.0, 0.0),
    )
    assert is_bounded_check(unbounded) is False

    assert is_bounded_check({"expect_value": "TB-21"}) is True
    assert is_bounded_check({"question": "no criteria here"}) is False
    print("is_bounded_check OK")


def test_decider_question_carries_criteria():
    check = VerificationCheck(
        task_id="t1", task_type="change_text_value",
        question="What is the revision letter?", crop_center=(0.0, 0.0),
        expect_value="B",
    )
    q = decider_question_for_check(check)
    assert "What is the revision letter?" in q
    assert "Expected value: 'B'" in q
    assert "unknown" in q
    print("decider_question_for_check OK")


def test_decider_enabled_env(monkeypatch):
    monkeypatch.delenv("VERIFY_DECIDER", raising=False)
    assert decider_enabled() is True
    monkeypatch.setenv("VERIFY_DECIDER", "0")
    assert decider_enabled() is False
    monkeypatch.setenv("VERIFY_DECIDER", "1")
    assert decider_enabled() is True
    print("decider_enabled env OK")


# ── JSON extraction ───────────────────────────────────────────

def test_extract_json():
    assert _extract_json('{"verdict": "yes", "evidence": "x"}') == {
        "verdict": "yes", "evidence": "x"}
    fenced = '```json\n{"verdict": "no", "evidence": "y"}\n```'
    assert _extract_json(fenced)["verdict"] == "no"
    noisy = 'Sure! {"verdict": "unknown", "evidence": "z"} hope that helps'
    assert _extract_json(noisy)["verdict"] == "unknown"
    assert _extract_json("plain text, no json") is None
    assert _extract_json("") is None
    assert _extract_json("{broken") is None
    print("_extract_json OK")


# ── Definite verdicts ─────────────────────────────────────────

def test_decide_definite_verdicts(tmp_path):
    crop = _crop(tmp_path)
    with _FakeOllama([
        _reply('{"verdict": "yes", "evidence": "tag reads TB-21"}'),
        _reply('{"verdict": "no", "evidence": "old tag still visible"}'),
    ]) as fake:
        dec = StructuredDecider(ollama_url=fake.url, model="test-model")
        v1 = dec.decide("Is the tag TB-21?", crop)
        assert v1.passed is True and v1.route == "decider"
        assert v1.model == "test-model" and v1.latency_ms > 0
        v2 = dec.decide("Is the tag TB-21?", crop)
        assert v2.passed is False and v2.route == "decider"
        # The request must carry the structured schema and a cold setting.
        req = fake.requests[0]
        assert req["format"]["properties"]["verdict"]["enum"] == [
            "yes", "no", "unknown"]
        assert req["options"]["temperature"] == 0
        assert req["think"] is False
    print("definite verdicts OK")


def test_decide_escalation_paths(tmp_path):
    crop = _crop(tmp_path)
    with _FakeOllama([
        _reply('{"verdict": "unknown", "evidence": "crop too blurry"}'),
        _reply("I think the tag is TB-21"),  # no JSON at all
        _reply('{"verdict": "yes", "evidence": ""}'),  # no evidence
        ("status", 500),
    ]) as fake:
        dec = StructuredDecider(ollama_url=fake.url, model="test-model",
                                max_attempts=1)
        v = dec.decide("q", crop)
        assert v.passed is None and v.route == "escalate" and "not definite" in v.error
        v = dec.decide("q", crop)
        assert v.passed is None and "no JSON" in v.error
        v = dec.decide("q", crop)
        assert v.passed is None and "no evidence" in v.error
        v = dec.decide("q", crop)
        assert v.passed is None and "HTTP 500" in v.error
    print("escalation paths OK")


def test_decide_check_routing(tmp_path, monkeypatch):
    crop = _crop(tmp_path)
    bounded = VerificationCheck(
        task_id="t1", task_type="delete_clouded_entities",
        question="q", crop_center=(0.0, 0.0), expect_absent=["OLD"],
    )
    unbounded = VerificationCheck(
        task_id="t2", task_type="overlap_check",
        question="q", crop_center=(0.0, 0.0),
    )
    # Disabled -> None regardless of boundedness.
    monkeypatch.setenv("VERIFY_DECIDER", "0")
    assert decide_check(bounded, crop) is None
    # Enabled but unbounded -> None (full VLM keeps it).
    monkeypatch.setenv("VERIFY_DECIDER", "1")
    assert decide_check(unbounded, crop) is None
    # Enabled and bounded -> decider runs.
    with _FakeOllama([_reply('{"verdict": "yes", "evidence": "gone"}')]) as fake:
        dec = StructuredDecider(ollama_url=fake.url)
        v = decide_check(bounded, crop, decider=dec)
        assert isinstance(v, DeciderVerdict) and v.passed is True
    print("decide_check routing OK")


# ── Pipeline per-task routing ─────────────────────────────────

def test_pipeline_verify_task_decider_and_fallback(tmp_path, monkeypatch):
    from cli_anything.qcad.pipelines.markup_pipeline import MarkupPipeline

    class _StubRenderer:
        def __init__(self, ok=True):
            self.ok = ok
            self.rendered = []

        def render(self, src, out):
            self.rendered.append((src, out))
            if self.ok:
                from PIL import Image
                Image.new("RGB", (8, 8), "white").save(out)
            return self.ok

    class _StubVerifier:
        def __init__(self):
            self.calls = []

        def verify(self, dwg, question):
            self.calls.append((dwg, question))
            return {"answer": "YES from the full VLM"}

    calls = {"n": 0}

    def make_pipeline(responses):
        fake = _FakeOllama(responses)
        fake.__enter__()
        p = MarkupPipeline(verifier=_StubVerifier(), decider=True)
        p._decider.ollama_url = fake.url
        return p, fake

    dxf = str(tmp_path / "checkpoint_t1.dxf")
    Path(dxf).write_text("stub")
    question = "Confirm the change. Answer YES or NO."

    # Definite decider verdict wins; the full VLM is never called.
    p, fake = make_pipeline([_reply('{"verdict": "yes", "evidence": "clean"}')])
    renderer = _StubRenderer()
    ok, answer = p._verify_task(dxf, question, renderer)
    assert ok is True and "decider:" in answer
    assert p.verifier.calls == []
    assert renderer.rendered  # decider lane renders offscreen
    fake.__exit__(None, None, None)

    # Escalation falls through to the full VLM verifier.
    p, fake = make_pipeline([_reply('{"verdict": "unknown", "evidence": "?"}')])
    ok, answer = p._verify_task(dxf, question, _StubRenderer())
    assert ok is True and "full VLM" in answer
    assert len(p.verifier.calls) == 1
    fake.__exit__(None, None, None)

    # A broken renderer must not break the run: straight to the VLM.
    p, fake = make_pipeline([])
    ok, answer = p._verify_task(dxf, question, _StubRenderer(ok=False))
    assert ok is True and p.verifier.calls
    fake.__exit__(None, None, None)
    print("pipeline _verify_task routing OK")


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))
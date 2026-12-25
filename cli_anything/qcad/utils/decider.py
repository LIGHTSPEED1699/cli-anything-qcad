"""Cheap structured-output decider for bounded per-task yes/no checks.

Borrowed shape from freefall's planner/decider split: bounded yes/no
questions go to a cheap decision backend instead of a full VLM call.
Here the cheap backend is a small Ollama model (the flash tier) answering
with a strict JSON schema, low num_predict and temperature 0.  The full
VLM path (vlm_verify_loop.query_vlm / QcadVlmVerifier) stays the fallback
for every question the decider cannot answer definitively.

Routing rule (explicit and configurable):
  * A check is BOUNDED iff its pass criterion is structured:
      - a VerificationCheck (or dict) with non-empty expect_present,
        expect_absent or expect_value, or
      - a pipeline prompt that forces a YES/NO answer (per-task verify).
  * Bounded questions go to the decider.  A verdict counts only when the
    model returns "yes"/"no" with non-empty evidence; anything else
    ("unknown", malformed JSON, HTTP failure, timeout, empty evidence)
    escalates.
  * Everything else — open questions, escalations — keeps the full VLM
    path untouched.

Configuration (env):
  VERIFY_DECIDER   "0" disables the decider everywhere (default: enabled)
  DECIDER_MODEL    decider model (default: deepseek-v4.1-flash:cloud)
  DECIDER_URL      Ollama URL (default: OLLAMA_URL, else localhost:11434)
"""
from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, Optional

DEFAULT_DECIDER_MODEL = "deepseek-v4.1-flash:cloud"

# The decider must never spend minutes like the full VLM path: it is the
# cheap lane, and a slow answer means escalate, not wait.
DEFAULT_TIMEOUT = 30

_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["yes", "no", "unknown"]},
        "evidence": {"type": "string"},
    },
    "required": ["verdict", "evidence"],
    "additionalProperties": False,
}

_SYSTEM_PROMPT = (
    "You are a strict verification decider for CAD drawing crops. "
    "You answer one bounded question with JSON only, in this shape: "
    '{"verdict": "yes"|"no"|"unknown", "evidence": "<one short sentence '
    'naming what you see>"}. "unknown" is required when the crop does not '
    "clearly show the answer. Never guess."
)


def decider_enabled(env: Optional[Dict[str, str]] = None) -> bool:
    """True unless VERIFY_DECIDER is explicitly "0"."""
    env = env if env is not None else os.environ
    return env.get("VERIFY_DECIDER", "1") != "0"


def _ollama_url() -> str:
    return (os.environ.get("DECIDER_URL")
            or os.environ.get("OLLAMA_URL")
            or "http://localhost:11434")


def _model_name() -> str:
    return os.environ.get("DECIDER_MODEL", DEFAULT_DECIDER_MODEL)


def is_bounded_check(check: Any) -> bool:
    """True when a check carries structured pass criteria.

    Accepts a VerificationCheck dataclass or the task/check dicts the
    pipeline passes around.  A check is bounded when expect_present,
    expect_absent or expect_value is non-empty: those are exactly the
    fields evaluate_check can turn into a deterministic verdict.
    """
    if isinstance(check, dict):
        get = check.get
    else:
        get = lambda name: getattr(check, name, None)  # noqa: E731
    for field in ("expect_present", "expect_absent", "expect_value"):
        val = get(field)
        if val:
            return True
    return False


def decider_question_for_check(check: Any) -> str:
    """Build the bounded question for a VerificationCheck.

    Keeps the check's neutral observation question, then states the pass
    criteria so the decider can return a definite yes/no against them.
    """
    if isinstance(check, dict):
        question = check.get("question", "")
        present = check.get("expect_present") or []
        absent = check.get("expect_absent") or []
        value = check.get("expect_value")
    else:
        question = getattr(check, "question", "")
        present = getattr(check, "expect_present", None) or []
        absent = getattr(check, "expect_absent", None) or []
        value = getattr(check, "expect_value", None)

    parts = [question] if question else []
    if present:
        parts.append("Expected to be present: " + "; ".join(present) + ".")
    if absent:
        parts.append("Expected to be absent: " + "; ".join(absent) + ".")
    if value:
        parts.append(f"Expected value: {value!r}.")
    parts.append(
        "Answer yes if the crop matches every expectation, no if it "
        "clearly does not, unknown if you cannot tell."
    )
    return "\n".join(parts)


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    """Pull the first JSON object out of a model answer, fences included."""
    if not text:
        return None
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1] if "\n" in text else text
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        pass
    start = text.find("{")
    if start == -1:
        return None
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                try:
                    obj = json.loads(text[start:i + 1])
                    return obj if isinstance(obj, dict) else None
                except ValueError:
                    return None
    return None


@dataclass
class DeciderVerdict:
    """Outcome of one decider call.

    passed is True/False only for a definite verdict; None means the
    caller must escalate to the full VLM path (route then says why).
    """
    passed: Optional[bool]
    route: str  # "decider" | "escalate"
    evidence: str = ""
    model: str = ""
    latency_ms: float = 0.0
    error: str = ""


class StructuredDecider:
    """Ask a cheap Ollama model one bounded question about one image."""

    def __init__(
        self,
        ollama_url: Optional[str] = None,
        model: Optional[str] = None,
        timeout: int = DEFAULT_TIMEOUT,
        num_predict: int = 1024,
        max_attempts: int = 1,
    ):
        self.ollama_url = (ollama_url or _ollama_url()).rstrip("/")
        self.model = model or _model_name()
        self.timeout = timeout
        self.num_predict = num_predict
        # Total attempts, not retries: 1 means a single try, no retry.
        self.max_attempts = max_attempts

    def decide(self, question: str, image_path: str) -> DeciderVerdict:
        """Return a DeciderVerdict; passed=None means escalate."""
        try:
            with open(image_path, "rb") as f:
                img_b64 = base64.b64encode(f.read()).decode()
        except OSError as e:
            return DeciderVerdict(passed=None, route="escalate",
                                  model=self.model, error=f"crop unreadable: {e}")

        payload = json.dumps({
            "model": self.model,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": question, "images": [img_b64]},
            ],
            "stream": False,
            "format": _JSON_SCHEMA,
            "think": False,
            "options": {"num_predict": self.num_predict, "temperature": 0},
        }).encode()

        last_err = ""
        t0 = time.monotonic()
        for attempt in range(self.max_attempts):
            try:
                req = urllib.request.Request(
                    f"{self.ollama_url}/api/chat",
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    result = json.loads(resp.read().decode())
                latency_ms = (time.monotonic() - t0) * 1000.0
                content = result.get("message", {}).get("content", "")
                return self._parse(content, latency_ms)
            except urllib.error.HTTPError as e:
                last_err = f"HTTP {e.code}"
            except Exception as e:  # timeout, connection, bad JSON body
                last_err = str(e)
        latency_ms = (time.monotonic() - t0) * 1000.0
        return DeciderVerdict(passed=None, route="escalate", model=self.model,
                              latency_ms=latency_ms, error=last_err)

    def _parse(self, content: str, latency_ms: float) -> DeciderVerdict:
        obj = _extract_json(content)
        if obj is None:
            return DeciderVerdict(passed=None, route="escalate",
                                  model=self.model, latency_ms=latency_ms,
                                  error=f"decider returned no JSON: {content[:120]!r}")
        verdict = str(obj.get("verdict", "")).strip().lower()
        evidence = str(obj.get("evidence", "")).strip()
        if verdict not in ("yes", "no"):
            return DeciderVerdict(passed=None, route="escalate",
                                  model=self.model, latency_ms=latency_ms,
                                  evidence=evidence,
                                  error=f"decider verdict {verdict!r} is not definite")
        if not evidence:
            # A definite verdict without evidence is not defensible.
            return DeciderVerdict(passed=None, route="escalate",
                                  model=self.model, latency_ms=latency_ms,
                                  error="decider verdict carried no evidence")
        return DeciderVerdict(passed=(verdict == "yes"), route="decider",
                              evidence=evidence, model=self.model,
                              latency_ms=latency_ms)


def decide_check(check: Any, image_path: str,
                 decider: Optional[StructuredDecider] = None,
                 **kwargs) -> Optional[DeciderVerdict]:
    """Route one check through the decider, or None to use the VLM path.

    Returns None when the decider is disabled or the check is not bounded;
    the caller keeps its full-VLM behaviour in that case.
    """
    if not decider_enabled(kwargs.get("env")):
        return None
    if not is_bounded_check(check):
        return None
    decider = decider or StructuredDecider()
    return decider.decide(decider_question_for_check(check), image_path)
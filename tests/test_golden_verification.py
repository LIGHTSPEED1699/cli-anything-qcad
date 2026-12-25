#!/usr/bin/env python3
"""Golden-file regression tests for the verification loop.

Fixed drawing pairs (input drawing + expected output) under tests/golden/,
compared semantically (entity signatures), so an ezdxf version bump alone
does not break them.  Plain pytest, no pytest-qt, no QCAD, no network:
everything here is deterministic.

Covered legs of the verification loop:
  * engine output on a fixed pair == the golden expected output;
  * check building from fixed tasks == the golden check structure;
  * DXF-level verification verdicts: the same delete check FAILS on the
    input drawing and PASSES on the expected output;
  * decider routing: bounded/unbounded classification and the bounded
    question text are golden;
  * the ezdxf structural leg: golden pass/fail + defect codes per fixture.

To rebuild the fixtures after an intended behaviour change:
    python tests/golden/build_fixtures.py
then review and commit the tests/golden/ diff together with the change.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

GOLDEN = Path(__file__).resolve().parent / "golden"


def _load(name):
    return json.loads((GOLDEN / name).read_text())


# ── Semantic DXF comparison ───────────────────────────────────

def _r(v):
    return round(float(v), 4)


def _sig(ent):
    """A content-only signature of one entity (no volatile formatting)."""
    t = ent.dxftype()
    h = str(ent.dxf.handle)
    layer = str(getattr(ent.dxf, "layer", "") or "")
    if t == "LINE":
        return ("LINE", h, layer, _r(ent.dxf.start.x), _r(ent.dxf.start.y),
                _r(ent.dxf.end.x), _r(ent.dxf.end.y))
    if t == "TEXT":
        return ("TEXT", h, layer, ent.dxf.text, _r(ent.dxf.insert.x),
                _r(ent.dxf.insert.y), _r(ent.dxf.height))
    if t == "LWPOLYLINE":
        pts = tuple((_r(p[0]), _r(p[1])) for p in ent.get_points("xy"))
        return ("LWPOLYLINE", h, layer, pts, bool(ent.closed))
    if t == "CIRCLE":
        return ("CIRCLE", h, layer, _r(ent.dxf.center.x), _r(ent.dxf.center.y),
                _r(ent.dxf.radius))
    return (t, h, layer)


def _doc_sigs(path):
    import ezdxf
    doc = ezdxf.readfile(str(path))
    return sorted(_sig(e) for e in doc.modelspace())


# ── Engine pairs ──────────────────────────────────────────────

def test_delete_engine_matches_golden(tmp_path):
    from cli_anything.qcad.engines.delete_clouded_entities import (
        DeleteCloudedEntitiesEngine,
    )
    cloud = {"type": "polygon",
             "verts": [[12.5, 1.5], [20.5, 1.5], [20.5, 4.5], [12.5, 4.5]]}
    out = tmp_path / "deleted.dxf"
    result = DeleteCloudedEntitiesEngine().run(
        str(GOLDEN / "pair_delete" / "input.dxf"), {"regions": [cloud]},
        str(out))
    golden = _load("pair_delete/expected_result.json")
    assert sorted(result.get("deleted_handles", [])) == golden["deleted_handles"]
    assert _doc_sigs(out) == _doc_sigs(GOLDEN / "pair_delete" / "expected.dxf")
    print("delete engine golden OK")


def test_text_change_engine_matches_golden(tmp_path):
    from cli_anything.qcad.engines.text_value import ChangeTextValueEngine
    out = tmp_path / "changed.dxf"
    ChangeTextValueEngine().run(
        str(GOLDEN / "pair_text" / "input.dxf"),
        {"target_text": "REV A", "new_value": "REV B"}, str(out))
    golden = _load("pair_text/expected_result.json")
    assert golden["changed"] == 1 and golden["matches_found"] == 1
    assert _doc_sigs(out) == _doc_sigs(GOLDEN / "pair_text" / "expected.dxf")
    # And semantically: REV A gone, REV B present.
    texts = {s[3] for s in _doc_sigs(out) if s[0] == "TEXT"}
    assert "REV A" not in texts and "REV B" in texts
    print("text change engine golden OK")


# ── Check building + DXF verdicts ─────────────────────────────

def test_build_checks_matches_golden():
    from cli_anything.qcad.utils.vlm_verify_loop import build_checks_from_tasks
    tasks = _load("tasks.json")
    checks = build_checks_from_tasks(
        tasks, str(GOLDEN / "pair_delete" / "input.dxf"))
    golden = _load("expected_checks.json")
    assert len(checks) == len(golden)
    for c, g in zip(checks, golden):
        assert c.task_id == g["task_id"]
        assert c.task_type == g["task_type"]
        assert c.question == g["question"]
        assert [round(v, 6) for v in c.crop_center] == g["crop_center"]
        assert c.crop_size == g["crop_size"]
        assert c.expect_present == g["expect_present"]
        assert c.expect_absent == g["expect_absent"]
        assert c.expect_value == g["expect_value"]
    print("build_checks golden OK")


def test_dxf_verify_golden_verdicts():
    from cli_anything.qcad.utils.vlm_verify_loop import (
        _dxf_verify, build_checks_from_tasks,
    )
    tasks = _load("tasks.json")
    checks = build_checks_from_tasks(
        tasks, str(GOLDEN / "pair_delete" / "input.dxf"))
    t001 = next(c for c in checks if c.task_id == "t001")
    golden = _load("expected_dxf_verdicts.json")
    # The same check fails on the input (STARTECK still in the region)
    # and passes on the expected output (deleted).
    on_input = _dxf_verify(t001, str(GOLDEN / "pair_delete" / "input.dxf"))
    on_expected = _dxf_verify(t001, str(GOLDEN / "pair_delete" / "expected.dxf"))
    assert on_input == golden["t001_on_input"]
    assert golden["t001_on_input"] is False
    assert on_expected == golden["t001_on_expected"]
    assert golden["t001_on_expected"] is True
    print("dxf verify golden OK")


# ── Decider routing ───────────────────────────────────────────

def test_decider_routing_golden():
    from cli_anything.qcad.utils.vlm_verify_loop import build_checks_from_tasks
    from cli_anything.qcad.utils.decider import (
        decider_question_for_check, is_bounded_check,
    )
    tasks = _load("tasks.json")
    checks = build_checks_from_tasks(
        tasks, str(GOLDEN / "pair_delete" / "input.dxf"))
    golden = _load("expected_routing.json")
    assert len(checks) == len(golden)
    for c, g in zip(checks, golden):
        assert is_bounded_check(c) == g["bounded"], c.task_id
        assert decider_question_for_check(c) == g["question"], c.task_id
    # The routing rule must split the fixed task list exactly this way:
    # criteria-bearing checks bounded, the generic move check not.
    assert [g["bounded"] for g in golden] == [True, True, True, False]
    print("decider routing golden OK")


# ── Structural leg ────────────────────────────────────────────

def test_structural_golden():
    from cli_anything.qcad.backends.dxf_structural import structural_audit
    golden = _load("structural/expected_structural.json")
    for name, exp in golden.items():
        r = structural_audit(str(GOLDEN / "structural" / f"{name}.dxf"))
        codes = sorted({d["code"] for d in r["invariants"]})
        assert r["passed"] == exp["passed"], name
        assert codes == exp["codes"], (name, codes)
        assert r["recovered"] == exp["recovered"], name
        assert bool(r["read_error"]) == exp["has_read_error"], name
    print("structural golden OK")


def test_structural_recovery_needed_fails_leg(monkeypatch):
    """A file only recover can read is structurally broken: fail the leg
    even when recovery itself succeeds."""
    import ezdxf
    from cli_anything.qcad.backends import dxf_structural

    def _boom(path):
        raise ValueError("strict read fails on purpose")

    real_doc = ezdxf.readfile(str(GOLDEN / "structural" / "clean.dxf"))

    class _FakeAuditor:
        errors = []
        fixes = []

    monkeypatch.setattr(dxf_structural.ezdxf, "readfile", _boom)
    monkeypatch.setattr(dxf_structural.ezdxf_recover, "readfile",
                        lambda path: (real_doc, _FakeAuditor()))
    r = dxf_structural.structural_audit(str(GOLDEN / "structural" / "clean.dxf"))
    assert r["recovered"] is True
    assert r["passed"] is False
    print("recovery-needed fails leg OK")


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))
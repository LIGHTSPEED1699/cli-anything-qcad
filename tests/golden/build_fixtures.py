#!/usr/bin/env python3
"""Build (or rebuild) the golden-file fixtures for test_golden_verification.

Run from the repo root:
    ~/.venvs/cli-anything-qcad/bin/python tests/golden/build_fixtures.py

Regenerate the golden files ONLY when an engine behaviour change is
intended: run the builder, read the diff of tests/golden/, and commit both
together.  The tests compare semantically (entity signatures), not by
bytes, so an ezdxf version bump alone does not invalidate them.
"""
import json
import sys
from pathlib import Path

GOLDEN = Path(__file__).resolve().parent
sys.path.insert(0, str(GOLDEN.parent.parent))

import ezdxf  # noqa: E402

from cli_anything.qcad.engines.delete_clouded_entities import (  # noqa: E402
    DeleteCloudedEntitiesEngine,
)
from cli_anything.qcad.engines.text_value import ChangeTextValueEngine  # noqa: E402


# ── pair_delete: terminal grid + wires, cloud covers two labels ──

def build_delete_pair():
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    # Two wire rows with terminal labels X1..X12.
    for row, y in enumerate((3.0, 7.0)):
        msp.add_line((1.0, y - 0.5), (25.0, y - 0.5))  # the wire
        for col in range(6):
            x = 3.0 + 4.0 * col
            num = row * 6 + col + 1
            msp.add_text(f"X{num}", dxfattribs={
                "height": 1.0, "insert": (x, y)})
    # A STARTECK label inside the cloud: makes the DXF-level verification
    # verdict differ between input (FAIL: still present in the region) and
    # expected output (PASS: deleted).
    msp.add_text("STARTECK", dxfattribs={"height": 1.0, "insert": (16.0, 3.0)})
    dxf_in = GOLDEN / "pair_delete" / "input.dxf"
    dxf_in.parent.mkdir(exist_ok=True)
    doc.saveas(dxf_in)

    # Cloud polygon covering X4 (x=15) and X5 (x=19) on the first row.
    cloud = {"type": "polygon",
             "verts": [[12.5, 1.5], [20.5, 1.5], [20.5, 4.5], [12.5, 4.5]]}
    engine = DeleteCloudedEntitiesEngine()
    result = engine.run(str(dxf_in), {"regions": [cloud]},
                        str(GOLDEN / "pair_delete" / "expected.dxf"))
    (GOLDEN / "pair_delete" / "expected_result.json").write_text(
        json.dumps({"deleted_handles": sorted(result.get("deleted_handles", [])),
                    "engine": result.get("engine"),
                    "regions": result.get("regions")}, indent=2))
    print("pair_delete: deleted", sorted(result.get("deleted_handles", [])))


# ── pair_text: revision letter change ──

def build_text_pair():
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    msp.add_text("REV A", dxfattribs={"height": 2.5, "insert": (5.0, 5.0)})
    msp.add_text("STARTECK", dxfattribs={"height": 1.5, "insert": (10.0, 8.0)})
    msp.add_line((0.0, 0.0), (20.0, 0.0))
    dxf_in = GOLDEN / "pair_text" / "input.dxf"
    dxf_in.parent.mkdir(exist_ok=True)
    doc.saveas(dxf_in)

    engine = ChangeTextValueEngine()
    result = engine.run(str(dxf_in),
                        {"target_text": "REV A", "new_value": "REV B"},
                        str(GOLDEN / "pair_text" / "expected.dxf"))
    (GOLDEN / "pair_text" / "expected_result.json").write_text(
        json.dumps({"matches_found": result.get("matches_found"),
                    "changed": result.get("changed"),
                    "new_value": result.get("new_value")}, indent=2))
    print("pair_text:", result)


# ── structural fixtures ──

def build_structural_fixtures():
    out = GOLDEN / "structural"
    out.mkdir(exist_ok=True)

    # clean: a valid small drawing
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    msp.add_line((0, 0), (10, 10))
    msp.add_text("OK", dxfattribs={"height": 2.5, "insert": (1, 1)})
    doc.saveas(out / "clean.dxf")

    # zero_height: hand-written DXF (the ezdxf writer normalises 0 -> 2.5,
    # so the defect has to come in as raw file content)
    lines = ["  0", "SECTION", "  2", "HEADER", "  9", "$ACADVER", "  1",
             "AC1024", "  0", "ENDSEC", "  0", "SECTION", "  2", "ENTITIES",
             "  0", "TEXT", "  8", "0", " 10", "1.0", " 20", "2.0", " 30",
             "0.0", " 40", "0.0", "  1", "HELLO", "  0", "ENDSEC", "  0",
             "EOF", ""]
    (out / "zero_height.dxf").write_text("\n".join(lines))

    # empty_text
    doc = ezdxf.new("R2010")
    doc.modelspace().add_text("   ", dxfattribs={"height": 2.5,
                                                 "insert": (1, 1)})
    doc.saveas(out / "empty_text.dxf")

    # dup_handles: two entities sharing one handle
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    a = msp.add_line((0, 0), (1, 1))
    b = msp.add_line((2, 2), (3, 3))
    b.dxf.handle = a.dxf.handle
    doc.saveas(out / "dup_handles.dxf")

    # dup_in_anon_block: duplicate handle inside an anonymous (*) block —
    # the duplicate-handle contract covers anonymous blocks too.
    doc = ezdxf.new("R2010")
    anon = doc.blocks.new("*Test_Anon")
    a = anon.add_line((0, 0), (1, 1))
    b = anon.add_line((2, 2), (3, 3))
    b.dxf.handle = a.dxf.handle
    doc.saveas(out / "dup_in_anon_block.dxf")

    # point_nan: POINT at non-finite coordinates
    doc = ezdxf.new("R2010")
    doc.modelspace().add_point((float("nan"), float("nan"), 0))
    doc.saveas(out / "point_nan.dxf")

    # bad_coords: LWPOLYLINE with a NaN vertex
    doc = ezdxf.new("R2010")
    doc.modelspace().add_lwpolyline([(0, 0), (float("nan"), 1)])
    doc.saveas(out / "bad_coords.dxf")

    # missing_block: INSERT referencing a block that does not exist
    doc = ezdxf.new("R2010")
    doc.modelspace().add_blockref("NO_SUCH_BLOCK", (1, 1))
    doc.saveas(out / "missing_block.dxf")

    # undefined_layer: entity on a layer nobody defined
    doc = ezdxf.new("R2010")
    doc.modelspace().add_line((0, 0), (1, 1),
                              dxfattribs={"layer": "GHOST_LAYER_XYZ"})
    doc.saveas(out / "undefined_layer.dxf")

    # corrupt: not a DXF at all; strict read AND recovery both fail
    (out / "corrupt.dxf").write_bytes(b"this is not a dxf file\n\x00\x01")

    # golden expectations for the structural leg on these fixtures
    from cli_anything.qcad.backends.dxf_structural import structural_audit
    expected = {}
    for name in ("clean", "zero_height", "empty_text", "dup_handles",
                 "dup_in_anon_block", "point_nan", "bad_coords",
                 "missing_block", "undefined_layer", "corrupt"):
        r = structural_audit(str(out / f"{name}.dxf"))
        expected[name] = {
            "passed": r["passed"],
            "codes": sorted({d["code"] for d in r["invariants"]}),
            "recovered": r["recovered"],
            "has_read_error": bool(r["read_error"]),
        }
    (out / "expected_structural.json").write_text(
        json.dumps(expected, indent=2))
    print("structural fixtures built")


# ── verification-loop fixtures: tasks + golden expectations ──

def build_loop_fixtures():
    tasks = [
        {"task_id": "t001", "task_type": "delete_clouded_entities",
         "text": "delete the STARTECK labels in this cloud",
         "parameters": {},
         "dxf_region": {"type": "polygon",
                        "verts": [[12.5, 1.5], [20.5, 1.5], [20.5, 4.5],
                                  [12.5, 4.5]],
                        "bbox": [12.5, 20.5, 1.5, 4.5]}},
        {"task_id": "t002", "task_type": "change_text_value",
         "text": "change REV A to REV B",
         "parameters": {"target_text": "REV A", "new_value": "REV B"},
         "dxf_region": {"type": "bbox", "coords": [4.0, 7.0, 4.0, 6.0]}},
        {"task_id": "t003", "task_type": "add_text_label",
         "text": "add revision row entry C",
         "parameters": {"new_value": "C, 2026-12-25"},
         "dxf_region": {"type": "polygon",
                        "verts": [[13.0, 0.5], [16.0, 0.5], [16.0, 2.0],
                                  [13.0, 2.0]],
                        "bbox": [13.0, 16.0, 0.5, 2.0]}},
        {"task_id": "t004", "task_type": "move_entity",
         "text": "move the valve to the right",
         "parameters": {}, "dxf_region": None},
    ]
    (GOLDEN / "tasks.json").write_text(json.dumps(tasks, indent=2))

    from cli_anything.qcad.utils.vlm_verify_loop import build_checks_from_tasks
    from cli_anything.qcad.utils.decider import (
        decider_question_for_check, is_bounded_check,
    )
    dxf_in = str(GOLDEN / "pair_delete" / "input.dxf")
    checks = build_checks_from_tasks(tasks, dxf_in)
    golden_checks = [{
        "task_id": c.task_id,
        "task_type": c.task_type,
        "question": c.question,
        "crop_center": [round(c.crop_center[0], 6), round(c.crop_center[1], 6)],
        "crop_size": c.crop_size,
        "expect_present": c.expect_present,
        "expect_absent": c.expect_absent,
        "expect_value": c.expect_value,
    } for c in checks]
    (GOLDEN / "expected_checks.json").write_text(
        json.dumps(golden_checks, indent=2))

    routing = [{"task_id": c.task_id, "bounded": is_bounded_check(c),
                "question": decider_question_for_check(c)}
               for c in checks]
    (GOLDEN / "expected_routing.json").write_text(
        json.dumps(routing, indent=2))
    print("loop fixtures built:",
          [(c["task_id"], c["bounded"]) for c in routing])

    # Golden DXF-level verdicts for the delete check: the same check must
    # FAIL on the input (STARTECK still in the region) and PASS on the
    # expected output (deleted).  Only t001 has a fixture that matches its
    # criterion; t002/t003 target title-block structures the synthetic
    # fixtures do not carry.
    from cli_anything.qcad.utils.vlm_verify_loop import _dxf_verify
    t001 = next(c for c in checks if c.task_id == "t001")
    verdicts = {
        "t001_on_input": _dxf_verify(t001, str(GOLDEN / "pair_delete" / "input.dxf")),
        "t001_on_expected": _dxf_verify(t001, str(GOLDEN / "pair_delete" / "expected.dxf")),
    }
    (GOLDEN / "expected_dxf_verdicts.json").write_text(
        json.dumps(verdicts, indent=2))
    print("dxf verdicts:", verdicts)


if __name__ == "__main__":
    build_delete_pair()
    build_text_pair()
    build_structural_fixtures()
    build_loop_fixtures()
    print("done")
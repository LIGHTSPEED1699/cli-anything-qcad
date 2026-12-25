#!/usr/bin/env python3
"""Benchmark: cheap structured-output decider vs the full VLM call.

Same crops, same questions, both lanes, raw milliseconds — the numbers
behind the "route bounded yes/no checks to the decider" decision.

Run:
    ~/.venvs/cli-anything-qcad/bin/python tests/benchmark_decider.py

What it does:
  1. Renders tests/golden/pair_delete/input.dxf offscreen (dwg2bmp) and
     crops each verification region with make_zoomed_crop, exactly like
     the verification loop does.
  2. For every bounded check question:
       - decider lane: StructuredDecider (structured JSON, low budget),
         once per decider model available;
       - full VLM lane: vlm_verify_loop.query_vlm with the check's
         neutral question (the production path today).
     N repetitions each; every raw latency and the token counts are
     printed and dumped to JSON.

The full VLM lane can be slow and the cloud backend flaky; that is
recorded, not hidden.
"""
import json
import statistics
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from cli_anything.qcad.utils.decider import (  # noqa: E402
    DEFAULT_DECIDER_MODEL, StructuredDecider, decider_question_for_check,
)
from cli_anything.qcad.utils.vlm_verify_loop import (  # noqa: E402
    build_checks_from_tasks, make_zoomed_crop, query_vlm,
)

GOLDEN = REPO / "tests" / "golden"
QCAD_DIR = Path.home() / "opt/qcad-27.1.0-pro-linux-qt6-x86_64"
REPEATS = 3
DECIDER_MODELS = [
    DEFAULT_DECIDER_MODEL,
    "glm-5.3-flash:cloud",
    "minimax-m3.1-flash:cloud",
]


def prepare_crops(workdir: Path):
    """Render the golden fixture offscreen and crop each region."""
    from cli_anything.qcad.utils.visual_verify import QcadRenderer
    import ezdxf

    dxf = GOLDEN / "pair_delete" / "input.dxf"
    full_png = workdir / "full.png"
    renderer = QcadRenderer(qcad_dir=str(QCAD_DIR))
    if not renderer.render(str(dxf), str(full_png), resolution=200):
        raise SystemExit("dwg2bmp render failed")

    doc = ezdxf.readfile(str(dxf))
    import ezdxf.bbox as bbox_mod
    cache = bbox_mod.Cache()
    ext = bbox_mod.extents(doc.modelspace(), cache=cache)
    # make_zoomed_crop expects (xmin, xmax, ymin, ymax).
    drawing_extents = (ext.extmin.x, ext.extmax.x, ext.extmin.y, ext.extmax.y)

    from cli_anything.qcad.utils.vlm_verify_loop import VerificationCheck

    tasks = json.loads((GOLDEN / "tasks.json").read_text())
    real_checks = build_checks_from_tasks(tasks, str(dxf))
    # Question 1: the real delete check (t001) — its region fits the
    # fixture and has known ground truth (STARTECK present in input).
    q1 = next(c for c in real_checks if c.task_id == "t001")
    # Question 2: a bounded presence check aimed inside the fixture
    # (X10 sits at (15, 7)); t002/t003 hardcode title-block locations of
    # the real 34x22 drawing and cannot be aimed at this fixture.
    q2 = VerificationCheck(
        task_id="bench_x10", task_type="delete_clouded_entities",
        question=("This is a zoomed crop of an engineering drawing. "
                  "List all text labels you can read, exactly as printed."),
        crop_center=(15.0, 7.0), crop_size=4.0,
        expect_present=["X10"],
    )
    crops = []
    for tag, c in (("t001", q1), ("x10", q2)):
        out = workdir / f"crop_{tag}.png"
        make_zoomed_crop(str(full_png), c.crop_center, c.crop_size, str(out),
                         drawing_extents=drawing_extents,
                         ui_margins=(0, 0, 0, 0), upscale=4)
        crops.append((c, str(out)))
    return crops


def time_decider(model: str, question: str, crop: str):
    dec = StructuredDecider(model=model)
    samples = []
    for _ in range(REPEATS):
        t0 = time.monotonic()
        v = dec.decide(question, crop)
        samples.append({
            "latency_ms": round((time.monotonic() - t0) * 1000, 1),
            "passed": v.passed,
            "route": v.route,
            "evidence": v.evidence,
            "error": v.error,
        })
    return samples


def time_vlm(question: str, crop: str):
    samples = []
    for _ in range(REPEATS):
        t0 = time.monotonic()
        answer = query_vlm(crop, question, timeout=300)
        samples.append({
            "latency_ms": round((time.monotonic() - t0) * 1000, 1),
            "answer_len": len(answer or ""),
            "answer_head": (answer or "")[:120],
        })
    return samples


def main():
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        workdir = Path(td)
        crops = prepare_crops(workdir)
        results = []
        for check, crop in crops:
            entry = {"task_id": check.task_id, "crop": crop,
                     "decider_by_model": {}, "vlm_samples": []}
            dq = decider_question_for_check(check)
            print(f"\n=== {check.task_id} ({check.task_type}) ===")
            for model in DECIDER_MODELS:
                print(f"  decider [{model}]...", flush=True)
                samples = time_decider(model, dq, crop)
                entry["decider_by_model"][model] = samples
                lats = [s["latency_ms"] for s in samples]
                verdicts = [s["passed"] for s in samples]
                print(f"    latencies ms: {lats} "
                      f"(median {statistics.median(lats):.0f}) verdicts: {verdicts}")
            print("  full VLM (query_vlm, production path)...", flush=True)
            entry["vlm_samples"] = time_vlm(check.question, crop)
            lats = [s["latency_ms"] for s in entry["vlm_samples"]]
            print(f"    latencies ms: {lats} "
                  f"(median {statistics.median(lats):.0f})")
            results.append(entry)

        out = Path("/tmp/benchmark_decider_results.json")
        out.write_text(json.dumps(results, indent=2))
        print(f"\nraw results written to {out}")

        # Summary table
        print("\n=== summary (median ms) ===")
        print(f"{'task':10s} {'decider(best)':>14s} {'full VLM':>10s}")
        for r in results:
            best = min(statistics.median([s["latency_ms"] for s in ss])
                       for ss in r["decider_by_model"].values())
            v = statistics.median([s["latency_ms"] for s in r["vlm_samples"]])
            print(f"{r['task_id']:10s} {best:14.0f} {v:10.0f}")


if __name__ == "__main__":
    main()
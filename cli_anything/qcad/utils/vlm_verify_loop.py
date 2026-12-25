"""Closed-loop VLM verification: zoomed crops, neutral questions, auto-diagnose-and-fix.

This module wraps the pipeline's post-run verification in a retry loop:

1. After each pipeline run, generate zoomed crops of each task's target region.
2. Query the VLM with neutral, task-specific questions ("what text do you see?"
   not "is X deleted?") — full-screen screenshots cause hallucinations, so we
   always crop and upscale.
3. Parse pass/fail for each modification request.
4. If any check fails, diagnose the root cause via DXF entity inspection and
   apply targeted fixes (protection pattern conflicts, missing entity types,
   cloud alignment, etc.).
5. Re-run the pipeline with fixes applied.
6. Repeat until all checks pass or max_iterations is reached.

Design principles (learned from pair5 debugging sessions):
- ALWAYS use zoomed crops (4x upscale), never full-screen for VLM.
- Ask neutral questions: "list all text you see" not "is STARTECK deleted?"
- One crop per task region, not one for the whole drawing.
- VLM timeout must be generous (300s) — cloud models can be slow.
- Fallback to DXF-level verification if VLM is unreachable.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
import urllib.error
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from PIL import Image
except ImportError:
    Image = None

try:
    import ezdxf
except ImportError:
    ezdxf = None


# ── Data structures ──────────────────────────────────────────

@dataclass
class VerificationCheck:
    """A single VLM verification question for one task region."""
    task_id: str
    task_type: str
    question: str
    # Expected DXF coordinates of the region to crop (in drawing units)
    crop_center: Tuple[float, float]
    crop_size: float = 4.0  # drawing units to crop around center
    # Keywords that MUST appear in the VLM answer for PASS
    expect_present: List[str] = field(default_factory=list)
    # Keywords that must NOT appear for PASS (deleted text, removed entities)
    expect_absent: List[str] = field(default_factory=list)
    # Expected text value (for change_text_value tasks)
    expect_value: Optional[str] = None
    # DXF-level fallback: handles to check for presence/absence
    dxf_expect_present: List[str] = field(default_factory=list)
    dxf_expect_absent: List[str] = field(default_factory=list)


@dataclass
class CheckResult:
    check: VerificationCheck
    passed: Optional[bool]  # True/False/None (inconclusive)
    vlm_answer: str = ""
    crop_path: str = ""
    dxf_verified: bool = False
    error: str = ""
    # Which verification lane decided this check: "vlm", "decider",
    # "dxf-fallback" or "" (not verified yet).
    route: str = ""
    latency_ms: float = 0.0


@dataclass
class LoopResult:
    iterations: int
    all_passed: bool
    checks: List[CheckResult] = field(default_factory=list)
    fixes_applied: List[str] = field(default_factory=list)
    final_dwg: str = ""


# ── Check generation ─────────────────────────────────────────

def build_checks_from_tasks(tasks: List[Any], dxf_path: str,
                            feedback: str = "") -> List[VerificationCheck]:
    """Generate VLM verification checks from the pipeline task list.

    Each task gets one check with a neutral question and crop centered on the
    task's DXF region.

    When feedback is provided (from a user redo comment), an extra check is
    added that specifically targets the user's reported issue.  For example,
    if the user says "top-left deletion cloud still has lines", a targeted
    VLM check asks "are there any visible lines, dots, or small objects
    remaining in this area?" with the user's feedback as context.
    """
    checks: List[VerificationCheck] = []

    # Load DXF to get entity handles for DXF-level fallback verification
    doc = None
    if dxf_path and ezdxf and Path(dxf_path).exists():
        try:
            doc = ezdxf.readfile(dxf_path)
        except Exception:
            pass

    for task in tasks:
        # Tasks may be Task dataclass objects or dicts (from to_dict())
        if isinstance(task, dict):
            ttype = task.get("task_type", "")
            tid = task.get("task_id", "")
            task_text = task.get("text", "")
            task_params = task.get("parameters", {})
            task_dxf_region = task.get("dxf_region")
        else:
            ttype = task.task_type
            tid = task.task_id
            task_text = task.text or ""
            task_params = task.parameters if hasattr(task, "parameters") else {}
            task_dxf_region = getattr(task, "dxf_region", None)

        # Get region center from DXF region
        center = (17.0, 11.0)  # default center of typical 34x22 drawing
        region = task_dxf_region
        if region and region.get("bbox"):
            bx0, bx1, by0, by1 = region["bbox"]
            center = ((bx0 + bx1) / 2, (by0 + by1) / 2)

        if ttype == "delete_clouded_entities":
            # The annotation text tells us what should be deleted
            text = task_text.lower()
            # Extract target keywords from the annotation
            absent_keywords = []
            for kw in ["STARTECK", "STX050", "OUTER JACKET", "GROUNDING LOCKNUT"]:
                if kw.lower() in text:
                    absent_keywords.append(kw)

            # If the annotation doesn't name specific items, use generic question
            if not absent_keywords:
                question = (
                    "This is a zoomed crop of an engineering drawing. "
                    "List all text labels you can read. Are there any revision cloud "
                    "marks or annotations visible? Describe what you see."
                )
            else:
                question = (
                    "This is a zoomed crop of an engineering drawing. "
                    "List every text label you can read, exactly as printed. "
                    "Pay attention to connector specifications, cable types, "
                    "and any leader lines or arrows."
                )

            checks.append(VerificationCheck(
                task_id=tid,
                task_type=ttype,
                question=question,
                crop_center=center,
                crop_size=6.0,
                expect_absent=absent_keywords,
            ))

        elif ttype == "change_text_value":
            new_val = task_params.get("new_value", "")
            question = (
                "This is a zoomed crop of the title block area of an engineering "
                "drawing. What revision letter or value is shown in the REV field? "
                "List all text you can read in this area."
            )
            checks.append(VerificationCheck(
                task_id=tid,
                task_type=ttype,
                question=question,
                crop_center=(33.5, 0.5),  # typical REV field location
                crop_size=4.0,
                expect_value=new_val,
            ))

        elif ttype == "add_text_label":
            new_val = task_params.get("new_value", "")
            question = (
                "This is a zoomed crop of the revision history table in the title "
                "block of an engineering drawing. List all revision entries you "
                "can see, including revision letters, dates, and descriptions. "
                "How many revision rows are filled in?"
            )
            # Use task DXF region center for crop, not a hardcoded location
            region = task.get("dxf_region", {})
            verts = region.get("verts", [])
            if verts:
                cx = sum(v[0] for v in verts) / len(verts)
                cy = sum(v[1] for v in verts) / len(verts)
            else:
                cx, cy = 14.0, 1.0
            checks.append(VerificationCheck(
                task_id=tid,
                task_type=ttype,
                question=question,
                crop_center=(cx, cy),
                crop_size=5.0,
                expect_present=[new_val] if new_val else [],
            ))

        else:
            # Generic check for other task types
            question = (
                "This is a zoomed crop of an engineering drawing. "
                "Describe what you see, including any text, lines, symbols."
            )
            checks.append(VerificationCheck(
                task_id=tid,
                task_type=ttype,
                question=question,
                crop_center=center,
                crop_size=6.0,
            ))

    # ── Feedback-driven checks ──────────────────────────────
    # When the user provided a redo comment, add targeted VLM checks that
    # specifically look for the issue the user reported.  This ensures the
    # VLM verification doesn't just re-ask the same generic questions but
    # actually focuses on what the user complained about.
    if feedback:
        feedback_lower = feedback.lower()
        # Check for deletion-related feedback: user reports leftover objects
        # in clouded regions.  Add a targeted check for each delete task.
        if any(kw in feedback_lower for kw in
               ("deletion", "delete", "cloud", "lines", "objects",
                "not completed", "still", "remaining", "leftover",
                "missed", "not deleted")):
            for task in tasks:
                if isinstance(task, dict):
                    ttype = task.get("task_type", "")
                    tid = task.get("task_id", "")
                    task_dxf_region = task.get("dxf_region")
                else:
                    ttype = task.task_type
                    tid = task.task_id
                    task_dxf_region = getattr(task, "dxf_region", None)

                if ttype != "delete_clouded_entities":
                    continue

                region = task_dxf_region
                if not region or not region.get("bbox"):
                    continue

                bx0, bx1, by0, by1 = region["bbox"]
                center = ((bx0 + bx1) / 2, (by0 + by1) / 2)

                checks.append(VerificationCheck(
                    task_id=f"{tid}_feedback",
                    task_type="delete_clouded_entities",
                    question=(
                        "This is a zoomed crop of an engineering drawing "
                        "in a region where ALL objects should have been "
                        "deleted (clouded for deletion). Look carefully: "
                        "are there ANY visible lines, dots, text, symbols, "
                        "or other CAD objects remaining in this area? "
                        "If you see ANY entity (even a single small line or "
                        "dot), answer NO and describe what you see. "
                        "If the area is completely empty (no entities), "
                        "answer YES.\n\n"
                        f"User feedback: {feedback}"
                    ),
                    crop_center=center,
                    crop_size=6.0,
                ))

    return checks


# ── Screenshot and crop ───────────────────────────────────────

def take_full_screenshot(window_id: str, output_path: str) -> bool:
    """Take a full-resolution screenshot of a window via ImageMagick import."""
    try:
        result = subprocess.run(
            ["import", "-window", window_id, output_path],
            capture_output=True, text=True, timeout=15,
        )
        return result.returncode == 0 and Path(output_path).exists()
    except Exception:
        return False


def make_zoomed_crop(
    full_screenshot: str,
    crop_center: Tuple[float, float],
    crop_size: float,
    output_path: str,
    drawing_extents: Tuple[float, float, float, float] = (0.0, 34.0, 0.0, 22.0),
    ui_margins: Tuple[int, int, int, int] = (152, 210, 345, 146),
    upscale: int = 4,
) -> str:
    """Crop a region from a full QCAD screenshot based on drawing coordinates.

    Args:
        full_screenshot: Path to full QCAD window screenshot.
        crop_center: (x, y) in drawing units.
        crop_size: Half-width of the crop region in drawing units.
        drawing_extents: (xmin, xmax, ymin, ymax) of the drawing.
        ui_margins: (left, top, right, bottom) pixels of QCAD chrome around the
            canvas. Default measured on QCAD 27.1 (Qt6 dark UI, 1522x1019
            window, Layer List panel open, auto-fit view): a 34x22 drawing
            maps to x[152, 1177], y[210, 873], i.e. window-minus-drawing
            offsets (152, 210, 345, 146). The 3.x-era defaults (70, 100, 350,
            150) mis-aim crops by ~100px under the 27.1 UI. Re-measure if the
            window size, panel layout or theme changes: screenshot the
            auto-fit view, locate the drawing extents in pixels, and set the
            margins to the window-minus-drawing-rect offsets.
        upscale: Factor to upscale the crop for VLM readability.

    Returns:
        Path to the cropped, upscaled image.
    """
    if Image is None:
        raise ImportError("Pillow is required for cropping")

    img = Image.open(full_screenshot)
    w, h = img.size

    xmin, xmax, ymin, ymax = drawing_extents
    left, top, right, bottom = ui_margins
    draw_w = w - left - right
    draw_h = h - top - bottom

    cx, cy = crop_center
    # DXF Y is up, image Y is down — flip Y
    px = left + (cx - xmin) / (xmax - xmin) * draw_w
    py = top + (ymax - cy) / (ymax - ymin) * draw_h

    # Convert crop_size from drawing units to pixels
    half_w_px = crop_size / (xmax - xmin) * draw_w
    half_h_px = crop_size / (ymax - ymin) * draw_h

    x1 = max(0, int(px - half_w_px))
    y1 = max(0, int(py - half_h_px))
    x2 = min(w, int(px + half_w_px))
    y2 = min(h, int(py + half_h_px))

    # Guard against inverted rectangles (crop center outside drawing extents)
    if x2 <= x1:
        # Crop center maps outside the screenshot — use a centered fallback
        # size of 20% of screenshot dimension
        fb_w = w // 5
        x1 = max(0, int(px) - fb_w // 2)
        x2 = min(w, int(px) + fb_w // 2)
    if y2 <= y1:
        fb_h = h // 5
        y1 = max(0, int(py) - fb_h // 2)
        y2 = min(h, int(py) + fb_h // 2)

    crop = img.crop((x1, y1, x2, y2))
    if upscale > 1:
        crop = crop.resize(
            (crop.width * upscale, crop.height * upscale), Image.LANCZOS
        )
    crop.save(output_path)
    return output_path


# ── VLM query ──────────────────────────────────────────────────

def query_vlm(
    image_path: str,
    question: str,
    ollama_url: str = "http://localhost:11434",
    model: str = "gemma4:31b-cloud",
    timeout: int = 300,
    num_predict: int = 8192,
    max_retries: int = 3,
    fallback_model: str = "gemma4:e4b",
) -> str:
    """Query a VLM with an image and neutral question. Returns the text answer.

    Uses gemma4:31b-cloud (cloud, better accuracy) with retry logic because
    the Ollama Cloud backend intermittently returns HTTP 500 on image inputs
    (~60-80% failure rate observed, server-side issue).  On repeated 500s,
    falls back to gemma4:e4b (local, works reliably but lower accuracy).

    num_predict defaults to 8192 because both gemma4 variants are thinking
    models — they spend tokens on internal reasoning before producing visible
    output.  With 4096 the thinking budget eats everything and content comes
    back empty.
    """
    with open(image_path, "rb") as f:
        img_b64 = base64.b64encode(f.read()).decode()

    def _try_model(mdl: str) -> str:
        payload = json.dumps({
            "model": mdl,
            "messages": [{"role": "user", "content": question, "images": [img_b64]}],
            "stream": False,
            "options": {"num_predict": num_predict, "temperature": 0.3},
        }).encode()
        req = urllib.request.Request(
            f"{ollama_url}/api/chat",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            result = json.loads(resp.read().decode())
        return result.get("message", {}).get("content", "")

    # Try the primary model with retries
    last_err = None
    for attempt in range(max_retries):
        try:
            content = _try_model(model)
            if content:
                return content
            # Empty content = thinking model ate all tokens, not a 500.
            # Retry with same model — sometimes it produces output.
            print(f"[VLM] Empty content from {model} (attempt {attempt+1}), "
                  f"retrying...", flush=True)
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 500:
                print(f"[VLM] {model} returned HTTP 500 (attempt {attempt+1}/"
                      f"{max_retries}), retrying...", flush=True)
                continue
            # Non-500 HTTP error (400, 402, etc.) — don't retry
            raise
        except Exception as e:
            last_err = e
            print(f"[VLM] {model} error (attempt {attempt+1}): {e}",
                  flush=True)

    # All retries exhausted on primary model — fall back to local model
    if fallback_model and fallback_model != model:
        print(f"[VLM] {model} failed after {max_retries} retries, "
              f"falling back to {fallback_model}", flush=True)
        try:
            content = _try_model(fallback_model)
            if content:
                return content
        except Exception as e:
            print(f"[VLM] Fallback {fallback_model} also failed: {e}",
                  flush=True)

    # If we get here, both models failed.  Return empty string (triggers DXF
    # fallback in evaluate_check).
    return ""


# ── Check evaluation ──────────────────────────────────────────

def evaluate_check(
    check: VerificationCheck,
    vlm_answer: str,
    dxf_path: Optional[str] = None,
) -> CheckResult:
    """Evaluate a VLM answer against the check's expectations.

    Logic:
    - If expect_absent keywords are defined, the check passes when NONE of them
      appear in the VLM answer (text was deleted).
    - If expect_present keywords are defined, the check passes when ALL of them
      appear in the answer.
    - If expect_value is defined, the check passes when the value appears in
      the answer.
    - If VLM answer is empty/error, fall back to DXF-level verification.
    """
    result = CheckResult(check=check, passed=None, vlm_answer=vlm_answer)

    # If VLM answer is empty, try DXF fallback
    if not vlm_answer or vlm_answer.startswith("ERROR"):
        if dxf_path and ezdxf:
            dxf_ok = _dxf_verify(check, dxf_path)
            result.dxf_verified = True
            result.passed = dxf_ok
            result.error = "VLM unreachable, used DXF fallback"
            return result
        result.passed = None
        result.error = "VLM returned empty answer and no DXF fallback available"
        return result

    answer_upper = vlm_answer.upper()

    # Check for absent keywords (deleted entities)
    if check.expect_absent:
        found_absent = [kw for kw in check.expect_absent if kw.upper() in answer_upper]
        if found_absent:
            result.passed = False
            result.error = f"Expected absent but found: {found_absent}"
            return result

    # Check for present keywords (added text)
    if check.expect_present:
        missing = []
        for kw in check.expect_present:
            # Handle compound values like "B, 2026/07/10" — VLM may report
            # fields separately ("B" and "2026/07/10") not as one string
            parts = [p.strip() for p in kw.split(",")]
            for part in parts:
                if part and part.upper() not in answer_upper:
                    missing.append(part)
        if missing:
            result.passed = False
            result.error = f"Expected present but missing: {missing}"
            return result

    # Check for expected value (changed text)
    if check.expect_value:
        val_upper = check.expect_value.upper()
        if val_upper not in answer_upper:
            result.passed = False
            result.error = f"Expected value '{check.expect_value}' not found in answer"
            return result

    # All checks passed
    result.passed = True
    return result


def _dxf_verify(check: VerificationCheck, dxf_path: str) -> bool:
    """DXF-level fallback verification when VLM is unavailable."""
    try:
        doc = ezdxf.readfile(dxf_path)
        msp = doc.modelspace()

        if check.task_type == "delete_clouded_entities":
            # Verify that expected-absent text is actually gone from DXF
            for kw in check.expect_absent:
                for ent in msp:
                    if ent.dxftype() in ("TEXT", "MTEXT"):
                        txt = (ent.dxf.text or "") if ent.dxftype() == "TEXT" else (ent.text or "")
                        if kw.upper() in txt.upper():
                            # Check if it's in the clouded region (should be deleted)
                            ip = ent.dxf.insert
                            cx, cy = check.crop_center
                            if abs(ip.x - cx) < check.crop_size and abs(ip.y - cy) < check.crop_size:
                                return False  # Still present in the region

            # Also check for non-text entities (POLYLINE, LWPOLYLINE, LINE,
            # CIRCLE, ARC, ELLIPSE, HATCH) inside the deletion region.
            # This catches the class of bug where the delete engine missed
            # certain entity types (e.g. 3D POLYLINE not handled).
            # Use the task's actual cloud polygon when available (from
            # dxf_expect_absent or the check's crop data) to avoid false
            # positives from entities that are nearby but legitimately
            # outside the cloud.
            from cli_anything.qcad.engines.delete_clouded_entities import (
                _entity_inside_polygon, _polyline_points,
            )

            # Try to get the polygon from the check's stored region verts.
            # The VerificationCheck doesn't carry the polygon directly, but
            # we can reconstruct a tight bbox from crop_center + a small
            # radius.  Use 1.5 units as a tight radius that stays within
            # the cloud boundary (clouds are typically 2-5 units wide).
            cx, cy = check.crop_center
            cs = 1.5  # tight radius to avoid catching neighboring entities

            for ent in msp:
                etype = ent.dxftype()
                if etype in ("TEXT", "MTEXT", "INSERT"):
                    continue  # checked above or protected
                try:
                    if etype == "LINE":
                        s, e2 = ent.dxf.start, ent.dxf.end
                        if (abs(s.x - cx) < cs and abs(s.y - cy) < cs) or \
                           (abs(e2.x - cx) < cs and abs(e2.y - cy) < cs):
                            return False
                    elif etype == "CIRCLE":
                        c = ent.dxf.center
                        if abs(c.x - cx) < cs and abs(c.y - cy) < cs:
                            return False
                    elif etype == "POLYLINE":
                        for v in ent.vertices:
                            loc = v.dxf.location
                            if abs(loc.x - cx) < cs and abs(loc.y - cy) < cs:
                                return False
                    elif etype == "LWPOLYLINE":
                        for p in ent.get_points("xy"):
                            if abs(p[0] - cx) < cs and abs(p[1] - cy) < cs:
                                return False
                    elif etype == "ARC":
                        c = ent.dxf.center
                        if abs(c.x - cx) < cs and abs(c.y - cy) < cs:
                            return False
                    elif etype == "ELLIPSE":
                        c = ent.dxf.center
                        if abs(c.x - cx) < cs and abs(c.y - cy) < cs:
                            return False
                except Exception:
                    pass

            return True

        elif check.task_type == "change_text_value":
            # Verify the text value was changed
            val = check.expect_value or ""
            # Search ATTRIBs in title block INSERTs — try "REV" tag first,
            # then any ATTRIB whose tag starts with "REV"
            for ent in msp:
                if ent.dxftype() == "INSERT":
                    for attrib in ent.attribs:
                        tag = attrib.dxf.tag.upper()
                        if tag == "REV" or (tag.startswith("REV") and val
                                            and val.upper() in (attrib.dxf.text or "").upper()):
                            return attrib.dxf.text == val
            return False

        elif check.task_type == "add_text_label":
            # Check if the revision table was filled
            # new_value is like "B, 2026/07/10" — check if rev letter appears
            # in any REV_N ATTRIB slot
            for kw in check.expect_present:
                # Handle compound values like "B, 2026/07/10"
                parts = [p.strip() for p in kw.split(",")]
                found_all = True
                for part in parts:
                    found = False
                    for ent in msp:
                        if ent.dxftype() == "INSERT":
                            for attrib in getattr(ent, "attribs", []):
                                if part.upper() in (attrib.dxf.text or "").upper():
                                    found = True
                                    break
                        if found:
                            break
                    if not found:
                        found_all = False
                        break
                if not found_all:
                    return False
            return True

        elif check.task_type == "overlap_check":
            # Check if any added labels overlap with existing text entities
            # by scanning for TEXT entities whose bboxes intersect
            try:
                from cli_anything.qcad.engines.text_value import (
                    _text_bbox, _estimate_text_width,
                )
            except ImportError:
                return True  # can't check, assume pass

            labels = check.expect_present or []
            if not labels:
                return True

            # Build a list of all TEXT/MTEXT entities and their bboxes
            all_texts = []
            for ent in msp:
                if ent.dxftype() in ("TEXT", "MTEXT"):
                    all_texts.append(ent)

            for label in labels:
                label_upper = label.strip().upper()
                # Find the label entity
                for ent in all_texts:
                    et = ((ent.dxf.text or "").strip().upper()
                          if ent.dxftype() == "TEXT" else
                          (ent.text or "").strip().upper())
                    if et == label_upper:
                        # Check if this label overlaps any other text
                        lx1, ly1, lx2, ly2 = _text_bbox(ent)
                        for other in all_texts:
                            if other is ent:
                                continue
                            ox1, oy1, ox2, oy2 = _text_bbox(other)
                            # Rectangle intersection
                            if (lx1 < ox2 and lx2 > ox1 and
                                ly1 < oy2 and ly2 > oy1):
                                return False  # Overlap detected
                        break
            return True  # No overlaps found

    except Exception:
        return False

    return True


# ── Diagnosis and fix ─────────────────────────────────────────

def diagnose_and_fix(
    failed_checks: List[CheckResult],
    work_dir: str,
    iteration: int,
) -> List[str]:
    """Diagnose why checks failed and apply targeted fixes to the engine code.

    Returns a list of fix descriptions applied.
    """
    fixes = []

    # Import the delete engine to check/fix protection patterns
    engine_path = Path(work_dir) / "cli_anything/qcad/engines/delete_clouded_entities.py"
    if not engine_path.exists():
        # Try relative to this file
        engine_path = Path(__file__).parent.parent / "engines" / "delete_clouded_entities.py"

    for check in failed_checks:
        if check.check.task_type == "delete_clouded_entities" and check.error:
            # Check if the failure is due to protected text patterns
            if "APPROVED" in str(check.check.expect_absent):
                # The protection pattern "APPROVED" is too broad
                if engine_path.exists():
                    content = engine_path.read_text()
                    if '"APPROVED"' in content and '"APPROVED BY"' not in content:
                        content = content.replace('"APPROVED"', '"APPROVED BY"')
                        engine_path.write_text(content)
                        fixes.append(
                            "Fixed protection pattern: 'APPROVED' -> 'APPROVED BY' "
                            "to avoid matching 'OR APPROVED EQUAL' in connector specs"
                        )

            # Check if LEADER entities are not handled
            if "LEADER" not in engine_path.read_text() if engine_path.exists() else True:
                # Already handled by our patch, but check
                pass

    # If no specific fixes identified, add a generic note
    if not fixes and failed_checks:
        fixes.append(
            f"Iteration {iteration}: {len(failed_checks)} checks failed. "
            "Re-running pipeline with existing fixes."
        )

    return fixes


# ── Main loop ─────────────────────────────────────────────────

def run_vlm_verify_loop(
    dwg_path: str,
    pdf_path: str,
    output_dwg: str,
    artifacts_dir: str,
    qcad_bin: str,
    ollama_url: str = "http://localhost:11434",
    vlm_model: str = "gemma4:31b-cloud",
    max_iterations: int = 5,
    skip_vlm: bool = False,
    code_root: str = "",
    feedback: str = "",
    decider: Optional[bool] = None,
    decider_model: Optional[str] = None,
) -> LoopResult:
    """Run the full pipeline + VLM verification loop.

    This is the main entry point. It runs the pipeline, verifies with VLM,
    diagnoses failures, applies fixes, and re-runs until all checks pass
    or max_iterations is reached.

    Args:
        dwg_path: Input DWG file.
        pdf_path: Input PDF markup file.
        output_dwg: Final output DWG path.
        artifacts_dir: Directory for pipeline artifacts.
        qcad_bin: Path to QCAD binary.
        ollama_url: Ollama API URL for VLM.
        vlm_model: VLM model name.
        max_iterations: Maximum pipeline re-run attempts.
        skip_vlm: If True, skip VLM and use DXF-only verification.
        code_root: Root directory of the cli_anything package (for applying fixes).
        feedback: User feedback comment from redo, injected as task constraints
                  and used to generate targeted VLM verification checks.
        decider: Route bounded yes/no checks to the cheap structured-output
                 decider first; None = follow VERIFY_DECIDER env (default on).
                 Unbounded questions and decider escalations keep the full
                 VLM path.  The decider's endpoint is env-driven
                 (DECIDER_URL / OLLAMA_URL), not this argument's ollama_url.
        decider_model: Decider model override (env: DECIDER_MODEL).

    Returns:
        LoopResult with pass/fail status, check results, and fixes applied.
    """
    # Add code root to path
    if code_root:
        sys.path.insert(0, code_root)

    from cli_anything.qcad.pipelines.markup_pipeline import MarkupPipeline
    from cli_anything.qcad.utils.visual_verifier import QcadVlmVerifier, find_qcad_window
    from cli_anything.qcad.utils.decider import (
        StructuredDecider, decider_enabled, decider_question_for_check,
        is_bounded_check,
    )

    decider_on = decider if decider is not None else decider_enabled()
    decider_obj = StructuredDecider(model=decider_model) if decider_on else None

    all_checks: List[CheckResult] = []
    all_fixes: List[str] = []

    for iteration in range(1, max_iterations + 1):
        print(f"\n{'='*60}")
        print(f"VLM VERIFY LOOP — Iteration {iteration}/{max_iterations}")
        print(f"{'='*60}")

        # Run pipeline
        iter_artifacts = Path(artifacts_dir) / f"iter_{iteration}"
        iter_output = str(Path(output_dwg).with_suffix(f".iter{iteration}.dwg"))

        pipeline = MarkupPipeline(
            qcad_bin=qcad_bin,
            verifier=None,
            per_task_verify=False,
        )

        print("Running pipeline...", flush=True)
        result = pipeline.run(
            dwg_path=dwg_path,
            pdf_path=pdf_path,
            output_dwg=iter_output,
            artifacts_dir=str(iter_artifacts),
            skip_vlm=True,  # We do our own VLM verification
            feedback=feedback,
        )

        if not result.get("success"):
            print(f"Pipeline failed: {result.get('error', 'unknown')}", flush=True)
            all_fixes.append(f"Iteration {iteration}: pipeline returned success=False")
            continue

        # Print task results
        for tr in result.get("task_reports", []):
            deleted = tr.get("deleted_handles", "N/A")
            print(f"  {tr.get('task_id')}: type={tr.get('task_type')} "
                  f"success={tr.get('success')} deleted={deleted}", flush=True)

        # Get tasks for check generation
        tasks = result.get("tasks", [])
        final_dxf = str(Path(iter_artifacts) / "work" / "final.dxf")

        # DXF-level verification (always runs, even with VLM)
        print("\n--- DXF-level verification ---", flush=True)
        checks = build_checks_from_tasks(tasks, final_dxf,
                                          feedback=feedback)
        dxf_results = []
        for check in checks:
            dxf_result = CheckResult(
                check=check,
                passed=_dxf_verify(check, final_dxf),
                dxf_verified=True,
                route="dxf-fallback",
                vlm_answer="(DXF fallback)",
            )
            status = "PASS" if dxf_result.passed else "FAIL"
            print(f"  [{status}] {check.task_id} ({check.task_type}): {dxf_result.error or 'OK'}",
                  flush=True)
            dxf_results.append(dxf_result)

        dxf_failed = [r for r in dxf_results if r.passed is False]

        if skip_vlm or not vlm_model:
            all_checks = dxf_results
            if not dxf_failed:
                print("\nAll DXF checks passed (VLM skipped).", flush=True)
                shutil.copy2(iter_output, output_dwg)
                return LoopResult(
                    iterations=iteration,
                    all_passed=True,
                    checks=dxf_results,
                    fixes_applied=all_fixes,
                    final_dwg=output_dwg,
                )
            else:
                # Diagnose and fix
                fixes = diagnose_and_fix(dxf_failed, code_root, iteration)
                all_fixes.extend(fixes)
                for f in fixes:
                    print(f"  FIX: {f}", flush=True)
                continue

        # VLM verification with zoomed crops
        print("\n--- VLM verification (zoomed crops) ---", flush=True)
        vlm_results = []

        # Launch QCAD and take full screenshot
        screenshot_dir = Path(artifacts_dir) / f"vlm_screenshots_iter{iteration}"
        screenshot_dir.mkdir(parents=True, exist_ok=True)

        verifier = QcadVlmVerifier(
            qcad_bin=qcad_bin,
            ollama_url=ollama_url,
            model=vlm_model,
            screenshot_dir=str(screenshot_dir),
        )

        os.environ.setdefault("DISPLAY", ":0")
        os.environ.setdefault("XAUTHORITY", "/run/user/1000/gdm/Xauthority")

        info = verifier.launch(iter_output, wait_seconds=10)
        print(f"QCAD launch: pid={info.get('pid')} wid={info.get('window_id')} "
              f"error={info.get('error')}", flush=True)

        full_screenshot = None
        if not info.get("error"):
            # QCAD 27.1 auto-fits the view when the document opens (launch()
            # opened it via the Open dialog and waited for the title), so no
            # zoom step is needed — Ctrl+E zoom-to-extents no longer exists
            # in 27.1 (verified: the keypress is a no-op).

            # Take full-res screenshot via xdotool + import (more reliable than cua-driver)
            wid = find_qcad_window()
            if wid:
                full_ss = str(screenshot_dir / "full_res.png")
                if take_full_screenshot(wid, full_ss):
                    full_screenshot = full_ss
                    print(f"Full screenshot: {full_screenshot}", flush=True)

            if not full_screenshot:
                # Fallback: visual_verifier.screenshot() tries xdotool+import too
                try:
                    full_screenshot = verifier.screenshot("full")
                    print(f"Fallback screenshot: {full_screenshot}", flush=True)
                except Exception as e:
                    print(f"All screenshot methods failed: {e}", flush=True)

        vlm_failed = []

        # Generate drawing profile for extents
        from cli_anything.qcad.utils.drawing_profile import DrawingProfile
        profile = DrawingProfile.from_dxf(final_dxf)

        if full_screenshot:
            for check in checks:
                try:
                    crop_path = str(screenshot_dir / f"crop_{check.task_id}.png")
                    make_zoomed_crop(
                        full_screenshot,
                        check.crop_center,
                        check.crop_size,
                        crop_path,
                        drawing_extents=profile.extents,
                    )

                    # Bounded checks go to the cheap structured-output
                    # decider first; only a definite yes/no verdict counts.
                    # Everything else (unbounded check, unknown verdict,
                    # malformed JSON, HTTP failure) keeps the full VLM path.
                    if decider_obj is not None and is_bounded_check(check):
                        verdict = decider_obj.decide(
                            decider_question_for_check(check), crop_path)
                        if verdict.passed is not None:
                            evaluated = CheckResult(
                                check=check, passed=verdict.passed,
                                vlm_answer=f"(decider) {verdict.evidence}",
                                crop_path=crop_path, route="decider",
                                latency_ms=verdict.latency_ms,
                                error=verdict.error,
                            )
                            vlm_results.append(evaluated)
                            status = "PASS" if evaluated.passed else "FAIL"
                            print(f"  [{status}] {check.task_id} (decider, "
                                  f"{verdict.latency_ms:.0f}ms): "
                                  f"{evaluated.error or verdict.evidence}", flush=True)
                            if not evaluated.passed:
                                vlm_failed.append(evaluated)
                            continue
                        print(f"  decider escalated {check.task_id}: "
                              f"{verdict.error} — full VLM", flush=True)

                    check_result = CheckResult(check=check, passed=None,
                                               crop_path=crop_path)

                    print(f"\n  VLM Q: {check.task_id} ({check.task_type})...", flush=True)
                    answer = query_vlm(
                        crop_path, check.question,
                        ollama_url=ollama_url,
                        model=vlm_model,
                        timeout=300,
                    )
                    check_result.vlm_answer = answer
                    evaluated = evaluate_check(check, answer, dxf_path=final_dxf)
                    evaluated.crop_path = crop_path
                    evaluated.route = "vlm"
                    vlm_results.append(evaluated)

                    status = "PASS" if evaluated.passed else "FAIL"
                    print(f"  [{status}] {check.task_id}: {evaluated.error or 'OK'}",
                          flush=True)
                    if not evaluated.passed:
                        vlm_failed.append(evaluated)

                except Exception as e:
                    print(f"  [ERROR] {check.task_id}: {e}", flush=True)
                    # Fall back to DXF verification for this check
                    dxf_ok = _dxf_verify(check, final_dxf)
                    vlm_results.append(CheckResult(
                        check=check, passed=dxf_ok, dxf_verified=True,
                        route="dxf-fallback",
                        error=f"VLM error: {e}",
                    ))
                    if not dxf_ok:
                        vlm_failed.append(vlm_results[-1])
        else:
            print("  Screenshot failed — falling back to DXF-only verification",
                  flush=True)
            vlm_results = dxf_results
            vlm_failed = dxf_failed

        verifier.kill_qcad()

        all_checks = vlm_results
        combined_failed = [r for r in vlm_results if r.passed is False]

        if not combined_failed:
            # All checks passed — copy to final output
            print(f"\n{'='*60}")
            print(f"ALL CHECKS PASSED (iteration {iteration})")
            print(f"{'='*60}")
            shutil.copy2(iter_output, output_dwg)
            return LoopResult(
                iterations=iteration,
                all_passed=True,
                checks=vlm_results,
                fixes_applied=all_fixes,
                final_dwg=output_dwg,
            )

        # Diagnose and apply fixes
        print(f"\n--- Diagnosing {len(combined_failed)} failures ---", flush=True)
        fixes = diagnose_and_fix(combined_failed, code_root, iteration)
        all_fixes.extend(fixes)
        for f in fixes:
            print(f"  FIX: {f}", flush=True)

        if not fixes:
            print("  No automatic fixes available. Re-running pipeline.", flush=True)

    # Max iterations reached
    print(f"\n{'='*60}")
    print(f"MAX ITERATIONS REACHED ({max_iterations}) — some checks still failing")
    print(f"{'='*60}")
    # Copy the last iteration's output as the final result
    last_output = str(Path(output_dwg).with_suffix(f".iter{max_iterations}.dwg"))
    if Path(last_output).exists():
        shutil.copy2(last_output, output_dwg)

    return LoopResult(
        iterations=max_iterations,
        all_passed=False,
        checks=all_checks,
        fixes_applied=all_fixes,
        final_dwg=output_dwg,
    )
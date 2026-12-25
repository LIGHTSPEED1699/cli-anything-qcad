"""Generic markup pipeline: planner -> task-type engines -> verify.

This replaces the old pair-specific dispatch with a reusable architecture:
  1. Ingest PDF annotations.
  2. Calibrate PDF coordinates to DXF.
  3. Classify each annotation into a task type (rule + VLM).
  4. Route to the correct engine.
  5. Execute tasks in order, checkpointing after each.
  6. Verify per-task with render + VLM.
  7. Export final DXF back to DWG.
"""
import json
import os
import shutil
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional

from cli_anything.qcad.backends.dwg_converter import DwgConverter
from cli_anything.qcad.core.planner import MarkupPlanner, Task
from cli_anything.qcad.engines.delete_clouded_entities import DeleteCloudedEntitiesEngine
from cli_anything.qcad.engines.text_value import ChangeTextValueEngine, AddTextLabelEngine
from cli_anything.qcad.engines.clone_terminal_wires import CloneTerminalWiresEngine
from cli_anything.qcad.engines.cloud_clone import CloudCloneEngine
from cli_anything.qcad.engines.text_based_clone import TextBasedCloneEngine
from cli_anything.qcad.engines.extra_ops import ResizeBoundingBoxEngine, MarkSpareWiresEngine
from cli_anything.qcad.engines.geometry_ops import AddDimensionEngine, AddLeaderEngine, MoveEntityEngine
from cli_anything.qcad.utils.visual_verify import QcadRenderer
from cli_anything.qcad.utils.cloud_overlay import generate_cloud_overlay
from cli_anything.qcad.utils.decider import StructuredDecider, decider_enabled
from cli_anything.qcad.backends.dxf_structural import (
    mcp_leg_status, structural_audit as run_structural_audit,
)


class MarkupPipeline:
    """Run the full DWG markup pipeline using reusable task-type engines."""

    _engines = {
        "delete_clouded_entities": DeleteCloudedEntitiesEngine,
        "change_text_value": ChangeTextValueEngine,
        "add_text_label": AddTextLabelEngine,
        "clone_terminal_wires": CloneTerminalWiresEngine,
        "cloud_clone": CloudCloneEngine,
        "text_based_clone": TextBasedCloneEngine,
        "resize_bounding_box": ResizeBoundingBoxEngine,
        "mark_spare_wires": MarkSpareWiresEngine,
        "add_dimension": AddDimensionEngine,
        "add_leader": AddLeaderEngine,
        "move_entity": MoveEntityEngine,
    }

    def __init__(
        self,
        pdf_parser=None,
        converter=None,
        verifier=None,
        qcad_bin: Optional[str] = None,
        per_task_verify: bool = False,
        max_verify_retries: int = 1,
        decider: Optional[bool] = None,
        decider_model: Optional[str] = None,
        structural_audit: Optional[bool] = None,
    ):
        self.pdf_parser = pdf_parser
        self.converter = converter or DwgConverter(qcad_bin=qcad_bin)
        self.verifier = verifier
        self.qcad_bin = Path(qcad_bin) if qcad_bin else None
        self.per_task_verify = per_task_verify
        self.max_verify_retries = max_verify_retries
        # Per-task YES/NO checks route to the cheap structured-output
        # decider when enabled (VERIFY_DECIDER env, default on); the full
        # VLM verifier stays the fallback for every escalation.
        self._decider_on = decider if decider is not None else decider_enabled()
        self._decider = (StructuredDecider(model=decider_model)
                         if self._decider_on else None)
        # Structural third leg (ezdxf recover/audit/validate + invariants)
        # on the DXF the engines wrote; STRUCTURAL_AUDIT=0 disables it.
        self._structural_on = (structural_audit
                               if structural_audit is not None
                               else os.environ.get("STRUCTURAL_AUDIT", "1") != "0")
        self.max_engine_retries = 1
        self.planner = MarkupPlanner()

    def run(
        self,
        dwg_path: str,
        pdf_path: str,
        output_dwg: Optional[str] = None,
        overrides=None,
        artifacts_dir: Optional[str] = None,
        skip_vlm: bool = False,
        feedback: str = "",
        tier: str = "T1",
    ) -> Dict[str, Any]:
        output_dir = Path(artifacts_dir) if artifacts_dir else Path(output_dwg).parent if output_dwg else Path.cwd()
        output_dir.mkdir(parents=True, exist_ok=True)
        work = output_dir / "work"
        work.mkdir(parents=True, exist_ok=True)

        dwg_work = work / Path(dwg_path).name
        pdf_work = work / Path(pdf_path).name
        shutil.copy2(dwg_path, dwg_work)
        shutil.copy2(pdf_path, pdf_work)

        original_dxf = work / "original.dxf"
        if not self.converter.dwg_to_dxf(str(dwg_work), str(original_dxf)):
            return {"success": False, "error": "DWG→DXF conversion failed"}

        # Plan tasks (pass user feedback from redo comments)
        tasks = self.planner.plan(str(pdf_work), str(original_dxf),
                                  feedback=feedback)
        if not tasks:
            return {"success": False, "error": "No tasks generated from PDF annotations"}

        # Generate cloud detection overlay for diagnostics
        overlay_png = str(output_dir / "cloud_detection_overlay.png")
        try:
            from cli_anything.qcad.utils.cloud_overlay import generate_dwg_cloud_overlay
            generate_dwg_cloud_overlay(str(dwg_work), str(pdf_work), overlay_png,
                                       show_labels=False)
        except Exception as exc:
            # Non-fatal: overlay is diagnostic, pipeline should continue
            overlay_png = None

        # Sort tasks: mark spare FIRST (before deletes that share the same
        # cloud polygon and would delete the wires), then deletions, then
        # changes/adds.  Without this, a delete task with the same region as
        # a mark_spare task kills the wires before spare labels can be added.
        order = {
            "mark_spare_wires": 0,
            "delete_clouded_entities": 1,
            "resize_bounding_box": 2,
            "change_text_value": 3,
            "add_text_label": 4,
            "clone_terminal_wires": 5,
            "cloud_clone": 5,
        }
        tasks.sort(key=lambda t: (order.get(t.task_type, 6), t.task_id))

        # T3: execute the planned tasks against the original DWG, in DWG space.
        # The DXF above is only a planning artifact; nothing is written back
        # through it, so blocks, attributes and handles are not round-tripped.
        if tier == "T3":
            from cli_anything.qcad.backends.dwg_native import DwgNativeEngine
            if output_dwg:
                out_dwg = Path(output_dwg)
            else:
                out_dwg = output_dir / f"{Path(dwg_path).stem}_modified.dwg"
            engine = DwgNativeEngine(qcad_bin=self.qcad_bin)
            t3 = engine.run(str(dwg_work), [t.to_dict() for t in tasks], str(out_dwg))
            t3.update({
                "tier": "T3",
                "input_dwg": str(dwg_path),
                "input_pdf": str(pdf_path),
                "output_dwg": str(out_dwg),
                "tasks": [t.to_dict() for t in tasks],
            })
            (output_dir / "pipeline_report.json").write_text(
                json.dumps(t3, indent=2, default=str)
            )
            return t3

        # Apply agent-provided parameter overrides to specific tasks.
        # overrides is a dict: {"t002": {"tolerance": 1.5}, "t006": {"offset": 4.0}}
        if overrides:
            for task in tasks:
                task_overrides = overrides.get(task.task_id)
                if task_overrides:
                    task.parameters.update(task_overrides)

        # Generate drawing profile for auto-discovery
        from cli_anything.qcad.utils.drawing_profile import DrawingProfile
        profile = DrawingProfile.from_dxf(str(original_dxf))

        # Execute tasks with checkpoints
        current_dxf = str(original_dxf)
        task_reports: List[Dict[str, Any]] = []
        qcad_dir = str(self.qcad_bin.parent) if self.qcad_bin else None
        renderer = QcadRenderer(qcad_dir=qcad_dir)

        for task in tasks:
            next_dxf = str(work / f"checkpoint_{task.task_id}.dxf")
            report, attempt = self._execute_task_with_retry(
                current_dxf, task, next_dxf, profile=profile)
            task_reports.append(report)

            if report.get("success") and self.per_task_verify and self.verifier and not skip_vlm:
                verify_png = str(work / f"verify_{task.task_id}.png")
                renderer.compare(current_dxf, next_dxf, verify_png, converter=self.converter)
                vq = self._task_verification_prompt(task)
                ok, vlm = self._verify_task(next_dxf, vq, renderer)
                report["verify"] = {"pass": ok, "answer": vlm, "png": verify_png}
                if not ok:
                    report["success"] = False
                    report["error"] = report.get("error") or f"per-task verification failed for {task.task_id}"

            current_dxf = next_dxf

        final_dxf = str(work / "final.dxf")
        shutil.copy2(current_dxf, final_dxf)

        # Structural third leg: ezdxf recover/audit/validate plus the
        # repo's invariants (zero-height text, empty text, duplicate
        # handles, ...) on the DXF the engines wrote, before it is
        # exported to DWG.  Next to pixel diff and apply_audit, not a
        # replacement: it catches defects the other two legs cannot see.
        if self._structural_on:
            structural = run_structural_audit(final_dxf)
            structural["dwg_mcp"] = mcp_leg_status()
        else:
            structural = {"passed": True,
                          "skipped": "structural audit disabled "
                                     "(flag or STRUCTURAL_AUDIT=0)"}

        # Export to DWG
        if output_dwg:
            out_dwg = Path(output_dwg)
        else:
            out_dwg = output_dir / f"{Path(dwg_path).stem}_modified.dwg"
        if not self.converter.dxf_to_dwg(final_dxf, str(out_dwg)):
            return {"success": False, "error": "DXF→DWG export failed",
                    "structural": structural}

        # Compare original vs modified
        comparison_png = str(output_dir / "comparison.png")
        comparison = renderer.compare(str(dwg_work), str(out_dwg), comparison_png)

        # Optional final VLM verification
        vlm_report = None
        if not skip_vlm and self.verifier:
            try:
                vlm_report = self.verifier.verify(str(out_dwg), self._verification_prompt(tasks))
            except Exception:
                vlm_report = {"error": traceback.format_exc()}

        tasks_ok = all(r.get("success", False) for r in task_reports)
        structural_ok = structural.get("passed", True)
        report_data = {
            "success": tasks_ok and structural_ok,
            "input_dwg": str(dwg_path),
            "input_pdf": str(pdf_path),
            "output_dwg": str(out_dwg),
            "tasks": [t.to_dict() for t in tasks],
            "task_reports": task_reports,
            "comparison": comparison,
            "cloud_detection_overlay": overlay_png,
            "vlm_report": vlm_report,
            "structural": structural,
        }
        if not structural_ok:
            codes = sorted({d.get("code", "?") for d in structural.get("invariants", [])})
            detail = []
            if structural.get("recovered"):
                detail.append("file required recovery")
            if structural.get("audit_errors"):
                detail.append(f"{len(structural['audit_errors'])} audit error(s)")
            if structural.get("validate") is False:
                detail.append("validate() failed")
            if codes:
                detail.append(f"invariant defects: {', '.join(codes)}")
            msg = "structural audit failed"
            if detail:
                msg += ": " + "; ".join(detail)
            report_data["error"] = msg
        (output_dir / "pipeline_report.json").write_text(
            json.dumps(report_data, indent=2, default=str)
        )
        return report_data

    def _execute_task(self, input_dxf: str, task: Task, output_dxf: str,
                        params_override: Optional[Dict[str, Any]] = None,
                        profile=None) -> Dict[str, Any]:
        engine_cls = self._engines.get(task.task_type)
        if not engine_cls:
            shutil.copy2(input_dxf, output_dxf)
            return {"task_id": task.task_id, "success": False,
                    "error": f"no engine for {task.task_type}"}

        # Pass profile-discovered protected blocks to delete engine
        if profile and profile.protected_blocks and task.task_type == "delete_clouded_entities":
            engine = engine_cls(protected_block_names=profile.protected_blocks)
        else:
            engine = engine_cls()
        params = dict(task.parameters)
        # Pass the annotation text to the engine for pattern matching
        # (e.g., AddTextLabelEngine checks if text mentions "revision row")
        params.setdefault("text", task.text or "")
        # Pass task constraints (including USER FEEDBACK from redo comments)
        # so engines that read them can adjust behavior on re-runs.
        if task.constraints:
            params.setdefault("constraints", list(task.constraints))
        if params_override:
            params.update(params_override)
        if task.dxf_region:
            if task.task_type in ("delete_clouded_entities", "cloud_clone"):
                params.setdefault("regions", []).append(task.dxf_region)
            elif task.task_type == "mark_spare_wires":
                params["region"] = task.dxf_region
            elif task.task_type in ("change_text_value", "add_text_label"):
                if "point" not in params:
                    reg = task.dxf_region
                    # For add_text_label/change_text_value with a callout arrow,
                    # use the arrow tip (last vertex) as the target point —
                    # that's where the user pointed.
                    source = task.source_annotation or {}
                    arrow_verts = source.get("arrow_vertices") or source.get("cloud_vertices")
                    if arrow_verts and reg and reg.get("type") == "polygon" and reg.get("verts"):
                        # Last vertex = arrow tip in DXF space
                        dxf_verts = reg["verts"]
                        tip_dxf = dxf_verts[-1]
                        params["point"] = (tip_dxf[0], tip_dxf[1])
                        params["near_point"] = params["point"]
                    elif reg and reg.get("type") == "point":
                        params["point"] = reg["coords"]
                        params["near_point"] = reg["coords"]
                    elif reg.get("type") == "bbox":
                        c = reg["coords"]
                        params["point"] = (c[0], c[3])
                        params["near_point"] = params["point"]
                    elif reg.get("type") == "polygon":
                        bbox = reg.get("bbox")
                        if bbox:
                            params["point"] = (bbox[0], bbox[3])
                            params["near_point"] = params["point"]
                    elif reg.get("type") == "point":
                        params["point"] = reg["coords"]
                        params["near_point"] = reg["coords"]

        try:
            result = engine.run(input_dxf, params, output_dxf)
            # Engine may return success=False without writing output_dxf
            # (e.g. missing parameters).  Ensure a checkpoint exists so the
            # pipeline can continue to the next task.
            if not Path(output_dxf).exists():
                shutil.copy2(input_dxf, output_dxf)
            engine_success = result.get("success", True) if isinstance(result, dict) else True
            return {"task_id": task.task_id, "task_type": task.task_type,
                    "success": engine_success, **result}
        except Exception as e:
            shutil.copy2(input_dxf, output_dxf)
            return {"task_id": task.task_id, "task_type": task.task_type,
                    "success": False, "error": str(e),
                    "traceback": traceback.format_exc()}

    def _execute_task_with_retry(self, input_dxf: str, task: Task,
                                  output_dxf: str, profile=None) -> tuple:
        """Run task. If it fails, optionally perturb parameters and retry once."""
        report = self._execute_task(input_dxf, task, output_dxf, profile=profile)
        attempt = 1
        if not report.get("success") and self.max_engine_retries > 0:
            perturbed = self._perturb_params(task.task_type, dict(task.parameters), attempt)
            report = self._execute_task(input_dxf, task, output_dxf, perturbed, profile=profile)
            report["retried"] = True
            report["retry_params"] = perturbed
            attempt = 2
        return report, attempt

    def _perturb_params(self, task_type: str, params: Dict[str, Any],
                        attempt: int) -> Dict[str, Any]:
        """Adjust engine parameters to recover from failures or VLM rejection."""
        p = dict(params)
        if task_type == "delete_clouded_entities":
            # Be more conservative: shrink tolerance to avoid over-deletion
            p["tolerance"] = p.get("tolerance", 0.0) - 0.5 * attempt
        elif task_type == "resize_bounding_box":
            # Expand the search margin
            p["margin"] = p.get("margin", 0.0) + 2.0 * attempt
        elif task_type == "change_text_value":
            p["fuzzy"] = True
            p["threshold"] = max(0.5, p.get("threshold", 0.9) - 0.2 * attempt)
        elif task_type == "mark_spare_wires":
            p["label_offset"] = p.get("label_offset", 2.0) + 2.0 * attempt
        elif task_type in ("clone_terminal_wires", "cloud_clone"):
            p["tolerance"] = p.get("tolerance", 1.0) + 1.0 * attempt
        elif task_type == "add_text_label":
            p["height"] = p.get("height", 2.5) * (1 + 0.2 * attempt)
        elif task_type in ("add_dimension", "add_leader"):
            p["offset"] = p.get("offset", 5.0) + 2.0 * attempt
        elif task_type == "move_entity":
            p["tol"] = p.get("tol", 5.0) + 3.0 * attempt
        return p

    def _verify_task(self, dwg_path: str, question: str, renderer) -> tuple:
        """Per-task YES/NO verification: decider first, full VLM fallback.

        The per-task prompt forces a YES/NO answer, so it is bounded and
        routes to the cheap structured-output decider.  Only a definite
        verdict (yes/no with evidence) decides; an unknown verdict,
        malformed JSON or a failed decider call falls through to the full
        VLM verifier untouched.  Decider problems never break the run.
        """
        if self._decider_on and self._decider is not None and renderer is not None:
            png = str(Path(dwg_path).with_suffix("")) + "_decider_render.png"
            try:
                if renderer.render(dwg_path, png):
                    verdict = self._decider.decide(question, png)
                    if verdict.passed is not None:
                        return verdict.passed, (f"(decider:{verdict.model}) "
                                                f"{verdict.evidence}")
            except Exception:
                pass  # fall through to the full VLM path
        return self._verify_with_retry(dwg_path, question)

    def _verify_with_retry(self, dwg_path: str, question: str) -> tuple:
        for attempt in range(self.max_verify_retries):
            try:
                result = self.verifier.verify(dwg_path, question)
                answer = str(result.get("answer", "")).lower()
                ok = "yes" in answer[:80]
                return ok, result.get("answer")
            except Exception as e:
                if attempt == self.max_verify_retries - 1:
                    return False, f"VLM verification error after {self.max_verify_retries} attempts: {e}"
        return False, "verification failed"

    def _task_verification_prompt(self, task: Task) -> str:
        action = task.task_type.replace("_", " ")
        region = task.dxf_region
        region_desc = ""
        if region:
            bbox = region.get("bbox")
            if bbox:
                region_desc = f" in region {bbox}"
        return (
            f"Verify the CAD drawing after this operation: {action}{region_desc}. "
            f"Instruction was: '{task.text}'. Confirm the change looks correct and "
            "no unintended entities were modified. Answer YES or NO."
        )

    def _verification_prompt(self, tasks: List[Task]) -> str:
        actions = ", ".join(sorted({t.task_type for t in tasks}))
        return (
            f"Verify this CAD drawing after applying these operations: {actions}. "
            "Confirm no over-deletion, terminal blocks and title blocks preserved, "
            "text changes applied, and cloned geometry is clean with no duplicate arcs. "
            "Answer YES or NO."
        )

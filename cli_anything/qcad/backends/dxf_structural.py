"""ezdxf structural audit: the third verification leg, next to pixels and ops.

The verification loop today has two legs: pixel diff (visual_verify renders
and compares) and apply_audit (every op checked against the re-read file).
Both look at the drawing from the outside.  This leg reads the DXF itself
and catches structural defects neither of them can see:

  * a file that only recovers (strict ezdxf read fails) — corrupted by a
    round-trip;
  * unrecoverable ezdxf audit errors;
  * TEXT entities with zero/missing height — the "text added without a
    height, exports as empty text" bug class apply_audit documents; the
    entity carries the text, so the op audit passes, and pixels may never
    show it;
  * empty TEXT/MTEXT content for the same reason;
  * duplicate entity handles (break any re-import);
  * non-finite coordinates and non-positive radii;
  * entities on undefined layers, INSERTs referencing missing blocks.

Calibration note: benign audit *fixes* happen in real QCAD files (e.g. an
orphan PLOTSETTINGS dict entry, audit code 202).  They are reported but do
not fail the leg; only errors, recovery, validate failure and the
invariants above do.  Verified 2026-12-25 against example_panel_layout.dxf
(1 benign fix, passes) and a DWG-converted DXF (fully clean, passes).

DWG side: this leg is DXF-only by nature.  The equivalent QCAD-side leg is
the MCP problem-check (backends/qcad_mcp.run_check, mcp-check/mcp-gate
CLI), which checks the drawing open in QCAD; it is the applicable tool
whenever the interactive MCP layer is in use.  mcp_leg_status() reports
whether that leg is available on this machine.
"""
from __future__ import annotations

import math
from collections import Counter
from typing import Any, Dict, List, Optional

try:
    import ezdxf
    from ezdxf import recover as ezdxf_recover
except ImportError:  # pragma: no cover - ezdxf is a hard dependency
    ezdxf = None
    ezdxf_recover = None


# Invariant defect codes (reported in "invariants", each fails the leg).
CODE_ZERO_HEIGHT = "zero_height_text"
CODE_EMPTY_TEXT = "empty_text"
CODE_DUP_HANDLE = "duplicate_handle"
CODE_BAD_COORDS = "bad_coordinates"
CODE_UNDEFINED_LAYER = "undefined_layer"
CODE_MISSING_BLOCK = "missing_block"


def _is_finite(*values) -> bool:
    return all(isinstance(v, (int, float)) and math.isfinite(v) for v in values)


def _entity_bad_coords(ent) -> bool:
    """True when an entity carries non-finite coords or a bad radius."""
    t = ent.dxftype()
    try:
        if t in ("LINE",):
            s, e = ent.dxf.start, ent.dxf.end
            return not (_is_finite(s.x, s.y, e.x, e.y))
        if t in ("CIRCLE", "ARC"):
            c = ent.dxf.center
            if not _is_finite(c.x, c.y):
                return True
            r = ent.dxf.radius
            return not (isinstance(r, (int, float)) and r > 0 and math.isfinite(r))
        if t == "ELLIPSE":
            c = ent.dxf.center
            if not _is_finite(c.x, c.y):
                return True
            ma = ent.dxf.major_axis
            if not _is_finite(ma.x, ma.y, ma.z):
                return True
            if not (math.isfinite(ma.magnitude) and ma.magnitude > 0):
                return True
            ratio = ent.dxf.ratio
            return not (isinstance(ratio, (int, float))
                        and 0 < ratio <= 1 and math.isfinite(ratio))
        if t == "LWPOLYLINE":
            for x, y, *_ in ent.get_points("xy"):
                if not _is_finite(x, y):
                    return True
            return False
        if t == "POLYLINE":
            for v in ent.vertices:
                loc = v.dxf.location
                if not _is_finite(loc.x, loc.y):
                    return True
            return False
        if t in ("TEXT", "INSERT"):
            p = ent.dxf.insert
            return not _is_finite(p.x, p.y)
        if t == "POINT":
            p = ent.dxf.position
            return not _is_finite(p.x, p.y, p.z)
        if t == "SPLINE":
            for attr in ("control_points", "fit_points"):
                for v in (getattr(ent.dxf, attr, None) or []):
                    if not _is_finite(v.x, v.y, v.z):
                        return True
            return False
    except Exception:
        # An entity whose coords cannot even be read is itself a defect.
        return True
    return False


def structural_audit(dxf_path: str) -> Dict[str, Any]:
    """Run the structural leg on a DXF file.

    Returns a dict with:
      passed          bool — False only for real structural defects
      skipped         reason string when the leg could not run at all
      recovered       True when the strict read failed and recovery was needed
      read_error      strict-read failure message ("" on clean read)
      audit_fixes     benign ezdxf audit repairs (reported, not gating)
      audit_errors    unrecoverable ezdxf audit errors (gating)
      validate        doc.validate() result (False gates)
      invariants      list of {"code", "entity", "detail"} defects (gating)
      entity_counts   modelspace entity type counts (informational)

    Limitation: a TEXT entity missing the height attribute entirely reads
    back with ezdxf's synthesized default height (2.5), so only explicit
    zero/invalid heights are caught; hand-written files omitting group 40
    slip through.
    """
    result: Dict[str, Any] = {
        "passed": True,
        "skipped": "",
        "recovered": False,
        "read_error": "",
        "audit_fixes": [],
        "audit_errors": [],
        "validate": None,
        "invariants": [],
        "entity_counts": {},
    }
    if ezdxf is None:
        result["passed"] = True
        result["skipped"] = "ezdxf not installed"
        return result

    doc = None
    auditor = None
    try:
        doc = ezdxf.readfile(dxf_path)
    except Exception as e:
        result["read_error"] = f"{type(e).__name__}: {e}"
        if ezdxf_recover is None:
            result["passed"] = False
            return result
        try:
            doc, auditor = ezdxf_recover.readfile(dxf_path)
            result["recovered"] = True
        except Exception as re_:
            result["passed"] = False
            result["read_error"] += f" | recovery failed: {re_}"
            return result

    if doc is None:
        result["passed"] = False
        return result

    # Repo-specific invariants over modelspace + blocks.  This runs BEFORE
    # the ezdxf audit on purpose: the audit mutates the document (e.g. it
    # deletes entities carrying duplicate handles), and the leg must report
    # the file as written, not as the audit left it.
    defects: List[Dict[str, Any]] = []
    counts: Counter = Counter()
    seen_handles: Dict[str, str] = {}
    layer_names: set = {"0"}  # layer 0 always exists in a usable drawing

    def _scan_handles(entity_iter, scope: str):
        """Duplicate-handle check.  Runs over anonymous blocks too: the
        module contract gates duplicate handles wherever they appear."""
        for ent in entity_iter:
            handle = str(getattr(ent.dxf, "handle", "") or "")
            if not handle:
                continue
            if handle in seen_handles:
                defects.append({
                    "code": CODE_DUP_HANDLE, "entity": scope,
                    "detail": f"handle {handle} used by {seen_handles[handle]} "
                              f"and {scope} {ent.dxftype()}",
                })
            else:
                seen_handles[handle] = f"{scope} {ent.dxftype()}"

    def _scan(entity_iter, scope: str):
        entity_iter = list(entity_iter)
        _scan_handles(entity_iter, scope)
        for ent in entity_iter:
            counts[ent.dxftype()] += 1
            handle = str(getattr(ent.dxf, "handle", "") or "")

            t = ent.dxftype()
            if t == "TEXT":
                height = ent.dxf.height
                if not (isinstance(height, (int, float))
                        and height > 0 and math.isfinite(height)):
                    defects.append({
                        "code": CODE_ZERO_HEIGHT, "entity": scope,
                        "detail": f"TEXT handle {handle} has height {height!r}",
                    })
                txt = ent.dxf.text or ""
                if not txt.strip():
                    defects.append({
                        "code": CODE_EMPTY_TEXT, "entity": scope,
                        "detail": f"TEXT handle {handle} is empty",
                    })
            elif t == "MTEXT":
                txt = ent.text or ""
                if not txt.strip():
                    defects.append({
                        "code": CODE_EMPTY_TEXT, "entity": scope,
                        "detail": f"MTEXT handle {handle} is empty",
                    })

            layer = getattr(ent.dxf, "layer", None)
            if layer and layer not in layer_names:
                defects.append({
                    "code": CODE_UNDEFINED_LAYER, "entity": scope,
                    "detail": f"{t} handle {handle} on undefined layer {layer!r}",
                })

            if t == "INSERT":
                try:
                    if doc.blocks.get(ent.dxf.name) is None:
                        defects.append({
                            "code": CODE_MISSING_BLOCK, "entity": scope,
                            "detail": f"INSERT handle {handle} references "
                                      f"missing block {ent.dxf.name!r}",
                        })
                except Exception:
                    defects.append({
                        "code": CODE_MISSING_BLOCK, "entity": scope,
                        "detail": f"INSERT handle {handle} references "
                                  f"missing block {ent.dxf.name!r}",
                    })

            if _entity_bad_coords(ent):
                defects.append({
                    "code": CODE_BAD_COORDS, "entity": scope,
                    "detail": f"{t} handle {handle} has non-finite coords "
                              f"or invalid radius",
                })

    try:
        layer_names.clear()
        layer_names.update(l.dxf.name for l in doc.layers)
        layer_names.add("0")
        _scan(doc.modelspace(), "modelspace")
        for block in doc.blocks:
            if block.name in ("*Model_Space", "*Paper_Space"):
                # Layout blocks: modelspace was fully scanned above;
                # paper space is not part of the T1 editing path.
                continue
            if block.name.startswith("*"):
                # Anonymous blocks (*Attribute_Def and friends) hold no
                # user geometry worth gating on, but the duplicate-handle
                # contract covers them too.
                _scan_handles(block, f"block {block.name}")
                continue
            _scan(block, f"block {block.name}")
    except Exception as e:
        defects.append({"code": "scan_crashed", "entity": None,
                        "detail": str(e)})

    result["invariants"] = defects
    result["entity_counts"] = dict(counts)

    # ezdxf audit pass.  Errors gate; fixes are reported (benign repairs
    # like orphan PLOTSETTINGS entries happen in real QCAD files).
    try:
        aud = doc.audit()
        result["audit_fixes"] = [
            {"code": f.code, "message": f.message} for f in aud.fixes
        ]
        result["audit_errors"] = [
            {"code": f.code, "message": f.message} for f in aud.errors
        ]
    except Exception as e:
        result["audit_errors"] = [{"code": -1, "message": f"audit crashed: {e}"}]

    # Validator pass.  validate() internally re-runs the audit on the
    # (now repaired) document, so its verdict describes the post-repair
    # view and the audit cost is paid twice — accepted deliberately: the
    # spec asks for a distinct validator pass, and every gating defect is
    # already caught pre-audit above, so no false pass is possible.
    # print_report=False keeps --json stdout parseable.
    try:
        result["validate"] = bool(doc.validate(print_report=False))
    except Exception as e:
        result["validate"] = None
        result["invariants"].append(
            {"code": "validate_crashed", "entity": None, "detail": str(e)})

    # Verdict: recovery needed, audit errors, validate failure or any
    # invariant defect fails the leg.  Benign audit fixes do not.
    result["passed"] = not (
        result["recovered"]
        or result["audit_errors"]
        or result["validate"] is False
        or defects
    )
    return result


def mcp_leg_status(host: Optional[str] = None,
                   port: Optional[int] = None) -> Dict[str, Any]:
    """Is the QCAD-side structural leg (MCP problem-check) available?

    The MCP problem-check inspects the drawing open in QCAD, so it is the
    DWG-side counterpart of this leg whenever the interactive MCP layer is
    in use.  Reports availability only; it never gates a batch run.
    """
    try:
        from cli_anything.qcad.backends.qcad_mcp import QcadMcpClient
        client = QcadMcpClient(host=host, port=port)
        client.initialize()
        return {"available": True, "url": client.url}
    except Exception as e:
        return {"available": False, "reason": str(e)}
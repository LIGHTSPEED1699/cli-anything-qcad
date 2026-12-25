"""CLI entry point for cli-anything-qcad."""
import glob
import json
import sys
from pathlib import Path

import click

from cli_anything.qcad.backends.dwg_converter import DwgConverter
from cli_anything.qcad.core.session import JobSession
from cli_anything.qcad.pipelines.markup_pipeline import MarkupPipeline
from cli_anything.qcad.utils.pdf_parser import PdfAnnotationParser
from cli_anything.qcad.utils.render import QcadRenderer
from cli_anything.qcad.utils.visual_verifier import QcadVlmVerifier


class VisualVerifier:
    """High-level wrapper: render DWG and ask a yes/no VLM question."""

    def __init__(self, renderer=None, qcad_bin: str = None, model: str = None):
        self.qcad_bin = qcad_bin
        self.model = model
        if renderer is not None:
            self.renderer = renderer
        else:
            self.renderer = QcadRenderer(qcad_bin=qcad_bin)

    def verify(self, dwg_path: str, question: str) -> dict:
        qcad_bin = self.qcad_bin
        if not qcad_bin and hasattr(self.renderer, 'qcad_dir'):
            qcad_bin = str(self.renderer.qcad_dir / 'qcad')
        verifier = QcadVlmVerifier(qcad_bin=qcad_bin, model=self.model)
        return verifier.verify(dwg_path, question)


@click.group(invoke_without_command=True)
@click.option("--json", "json_output", is_flag=True, help="Emit machine-readable JSON.")
@click.option("--qcad", default=None, help="Path to QCAD binary.")
@click.option("--oda", default=None, help="Path to ODAFileConverter binary.")
@click.option("--overrides", default=None, help="JSON file with handle overrides for cloud deletion.")
@click.pass_context
def cli(ctx, json_output, qcad, oda, overrides):
    """CLI-Anything harness for QCAD: PDF markup → verified DWG."""
    ctx.ensure_object(dict)
    ctx.obj["json_output"] = json_output
    ctx.obj["qcad"] = qcad
    ctx.obj["oda"] = oda
    ctx.obj["overrides"] = overrides
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())


@cli.command()
@click.argument("dwg_path")
@click.argument("pdf_path")
@click.option("--output", "-o", default=None, help="Output DWG path.")
@click.option("--artifacts", "-a", default=None, help="Directory to save per-step artifacts.")
@click.option("--skip-vlm", is_flag=True, help="Skip final and per-task VLM verification calls.")
@click.option("--per-task-vlm", is_flag=True, help="Run VLM verification after each successful task.")
@click.option("--dry-run", is_flag=True, help="Plan only, do not execute edits.")
@click.option("--tier", default="T1",
              help="Execution tier. T3 edits the DWG natively, without the DXF round-trip.")
@click.option("--decider/--no-decider", "decider", default=None,
              help="Route per-task yes/no checks to the cheap structured-output "
                   "decider (default: on, env VERIFY_DECIDER=0 disables).")
@click.option("--decider-model", default=None,
              help="Decider model (env: DECIDER_MODEL, default deepseek-v4.1-flash:cloud).")
@click.option("--structural-audit/--no-structural-audit", "structural_audit", default=None,
              help="Run the ezdxf structural audit leg on the output DXF "
                   "(default: on, env STRUCTURAL_AUDIT=0 disables).")
@click.pass_context
def apply(ctx, dwg_path, pdf_path, output, artifacts, skip_vlm, per_task_vlm, dry_run, tier,
          decider, decider_model, structural_audit):
    """Apply PDF markups to a DWG file and verify the result."""
    converter = DwgConverter(qcad_bin=ctx.obj.get("qcad"), oda_converter=ctx.obj.get("oda"))
    overrides = None
    if ctx.obj.get("overrides"):
        with open(ctx.obj.get("overrides")) as f:
            overrides = json.load(f)

    renderer = QcadRenderer(qcad_bin=ctx.obj.get("qcad"))
    verifier = VisualVerifier(renderer=renderer)

    if dry_run:
        parser = PdfAnnotationParser()
        annotations = parser.parse(pdf_path)
        from cli_anything.qcad.core.categories import classify
        plan = []
        for annot in annotations:
            cat = classify(annot.get("text", ""))
            plan.append({"text": annot.get("text"), "category": cat.name, "tier": cat.default_tier})
        _emit(ctx, {"dry_run": True, "plan": plan})
        return

    pipeline = MarkupPipeline(
        pdf_parser=PdfAnnotationParser(),
        converter=converter,
        verifier=verifier,
        qcad_bin=ctx.obj.get("qcad"),
        per_task_verify=per_task_vlm,
        decider=decider,
        decider_model=decider_model,
        structural_audit=structural_audit,
    )
    job = pipeline.run(dwg_path, pdf_path, output_dwg=output, overrides=overrides,
                       artifacts_dir=artifacts, skip_vlm=skip_vlm, tier=tier)
    _emit(ctx, job)


@cli.command()
@click.argument("directory")
@click.option("--output-dir", "-o", required=True, help="Base directory for batch results.")
@click.option("--pattern", "-p", default="*.dwg", help="DWG file glob pattern.")
@click.option("--pdf-suffix", default=".pdf", help="Suffix to map DWG → PDF markup file.")
@click.option("--skip-vlm", is_flag=True, help="Skip VLM verification calls.")
@click.option("--per-task-vlm", is_flag=True, help="Run VLM verification after each task.")
@click.option("--decider/--no-decider", "decider", default=None,
              help="Route per-task yes/no checks to the cheap structured-output "
                   "decider (default: on, env VERIFY_DECIDER=0 disables).")
@click.option("--decider-model", default=None,
              help="Decider model (env: DECIDER_MODEL, default deepseek-v4.1-flash:cloud).")
@click.option("--structural-audit/--no-structural-audit", "structural_audit", default=None,
              help="Run the ezdxf structural audit leg on the output DXF "
                   "(default: on, env STRUCTURAL_AUDIT=0 disables).")
@click.pass_context
def batch(ctx, directory, output_dir, pattern, pdf_suffix, skip_vlm, per_task_vlm,
          decider, decider_model, structural_audit):
    """Run the apply pipeline on every DWG file in a directory."""
    base = Path(directory)
    out_base = Path(output_dir)
    out_base.mkdir(parents=True, exist_ok=True)

    converter = DwgConverter(qcad_bin=ctx.obj.get("qcad"), oda_converter=ctx.obj.get("oda"))
    renderer = QcadRenderer(qcad_bin=ctx.obj.get("qcad"))
    verifier = VisualVerifier(renderer=renderer)

    pipeline = MarkupPipeline(
        pdf_parser=PdfAnnotationParser(),
        converter=converter,
        verifier=verifier,
        qcad_bin=ctx.obj.get("qcad"),
        per_task_verify=per_task_vlm,
        decider=decider,
        decider_model=decider_model,
        structural_audit=structural_audit,
    )

    results = []
    for dwg_path in sorted(base.glob(pattern)):
        pdf_path = dwg_path.with_suffix(pdf_suffix)
        if not pdf_path.exists():
            pdf_path = Path(str(dwg_path).replace('.dwg', pdf_suffix))
        if not pdf_path.exists():
            results.append({"input_dwg": str(dwg_path), "success": False,
                            "error": f"PDF not found: {pdf_path}"})
            continue
        job_out = out_base / dwg_path.stem
        out_dwg = job_out / f"{dwg_path.stem}_modified.dwg"
        try:
            job = pipeline.run(str(dwg_path), str(pdf_path), output_dwg=str(out_dwg),
                               artifacts_dir=str(job_out), skip_vlm=skip_vlm)
            results.append({"input_dwg": str(dwg_path), "success": job.get("success"),
                            "output_dwg": str(out_dwg)})
        except Exception as e:
            results.append({"input_dwg": str(dwg_path), "success": False, "error": str(e)})

    summary = {
        "total": len(results),
        "passed": sum(1 for r in results if r.get("success")),
        "failed": sum(1 for r in results if not r.get("success")),
        "results": results,
    }
    _emit(ctx, summary)


@cli.command()
@click.argument("dwg_path")
@click.argument("dxf_path")
@click.pass_context
def dwg2dxf(ctx, dwg_path, dxf_path):
    """Convert DWG to DXF."""
    converter = DwgConverter(qcad_bin=ctx.obj.get("qcad"), oda_converter=ctx.obj.get("oda"))
    success = converter.dwg_to_dxf(dwg_path, dxf_path)
    _emit(ctx, {"success": success, "dxf": dxf_path})


@cli.command()
@click.argument("dxf_path")
@click.argument("dwg_path")
@click.pass_context
def dxf2dwg(ctx, dxf_path, dwg_path):
    """Convert DXF to DWG."""
    converter = DwgConverter(qcad_bin=ctx.obj.get("qcad"), oda_converter=ctx.obj.get("oda"))
    success = converter.dxf_to_dwg(dxf_path, dwg_path)
    _emit(ctx, {"success": success, "dwg": dwg_path})


@cli.command()
@click.argument("pdf_path")
@click.pass_context
def parse(ctx, pdf_path):
    """Extract actionable annotations from a PDF markup file."""
    parser = PdfAnnotationParser()
    annotations = parser.parse(pdf_path)
    _emit(ctx, {"annotations": annotations})


@cli.command()
@click.argument("dwg_path")
@click.option("--out", "-o", required=True, help="Output PNG path.")
@click.pass_context
def render(ctx, dwg_path, out):
    """Render a DWG/DXF to PNG."""
    renderer = QcadRenderer(qcad_bin=ctx.obj.get("qcad"))
    success = renderer.render(dwg_path, out)
    _emit(ctx, {"success": success, "png": out})


@cli.command()
@click.argument("dwg_path")
@click.option("--question", "-q", required=True, help="Question for VLM verification.")
@click.option("--model", default=None, help="Vision model override.")
@click.pass_context
def verify(ctx, dwg_path, question, model):
    """Render DWG and ask a VLM a yes/no verification question."""
    from cli_anything.qcad.utils.visual_verifier import QcadVlmVerifier
    verifier = QcadVlmVerifier(qcad_bin=ctx.obj.get("qcad"), model=model)
    result = verifier.verify(dwg_path, question)
    _emit(ctx, result)


@cli.command("mcp-status")
@click.option("--host", default=None, help="MCP host (env: QCAD_MCP_HOST).")
@click.option("--port", type=int, default=None, help="MCP port (env: QCAD_MCP_PORT).")
@click.pass_context
def mcp_status(ctx, host, port):
    """Check whether the QCAD MCP server is up, and report the active drawing."""
    from cli_anything.qcad.backends.qcad_mcp import QcadMcpClient, McpError, drawing_info
    try:
        client = QcadMcpClient(host=host, port=port)
    except ValueError as e:
        _emit(ctx, {"running": False, "error": str(e)})
        return
    try:
        server = client.initialize()
        out = {"running": True, "url": client.url, "server": server}
        try:
            out["drawing"] = drawing_info(client)
        except McpError as e:
            out["drawing"] = {"error": str(e)}
    except McpError as e:
        out = {"running": False, "url": client.url, "error": str(e)}
    _emit(ctx, out)


@cli.command("mcp-tools")
@click.option("--host", default=None, help="MCP host (env: QCAD_MCP_HOST).")
@click.option("--port", type=int, default=None, help="MCP port (env: QCAD_MCP_PORT).")
@click.pass_context
def mcp_tools(ctx, host, port):
    """List the tools the QCAD MCP server exposes."""
    from cli_anything.qcad.backends.qcad_mcp import QcadMcpClient, McpError
    try:
        client = QcadMcpClient(host=host, port=port)
    except ValueError as e:
        _emit(ctx, {"error": str(e)})
        return
    try:
        tools = client.list_tools()
    except McpError as e:
        _emit(ctx, {"error": str(e)})
        return
    _emit(ctx, {"count": len(tools),
                "tools": [{"name": t.get("name"),
                           "description": (t.get("description") or "")} for t in tools]})


@cli.command("mcp-check")
@click.option("--checks", default=None,
              help="Comma-separated check subset (default: all). One or more of: "
                   "unclosed_polylines, zero_length_entities, duplicate_entities, "
                   "empty_layers, entities_on_layer_0, annotation_on_geometry_layers, "
                   "layer_naming.")
@click.option("--layer-name-pattern", default=None,
              help="Regex every layer name must match (enables the layer_naming check).")
@click.option("--host", default=None, help="MCP host (env: QCAD_MCP_HOST).")
@click.option("--port", type=int, default=None, help="MCP port (env: QCAD_MCP_PORT).")
@click.pass_context
def mcp_check(ctx, checks, layer_name_pattern, host, port):
    """Problem gate: drawing-health checks on the drawing open in QCAD."""
    from cli_anything.qcad.backends.qcad_mcp import (ALL_CHECKS, QcadMcpClient,
                                                      McpError, run_check)
    check_list = checks.split(",") if checks else None
    if check_list:
        unknown = [c for c in check_list if c not in ALL_CHECKS]
        if unknown:
            _emit(ctx, {"error": "unknown check(s): {}. Known checks: {}".format(
                unknown, sorted(ALL_CHECKS))})
            return
    try:
        client = QcadMcpClient(host=host, port=port)
    except ValueError as e:
        _emit(ctx, {"error": str(e)})
        return
    try:
        report = run_check(client, checks=check_list,
                           layer_name_pattern=layer_name_pattern)
    except McpError as e:
        _emit(ctx, {"error": str(e)})
        return
    _emit(ctx, report)


@cli.command("mcp-call")
@click.argument("tool")
@click.argument("args_json", required=False, default="{}",
              help="Tool arguments as a JSON object. Some edit tools preview by "
                   "default (modify_entities and delete_entities change nothing "
                   "unless apply=true); add_entities always applies.")
@click.option("--host", default=None, help="MCP host (env: QCAD_MCP_HOST).")
@click.option("--port", type=int, default=None, help="MCP port (env: QCAD_MCP_PORT).")
@click.pass_context
def mcp_call(ctx, tool, args_json, host, port):
    """Call an MCP tool directly: structured reads, measures, dry-run edits."""
    from cli_anything.qcad.backends.qcad_mcp import QcadMcpClient, McpError
    try:
        arguments = json.loads(args_json)
    except ValueError as e:
        _emit(ctx, {"error": "invalid args JSON: {}".format(e)})
        return
    if not isinstance(arguments, dict):
        _emit(ctx, {"error": "args must be a JSON object"})
        return
    try:
        client = QcadMcpClient(host=host, port=port)
    except ValueError as e:
        _emit(ctx, {"error": str(e)})
        return
    try:
        result = client.call_tool(tool, arguments)
    except McpError as e:
        _emit(ctx, {"tool": tool, "error": str(e)})
        return
    _emit(ctx, {"tool": tool, "result": result})


@cli.command("mcp-gate")
@click.argument("tool")
@click.argument("args_json", required=False, default="{}",
              help="Tool arguments as a JSON object.")
@click.option("--checks", default=None,
              help="Comma-separated tracked checks (default: unclosed_polylines,"
                   "duplicate_entities,entities_on_layer_0).")
@click.option("--host", default=None, help="MCP host (env: QCAD_MCP_HOST).")
@click.option("--port", type=int, default=None, help="MCP port (env: QCAD_MCP_PORT).")
@click.pass_context
def mcp_gate(ctx, tool, args_json, checks, host, port):
    """Run an edit tool between pre/post problem-check sweeps.

    Exit codes: 0 = no regression; 1 = a tracked check got worse;
    2 = the gate could not complete (bad args, unknown check name, server
    error, or post-sweep failure - with the latter the edit itself may still
    have been applied; see post_sweep_error in the output)."""
    from cli_anything.qcad.backends.qcad_mcp import (ALL_CHECKS, QcadMcpClient,
                                                      McpError, run_gated_edit)
    try:
        arguments = json.loads(args_json)
    except ValueError as e:
        _emit(ctx, {"error": "invalid args JSON: {}".format(e)})
        ctx.exit(2)
        return
    if not isinstance(arguments, dict):
        _emit(ctx, {"error": "args must be a JSON object"})
        ctx.exit(2)
        return
    check_list = checks.split(",") if checks else None
    if check_list:
        unknown = [c for c in check_list if c not in ALL_CHECKS]
        if unknown:
            _emit(ctx, {"error": "unknown check(s): {}. Known checks: {}".format(
                unknown, sorted(ALL_CHECKS))})
            ctx.exit(2)
            return
    try:
        client = QcadMcpClient(host=host, port=port)
    except ValueError as e:
        _emit(ctx, {"error": str(e)})
        ctx.exit(2)
        return
    try:
        out = run_gated_edit(client, tool, arguments, checks=check_list)
    except McpError as e:
        _emit(ctx, {"tool": tool, "error": str(e)})
        ctx.exit(2)
        return
    _emit(ctx, out)
    if out["verdict"] is None:
        ctx.exit(2)
    if not out["verdict"]["passed"]:
        ctx.exit(1)


def _emit(ctx, data):
    if ctx.obj.get("json_output"):
        click.echo(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    else:
        for k, v in data.items():
            click.echo(f"{k}: {v}")


def entrypoint(argv=None):
    return cli.main(args=argv, prog_name="cli-anything-qcad", standalone_mode=False)


if __name__ == "__main__":
    sys.exit(entrypoint())

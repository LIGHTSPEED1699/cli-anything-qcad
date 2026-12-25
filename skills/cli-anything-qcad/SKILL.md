---
title: CLI-Anything QCAD
---

## Overview

CLI-Anything harness for QCAD. Applies PDF markups to a DWG file through a categorized, tier-routed pipeline and verifies the result visually.

## When to use

- You have a DWG file and a PDF print with markup annotations.
- You want an agent to interpret the markups, apply the edits deterministically, and verify the output.
- You want repeatable DWG modification workflows instead of one-off scripts.

## Commands

- `cli-anything-qcad apply <dwg> <pdf> [-o <out>] [--json]`
- `cli-anything-qcad dwg2dxf <dwg> <dxf>`
- `cli-anything-qcad dxf2dwg <dxf> <dwg>`
- `cli-anything-qcad parse <pdf> [--json]`
- `cli-anything-qcad render <dwg/dxf> --out <png>`
- `cli-anything-qcad --json mcp-status`
- `cli-anything-qcad --json mcp-tools`
- `cli-anything-qcad --json mcp-check [--checks a,b,c]`
- `cli-anything-qcad --json mcp-call <tool> ['<args-json>']`
- `cli-anything-qcad --json mcp-gate <tool> ['<args-json>'] [--checks a,b,c]`

## MCP verification layer (QCAD 27.x)

QCAD 27.x ships an experimental MCP server that speaks JSON-RPC 2.0 over HTTP
(`http://127.0.0.1:3907/mcp`, localhost only). The `mcp-*` commands are the
interactive verification layer next to the headless batch backbone: drawing
health checks, structured entity reads, and dry-run-default edits on the
drawing that is open in a running QCAD GUI session.

- Start the server per GUI session: Misc > MCP > Start, or press Ctrl+M, type
  `mcpstart`, Enter (the 27.1 menu does not respond to synthetic clicks).
- `mcp-check` runs the problem checks (unclosed polylines, duplicate entities,
  geometry on layer 0, ...) on the active drawing.
- `mcp-gate <tool>` wraps an edit tool with pre/post sweeps. Exit codes: 0 no
  regression, 1 a tracked check got worse, 2 the gate could not complete (the
  edit may still have been applied; see `post_sweep_error`). Edit tool dry-run
  behavior varies: `modify_entities` and `delete_entities` preview unless
  `apply: true`; `add_entities` always applies.
- Host/port: `--host`/`--port` flags or `QCAD_MCP_HOST`/`QCAD_MCP_PORT`.

Caveats, all measured on 27.1: one QCAD window serves one port; QCAD cannot
answer while a dialog is open; everything read is sent to the assistant in the
conversation (keep queries narrow, mind privacy and size); and MCP does not
verify the file written to disk — that stays the headless backbone's job
(`apply` + `apply_audit`). Use MCP to check and debug, the backbone to produce.

## Pipeline

1. Parse PDF annotations.
2. Convert DWG → DXF.
3. Classify each annotation into a modification category.
4. Route to backend tier:
   - T1 `ezdxf` for text/property edits and deletions.
   - T2 QCAD ECMAScript for moves/clones/reorders/adds/block swaps.
   - T3 ODA round-trip for DWG fidelity.
   - T4 VLM + X11 for ambiguous instructions.
5. Execute edits.
6. Render original + modified → pixel diff + VLM semantic verify.
7. Export verified DXF → DWG.

## Requirements

- Python 3.10+
- QCAD Professional for Linux or ODA File Converter
- `pip install -e .` installs the package

## Note

This is an early scaffold. Backend implementations are being ported from `QCAD-VLM-automation`.

"""QCAD MCP client: the interactive verification layer next to the headless backbone.

QCAD 27.x ships an experimental MCP server (Misc > MCP > Start). Measured on
27.1.0: it speaks JSON-RPC 2.0 over plain HTTP POST to http://127.0.0.1:3907/mcp
(localhost only). The bundled Node server is just a stdio bridge for Claude
Desktop, so a stdlib client talks to QCAD directly - no Node dependency.

Operational facts, all measured, all caveats for callers:
  - The server runs inside a GUI session and must be started per session. The
    Misc > MCP menu does not respond to synthetic (xdotool/XTEST) clicks on
    27.1; the McpStart action registers the command ``mcpstart`` and Ctrl+M
    focuses the command line, so the reliable scripted start is
    Ctrl+M, type mcpstart, Enter.
  - One QCAD window serves one port, on that window's active drawing.
  - QCAD cannot answer while a dialog is open.
  - Everything read is sent to the assistant in the conversation: keep queries
    narrow and do not point it at sensitive drawings without care.
  - It does not verify the file written to disk. That stays the headless
    backbone's job (qcad_headless + apply_audit); MCP is the interactive
    problem-gate and structured-read layer alongside it.

The problem gate wraps the ``check_drawing`` tool: a pre/post-edit sweep
(unclosed polylines, duplicate entities, geometry on layer 0, ...) as a cheap
drawing-health verdict around an edit.
"""
import json
import os
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 3907
PROTOCOL_VERSION = "2025-06-18"

# The checks the gate tracks by default: the drawing-health trio from the
# integration brief. check_drawing also offers zero_length_entities,
# empty_layers, annotation_on_geometry_layers and layer_naming; empty_layers
# is deliberately not tracked (an empty layer 0 is normal and unavoidable).
GATE_CHECKS = ("unclosed_polylines", "duplicate_entities", "entities_on_layer_0")

ALL_CHECKS = ("unclosed_polylines", "zero_length_entities", "duplicate_entities",
              "empty_layers", "entities_on_layer_0", "annotation_on_geometry_layers",
              "layer_naming")

_START_HINT = ("MCP server not reachable at {url}. Start it in the running QCAD "
               "window: Misc > MCP > Start, or press Ctrl+M, type mcpstart, Enter. "
               "It must be started per GUI session; dialogs block its responses.")


class McpError(RuntimeError):
    """Base error for MCP client failures."""


class McpNotRunning(McpError):
    """The QCAD MCP server is not listening (QCAD closed, or server not started)."""


class McpToolError(McpError):
    """A tool call failed: JSON-RPC error or isError result."""


class QcadMcpClient:
    """Minimal JSON-RPC 2.0 client for the QCAD MCP endpoint (stdlib only)."""

    def __init__(self, host: Optional[str] = None, port: Optional[int] = None,
                 timeout: float = 60.0):
        self.host = host or os.environ.get("QCAD_MCP_HOST") or DEFAULT_HOST
        try:
            self.port = int(port or os.environ.get("QCAD_MCP_PORT") or DEFAULT_PORT)
        except (TypeError, ValueError):
            self.port = DEFAULT_PORT
        self.timeout = timeout
        self._server_info: Optional[Dict[str, Any]] = None

    @property
    def url(self) -> str:
        return "http://{}:{}/mcp".format(self.host, self.port)

    # -- transport ---------------------------------------------------------

    def _post(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        data = json.dumps(payload).encode()
        req = urllib.request.Request(self.url, data=data, method="POST", headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        })
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read().decode()
                ctype = (resp.headers.get("Content-Type") or "").lower()
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode()[:500]
            except Exception:
                pass
            raise McpError("HTTP {} from {}: {}".format(e.code, self.url, detail))
        except urllib.error.URLError as e:
            if isinstance(e.reason, TimeoutError):
                raise McpError("MCP request to {} timed out".format(self.url))
            raise McpNotRunning(_START_HINT.format(url=self.url))
        except TimeoutError:
            raise McpError("MCP request to {} timed out".format(self.url))
        except OSError:
            raise McpNotRunning(_START_HINT.format(url=self.url))

        if not body.strip():
            return None  # 202 notification ack
        if "text/event-stream" in ctype:
            return self._parse_sse(body, payload.get("id"))
        try:
            return json.loads(body)
        except ValueError:
            raise McpError("Non-JSON response from {}: {!r}".format(self.url, body[:200]))

    @staticmethod
    def _parse_sse(body: str, want_id: Any) -> Optional[Dict[str, Any]]:
        """Pull the JSON-RPC reply out of an SSE body (data: lines)."""
        fallback = None
        for line in body.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            chunk = line[len("data:"):].strip()
            if not chunk:
                continue
            try:
                msg = json.loads(chunk)
            except ValueError:
                continue
            if isinstance(msg, dict) and ("result" in msg or "error" in msg):
                if want_id is None or msg.get("id") == want_id:
                    return msg
                fallback = fallback or msg
        return fallback

    @staticmethod
    def _unwrap(rpc: Optional[Dict[str, Any]]) -> Any:
        if rpc is None:
            return None
        if "error" in rpc:
            err = rpc["error"]
            raise McpToolError("JSON-RPC error {}: {}".format(
                err.get("code"), err.get("message")))
        return rpc.get("result")

    # -- MCP surface ---------------------------------------------------------

    def initialize(self) -> Dict[str, Any]:
        """Handshake; cached. Returns the serverInfo dict."""
        if self._server_info is not None:
            return self._server_info
        rpc = self._post({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "cli-anything-qcad", "version": "0.2.0"},
            },
        })
        result = self._unwrap(rpc) or {}
        self._server_info = result.get("serverInfo", {})
        # Best-effort spec notification; a failure here is not fatal.
        try:
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except McpError:
            pass
        return self._server_info

    def is_running(self) -> bool:
        try:
            self.initialize()
            return True
        except McpError:
            return False

    def list_tools(self) -> List[Dict[str, Any]]:
        self.initialize()
        result = self._unwrap(self._post(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})) or {}
        return result.get("tools", [])

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Any:
        """Call a tool. Returns parsed JSON when the text content is JSON,
        else the raw text. Raises McpToolError on isError / RPC errors."""
        self.initialize()
        params: Dict[str, Any] = {"name": name}
        if arguments:
            params["arguments"] = arguments
        result = self._unwrap(self._post(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": params})) or {}
        if result.get("isError"):
            raise McpToolError("{}: {}".format(name, _content_text(result)))
        text = _content_text(result)
        try:
            return json.loads(text)
        except (ValueError, TypeError):
            return text


def _content_text(result: Dict[str, Any]) -> str:
    parts = []
    for item in result.get("content", []):
        if isinstance(item, dict) and item.get("type") == "text":
            parts.append(item.get("text", ""))
    return "\n".join(parts)


# -- structured reads (debugging lying ops) ----------------------------------

def drawing_info(client: QcadMcpClient) -> Dict[str, Any]:
    """File name, save state, unit, entity counts of the active drawing."""
    return client.call_tool("get_drawing_info")


def list_layers(client: QcadMcpClient) -> Any:
    """All layers with colour, entity count and state flags."""
    return client.call_tool("list_layers")


def get_entities(client: QcadMcpClient, **filters: Any) -> Any:
    """Geometry per entity. Filters: ids, layer, layers, types (substring
    match), plus whatever else the tool schema accepts."""
    return client.call_tool("get_entities", {k: v for k, v in filters.items()
                                             if v is not None})


def measure(client: QcadMcpClient, **kwargs: Any) -> Any:
    """mode 'distance' (x1,y1,x2,y2) or entity measurement totals."""
    return client.call_tool("measure", {k: v for k, v in kwargs.items()
                                        if v is not None})


# -- problem gate -------------------------------------------------------------

def run_check(client: QcadMcpClient, checks: Optional[List[str]] = None,
              layer_name_pattern: Optional[str] = None) -> Dict[str, Any]:
    """Run check_drawing; returns the parsed findings dict. Omit checks for
    all of them."""
    args: Dict[str, Any] = {}
    if checks:
        args["checks"] = list(checks)
    if layer_name_pattern:
        args["layerNamePattern"] = layer_name_pattern
    result = client.call_tool("check_drawing", args)
    if not isinstance(result, dict):
        raise McpToolError("check_drawing returned non-JSON: {!r}".format(result))
    return result


def gate_verdict(before: Dict[str, Any], after: Dict[str, Any],
                 tracked: tuple = GATE_CHECKS) -> Dict[str, Any]:
    """Compare two check_drawing results; a tracked check whose count grew is
    a regression. empty_layers and friends are reported, never tracked by
    default (an empty layer 0 is normal)."""
    def counts(report: Dict[str, Any]) -> Dict[str, int]:
        findings = report.get("findings", {})
        return {c: int(findings.get(c, {}).get("count", 0) or 0) for c in tracked}

    b, a = counts(before), counts(after)
    regressions = [{"check": c, "before": b[c], "after": a[c]}
                   for c in tracked if a[c] > b[c]]
    return {
        "passed": not regressions,
        "regressions": regressions,
        "tracked": list(tracked),
        "before": b,
        "after": a,
        "truncated_after": [c for c in tracked
                            if after.get("findings", {}).get(c, {}).get("truncated")],
    }


def run_gated_edit(client: QcadMcpClient, tool: str,
                   arguments: Optional[Dict[str, Any]] = None,
                   checks: Optional[List[str]] = None) -> Dict[str, Any]:
    """Pre-edit sweep, the edit, post-edit sweep, verdict.

    The edit tool keeps its own dry-run default (e.g. modify_entities previews
    unless apply=true); this wrapper only watches the health checks around it.
    """
    tracked = tuple(checks) if checks else GATE_CHECKS
    before = run_check(client, checks=tracked)
    result = client.call_tool(tool, arguments)
    after = run_check(client, checks=tracked)
    return {"result": result, "verdict": gate_verdict(before, after, tracked)}
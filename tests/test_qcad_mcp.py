#!/usr/bin/env python3
"""Test the QCAD MCP client and the problem gate against a fake endpoint.

The live-server test runs only when a QCAD MCP server is actually listening
(QCAD 27.x, Misc > MCP > Start or the mcpstart command); otherwise it skips.
"""
import contextlib
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli_anything.qcad.backends.qcad_mcp import (  # noqa: E402
    GATE_CHECKS, McpError, McpNotRunning, McpToolError, QcadMcpClient,
    gate_verdict, run_check, run_gated_edit,
)


def _report(counts=None):
    """A check_drawing-shaped report; given counts override the zeroes."""
    counts = counts or {}
    checks = ("unclosed_polylines", "zero_length_entities", "duplicate_entities",
              "empty_layers", "entities_on_layer_0", "annotation_on_geometry_layers")
    findings = {}
    for c in checks:
        n = int(counts.get(c, 0))
        entry = {"items": [], "count": n, "truncated": False}
        if c == "empty_layers" and n:
            entry["items"] = [{"layer": "0", "note": "Layer 0 is empty; it cannot be removed."}]
        findings[c] = entry
    return {"fileName": "", "scope": "model space", "checksRun": list(checks),
            "findings": findings, "totalFindings": sum(f["count"] for f in findings.values()),
            "clean": all(f["count"] == 0 for f in findings.values())}


def _text_result(mid, obj):
    return {"jsonrpc": "2.0", "id": mid,
            "result": {"content": [{"type": "text", "text": json.dumps(obj)}],
                       "isError": False}}


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            msg = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            msg = {}
        state = self.server.state
        if state.get("hang"):
            time.sleep(state.get("hang_seconds", 2))
        if state.get("http_error"):
            self.send_response(state["http_error"])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if state.get("empty_200") and msg.get("method") == "tools/call":
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        resp = self._dispatch(msg, state)
        if resp is None:
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if state.get("sse_wrong_id") and isinstance(resp, dict) and "id" in resp:
            resp = dict(resp, id=999)
        if state.get("bad_body") is not None:
            body = state["bad_body"].encode()
            ctype = "application/json"
        elif state.get("sse"):
            body = ("event: message\ndata: " + json.dumps(resp) + "\n\n").encode()
            ctype = "text/event-stream"
        else:
            body = json.dumps(resp).encode()
            ctype = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass  # client already gone (e.g. the timeout test)

    def _dispatch(self, msg, state):
        method = msg.get("method")
        mid = msg.get("id")
        if method == "initialize":
            state["initialize_calls"] = state.get("initialize_calls", 0) + 1
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "qcad", "title": "QCAD", "version": "0.1.0"}}}
        if method == "notifications/initialized":
            return None
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": mid, "result": {"tools": state.get("tools", [
                {"name": "get_drawing_info", "description": "info"},
                {"name": "check_drawing", "description": "checks"},
                {"name": "modify_entities", "description": "edits"},
            ])}}
        if method == "tools/call":
            params = msg.get("params", {})
            return self._tool_call(params.get("name"), params.get("arguments") or {},
                                   mid, state)
        return {"jsonrpc": "2.0", "id": mid,
                "error": {"code": -32601, "message": "Method not found: {}".format(method)}}

    def _tool_call(self, name, args, mid, state):
        if name == "get_drawing_info":
            return _text_result(mid, state.get("drawing_info", {"hasDrawing": True}))
        if name == "check_drawing":
            state["check_calls"] = state.get("check_calls", 0) + 1
            if state.get("fail_check_on") == state["check_calls"]:
                return {"jsonrpc": "2.0", "id": mid, "result": {
                    "content": [{"type": "text", "text": "check exploded"}],
                    "isError": True}}
            queue = state.get("check_queue")
            report = queue.pop(0) if queue else state.get("check_report", _report())
            return _text_result(mid, report)
        if name in state.get("fail_tools", ()):
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text",
                             "text": state.get("fail_message", "tool failed")}],
                "isError": True}}
        if name in state.get("error_tools", ()):
            return {"jsonrpc": "2.0", "id": mid,
                    "error": {"code": -32000, "message": "server says no: {}".format(name)}}
        if name in ("modify_entities", "add_entities", "delete_entities"):
            return _text_result(mid, {"applied": bool(args.get("apply")),
                                      "changed": state.get("edit_result", {})})
        return {"jsonrpc": "2.0", "id": mid,
                "error": {"code": -32602, "message": "unknown tool: {}".format(name)}}


@contextlib.contextmanager
def fake_mcp(state=None):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.state = state if state is not None else {}
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield srv.state, srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_handshake_and_list_tools():
    with fake_mcp() as (state, port):
        c = QcadMcpClient(port=port, timeout=5)
        info = c.initialize()
        assert info["name"] == "qcad", info
        # second initialize is cached: the server saw exactly one handshake
        c.initialize()
        assert state.get("initialize_calls") == 1, state
        tools = c.list_tools()
        assert [t["name"] for t in tools] == ["get_drawing_info", "check_drawing",
                                              "modify_entities"], tools
    print("handshake + list_tools OK")


def test_call_tool_parsing_and_errors():
    with fake_mcp(state={"drawing_info": {"hasDrawing": True, "entityCount": 3}}) as (_, port):
        c = QcadMcpClient(port=port, timeout=5)
        r = c.call_tool("get_drawing_info")
        assert r == {"hasDrawing": True, "entityCount": 3}, r
    with fake_mcp(state={"fail_tools": ("modify_entities",), "fail_message": "boom"}) as (_, port):
        c = QcadMcpClient(port=port, timeout=5)
        try:
            c.call_tool("modify_entities", {"apply": True})
            raise AssertionError("expected McpToolError")
        except McpToolError as e:
            assert "boom" in str(e), str(e)
    with fake_mcp(state={"error_tools": ("nope",)}) as (_, port):
        c = QcadMcpClient(port=port, timeout=5)
        try:
            c.call_tool("nope")
            raise AssertionError("expected McpToolError")
        except McpToolError as e:
            assert "server says no" in str(e), str(e)
    with fake_mcp() as (_, port):
        c = QcadMcpClient(port=port, timeout=5)
        try:
            c.call_tool("definitely_unknown")
            raise AssertionError("expected McpToolError")
        except McpToolError as e:
            assert "unknown tool" in str(e), str(e)
    print("call_tool parsing + errors OK")


def test_server_not_running():
    # _free_port has a TOCTOU window; retry in case something grabs the port.
    err = None
    c = None
    for _ in range(5):
        port = _free_port()
        c = QcadMcpClient(port=port, timeout=2)
        try:
            c.initialize()
            continue  # something answered on that port; try another
        except McpNotRunning as e:
            err = e
            break
    else:
        raise AssertionError("no dead port found in 5 tries")
    assert "mcpstart" in str(err), str(err)
    assert c.is_running() is False
    print("server-not-running OK")


def test_timeout_not_misclassified():
    """A hung server must surface as a timeout, never as 'not running'."""
    with fake_mcp(state={"hang": True, "hang_seconds": 2}) as (_, port):
        c = QcadMcpClient(port=port, timeout=0.3)
        try:
            c.initialize()
            raise AssertionError("expected McpError")
        except McpNotRunning:
            raise AssertionError("timeout misclassified as not-running")
        except McpError as e:
            assert "timed out" in str(e), str(e)
    print("timeout classification OK")


def test_http_error():
    with fake_mcp(state={"http_error": 500}) as (_, port):
        c = QcadMcpClient(port=port, timeout=5)
        try:
            c.initialize()
            raise AssertionError("expected McpError")
        except McpError as e:
            assert "HTTP 500" in str(e), str(e)
    print("http error OK")


def test_non_json_body():
    with fake_mcp(state={"bad_body": "not json"}) as (_, port):
        c = QcadMcpClient(port=port, timeout=5)
        try:
            c.initialize()
            raise AssertionError("expected McpError")
        except McpError as e:
            assert "Non-JSON" in str(e), str(e)
    print("non-json body OK")


def test_empty_call_response():
    with fake_mcp(state={"empty_200": True}) as (_, port):
        c = QcadMcpClient(port=port, timeout=5)
        try:
            c.call_tool("get_drawing_info")
            raise AssertionError("expected McpToolError")
        except McpToolError as e:
            assert "empty response" in str(e), str(e)
    print("empty call response OK")


def test_sse_wrong_id_fallback():
    """A reply whose id does not match still comes back via the fallback."""
    state = {"sse": True, "sse_wrong_id": True, "drawing_info": {"hasDrawing": True}}
    with fake_mcp(state=state) as (_, port):
        c = QcadMcpClient(port=port, timeout=5)
        info = c.initialize()
        assert info["name"] == "qcad", info
        r = c.call_tool("get_drawing_info")
        assert r == {"hasDrawing": True}, r
    print("sse wrong-id fallback OK")


def test_proxy_hermetic():
    """http_proxy env must not route the localhost endpoint through a proxy."""
    old_h, old_s = os.environ.get("http_proxy"), os.environ.get("https_proxy")
    try:
        os.environ["http_proxy"] = "http://127.0.0.1:9"
        os.environ["https_proxy"] = "http://127.0.0.1:9"
        with fake_mcp(state={"drawing_info": {"hasDrawing": True}}) as (_, port):
            c = QcadMcpClient(port=port, timeout=5)
            info = c.initialize()
            assert info["name"] == "qcad", info
    finally:
        for k, v in (("http_proxy", old_h), ("https_proxy", old_s)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    print("proxy hermetic OK")


def test_port_validation():
    for bad in ("abc", 0, -1, 70000):
        try:
            QcadMcpClient(port=bad)
            raise AssertionError("expected ValueError for port {!r}".format(bad))
        except ValueError:
            pass
    old = os.environ.get("QCAD_MCP_PORT")
    try:
        os.environ["QCAD_MCP_PORT"] = "abc"
        try:
            QcadMcpClient()
            raise AssertionError("expected ValueError from env port")
        except ValueError:
            pass
    finally:
        if old is None:
            os.environ.pop("QCAD_MCP_PORT", None)
        else:
            os.environ["QCAD_MCP_PORT"] = old
    print("port validation OK")


def test_gated_edit_tool_failure_fail_closed():
    """A failing edit tool propagates; no bogus verdict is produced."""
    state = {"check_queue": [_report({"empty_layers": 1})],
             "fail_tools": ("modify_entities",), "fail_message": "no operation given"}
    with fake_mcp(state=state) as (_, port):
        c = QcadMcpClient(port=port, timeout=5)
        try:
            run_gated_edit(c, "modify_entities", {"ids": [1]})
            raise AssertionError("expected McpToolError")
        except McpToolError as e:
            assert "no operation given" in str(e), str(e)
    print("gated edit fail-closed OK")


def test_post_sweep_failure_keeps_edit():
    """Edit applied, post-sweep fails: result kept, verdict inconclusive."""
    clean = _report({"empty_layers": 1})
    state = {"check_queue": [clean], "fail_check_on": 2, "edit_result": {"ids": [7]}}
    with fake_mcp(state=state) as (_, port):
        c = QcadMcpClient(port=port, timeout=5)
        out = run_gated_edit(c, "modify_entities", {"ids": [7], "apply": True})
        assert out["result"]["applied"] is True, out
        assert out["verdict"] is None, out
        assert "check exploded" in out["post_sweep_error"], out
    print("post-sweep failure keeps edit OK")


def test_gate_verdict_strict():
    """Missing/malformed tracked checks are errors, never silent passes."""
    good = _report({"duplicate_entities": 2})
    try:
        gate_verdict(good, {"findings": {}, "checksRun": []})
        raise AssertionError("expected McpToolError")
    except McpToolError as e:
        assert "missing from post-edit report" in str(e), str(e)
    try:
        gate_verdict(good, {"findings": {"unclosed_polylines": "x",
                                         "duplicate_entities": {"count": 2},
                                         "entities_on_layer_0": {"count": 0}}})
        raise AssertionError("expected McpToolError")
    except McpToolError as e:
        assert "not an object" in str(e), str(e)
    try:
        gate_verdict(good, {"findings": {"unclosed_polylines": {"count": "abc"},
                                         "duplicate_entities": {"count": 2},
                                         "entities_on_layer_0": {"count": 0}}})
        raise AssertionError("expected McpToolError")
    except McpToolError as e:
        assert "not numeric" in str(e), str(e)
    try:
        gate_verdict(good, {})
        raise AssertionError("expected McpToolError")
    except McpToolError as e:
        assert "no findings object" in str(e), str(e)
    print("gate_verdict strict OK")


def test_sse_response_parsed():
    with fake_mcp(state={"sse": True, "drawing_info": {"hasDrawing": True}}) as (_, port):
        c = QcadMcpClient(port=port, timeout=5)
        info = c.initialize()
        assert info["name"] == "qcad", info
        r = c.call_tool("get_drawing_info")
        assert r == {"hasDrawing": True}, r
    print("sse response OK")


def test_env_config():
    old_h = os.environ.get("QCAD_MCP_HOST")
    old_p = os.environ.get("QCAD_MCP_PORT")
    try:
        os.environ["QCAD_MCP_HOST"] = "192.168.1.5"
        os.environ["QCAD_MCP_PORT"] = "4321"
        c = QcadMcpClient()
        assert c.url == "http://192.168.1.5:4321/mcp", c.url
    finally:
        for k, v in (("QCAD_MCP_HOST", old_h), ("QCAD_MCP_PORT", old_p)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    print("env config OK")


def test_gate_verdict():
    before = _report({"duplicate_entities": 2, "entities_on_layer_0": 5})
    v = gate_verdict(before, _report({"duplicate_entities": 2, "entities_on_layer_0": 5}))
    assert v["passed"] is True and v["regressions"] == [], v
    v = gate_verdict(before, _report({"unclosed_polylines": 1, "duplicate_entities": 2,
                                      "entities_on_layer_0": 5}))
    assert v["passed"] is False, v
    assert v["regressions"] == [{"check": "unclosed_polylines", "before": 0, "after": 1}], v
    # improvements pass
    v = gate_verdict(before, _report({"duplicate_entities": 0, "entities_on_layer_0": 5}))
    assert v["passed"] is True, v
    # empty_layers is never tracked by default (an empty layer 0 is normal)
    v = gate_verdict(_report({"empty_layers": 1}), _report({"empty_layers": 3}))
    assert v["passed"] is True, v
    assert "empty_layers" not in v["tracked"]
    print("gate_verdict OK")


def test_run_gated_edit():
    clean = _report({"empty_layers": 1})
    dirty = _report({"duplicate_entities": 1, "empty_layers": 1})
    state = {"check_queue": [clean, dirty], "edit_result": {"ids": [7]}}
    with fake_mcp(state=state) as (_, port):
        c = QcadMcpClient(port=port, timeout=5)
        out = run_gated_edit(c, "modify_entities", {"ids": [7], "apply": True, "dx": 1.0})
        assert out["result"]["applied"] is True, out
        assert out["verdict"]["passed"] is False, out
        assert out["verdict"]["regressions"] == [
            {"check": "duplicate_entities", "before": 0, "after": 1}], out
    state = {"check_queue": [clean, clean], "edit_result": {}}
    with fake_mcp(state=state) as (_, port):
        c = QcadMcpClient(port=port, timeout=5)
        out = run_gated_edit(c, "modify_entities", {"ids": [7]})
        assert out["verdict"]["passed"] is True, out
        assert out["result"]["applied"] is False, out  # dry-run default preserved
    print("run_gated_edit OK")


def test_run_check_subset():
    state = {"check_report": _report({"unclosed_polylines": 2})}
    with fake_mcp(state=state) as (_, port):
        c = QcadMcpClient(port=port, timeout=5)
        r = run_check(c, checks=["unclosed_polylines", "entities_on_layer_0"])
        assert r["findings"]["unclosed_polylines"]["count"] == 2, r
    print("run_check OK")


def test_live_server_if_present():
    port = int(os.environ.get("QCAD_MCP_PORT", "3907"))
    s = socket.socket()
    s.settimeout(0.5)
    try:
        s.connect(("127.0.0.1", port))
    except OSError:
        s.close()
        print("no live QCAD MCP server on port {}; skipping".format(port))
        return
    s.close()
    c = QcadMcpClient(port=port, timeout=10)
    info = c.initialize()
    assert info.get("name") == "qcad", info
    tools = c.list_tools()
    assert len(tools) >= 1, len(tools)
    report = run_check(c, checks=list(GATE_CHECKS))
    assert "findings" in report, report
    print("live server OK ({} tools)".format(len(tools)))


if __name__ == "__main__":
    test_handshake_and_list_tools()
    test_call_tool_parsing_and_errors()
    test_server_not_running()
    test_timeout_not_misclassified()
    test_http_error()
    test_non_json_body()
    test_empty_call_response()
    test_sse_response_parsed()
    test_sse_wrong_id_fallback()
    test_proxy_hermetic()
    test_port_validation()
    test_env_config()
    test_gate_verdict()
    test_gate_verdict_strict()
    test_run_gated_edit()
    test_gated_edit_tool_failure_fail_closed()
    test_post_sweep_failure_keeps_edit()
    test_run_check_subset()
    test_live_server_if_present()
    print("all mcp tests passed")
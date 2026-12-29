import asyncio
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

import httpx
import pytest

from yoraito_core.mcp import AI_BOUNDARY, DaemonClient, DaemonError, DaemonNotRunning, ToolAudit, jsonable
from yoraito_core.mcp.audit import redact


# -- values -----------------------------------------------------------------------------


def test_jsonable_keeps_every_digit():
    value = {"amount": Decimal("48150.2500"), "as_of": date(2026, 10, 31),
             "rows": [(Decimal("0.1000"), datetime(2026, 11, 1, tzinfo=timezone.utc))]}
    assert jsonable(value) == {"amount": "48150.2500", "as_of": "2026-10-31",
                               "rows": [["0.1000", "2026-11-01T00:00:00+00:00"]]}


# -- audit ------------------------------------------------------------------------------


def test_audit_records_and_redacts(tmp_path):
    audit = ToolAudit(tmp_path / "tool_calls.jsonl")
    started = datetime.now(timezone.utc)
    # Long and distinctive: a short secret can occur by chance inside a SHA-256 digest in the file.
    secret, token = "sk-live-9f3a7c21e8b44d05", "tok-4d9c1a7e2b"
    audit.record("sync_pull", {"tenant_id": "qbo-1", "api_key": secret, "auth": {"token": token}}, "ok", started,
                 summary="started")
    audit.record("sync_query", {"sql": "SELECT 1"}, "error", started, error="bad")
    latest, first = audit.entries()
    assert (latest["tool"], latest["status"], latest["error"]) == ("sync_query", "error", "bad")
    assert first["arguments"] == {"tenant_id": "qbo-1", "api_key": "[redacted]", "auth": {"token": "[redacted]"}}
    text = (tmp_path / "tool_calls.jsonl").read_text()
    assert secret not in text and token not in text
    assert audit.verify() == (True, None)


def test_audit_chain_detects_edits_and_deletions(tmp_path):
    path = tmp_path / "tool_calls.jsonl"
    audit = ToolAudit(path)
    for i in range(3):
        audit.record("sync_status", {"n": i}, "ok", datetime.now(timezone.utc))
    lines = path.read_text().splitlines()
    edited = json.loads(lines[1])
    edited["status"] = "error"
    path.write_text("\n".join([lines[0], json.dumps(edited, sort_keys=True), lines[2]]) + "\n")
    assert audit.verify() == (False, 3)
    path.write_text("\n".join([lines[0], lines[2]]) + "\n")
    assert audit.verify() == (False, 2)


def test_redact_nested():
    assert redact({"password": "p", "x": {"Authorization": "Bearer y", "ok": 1}}) == {
        "password": "[redacted]", "x": {"Authorization": "[redacted]", "ok": 1}}


# -- daemon client -------------------------------------------------------------------------


def daemon(handler):
    return DaemonClient("http://127.0.0.1:8765", "k" * 43, http=httpx.Client(transport=httpx.MockTransport(handler)))


def test_daemon_client_sends_the_key_and_maps_errors():
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path == "/api/v1/tenants/x/trial-balance":
            return httpx.Response(404, json={"detail": "no_trial_balance"})
        if request.url.path == "/api/v1/locked":
            return httpx.Response(401, json={"error": "install_key_required"})
        return httpx.Response(200, json={"ok": True, "params": dict(request.url.params)})

    client = daemon(handler)
    assert client.get("/api/v1/sync/status", tenant_id="qbo-1", skip=None) == {"ok": True, "params": {"tenant_id": "qbo-1"}}
    assert seen[0].headers["x-yoraito-key"] == "k" * 43
    with pytest.raises(DaemonError) as err:
        client.get("/api/v1/tenants/x/trial-balance")
    assert (err.value.status, err.value.code) == (404, "no_trial_balance")
    with pytest.raises(DaemonError, match="install_key_required"):
        client.get("/api/v1/locked")


def test_daemon_not_running():
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(DaemonNotRunning, match="nothing is listening on http://127.0.0.1:8765"):
        daemon(handler).get("/api/health")


def test_daemon_must_be_local():
    with pytest.raises(ValueError):
        DaemonClient("https://example.com", "k" * 43)


# -- server and audited tools -----------------------------------------------------------------


mcp = pytest.importorskip("mcp")


def test_audited_tools_through_a_client(tmp_path):
    from mcp import Client

    from yoraito_core.mcp import audited, create_server, server_instructions

    audit = ToolAudit(tmp_path / "calls.jsonl")
    server = create_server("yoraito-test", server_instructions("Test tools.", "Call them."))

    @server.tool(name="balance")
    @audited(audit, "balance")
    def balance(tenant_id: str) -> dict[str, Any]:
        """A balance."""
        if tenant_id == "missing":
            raise DaemonError(404, "unknown_tenant")
        if tenant_id == "boom":
            raise RuntimeError("internal detail")
        return {"tenant_id": tenant_id, "rows": [{"amount": Decimal("10.5000")}]}

    async def main():
        async with Client(server) as client:
            ok = await client.call_tool("balance", {"tenant_id": "qbo-1"})
            missing = await client.call_tool("balance", {"tenant_id": "missing"})
            boom = await client.call_tool("balance", {"tenant_id": "boom"})
            tools = await client.list_tools()
            return ok, missing, boom, tools

    ok, missing, boom, tools = asyncio.run(main())
    assert not ok.is_error and ok.structured_content == {"tenant_id": "qbo-1", "rows": [{"amount": "10.5000"}]}
    assert missing.is_error and "unknown_tenant (HTTP 404)" in missing.content[0].text
    assert boom.is_error and "internal detail" not in boom.content[0].text
    assert [t.name for t in tools.tools] == ["balance"]
    statuses = [(e["tool"], e["status"]) for e in audit.entries()]
    assert statuses == [("balance", "error"), ("balance", "error"), ("balance", "ok")]
    assert audit.verify() == (True, None)


def test_tool_names_without_dots(tmp_path):
    from yoraito_core.mcp import audited

    with pytest.raises(ValueError, match="sync.pull"):
        audited(ToolAudit(tmp_path / "a.jsonl"), "sync.pull")


def test_boundary_says_numbers_come_from_tools():
    assert "must come from a tool result" in AI_BOUNDARY
    # Tools without snapshots (a file comparison) must not lead the model to say "no snapshot id was returned".
    assert "snapshot id when the tool returned one" in AI_BOUNDARY
    assert "If a tool returns no snapshot id, do not mention one." in AI_BOUNDARY


def test_serve_stdio_is_exported():
    from yoraito_core.mcp import serve_stdio

    assert callable(serve_stdio)


def test_serve_stdio_speaks_utf8_whatever_the_system_code_page_is(tmp_path):
    # Windows gives a child process its code page; a rupee sign used to end the writer, and the caller waited for ever.
    import json
    import os
    import subprocess
    import sys
    import threading

    program = tmp_path / "server.py"
    program.write_text("from yoraito_core.mcp import create_server, serve_stdio\n"
                       "server = create_server('t', 'test')\n"
                       "@server.tool(name='echo')\n"
                       "def echo(text: str) -> str:\n"
                       "    return text + ' \\u20b9'\n"
                       "serve_stdio(server)\n", encoding="utf-8")
    messages = [
        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                                     "clientInfo": {"name": "t", "version": "1"}}},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/call", "params": {"name": "echo", "arguments": {"text": "\u0907\u0902 \u00e4"}}},
    ]
    env = {**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}
    process = subprocess.Popen([sys.executable, str(program)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, env=env)
    watchdog = threading.Timer(60, process.kill)
    watchdog.start()
    try:
        for message in messages:
            process.stdin.write((json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n").encode())
        process.stdin.flush()
        reply = {}
        while reply.get("id") != 2:
            line = process.stdout.readline()
            assert line, "the server stopped or never answered"
            reply = json.loads(line)
    finally:
        watchdog.cancel()
        process.kill()
        process.wait()
    assert reply["result"]["content"][0]["text"] == "\u0907\u0902 \u00e4 \u20b9"

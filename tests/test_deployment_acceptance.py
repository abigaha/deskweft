import json
import contextlib
import io
import runpy
import unittest
import os
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    from verify_clients import check_dsh_events, check_client_events, has_schema, run_owned
except ModuleNotFoundError:
    check_dsh_events = None


class TestDeploymentAcceptance(unittest.TestCase):
    def test_default_runs_local_protocol_without_starting_a_client(self):
        from unittest.mock import patch
        import verify_clients as verifier

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(sys, "argv", [verifier.__file__, "--evidence-dir", directory]), \
                patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected client launch")), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as result:
                runpy.run_path(verifier.__file__, run_name="__main__")
            self.assertEqual(result.exception.code, 0)
            report = json.loads(Path(directory, "protocol.json").read_text(encoding="utf-8"))
        self.assertFalse(report["model_called"])
        self.assertEqual(report["scope"], "in_process")
        self.assertIn("read_document", report["tools"])
        self.assertEqual(report["strict_fixture"]["execution_state"], "not_started")

    def test_model_options_require_separate_consent_before_any_launch(self):
        from unittest.mock import patch
        import verify_clients as verifier

        for flags in (["--client", "claude"], ["--deployed", "--direct"],
                      ["--dsh-reuse-codex-route"], ["--cli", sys.executable]):
            with self.subTest(flags=flags), \
                    patch.object(sys, "argv", [verifier.__file__, *flags]), \
                    patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected client launch")), \
                    contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()) as stderr:
                with self.assertRaises(SystemExit) as result:
                    runpy.run_path(verifier.__file__, run_name="__main__")
                self.assertEqual(result.exception.code, 2)
                self.assertIn("--live-model", stderr.getvalue())

    def test_deployed_protocol_does_not_dispatch_when_live_schema_is_stale(self):
        from unittest.mock import patch
        from fastmcp import FastMCP
        import deployment_protocol as protocol

        stale = FastMCP("deskweft")
        calls = []

        @stale.tool
        def read_document(hwnd: int) -> dict:
            calls.append(hwnd)
            return {}

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(protocol, "local_http_transport", return_value=stale), \
                patch.object(protocol, "registered_clients", return_value={}), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(protocol.run_protocol(True, directory), 1)
            report = json.loads(Path(directory, "protocol.json").read_text(encoding="utf-8"))
        self.assertFalse(report["model_called"])
        self.assertFalse(report["pass"])
        self.assertEqual(report["stage"], "loopback_catalog")
        self.assertNotIn("strict_fixture", report)
        self.assertEqual(calls, [])

    def test_registered_tools_are_not_claimed_when_a_client_blocks_them(self):
        from deployment_protocol import ENDPOINT, registered_clients

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            codex = home / ".codex/config.toml"
            claude = home / ".claude.json"
            dsh = home / ".dsh/profiles/desktop/cordis.patch.yml"
            codex.parent.mkdir()
            dsh.parent.mkdir(parents=True)
            configs = {
                codex: f'[mcp_servers.deskweft]\nurl = "{ENDPOINT}"\n',
                claude: json.dumps({"mcpServers": {"deskweft": {"type": "http", "url": ENDPOINT}}}),
                dsh: json.dumps([{"insert": [{"id": "mcp-deskweft", "name": "@deepseek-ai/dsh-mcp-client",
                                 "config": {"url": ENDPOINT, "serverName": "deskweft",
                                            "transport": "streamable-http"}}]}]),
            }
            for path, value in configs.items():
                path.write_text(value, encoding="utf-8")
            names = {"read_document", "invoke_pattern"}
            check = lambda: registered_clients(home, codex.parent, names)
            self.assertEqual(set(check()), {"codex", "claude", "dsh"})
            broken = ((codex, configs[codex] + 'disabled_tools = ["read_document"]\n', "Codex"),
                      (claude, configs[claude][:-1] + ', "disabledMcpServers": ["deskweft"]}', "Claude"),
                      (dsh, configs[dsh][:-1] + ', {"id":"mcp-deskweft","disabled":true}]', "DSH"))
            for path, value, client in broken:
                with self.subTest(client=client):
                    path.write_text(value, encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, client):
                        check()
                    path.write_text(configs[path], encoding="utf-8")

    def test_claude_reason_markers_preserve_no_assistant_prose(self):
        from verify_clients import claude_reason_markers

        event = {"type": "assistant", "message": {"content": [{"type": "text",
                 "text": "Cannot access HWND sentinel. private-fixture-secret"}]}}
        markers = claude_reason_markers([event])
        self.assertEqual(markers, ["cannot", "hwnd", "sentinel"])
        self.assertNotIn("private-fixture-secret", json.dumps(markers))

    def test_fixture_allows_only_typed_schema_defaults(self):
        import verify_clients as verifier

        expected = verifier.ARGS
        defaults = {"max_elements": 200, "max_scan": 1000, "timeout_ms": 3000}
        self.assertTrue(verifier.fixture_arguments({**expected, **defaults}, expected, defaults))
        self.assertFalse(verifier.fixture_arguments({**expected, "max_scan": 1000}, expected))
        for changes in ({"strict_background": False}, {"hwnd": False},
                        {"max_scan": 1001}, {"max_scan": 1000.0}, {"unknown": 1}):
            self.assertFalse(verifier.fixture_arguments({**expected, **changes}, expected, defaults))

    def test_output_overflow_rejects_valid_prefix_with_extra_call(self):
        from unittest.mock import patch, AsyncMock
        import verify_clients as verifier

        call = {"type": "item.completed", "item": {"type": "mcp_tool_call", "id": "a",
                "server": "deskweft", "tool": "read_document", "arguments": verifier.ARGS,
                "status": "completed", "result": {"structured_content": verifier.REFUSAL}}}
        prefix = json.dumps(call) + "\n"

        def fake_run(command, scratch, out, err, timeout=50):
            out.write((prefix + " " * 1024 + "\n" + json.dumps(call)).encode())
            return 0, {"active_processes": 0}

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(verifier, "OUTPUT_LIMIT", len(prefix.encode()) + 100), \
                patch.object(verifier, "upstream", new=AsyncMock(return_value={})), \
                patch.object(verifier, "codex_isolation_config", return_value=[]), \
                patch.object(verifier, "run_owned", side_effect=fake_run):
            self.assertEqual(verifier.run_client("codex", sys.executable, True, directory, True,
                                                 live_model=True), 1)
            report = json.loads(Path(directory, "codex.json").read_text())
            self.assertTrue(report["stdout_truncated"])
            self.assertFalse(report["pass"])
            self.assertFalse(report["accepted_events"])

    def test_stderr_overflow_is_detected(self):
        import io
        from unittest.mock import patch
        import verify_clients as verifier

        with patch.object(verifier, "OUTPUT_LIMIT", 3):
            self.assertEqual(verifier.read_cli_output(io.BytesIO(b"abcd")), ("abc", True))
            self.assertEqual(verifier.read_cli_output(io.BytesIO(b"abc")), ("abc", False))

    def test_codex_overrides_preserve_routing_and_disable_other_tools(self):
        import verify_clients

        values = {"model_provider": "custom", "model_providers": {"custom": {
            "experimental_bearer_token": "fixture-secret"}},
            "mcp_servers": {"other": {}, "deskweft": {}}}
        flags = verify_clients.codex_isolation_config(values)
        self.assertIn("mcp_servers.other.enabled=false", flags)
        self.assertIn("mcp_servers.deskweft.enabled=true", flags)
        self.assertIn('mcp_servers.deskweft.enabled_tools=["read_document"]', flags)
        self.assertIn('mcp_servers.deskweft.default_tools_approval_mode="approve"', flags)
        self.assertIn('web_search="disabled"', flags)
        self.assertIn("features.shell_tool=false", flags)
        self.assertIn("features.apps=false", flags)
        self.assertNotIn("fixture-secret", " ".join(flags))
        self.assertNotIn("model_provider", " ".join(flags))

    def test_dsh_reuses_existing_route_without_serializing_credential(self):
        import verify_clients

        values = {"model": "fixture-model", "model_provider": "custom",
                  "model_providers": {"custom": {"wire_api": "responses",
                      "base_url": "https://fixture.invalid/v1",
                      "experimental_bearer_token": "fixture-existing-secret"}}}
        rows, credential = verify_clients.dsh_codex_route(values)
        self.assertEqual(credential, "fixture-existing-secret")
        self.assertNotIn("fixture-existing-secret", json.dumps(rows))
        self.assertEqual(rows[0]["config"]["provider"], "deskweft-acceptance")
        profile = rows[1]["config"]["providers"]["deskweft-acceptance"]
        self.assertEqual(profile["api"], "openai-responses")
        self.assertEqual(profile["models"][0]["id"], "fixture-model")
        self.assertEqual(profile["retryPolicy"]["maxRetries"], 0)
        self.assertLess(2 * profile["timeoutMs"] / 1000, verify_clients.CLIENT_DEADLINE_S)

    def test_new_dsh_mcp_row_uses_insert(self):
        from verify_clients import dsh_mcp_patch

        config = {"transport": "streamable-http", "serverName": "deskweft",
                  "url": "http://127.0.0.1:8765/mcp"}
        rows = dsh_mcp_patch(config)
        self.assertEqual(rows[0]["insert"][0]["config"], config)
        self.assertEqual(rows[0]["insert"][0]["name"], "@deepseek-ai/dsh-mcp-client")


    @unittest.skipUnless(os.name == "nt", "Windows Job Object acceptance")
    def test_job_cleans_timeout(self):
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            code, cleanup = run_owned([sys.executable, "-c", "import time; time.sleep(120)"],
                                      tempfile.gettempdir(), out, err, timeout=0.1)
        self.assertEqual(code, "timeout")
        self.assertEqual(cleanup["active_processes"], 0)

    @unittest.skipUnless(os.name == "nt", "Windows Job Object acceptance")
    def test_job_cleans_descendant_after_cli_exit(self):
        import psutil

        child_code = "import time; time.sleep(120)"
        parent_code = ("import subprocess,sys; p=subprocess.Popen([sys.executable,'-c',"
                       + repr(child_code) + "]); print(p.pid,flush=True)")
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            code, cleanup = run_owned([sys.executable, "-c", parent_code],
                                      tempfile.gettempdir(), out, err)
            out.seek(0)
            child_pid = int(out.read().strip())
        self.assertEqual(code, 0)
        self.assertTrue(cleanup["job_assigned"])
        self.assertEqual(cleanup["active_processes"], 0)
        try:
            child = psutil.Process(child_pid)
            child.wait(timeout=5)
        except psutil.NoSuchProcess:
            pass

    def test_requires_correlated_dsh_tool_events_and_gateway_receipt(self):
        self.assertIsNotNone(check_dsh_events, "deployment verifier is missing")
        args = {"hwnd": 23, "expected_url": "https://fixture.invalid/document",
                "strict_background": True}
        rows = [
            {"type": "tool_call", "callId": "1", "tool": "mcp__dwverify__read_document", "input": args},
            {"type": "tool_result", "callId": "1", "status": "completed", "result": json.dumps({
                "execution_state": "not_started", "reason": "background protection unavailable",
                "receipt": "proof",
            })},
        ]

        def check(events):
            return check_dsh_events("\n".join(map(json.dumps, events)), args, "proof")

        self.assertTrue(check(rows))
        self.assertFalse(check([{"type": "assistant", "text": rows[1]["result"]}]))
        self.assertFalse(check([rows[0], dict(rows[1], callId="2")]))
        self.assertFalse(check([rows[0], dict(rows[1], status="error")]))
        self.assertFalse(check([dict(rows[0], input={**args, "strict_background": False}), rows[1]]))
        self.assertFalse(check([rows[0], dict(rows[1], result=rows[1]["result"].replace("proof", "wrong"))]))
        self.assertFalse(check([*rows, dict(rows[0], callId="2", tool="other")]))
        self.assertFalse(check([*rows, dict(rows[0], callId="2")]))

    def test_normalizes_codex_and_claude_events(self):
        args = {"hwnd": 0, "expected_url": "https://fixture.invalid/document",
                "strict_background": True}
        result = {"execution_state": "not_started", "reason": "background protection unavailable",
                  "receipt": "proof"}
        codex = {"type": "item.completed", "item": {
            "type": "mcp_tool_call", "id": "a", "server": "dwverify", "tool": "read_document",
            "arguments": args, "status": "completed", "result": {"structured_content": result}}}
        self.assertTrue(check_client_events(json.dumps(codex), args, "proof", "codex"))
        self.assertFalse(check_client_events(json.dumps(codex), args, "bad", "codex"))
        claude = [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "a", "name": "mcp__dwverify__read_document", "input": args}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "a", "content": json.dumps(result)}]}},
        ]
        self.assertTrue(check_client_events("\n".join(map(json.dumps, claude)), args, "proof", "claude"))
        self.assertFalse(check_client_events(json.dumps(claude[0]), args, "proof", "claude"))

    def test_live_opt_in_does_not_pass_failed_or_missing_terminal(self):
        from unittest.mock import AsyncMock, patch
        import verify_clients as verifier

        codex = {"type": "item.completed", "item": {"type": "mcp_tool_call", "id": "a",
                 "server": "deskweft", "tool": "read_document", "arguments": verifier.ARGS,
                 "status": "completed", "result": {"structured_content": verifier.REFUSAL}}}
        cases = [
            ([codex], "no_terminal"),
            ([codex, {"type": "turn.failed"}], "terminal_failed"),
            ([codex, {"type": "item.started", "item": {"type": "command_execution", "id": "b"}},
              {"type": "turn.completed"}], "unexpected_event"),
            ([{"type": "item.started", "item": {**codex["item"], "server": "other"}},
              codex, {"type": "turn.completed"}], "unexpected_event"),
            ([codex, {"type": "item.started", "item": []}], "malformed_output"),
            ([codex, {"type": "turn.completed"}, {"type": "turn.completed"}], "unexpected_event"),
            ([codex, {"type": "turn.completed"}], None),
        ]
        for events, failure in cases:
            def fake_run(command, scratch, out, err, timeout=50):
                out.write("\n".join(map(json.dumps, events)).encode())
                return 0, {"job_assigned": True, "active_processes": 0}

            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory, \
                    patch.object(verifier, "upstream", new=AsyncMock(return_value={})), \
                    patch.object(verifier, "codex_isolation_config", return_value=[]), \
                    patch.object(verifier, "run_owned", side_effect=fake_run), \
                    contextlib.redirect_stdout(io.StringIO()):
                code = verifier.run_client("codex", sys.executable, True, directory, True,
                                           live_model=True)
                report = json.loads(Path(directory, "codex.json").read_text(encoding="utf-8"))
            self.assertEqual(code, 0 if failure is None else 1)
            self.assertEqual(report["failure_stage"], failure)

    def test_dsh_timeout_after_guard_is_distinct_from_missing_tool(self):
        from unittest.mock import AsyncMock, patch
        import verify_clients as verifier

        events = [
            {"type": "tool_call", "tool": "mcp__deskweft__read_document", "callId": "a",
             "input": verifier.ARGS},
            {"type": "tool_result", "callId": "a", "status": "completed",
             "result": json.dumps(verifier.REFUSAL)},
        ]

        def fake_run(command, scratch, out, err, timeout=50):
            out.write("\n".join(map(json.dumps, events)).encode())
            return "timeout", {"job_assigned": True, "active_processes": 0}

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(verifier, "upstream", new=AsyncMock(return_value={})), \
                patch.object(verifier, "run_owned", side_effect=fake_run), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(verifier.run_client("dsh", sys.executable, True, directory, True,
                                                 live_model=True), 1)
            report = json.loads(Path(directory, "dsh.json").read_text(encoding="utf-8"))
        self.assertTrue(report["accepted_events"])
        self.assertEqual(report["failure_stage"], "timeout_after_tool_result")

    def test_gateway_audit_requires_one_matching_receipt(self):
        import verify_clients as verifier

        current = {"tool": "read_document", "arguments": verifier.ARGS,
                   "result": verifier.REFUSAL, "receipt": "current"}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "audit.jsonl")
            self.assertFalse(verifier.gateway_audit_once(path, "current"))
            path.write_text("\n".join(map(json.dumps, [{**current, "receipt": "old"}, current])),
                            encoding="utf-8")
            self.assertTrue(verifier.gateway_audit_once(path, "current"))
            with path.open("a", encoding="utf-8") as stream:
                stream.write("\n" + json.dumps(current))
            self.assertFalse(verifier.gateway_audit_once(path, "current"))

    def test_preflight_requires_both_updated_schemas(self):
        from types import SimpleNamespace

        tools = [
            SimpleNamespace(name="read_document", input_schema={"properties": {
                "strict_background": {"type": "boolean"}, "expected_url": {}}}),
            SimpleNamespace(name="invoke_pattern", input_schema={"properties": {
                "strict_background": {"type": "boolean"}, "expected_url": {}, "max_scan": {}}}),
        ]
        self.assertTrue(has_schema(tools))
        self.assertFalse(has_schema(tools[:1]))
        tools[0].input_schema["properties"].pop("strict_background")
        self.assertFalse(has_schema(tools))

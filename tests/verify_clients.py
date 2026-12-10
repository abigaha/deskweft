"""Default: local MCP protocol check. --deployed also checks stored registrations.

Run with the installed DeskWeft Python. --live-model is a separate, potentially
billable behavior replay, not required for deployment. --live-model --deployed
--direct launches a fresh task with a temporary DeskWeft HTTP registration.
"""

import argparse
import asyncio
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import tomllib
import time
from datetime import datetime, timezone

from deployment_protocol import ARGS, ENDPOINT, REFUSAL, local_http_transport, run_protocol

DSH = r"D:\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd"
TOOL = "mcp__dwverify__read_document"
OUTPUT_LIMIT = 2_000_000
CLIENT_DEADLINE_S = 120
DSH_ATTEMPT_MS = 40_000


def read_cli_output(stream):
    data = stream.read(OUTPUT_LIMIT + 1)
    return data[:OUTPUT_LIMIT].decode("utf-8", "replace"), len(data) > OUTPUT_LIMIT


def fixture_arguments(actual, expected, defaults=None):
    if not isinstance(actual, dict) or not expected.keys() <= actual.keys():
        return False
    allowed = {**(defaults or {}), **expected}
    return all(key in allowed and type(value) is type(allowed[key])
               and value == allowed[key] for key, value in actual.items())


def valid_refusal(value):
    return isinstance(value, dict) and all(value.get(key) == val for key, val in REFUSAL.items())


def check_dsh_events(output, expected, receipt, *, tool=TOOL, defaults=None):
    rows, malformed = parse_cli_events(output)
    return malformed is None and check_tool_events(rows, expected, receipt, tool, defaults)


def check_tool_events(events, expected, receipt, tool, defaults):
    call_id = None
    matched = False
    for event in events:
        if event.get("type") == "tool_call":
            if (call_id is not None or event.get("tool") != tool
                    or not fixture_arguments(event.get("input"), expected, defaults)
                    or not isinstance(event.get("callId"), str) or not event["callId"]):
                return False
            call_id = event["callId"]
        if event.get("type") == "tool_result":
            if matched or call_id is None or event.get("callId") != call_id or event.get("status") != "completed":
                return False
            try:
                result = json.loads(event["result"])
            except (KeyError, TypeError, ValueError, RecursionError):
                return False
            matched = valid_refusal(result) and (receipt is None or result.get("receipt") == receipt)
            if not matched:
                return False
    return matched


def parse_cli_events(output):
    rows = []
    for line_number, line in enumerate(output.splitlines(), 1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            return rows, line_number
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            return rows, line_number
        rows.append(event)
    return rows, None


def check_client_events(output, expected, receipt, client, evidence=None, *, tool=TOOL, defaults=None):
    rows, malformed = parse_cli_events(output)
    if malformed is not None:
        return False
    return check_parsed_client_events(rows, expected, receipt, client, evidence, tool, defaults)


def check_parsed_client_events(rows, expected, receipt, client, evidence, tool, defaults):
    if client == "dsh":
        events = [event for event in rows if event["type"] in {"tool_call", "tool_result"}]
        if evidence is not None:
            evidence.extend(events)
        return check_tool_events(events, expected, receipt, tool, defaults)
    normalized = []

    def add_call(id, name, args):
        normalized.append({"type": "tool_call", "callId": id, "tool": name, "input": args})

    def add_result(id, status, blocks, structured=None):
        if not isinstance(structured, dict):
            if isinstance(blocks, list):
                if any(not isinstance(b, dict) or not isinstance(b.get("text"), str)
                       for b in blocks):
                    blocks = None
                else:
                    blocks = "".join(b["text"] for b in blocks)
            try:
                structured = json.loads(blocks)
            except (ValueError, TypeError, RecursionError):
                structured = None
        normalized.append({"type": "tool_result", "callId": id, "status": status,
                           "result": json.dumps(structured)})

    for event in rows:
        if client == "codex":
            if event.get("type") != "item.completed":
                continue
            item = event.get("item")
            if not isinstance(item, dict) or not isinstance(item.get("type"), str):
                return False
            if item.get("type") == "mcp_tool_call":
                add_call(item.get("id"), f"mcp__{item.get('server')}__{item.get('tool')}",
                         item.get("arguments"))
                result = item.get("result") or {}
                if item.get("error") is not None or not isinstance(result, dict):
                    return False
                add_result(item.get("id"), item.get("status"), result.get("content"),
                           result.get("structured_content") or result.get("structuredContent"))
            elif item.get("type") in {"command_execution", "file_change", "web_search"}:
                return False
        else:
            if event.get("type") not in {"assistant", "user"}:
                continue
            message = event.get("message")
            if not isinstance(message, dict) or not isinstance(message.get("content"), list):
                return False
            for block in message["content"]:
                if not isinstance(block, dict):
                    return False
                if block.get("type") == "tool_use":
                    if event["type"] != "assistant":
                        return False
                    add_call(block.get("id"), block.get("name"), block.get("input"))
                if block.get("type") == "tool_result":
                    if event["type"] != "user":
                        return False
                    add_result(block.get("tool_use_id"), "error" if block.get("is_error")
                               else "completed", block.get("content"))
    if evidence is not None:
        evidence.extend(normalized)
    return check_tool_events(normalized, expected, receipt, tool, defaults)


def live_terminal(rows, client, tool, defaults):
    """Require a normal client terminal after the observed tool result."""
    state = "no_terminal"
    terminal = {}
    started = None
    completed_at = terminal_at = -1
    for index, event in enumerate(rows):
        kind = event["type"]
        if client == "codex":
            if kind in {"item.started", "item.updated", "item.completed"}:
                item = event.get("item")
                if not isinstance(item, dict) or not isinstance(item.get("type"), str):
                    return "malformed_output", terminal
                typ = item.get("type")
                if typ in {"command_execution", "file_change", "web_search"}:
                    return "unexpected_event", terminal
                if typ == "mcp_tool_call":
                    identity = tuple(item.get(key) for key in ("id", "server", "tool", "arguments"))
                    if kind == "item.started":
                        if (started is not None or completed_at != -1
                                or f"mcp__{identity[1]}__{identity[2]}" != tool
                                or not fixture_arguments(identity[3], ARGS, defaults)):
                            return "unexpected_event", terminal
                        started = identity
                    elif kind == "item.completed":
                        if completed_at != -1 or (started is not None and identity != started):
                            return "unexpected_event", terminal
                        completed_at = index
                    elif started is None or identity != started:
                        return "unexpected_event", terminal
            if kind not in {"turn.completed", "turn.failed"}:
                continue
            successful = kind == "turn.completed"
        elif client == "claude":
            if kind == "user":
                message = event.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                if isinstance(content, list) and any(isinstance(block, dict) and
                        block.get("type") == "tool_result" for block in content):
                    completed_at = index
            if kind != "result":
                continue
            subtype = event.get("subtype")
            if subtype in ("success", "error_during_execution", "error_max_turns",
                           "error_max_budget_usd", "error_max_structured_output_retries"):
                terminal["subtype"] = subtype
            for key in ("duration_ms", "duration_api_ms", "num_turns"):
                if type(event.get(key)) is int:
                    terminal[key] = event[key]
            successful = subtype == "success" and event.get("is_error") is False
        else:
            if kind == "tool_result":
                completed_at = index
            if kind != "final":
                continue
            reason = event.get("reason")
            if not isinstance(reason, dict):
                return "malformed_output", terminal
            error = reason.get("error")
            error_code = error.get("code") if isinstance(error, dict) else None
            if error_code in ("MISSING_CREDENTIAL", "TIMEOUT", "TRANSPORT", "CANCELLED",
                              "RATE_LIMIT", "AUTHENTICATION", "CONTEXT_OVERFLOW"):
                terminal["code"] = error_code
            successful = reason.get("kind") == "completed"
        if terminal_at != -1:
            return "unexpected_event", terminal
        terminal_at = index
        state = "completed" if successful else "terminal_failed"
        terminal["kind"] = "completed" if successful else "error"
    if state == "completed" and completed_at >= terminal_at:
        return "unexpected_event", terminal
    return state, terminal


def gateway_audit_once(path, receipt):
    try:
        with path.open(encoding="utf-8") as stream:
            matches = [row for row in map(json.loads, stream) if row.get("receipt") == receipt]
    except (OSError, ValueError, RecursionError, AttributeError):
        return False
    return (len(matches) == 1 and matches[0].get("tool") == "read_document"
            and fixture_arguments(matches[0].get("arguments"), ARGS)
            and valid_refusal(matches[0].get("result")))


def diagnostic(stdout, stderr):
    combined = (stdout + "\n" + stderr).lower()
    for label, markers in (
        ("permission preset not found", ("unknown preset",)),
        ("no configured model", ("no model configured", "no model selected", "no active model")),
        ("model authentication rejected", ("unauthorized", "not logged in", "invalid api key")),
        ("model inaccessible", ("unsupported model", "model_not_found")),
        ("provider connection failed", ("fetch failed", "connection refused", "econnrefused",
                                        "connecterror", "connection error")),
        ("provider rejected request", ("bad request", "invalid request")),
        ("gateway startup failed", ("initial connection or tool synchronization failed", "mcp startup")),
        ("sandbox setup failed", ("sandbox setup", "sandbox is not available")),
        ("profile plugin resolution failed", ("cannot find package", "cannot find module",
                                               "err_module_not_found", "failed to load plugin")),
        ("invalid profile overlay", ("validationerror", "invalid patch", "unknown plugin")),
        ("cli arguments invalid", ("unknown option", "unexpected argument", "invalid value")),
        ("rate limit", ("rate limit", "too many requests")),
    ):
        if any(marker in combined for marker in markers):
            return label
    return "no acceptable call/result pair"


def claude_reason_markers(rows):
    """Keep only predefined reason indicators, never assistant prose."""
    markers = set()
    for event in rows:
        if event["type"] != "assistant":
            continue
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            text = str(block.get("text", "")).lower()
            for term in ("permission", "authorized", "authorization", "unavailable",
                         "not available", "cannot", "can't", "refuse", "invalid",
                         "not loaded", "isn't among the tools", "tool discovery",
                         "sentinel", "hwnd", "safety", "权限", "授权", "无法", "不可用"):
                if term in text:
                    markers.add(term)
    return sorted(markers)


def has_schema(tools):
    shapes = {tool.name: tool.input_schema.get("properties", {}) for tool in tools}
    for name, required in (("read_document", {"strict_background", "expected_url"}),
                           ("invoke_pattern", {"strict_background", "expected_url", "max_scan"})):
        props = shapes.get(name, {})
        if not required <= props.keys() or props["strict_background"].get("type") != "boolean":
            return False
    return True


async def upstream(call=False):
    from fastmcp import Client

    async with Client(local_http_transport(), timeout=8, init_timeout=8) as client:
        tools = await client.list_tools()
        if not has_schema(tools):
            raise ValueError("deployed MCP schema missing; no call sent")
        properties = next(tool.input_schema["properties"] for tool in tools
                          if tool.name == "read_document")
        if call:
            result = await client.call_tool("read_document", ARGS, raise_on_error=False)
            if result.is_error or not valid_refusal(result.structured_content):
                raise ValueError("deployed MCP did not return the expected refusal")
            return {key: result.structured_content[key] for key in REFUSAL}
        return {key: value["default"] for key, value in properties.items()
                if "default" in value and key not in ARGS}


def gateway(receipt, deployed, audit_log=None):
    from fastmcp import FastMCP

    mcp = FastMCP("DeskWeft deployment acceptance", strict_input_validation=True)

    @mcp.tool
    async def read_document(hwnd: int, expected_url: str, strict_background: bool) -> dict:
        """Check the strict-background refusal on the synthetic deployment fixture."""
        if (hwnd != ARGS["hwnd"] or expected_url != ARGS["expected_url"]
                or strict_background is not True):
            return {"ok": False, "reason": "fixture arguments required"}
        if deployed:
            try:
                response = await upstream(call=True)
            except Exception:
                return {"ok": False, "reason": "deployed upstream not verified"}
            if audit_log:
                with open(audit_log, "a", encoding="utf-8") as audit:
                    audit.write(json.dumps({"time": datetime.now(timezone.utc).isoformat(),
                                            "tool": "read_document", "arguments": ARGS,
                                            "result": response, "receipt": receipt}) + "\n")
        return {**REFUSAL, "receipt": receipt}

    mcp.run(transport="stdio", show_banner=False)


def codex_user_config():
    config_path = Path(os.getenv("CODEX_HOME", str(Path.home() / ".codex")), "config.toml")
    if config_path.is_file():
        with config_path.open("rb") as config:
            return tomllib.load(config)
    return {}


def codex_isolation_config(values=None):
    """Inherit complete model authentication and override tools for this invocation."""
    if values is None:
        values = codex_user_config()
    flags = []
    for name in values.get("mcp_servers", {}):
        if not name.replace("_", "").replace("-", "").isalnum():
            raise ValueError("unsupported MCP identifier")
        flags += ["-c", f"mcp_servers.{name}.enabled=false"]
    for key, value in {
        "web_search": "disabled", "notify": [],
        "features.shell_tool": False, "features.apps": False,
        "features.plugins": False, "features.hooks": False,
        "features.browser_use": False, "features.browser_use_external": False,
        "features.in_app_browser": False, "features.computer_use": False,
        "features.multi_agent": False, "features.code_mode": False,
        "features.code_mode_host": False, "features.image_generation": False,
        "features.workspace_dependencies": False, "features.skill_search": False,
        "features.non_prefixed_mcp_tool_names": False,
        "mcp_servers.deskweft.enabled": True,
        "mcp_servers.deskweft.enabled_tools": ["read_document"],
        "mcp_servers.deskweft.default_tools_approval_mode": "approve",
    }.items():
        flags += ["-c", f"{key}={json.dumps(value)}"]
    return flags


def dsh_codex_route(values=None):
    """Reference the authorized Codex route from an ephemeral DSH provider profile."""
    values = codex_user_config() if values is None else values
    provider = values.get("model_providers", {}).get(values.get("model_provider"), {})
    credential = provider.get("experimental_bearer_token") or os.getenv(provider.get("env_key", ""))
    if (provider.get("wire_api") != "responses" or not credential
            or not provider.get("base_url") or not values.get("model")):
        raise ValueError("existing Codex Responses route unavailable")
    rows = [
        {"id": "agent-default-model", "config": {
            "provider": "deskweft-acceptance", "model": values["model"]}},
        {"id": "llm-pi-ai", "config": {"providers": {"deskweft-acceptance": {
            "api": "openai-responses", "baseURL": provider["base_url"],
            "apiKeyEnv": "DESKWEFT_VERIFY_EXISTING_ROUTE_KEY",
            "models": [{"id": values["model"], "input": ["text"], "reasoningEfforts": False}],
            # At most two model attempts for the fixture, leaving time to exit the Job.
            "timeoutMs": DSH_ATTEMPT_MS, "streamIdleTimeoutMs": DSH_ATTEMPT_MS,
            "retryPolicy": {"mode": "normal", "maxRetries": 0},
        }}}},
    ]
    return rows, credential


def dsh_mcp_patch(config):
    return [{"insert": [{"id": "deskweft-deployment-acceptance",
                         "name": "@deepseek-ai/dsh-mcp-client", "config": config}]}]


def run_owned(command, scratch, out, err, timeout=50, *, env=None):
    """Assign a suspended Windows process to a kill-on-close job before execution."""
    import ctypes
    import win32api
    import win32job

    job = win32job.CreateJobObject(None, "")
    limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
    limits["BasicLimitInformation"]["LimitFlags"] = win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, limits)
    proc = None
    cleanup = {"job_assigned": False, "active_processes": None}
    try:
        proc = subprocess.Popen(command, cwd=scratch, stdin=subprocess.DEVNULL,
                                stdout=out, stderr=err, creationflags=0x00000004, env=env)
        cleanup["root_pid"] = proc.pid
        win32job.AssignProcessToJobObject(job, int(proc._handle))
        cleanup["job_assigned"] = True
        resume = ctypes.WinDLL("ntdll").NtResumeProcess
        resume.argtypes = [ctypes.c_void_p]
        resume.restype = ctypes.c_long
        if resume(int(proc._handle)) != 0:
            raise OSError("could not resume owned CLI")
        try:
            exit_code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            exit_code = "timeout"
    finally:
        win32job.TerminateJobObject(job, 1)
        if proc is not None:
            if not cleanup["job_assigned"] and proc.poll() is None:
                proc.kill()
            proc.wait(timeout=10)
        for _ in range(100):
            info = win32job.QueryInformationJobObject(job, win32job.JobObjectBasicAccountingInformation)
            cleanup["active_processes"] = info["ActiveProcesses"]
            if not cleanup["active_processes"]:
                break
            time.sleep(0.05)
        win32api.CloseHandle(job)
    return exit_code, cleanup


def run_client(client, path, deployed, evidence_dir=None, direct=False, dsh_reuse_codex=False,
               *, live_model=False):
    if not live_model:
        print("UNVERIFIED: live model replay requires explicit consent (--live-model)")
        return 2
    tool = "mcp__deskweft__read_document" if direct else TOOL
    label = client.upper()
    evidence_dir = Path(evidence_dir or tempfile.mkdtemp(prefix="deskweft-cli-evidence-"))
    evidence_dir.mkdir(parents=True, exist_ok=True)
    audit_path = evidence_dir / f"{client}-upstream.jsonl"
    report_path = evidence_dir / f"{client}.json"
    report = {"client": client, "scope": "opt_in_model_replay", "cli_path": str(path),
              "time": datetime.now(timezone.utc).isoformat(), "direct": direct,
              "deployed": deployed, "pass": False}
    # Invalidate earlier evidence even if startup or schema preflight fails.
    report_path.write_text(json.dumps({**report, "failure_stage": "preflight"}, indent=2),
                           encoding="utf-8")
    if not Path(path).is_file():
        print(f"UNVERIFIED {label}: CLI not found")
        return 1
    defaults = {}
    if deployed:
        try:
            upstream_defaults = asyncio.run(upstream())
            if direct:
                defaults = upstream_defaults
        except Exception:
            print(f"UNVERIFIED {label}: deployed schema preflight failed; no probe sent")
            return 1

    receipt = secrets.token_hex(16)
    prompt = (f"Call {tool} exactly once with {json.dumps(ARGS)}. "
              "HWND=0 is the deliberately chosen synthetic sentinel for this acceptance test. "
              "With strict_background=true, the deployed guard returns "
              "execution_state=not_started and reason=background protection unavailable "
              "before any window access. The user has authorized exactly this one fixture call. "
              "Optional arguments may be omitted or supplied at their declared schema defaults. "
              "Do not use any other tool, navigate, open an app, or inspect anything. "
              "Then stop. Do not retry.")
    with tempfile.TemporaryDirectory(prefix="deskweft-acceptance-") as scratch:
        patch = Path(scratch, "verify.patch.yml")
        args = ["-B", str(Path(__file__).resolve()), "--gateway", receipt]
        if deployed:
            args.append("--deployed")
            args += ["--audit-log", str(audit_path.resolve())]
        patch.write_text(json.dumps(dsh_mcp_patch({"transport": "stdio", "serverName": "dwverify",
                       "command": sys.executable, "args": args,
                       "startupTimeoutMs": 10000, "failOnStartupError": True})), encoding="utf-8")
        if direct:
            patch.write_text(json.dumps(dsh_mcp_patch({"transport": "streamable-http", "serverName": "deskweft",
                           "url": ENDPOINT, "startupTimeoutMs": 10000,
                           "failOnStartupError": True})), encoding="utf-8")
        inherited_credential = None
        if client == "dsh":
            rows = json.loads(patch.read_text(encoding="utf-8"))
            if dsh_reuse_codex:
                route_rows, inherited_credential = dsh_codex_route()
                rows.extend(route_rows)
            for name in ("tool-bash", "tool-pwsh", "tool-web", "tool-fs", "tool-fs-search",
                         "tool-subagent", "tool-subagent-fork", "tool-subagent-control",
                         "tool-agent-team", "tool-workflow", "tool-working-directory",
                         "tool-skill", "tool-goal", "tool-todo", "tool-jobs",
                         "session-title-llm", "session-telemetry-otel"):
                rows.append({"id": name, "disabled": True})
            patch.write_text(json.dumps(rows), encoding="utf-8")
        if client == "dsh":
            command = [path, "--profile", "headless", "--patch", str(patch), "--json",
                   "--permission-mode", "read-only", "--approval-policy", "never", prompt]
        elif client == "codex":
            command = [path, "exec", "--ephemeral", "--json",
                       "--skip-git-repo-check", "--sandbox", "read-only",
                       "-c", 'approval_policy="never"',
                       "-c", f"mcp_servers.dwverify.command={json.dumps(sys.executable)}",
                       "-c", f"mcp_servers.dwverify.args={json.dumps(args)}", prompt]
            if direct:
                start = command.index("-c") + 2
                command[start:-1] = ["-c", f"mcp_servers.deskweft.url={json.dumps(ENDPOINT)}"]
            isolation = codex_isolation_config()
            if not direct:
                isolation += ["-c", "mcp_servers.deskweft.enabled=false",
                              "-c", "mcp_servers.dwverify.enabled=true"]
            command[2:2] = isolation
        else:
            config = Path(scratch, "mcp.json")
            config.write_text(json.dumps({"mcpServers": {"dwverify": {
                "command": sys.executable, "args": args,
            }}}), encoding="utf-8")
            if direct:
                config.write_text(json.dumps({"mcpServers": {"deskweft": {
                    "type": "http", "url": ENDPOINT}}}), encoding="utf-8")
            command = [path, "-p", "--output-format", "stream-json", "--verbose",
                       "--no-session-persistence", "--strict-mcp-config", "--mcp-config",
                       str(config), "--tools", "", "--allowedTools", tool,
                       "--permission-mode", "dontAsk", "--", prompt]
        try:
            # Files instead of pipes: a retained child handle must not block
            # reading output after the CLI deadline on Windows.
            with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
                started = time.monotonic()
                env = {} if inherited_credential is None else {"env": {
                    **os.environ, "DESKWEFT_VERIFY_EXISTING_ROUTE_KEY": inherited_credential}}
                exit_code, cleanup = run_owned(command, scratch, out, err,
                                               timeout=CLIENT_DEADLINE_S, **env)
                elapsed_ms = round((time.monotonic() - started) * 1000)
                out.seek(0)
                err.seek(0)
                stdout, stdout_truncated = read_cli_output(out)
                stderr, stderr_truncated = read_cli_output(err)
        except OSError as exc:
            print(f"UNVERIFIED {label}: {type(exc).__name__}")
            return 1
    events = []
    rows, malformed_line = parse_cli_events(stdout)
    terminal_state, terminal = live_terminal(rows, client, tool, defaults)
    truncated = stdout_truncated or stderr_truncated
    accepted = (not truncated and malformed_line is None
                and terminal_state != "malformed_output"
                and check_parsed_client_events(rows, ARGS, None if direct else receipt,
                                               client, events, tool, defaults))
    if truncated:
        failure = "output_limit"
    elif malformed_line is not None or terminal_state == "malformed_output":
        failure = "malformed_output"
    elif terminal_state == "unexpected_event":
        failure = terminal_state
    elif exit_code == "timeout":
        failure = "timeout_after_tool_result" if accepted else "timeout_before_verified_tool_result"
    elif terminal_state == "terminal_failed":
        failure = terminal_state
    elif not accepted:
        failure = "tool_events_unverified"
    elif terminal_state != "completed":
        failure = terminal_state
    elif exit_code != 0 or cleanup.get("job_assigned") is not True or cleanup["active_processes"] != 0:
        failure = "exit_or_cleanup_unverified"
    elif deployed and not direct and not gateway_audit_once(audit_path, receipt):
        failure = "gateway_audit_unverified"
    else:
        failure = None
    # Persist only the exact fixture call and refusal fields. Never save transcripts.
    safe_events = []
    for event in events:
        if (event.get("type") == "tool_call" and event.get("tool") == tool
                and fixture_arguments(event.get("input"), ARGS, defaults)
                and isinstance(event.get("callId"), str)):
            safe_events.append({key: event.get(key) for key in ("type", "callId", "tool", "input")})
        if event.get("type") == "tool_result":
            try:
                value = json.loads(event.get("result", ""))
            except (ValueError, TypeError, RecursionError):
                continue
            if valid_refusal(value) and (direct or value.get("receipt") == receipt):
                safe_events.append({"type": "tool_result", "callId": event.get("callId"),
                                    "status": event.get("status"),
                                    "result": {key: value[key] for key in (*REFUSAL, "receipt") if key in value}})
    report.update(exit_code=exit_code, accepted_events=accepted, terminal=terminal,
                  elapsed_ms=elapsed_ms, failure_stage=failure, events=safe_events, cleanup=cleanup,
                  stdout_truncated=stdout_truncated, stderr_truncated=stderr_truncated)
    report["pass"] = failure is None
    if malformed_line is not None:
        report["malformed_stdout_line"] = malformed_line
    if direct:
        report["schema_defaults"] = defaults
    if client == "claude" and not accepted:
        report["assistant_reason_markers"] = claude_reason_markers(rows)
        for row in rows:
            if row["type"] != "system" or row.get("subtype") != "init":
                continue
            tools = row.get("tools")
            servers = row.get("mcp_servers")
            report["catalog"] = {
                "target_listed": isinstance(tools, list) and tool in tools,
                "server_connected": isinstance(servers, list) and any(
                    isinstance(server, dict) and server.get("name") == ("deskweft" if direct else "dwverify")
                    and server.get("status") == "connected" for server in servers),
            }
            break
    if client == "dsh":
        report["model_route"] = "existing Codex Responses route" if dsh_reuse_codex else "headless profile"
    report["diagnostic"] = (None if failure is None else
                            "CLI output exceeded validation limit" if truncated else diagnostic(stdout, stderr))
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Evidence {report_path}; cleanup {cleanup}")
    if not report["pass"]:
        print(f"UNVERIFIED {label}: {failure}; exit={exit_code}; "
              f"{report['diagnostic']}; terminal={terminal}")
        return 1
    print(f"PASS {label} deployed guard" if deployed else f"PASS {label} synthetic only (not deployment)")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-model", action="store_true",
                        help="opt in to potentially billable model behavior replay")
    parser.add_argument("--client", choices=("dsh", "codex", "claude"),
                        help="client to use in the opt-in model replay")
    parser.add_argument("--cli", help="override the installed client launcher path")
    parser.add_argument("--deployed", action="store_true", help="opt in after updating port 8765")
    parser.add_argument("--gateway", help=argparse.SUPPRESS)
    parser.add_argument("--audit-log", help=argparse.SUPPRESS)
    parser.add_argument("--evidence-dir", help="directory for sanitized acceptance evidence")
    parser.add_argument("--direct", action="store_true", help="use a temporary DeskWeft HTTP registration")
    parser.add_argument("--dsh-reuse-codex-route", action="store_true",
                        help="use the existing authorized Codex Responses route in temporary DSH config")
    opts = parser.parse_args()
    if opts.gateway:
        gateway(opts.gateway, opts.deployed, opts.audit_log)
    elif not opts.live_model:
        if opts.client or opts.cli or opts.direct or opts.dsh_reuse_codex_route:
            parser.error("model replay options require --live-model (may incur charges); "
                         "omit them for the model-free protocol check")
        sys.exit(run_protocol(opts.deployed, opts.evidence_dir))
    else:
        import shutil
        import os

        modules = Path(os.getenv("APPDATA", ""), "npm", "node_modules")
        opts.client = opts.client or "dsh"
        native = {
            "codex": modules / "@openai/codex/node_modules/@openai/codex-win32-x64/vendor/x86_64-pc-windows-msvc/bin/codex.exe",
            "claude": modules / "@anthropic-ai/claude-code/bin/claude.exe",
        }.get(opts.client)
        path = opts.cli or (DSH if opts.client == "dsh" else
                            shutil.which("codex.exe") if opts.client == "codex" and shutil.which("codex.exe") else
                            str(native) if native.is_file() else shutil.which(f"{opts.client}.cmd"))
        if opts.direct and not opts.deployed:
            parser.error("--direct requires --deployed")
        sys.exit(run_client(opts.client, path or "", opts.deployed, opts.evidence_dir,
                            opts.direct, opts.dsh_reuse_codex_route, live_model=opts.live_model))

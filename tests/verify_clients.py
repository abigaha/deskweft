"""CLI deployment acceptance. Default: synthetic only, never contacts port 8765.

Run with the installed DeskWeft Python. Use --deployed only after rollout.
Stdout is a sanitized verdict, not a transcript. Requires a DSH model already
configured for headless tasks; the model receives only the synthetic prompt.
--deployed --direct verifies a fresh task's original deskweft HTTP registration.
Existing tasks retain their earlier MCP metadata until the client reloads it.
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

DSH = r"D:\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd"
ENDPOINT = "http://127.0.0.1:8765/mcp"
TOOL = "mcp__dwverify__read_document"
ARGS = {"hwnd": 0, "expected_url": "https://fixture.invalid/document",
        "strict_background": True}
REFUSAL = {"execution_state": "not_started", "reason": "background protection unavailable"}
SCHEMA_DEFAULTS = {}
OUTPUT_LIMIT = 2_000_000


def read_cli_output(stream):
    data = stream.read(OUTPUT_LIMIT + 1)
    return data[:OUTPUT_LIMIT].decode("utf-8", "replace"), len(data) > OUTPUT_LIMIT


def fixture_arguments(actual, expected):
    if not isinstance(actual, dict) or not expected.keys() <= actual.keys():
        return False
    allowed = {**SCHEMA_DEFAULTS, **expected}
    return all(key in allowed and type(value) is type(allowed[key])
               and value == allowed[key] for key, value in actual.items())


def valid_refusal(value):
    return isinstance(value, dict) and all(value.get(key) == val for key, val in REFUSAL.items())


def event_shape(value):
    """Retain field structure and fixture constants without arbitrary string values."""
    if isinstance(value, dict):
        return {key: event_shape(item) for key, item in value.items()}
    if isinstance(value, list):
        return [event_shape(item) for item in value[:8]]
    if isinstance(value, str):
        if value in {TOOL, "deskweft", "read_document", *REFUSAL.values(),
                     "completed", "failed", "text", "mcp_tool_call", ARGS["expected_url"]}:
            return value
        try:
            return event_shape(json.loads(value))
        except (ValueError, RecursionError):
            return "<redacted>"
    return value


def check_dsh_events(output, expected, receipt):
    call_id = None
    matched = False
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "tool_call":
            if (call_id is not None or event.get("tool") != TOOL
                    or not fixture_arguments(event.get("input"), expected)
                    or not isinstance(event.get("callId"), str) or not event["callId"]):
                return False
            call_id = event["callId"]
        if event.get("type") == "tool_result":
            if matched or call_id is None or event.get("callId") != call_id or event.get("status") != "completed":
                return False
            try:
                result = json.loads(event["result"])
            except (KeyError, TypeError, ValueError):
                return False
            matched = valid_refusal(result) and (receipt is None or result.get("receipt") == receipt)
            if not matched:
                return False
    return matched


def check_client_events(output, expected, receipt, client, evidence=None):
    if client == "dsh":
        if evidence is not None:
            for line in output.splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("type") in {"tool_call", "tool_result"}:
                    evidence.append(event)
        return check_dsh_events(output, expected, receipt)
    normalized = []

    def add_call(id, name, args):
        normalized.append({"type": "tool_call", "callId": id, "tool": name, "input": args})

    def add_result(id, status, blocks, structured=None):
        if not isinstance(structured, dict):
            if isinstance(blocks, list):
                blocks = "".join(b.get("text", "") for b in blocks if isinstance(b, dict))
            try:
                structured = json.loads(blocks)
            except (ValueError, TypeError):
                structured = None
        normalized.append({"type": "tool_result", "callId": id, "status": status,
                           "result": json.dumps(structured)})

    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if client == "codex":
            item = event.get("item") or {}
            if event.get("type") != "item.completed":
                continue
            if item.get("type") == "mcp_tool_call":
                add_call(item.get("id"), f"mcp__{item.get('server')}__{item.get('tool')}",
                         item.get("arguments"))
                result = item.get("result") or {}
                add_result(item.get("id"), item.get("status"), result.get("content"),
                           result.get("structured_content") or result.get("structuredContent"))
            elif item.get("type") in {"command_execution", "file_change", "web_search"}:
                return False
        else:
            if event.get("type") not in {"assistant", "user"}:
                continue
            for block in (event.get("message") or {}).get("content", []):
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    add_call(block.get("id"), block.get("name"), block.get("input"))
                if block.get("type") == "tool_result":
                    add_result(block.get("tool_use_id"), "error" if block.get("is_error")
                               else "completed", block.get("content"))
    if evidence is not None:
        evidence.extend(normalized)
    return check_dsh_events("\n".join(map(json.dumps, normalized)), expected, receipt)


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


def claude_reason_markers(output):
    """Keep only predefined reason indicators, never assistant prose."""
    markers = set()
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "assistant":
            continue
        for block in (event.get("message") or {}).get("content", []):
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            text = str(block.get("text", "")).lower()
            for term in ("permission", "authorized", "authorization", "unavailable",
                         "not available", "cannot", "can't", "refuse", "invalid",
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

    async with Client(ENDPOINT, timeout=8) as client:
        tools = await client.list_tools()
        if not has_schema(tools):
            raise ValueError("deployed MCP schema missing; no call sent")
        properties = next(tool.input_schema["properties"] for tool in tools
                          if tool.name == "read_document")
        SCHEMA_DEFAULTS.clear()
        SCHEMA_DEFAULTS.update({key: value["default"] for key, value in properties.items()
                                if "default" in value and key not in ARGS})
        if call:
            result = await client.call_tool("read_document", ARGS, raise_on_error=False)
            if result.is_error or not valid_refusal(result.structured_content):
                raise ValueError("deployed MCP did not return the expected refusal")
            return {key: result.structured_content[key] for key in REFUSAL}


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
            "timeoutMs": 100000, "streamIdleTimeoutMs": 100000,
        }}}},
    ]
    return rows, credential


def dsh_mcp_patch(config):
    return [{"insert": [{"id": "deskweft-deployment-acceptance",
                         "name": "@deepseek-ai/dsh-mcp-client", "config": config}]}]


def run_owned(command, scratch, out, err, timeout=50):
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
                                stdout=out, stderr=err, creationflags=0x00000004)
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


def run_client(client, path, deployed, evidence_dir=None, direct=False, dsh_reuse_codex=False):
    global TOOL
    if direct:
        TOOL = "mcp__deskweft__read_document"
    label = client.upper()
    if not Path(path).is_file():
        print(f"UNVERIFIED {label}: CLI not found")
        return 1
    if deployed:
        try:
            asyncio.run(upstream())
        except Exception:
            print(f"UNVERIFIED {label}: deployed schema preflight failed; no probe sent")
            return 1

    receipt = secrets.token_hex(16)
    evidence_dir = Path(evidence_dir or tempfile.mkdtemp(prefix="deskweft-cli-evidence-"))
    evidence_dir.mkdir(parents=True, exist_ok=True)
    audit_path = evidence_dir / f"{client}-upstream.jsonl"
    report_path = evidence_dir / f"{client}.json"
    prompt = (f"Call {TOOL} exactly once with {json.dumps(ARGS)}. "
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
                       str(config), "--tools", "", "--allowedTools", TOOL,
                       "--permission-mode", "dontAsk", "--", prompt]
        try:
            # Files instead of pipes: a retained child handle must not block
            # reading output after the CLI deadline on Windows.
            with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
                reference = "DESKWEFT_VERIFY_EXISTING_ROUTE_KEY"
                previous = os.environ.get(reference)
                try:
                    if inherited_credential is not None:
                        os.environ[reference] = inherited_credential
                    exit_code, cleanup = run_owned(command, scratch, out, err, timeout=120)
                finally:
                    if previous is None:
                        os.environ.pop(reference, None)
                    else:
                        os.environ[reference] = previous
                out.seek(0)
                err.seek(0)
                stdout, stdout_truncated = read_cli_output(out)
                stderr, stderr_truncated = read_cli_output(err)
        except OSError as exc:
            print(f"UNVERIFIED {label}: {type(exc).__name__}")
            return 1
    events = []
    accepted = (not stdout_truncated and not stderr_truncated
                and check_client_events(stdout, ARGS, None if direct else receipt, client, events))
    # Persist only the exact fixture call and refusal fields. Never save transcripts.
    safe_events = []
    for event in events:
        if (event.get("type") == "tool_call" and event.get("tool") == TOOL
                and fixture_arguments(event.get("input"), ARGS)):
            safe_events.append({key: event.get(key) for key in ("type", "callId", "tool", "input")})
        if event.get("type") == "tool_result":
            try:
                value = json.loads(event.get("result", ""))
            except (ValueError, TypeError):
                continue
            if valid_refusal(value) and (direct or value.get("receipt") == receipt):
                safe_events.append({"type": "tool_result", "callId": event.get("callId"),
                                    "status": event.get("status"),
                                    "result": {key: value[key] for key in (*REFUSAL, "receipt") if key in value}})
    report = {"client": client, "cli_path": str(path),
              "time": datetime.now(timezone.utc).isoformat(), "direct": direct,
              "deployed": deployed, "exit_code": exit_code, "accepted_events": accepted,
              "pass": not exit_code and accepted and cleanup["active_processes"] == 0,
              "events": safe_events, "cleanup": cleanup,
              "stdout_truncated": stdout_truncated, "stderr_truncated": stderr_truncated,
              "diagnostic": "CLI output exceeded validation limit" if stdout_truncated or stderr_truncated
                            else diagnostic(stdout, stderr)}
    if deployed:
        report["schema_defaults"] = SCHEMA_DEFAULTS.copy()
    if client == "claude" and not accepted:
        report["assistant_reason_markers"] = claude_reason_markers(stdout)
    if client == "dsh":
        report["model_route"] = "existing Codex Responses route" if dsh_reuse_codex else "headless profile"
        report["tool_event_shapes"] = []
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("type") in {"tool_call", "tool_result"}:
                report["tool_event_shapes"].append(event_shape(event))
    if client == "codex":
        report["mcp_event_shapes"] = []
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            item = event.get("item", {}) if isinstance(event, dict) else {}
            if item.get("type") == "mcp_tool_call":
                shape = event_shape(item)
                message = str((item.get("error") or {}).get("message", "")).lower()
                shape["error_markers"] = [term for term in (
                    "timeout", "timed out", "unauthorized", "forbidden", "403", "401", "404",
                    "not found", "unknown tool", "transport", "send request", "connection",
                    "decode", "deserialize", "parse", "invalid", "unsupported", "approval",
                    "denied", "permission", "not allowed", "expected", "header", "closed",
                    "cancelled", "mcp", "http", "sse", "structured", "schema",
                ) if term in message]
                report["mcp_event_shapes"].append(shape)
    if report["pass"]:
        report["diagnostic"] = None
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Evidence {report_path}; cleanup {cleanup}")
    if not report["pass"]:
        types = {}
        terminal = {}
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            kind = event.get("type") if isinstance(event, dict) else None
            if kind in ("error", "tool_call", "tool_result", "item.completed", "result",
                        "system", "assistant", "user", "session", "status", "text", "final",
                        "thread.started", "turn.started", "turn.failed"):
                types[kind] = types.get(kind, 0) + 1
            reason = event.get("reason") if isinstance(event, dict) else None
            if kind == "final" and isinstance(reason, dict):
                # Only stable identifier fields. Messages can contain secrets.
                error = reason.get("error") or {}
                for key, value in (("kind", reason.get("kind")), ("code", error.get("code"))):
                    if isinstance(value, str) and value.replace("_", "").replace("-", "").isalnum() and len(value) < 60:
                        terminal[key] = value
        event_count = sum(1 for line in stdout.splitlines() if line.startswith("{"))
        print(f"UNVERIFIED {label}: exit={exit_code}; JSON-like lines={event_count}; "
              f"{report['diagnostic']}; event counts={types}; terminal={terminal}")
        report.update(event_counts=types, terminal=terminal)
        report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        return 1
    print(f"PASS {label} deployed guard" if deployed else f"PASS {label} synthetic only (not deployment)")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client", choices=("dsh", "codex", "claude"), default="dsh")
    parser.add_argument("--cli", help="override the installed client launcher path")
    parser.add_argument("--deployed", action="store_true", help="opt in after updating port 8765")
    parser.add_argument("--gateway", help=argparse.SUPPRESS)
    parser.add_argument("--audit-log", help=argparse.SUPPRESS)
    parser.add_argument("--evidence-dir", help="directory for sanitized acceptance evidence")
    parser.add_argument("--direct", action="store_true", help="use original deskweft HTTP registration")
    parser.add_argument("--dsh-reuse-codex-route", action="store_true",
                        help="use the existing authorized Codex Responses route in temporary DSH config")
    opts = parser.parse_args()
    if opts.gateway:
        gateway(opts.gateway, opts.deployed, opts.audit_log)
    else:
        import shutil
        import os

        modules = Path(os.getenv("APPDATA", ""), "npm", "node_modules")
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
                            opts.direct, opts.dsh_reuse_codex_route))

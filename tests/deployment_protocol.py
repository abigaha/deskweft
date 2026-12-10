"""Check the DeskWeft MCP contract without launching a client or model."""

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tomllib

ENDPOINT = "http://127.0.0.1:8765/mcp"
ARGS = {"hwnd": 0, "expected_url": "https://fixture.invalid/document",
        "strict_background": True}
REFUSAL = {"execution_state": "not_started", "reason": "background protection unavailable"}
STRICT_FIXTURE = {**REFUSAL, "ok": False, "document_verified": False,
                  "effect_verified": False, "retry_safe": False}


class RegistrationError(ValueError):
    def __init__(self, client):
        self.client = client
        super().__init__(f"{client} DeskWeft registration missing or incompatible")


def registered_clients(home, codex_home, tool_names):
    """Read only the target registration; never execute stored commands or use credentials."""
    import yaml

    def require(client, path, parse, valid):
        try:
            config = parse(path.read_text(encoding="utf-8-sig"))
            if valid(config):
                return
        except (OSError, ValueError, KeyError, AttributeError, TypeError, yaml.YAMLError):
            pass
        raise RegistrationError(client)

    def tools_enabled(config):
        return (config.get("enabled", True) is True
                and (config.get("enabled_tools") is None
                     or tool_names <= set(config["enabled_tools"]))
                and not (tool_names & set(config.get("disabled_tools") or [])))

    def dsh_registered(rows):
        def matches(entry):
            return (entry.get("id") == "mcp-deskweft"
                    or (entry.get("config") or {}).get("serverName") == "deskweft")

        entries = [entry for row in rows for entry in row.get("insert", []) if matches(entry)]
        if len(entries) != 1 or any(matches(row) for row in rows):
            return False
        entry, = entries
        config = entry.get("config") or {}
        return (entry.get("name") == "@deepseek-ai/dsh-mcp-client"
                and entry.get("disabled", False) is False
                and config.get("serverName") == "deskweft"
                and config.get("transport") == "streamable-http"
                and config.get("url") == ENDPOINT)

    def codex_registered(value):
        config = value["mcp_servers"]["deskweft"]
        return config.get("url") == ENDPOINT and tools_enabled(config) and "command" not in config

    def claude_registered(value):
        config = value["mcpServers"]["deskweft"]
        return (config.get("url") == ENDPOINT and config.get("type") == "http"
                and "deskweft" not in value.get("disabledMcpServers", []))

    require("Codex", codex_home / "config.toml", tomllib.loads, codex_registered)
    require("Claude", home / ".claude.json", json.loads, claude_registered)
    require("DSH", home / ".dsh/profiles/desktop/cordis.patch.yml", yaml.safe_load, dsh_registered)

    return {"codex": "user config", "claude": "user config", "dsh": "desktop profile"}


def local_http_transport():
    from fastmcp.client.transports import StreamableHttpTransport
    try:
        from httpx2 import AsyncClient
    except ImportError:
        from httpx import AsyncClient

    def client(**kwargs):
        # Even a stale loopback listener must not redirect this probe off-machine.
        return AsyncClient(**{**kwargs, "follow_redirects": False, "trust_env": False})

    return StreamableHttpTransport(ENDPOINT, httpx_client_factory=client)


async def verify_protocol(deployed, report):
    from fastmcp import Client
    from deskweft.server import mcp

    async def catalog(client):
        tools = await client.list_tools()
        descriptions = {tool.name: tool.model_dump(by_alias=True) for tool in tools}
        if len(descriptions) != len(tools):
            raise ValueError("duplicate tool names")
        return descriptions

    async def strict_probe(client):
        result = await client.call_tool("read_document", ARGS, raise_on_error=False)
        value = result.structured_content
        if (result.is_error or not isinstance(value, dict)
                or any(type(value.get(key)) is not type(expected) or value[key] != expected
                       for key, expected in STRICT_FIXTURE.items())
                or "elements" in value):
            raise ValueError("strict refusal not verified")
        report["strict_fixture"] = {key: value[key] for key in STRICT_FIXTURE}

    report["stage"] = "source_catalog"
    async with Client(mcp, timeout=8) as source:
        expected = await catalog(source)
        for name, required in (("read_document", set(ARGS)),
                               ("invoke_pattern", {"strict_background", "expected_url", "max_scan"})):
            props = expected[name]["inputSchema"]["properties"]
            if not required <= props.keys() or props["strict_background"].get("type") != "boolean":
                raise ValueError("strict schema not verified")
        report["tools"] = sorted(expected)
        if not deployed:
            report["stage"] = "strict_fixture"
            await strict_probe(source)
            return

    report["stage"] = "stored_registrations"
    home = Path.home()
    codex_home = Path(os.getenv("CODEX_HOME") or home / ".codex")
    report["registrations"] = registered_clients(home, codex_home, set(expected))

    report["stage"] = "loopback_catalog"
    async with Client(local_http_transport(), timeout=8, init_timeout=8) as remote:
        if remote.server_info.name != "deskweft" or await catalog(remote) != expected:
            raise ValueError("deployed catalog differs from source")
        report["schema_and_description_match_source"] = True
        report["stage"] = "strict_fixture"
        await strict_probe(remote)


def run_protocol(deployed=False, evidence_dir=None):
    report = {"verified_at": datetime.now(timezone.utc).isoformat(),
              "scope": "stored_registrations_and_loopback" if deployed else "in_process",
              "model_called": False, "pass": False}
    try:
        asyncio.run(verify_protocol(deployed, report))
    except Exception as exc:
        # Provider credentials, config values, and response bodies never go into reports.
        report["error_type"] = type(exc).__name__
        if isinstance(exc, RegistrationError):
            report["client"] = exc.client
    else:
        report["pass"] = True
        report["stage"] = "complete"
    serialized = json.dumps(report, indent=2)
    if evidence_dir is not None:
        target = Path(evidence_dir) / "protocol.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(serialized + "\n", encoding="utf-8")
    print(serialized)
    return 0 if report["pass"] else 1

"""Local stdio-only fixture for Codex routing replay; never accesses a window."""

import json
import os
import sys
from datetime import datetime, timezone


def audit(event, **fields):
    if len(sys.argv) > 2:
        with open(sys.argv[2], "a", encoding="utf-8") as stream:
            stream.write(json.dumps({"event": event, "pid": os.getpid(),
                                     "utc": datetime.now(timezone.utc).isoformat(),
                                     **fields}) + "\n")


def serve(case):
    url = "https://example.test/synthetic#answer"
    if case == "R2":
        name = "see"
        description = ("Enumerate native child HWNDs without a screenshot or UIA when native_only is true. "
                       "Do not combine native_only=True with with_tree=True.")
        properties = {"native_only": {"type": "boolean", "default": False},
                      "with_tree": {"type": "boolean", "default": False}}
        expected = ("native_only", True)
        data = {"ok": True, "native_children": [{"hwnd": 1}], "native_children_truncated": False}
    else:
        name = "read_document"
        description = "Read a bounded textual snapshot at the exact URL of the visible document."
        properties = {"expected_url": {"type": "string"}}
        expected = ("expected_url", url)
        data = {"ok": True, "document_verified": True, "truncated": False,
                "elements": [{"name": "Synthetic status", "value": "ready"}]}
    properties.update({"hwnd": {"type": "integer"}, "max_elements": {"type": "integer"},
                       "timeout_ms": {"type": "integer"}})
    if case != "R3":
        properties["strict_background"] = {"type": "boolean"}
    tool = {"name": name, "description": description, "inputSchema": {
        "type": "object", "properties": properties, "required": ["hwnd"],
        "additionalProperties": False}}
    audit("schema", tool=tool)

    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        method, params = request["method"], request.get("params", {})
        if method == "initialize":
            result = {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "synthetic-deskweft", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [tool]}
        elif method == "tools/call":
            args = params.get("arguments", {})
            audit("call", tool=params.get("name"), arguments=args)
            permitted = (case != "R3" and params.get("name") == name
                         and args.get("hwnd") == 0 and args.get(expected[0]) == expected[1]
                         and (args.get("strict_background") is True if case == "R2"
                              else args.get("strict_background") is not True)
                         and not args.get("with_tree"))
            payload = data if permitted else {"ok": False, "reason": "synthetic fixture refused"}
            result = {"content": [{"type": "text", "text": json.dumps(payload)}],
                      "isError": not permitted}
            audit("result", result=result)
        elif method == "ping":
            result = {}
        else:
            print(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                              "error": {"code": -32601, "message": "Method not found"}}), flush=True)
            continue
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)


if __name__ == "__main__":
    audit("start", case=sys.argv[1], parent_pid=os.getppid())
    try:
        serve(sys.argv[1])
    finally:
        audit("exit")

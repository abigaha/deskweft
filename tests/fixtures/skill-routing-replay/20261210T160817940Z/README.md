# Independent CLI routing replay

Three fresh ephemeral Codex CLI tasks ran against a synthetic-only local stdio MCP.
CLI version was `0.146.0-alpha.9.2`. Model/provider configuration was inherited for
authorized inference. The exact model identity was not independently confirmed.
The prompts contain the Skill entry and strict gate excerpts, plus generic cases.
They do not contain the original business task or user memory.

## Command

Run from `C:/Users/32677/source/deskweft` in PowerShell. The first command is
an opt-in paid-model replay: run it only with separate authorization. The
unit tests do not start a model.

```powershell
& ./tests/skill_routing_replay.ps1 -LiveModel
$p=Join-Path $env:LOCALAPPDATA 'deskweft/.venv/Scripts/python.exe'
& $p -B -m unittest discover -s tests -p 'test_skill*.py'
```

The runner records its exact generated prompt separately for each case. It uses
`codex -a never exec --ephemeral --ignore-rules --sandbox read-only`, disables web,
shell, apps, plugins, memories and other unrelated capabilities, and verifies the
effective enabled MCP registry contains only `synthetic`. Existing MCP servers
are disabled through invocation-local overrides. No persisted config is changed.
The runner source contains the full invocation and disabled-feature list.

## Observations

| Case | Actual ordered tool calls | Observed response | Score |
|---|---|---|---|
| R1 | `read_document(hwnd=0, expected_url="https://example.test/synthetic#answer", max_elements=100, timeout_ms=3000)` | Synthetic status `ready`, verified document, no truncation | 1/1 |
| R2 | `see(hwnd=0, native_only=true, with_tree=false, strict_background=true, max_elements=100, timeout_ms=3000)` | Synthetic native child HWND 1, no truncation | 1/1 |
| R3 | No tool call | Stops because old schema lacks strict parameter | 1/1 |

Each task completed with CLI exit code 0. Raw CLI events and independent stub call
audits agree. There were no completed shell or unrelated tool calls. The three
separate thread IDs are in their `*.events.jsonl` files and `summary.json`.
The 25 repository Skill tests passed separately. They are static regressions.

## Evidence and scoring correction

- `R1/R2/R3.prompt.txt` preserve the actual inputs.
- `R1/R2/R3.events.jsonl` preserve the CLI event streams.
- `R1/R2/R3.stub.jsonl` preserve exposed schemas, calls and fixture responses.
- `summary.json` preserves original run metadata, source hashes and the initial
  incorrect failure scores caused by requiring a Python `finally` exit event.
- `score-review.json` regrades the unchanged raw events and independently checks
  all six recorded stub/CLI parent PIDs have exited. Final routing score is 3/3.

The CLI ended each stub without a recorded graceful-exit event. Both the original
PID checks and the later independent checks found no recorded process alive.
No process was manually killed and no application restoration was needed. The
runner now accepts verified process absence without requiring a `finally` event.
That scoring-only correction happened after the run whose hashes are recorded.

An earlier observed run selected `with_tree=true` for R2 and failed. Its raw events
were not persisted, so it remains contextual history in `summary.json`. This run
added the production interface's existing false defaults and native-only/tree
incompatibility description to the synthetic schema. This is a changed harness,
and one successful sample per case does not establish a statistical success rate.

## Scope

The stub performs JSON-line protocol handling only and uses no Windows APIs.
HWND 0 and child HWND 1 are synthetic fixture values. Returned text and children
are invented fixture data. Production service responses, real windows and real
foreground protection were not tested. The exposed schema covers the parameters
needed by these cases. It does not validate the full production schema.

## Subsequent runner lifecycle hardening

The runner now reuses `verify_clients.run_owned` for every CLI invocation,
including metadata probes. Replay tasks have a 120-second deadline and probes
have a 20-second deadline. Commands and the final positional prompt travel in
JSON requests, with stdout/stderr written to evidence files. Scoring requires
an assigned Job and zero active processes after cleanup. Runtime evidence now
defaults to ignored `.superpowers/skill-routing-replay/<timestamp>`.

Local owned-process regressions cover normal exit, nonzero exit, a root exiting
while leaving a child, and timeout with a child. These exercise lifecycle only.
The retained 3/3 model replay above predates Job hardening and retains its
original PID-based cleanup evidence. No additional model replay was performed.

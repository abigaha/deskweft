# DeskWeft

A Windows automation framework combining a skill, local app/version memory,
and a controlled, window-addressed MCP execution layer.

The skill guides exploration, route selection, validation and recovery. Memory
keeps observations and reusable plans with their evidence and trust state. The
MCP layer targets windows by handle, validates requests and runs UIA work in a
bounded worker. Background execution requires protection verified for the
current target and method; provider calls can activate windows. Foreground
routes require authorization covering the action.

## Why not patch window-mcp

The model of the usual desktop MCP is "snapshot the whole desktop (every
window's UIA tree), hand back coordinates, move the real cursor, click." That
has three structural costs: a full-desktop traversal takes 11–15 s, a real
cursor cannot coexist with a human, and coordinates only hold for the snapshot
that produced them.

This tool changes the model: **address a single window by hwnd** and act with
window messages and `PrintWindow`.

### What the numbers in this README are, and are not

Numbers below came from this machine on the date recorded, on one version of one
application. They are observations, not guarantees:

- a measured 504 ms `InvokePattern` does not mean every provider is slow, and a
  measured no-focus change does not mean a provider never takes focus;
- a working route for QQ does not transfer to another app or another version —
  that is what per-version memory is for;
- the two samples around a call (`foreground_before`/`after`) are two points in
  time. They cannot prove focus was never taken in between.

Read every figure as "here is what happened once, under these conditions".

## Measurements (on a normal Windows desktop)

| Operation | Time | Takes foreground |
|---|---|---|
| `windows()` list | ~1 ms | no |
| `PrintWindow` background capture | 16–31 ms | no |
| UIA tree read | 5 ms – 14 s | no |
| Win32 `BM_CLICK` window message | **0.0 ms** | **no** |
| Win32 `WM_SETTEXT` write | **0.3 ms** | **no** |
| UIA `InvokePattern` | 504–518 ms | **yes** |
| UIA `ValuePattern.SetValue` | 514 ms | **yes** |

The conclusion that shaped the design: **a UIA pattern call can take the
foreground**, and it is orders of magnitude slower than a window message. So
window messages are the primary route, and UIA is only used after the user
agrees. These are historical observations from one machine, not a property of
every provider: the read-only members `invoke_pattern` allows in the background
are still subject to a provider that behaves badly, which is why a measured
counterexample belongs in memory with `uses_foreground=true`.

## Tools

Nineteen tools cover windows, document readback, generic queries, item-container enumeration and memory.

**Strict background.** Use `strict_background=true` on tools that expose
it when the user disallows foreground changes. The normal service verifies no
protection for a UIA provider, PrintWindow, window messages, launches or screen
changes, so it refuses those routes before dispatch
(`background protection unavailable`, `execution_state="not_started"`).
`see(native_only=true)` and `private_desktop(action="status")` remain
available; `windows()` and `app_info()` are metadata already. This is a
per-call gate, not a policy for shells or other tools. It is not interchangeable
with `allow_foreground`; never remove it to retry a blocked strict request.

**Reading and acting on one window**

- `windows()` — visible top-level windows: hwnd, title, class, pid, rect, foreground flag
- `app_info(hwnd)` — exe, version **and the evidence behind it**: `path_segment` /
  `child_cmdline` are strong, `sole_candidate` / `file_version` / `sibling_dir` are
  weaker and carry a warning, `source=null` means no evidence
- `see(hwnd, ...)` — a `PrintWindow` frame by default. Use `native_only=true`
  for native child handles without a screenshot or UIA walk; check
  `native_children_truncated` before assuming a match is unique. Use
  `with_tree=true` instead for image, children and UIA diagnostics
  (`timed_out`, `limit_reached`, `identity_complete`, `tree_diagnostics`).
- `read_document(hwnd, expected_url, max_elements=200, timeout_ms=3000, max_scan=1000)` —
  verify the URL of one exposed UIA document before and after reading, and
  against the cached root for content reads. Use `max_elements=0` for identity
  only. No navigation or screenshots; nested documents and password text are
  excluded. `max_scan` bounds locally visited elements per pass, not the
  provider's internal work; the worker still has a deadline. This is not an
  atomic browser snapshot. Check `truncated` and
  validate the required fields separately from identity.
- `find_items(hwnd, target="", property_id=0, value=null, start_index=0,
  max_items=100, timeout_ms=8000)` — bounded ItemContainer queries, including
  items outside the visible tree. NULL and continuation references stay inside
  one worker call; results are plain metadata, with paging and completeness
  diagnostics. It calls no Realize, scrolling, selection or focus operation
- `click(hwnd, target)` — a uniquely matching native control takes a window
  message and reports `delivery="queued"`; anything else needs `allow_foreground`.
  A missing, ambiguous or incompletely read target is refused — it never clicks
  the window centre or picks the first lookalike. `target` accepts the existing
  string form or the exact selector below
- `type_text(hwnd, target, text)` — `WM_SETTEXT` first, verified by read-back
  (`effect_verified`, or `text readback mismatch`)
- `key(hwnd, keys)` — keystrokes; always needs the foreground, and only when the
  window really holds it
- `scroll(hwnd, target, direction)` — UIA `ScrollPattern` with the documented
  enum pair; compares the position before and after, so a no-op is a failure
- `reveal(hwnd, expected_window_identity=...)` — shows a hidden window; this
  takes the foreground. When reusing a launch result, pass its identity token
  unchanged so a changed owner is refused before activation.
- `open_app(command, accessibility=false)` — starts a program and attempts to
  hide windows proven to descend from the new process; other windows remain
  candidates. Inspect `visibility_control`, `hidden_windows[].still_visible`
  and `foreground_restore` (not attempted, verified at the final sample, or
  not verified). A transient activation remains possible

**The generic routes**

- `invoke_pattern(hwnd, pattern, target, method, args=[])` — read or call one
  public UIA pattern member (`Value`, `GetSelection`, `DocumentRange.GetText`).
  Members on the explicit read-only table do not require `allow_foreground`;
  they may still activate a provider's window. Other members need
  `allow_foreground`. Optional `expected_url` and `max_scan` bind an exact
  selector to one verified document before calling a member, instead of
  scanning the full window tree for that target. A partial or ambiguous lookup
  refuses; the resulting pre-call check does not verify the operation's effect.
  Results are projected to plain data: a TextRange
  becomes bounded text, a Control becomes its metadata, and an object without a
  projection is reported as `result unsupported` rather than dropped. This
  includes background queries of Legacy `Name` / `Description` / `Value` and
  Window `WindowVisualState`; unknown members and setters still need permission
- `post_message(hwnd, msg, ...)` — raw window messages: `wait=true` sends with
  `SendMessageTimeoutW` and returns the message's own signed result, `wait=false`
  queues with `PostMessageW` and reports only `queued`. `WM_GETTEXT`/`WM_SETTEXT`
  are marshalled for you — no pointer ever crosses the protocol — and a write is
  verified by reading the control back inside the same budget. Broadcasts,
  `WM_COPYDATA`, `WM_DROPFILES` and same-process windows are refused.
  `foreground_observation` from this tool and `read_document` reports foreground
  events during the call separately from the before/after samples and business
  effects. Coverage is limited to the observer's desktop and the call interval.

**Memory**

- `recall(query, ...)` — exact key, or that app's versions as candidates. Use
  `max_body_chars=0` without a `plan_id` to shortlist by summary, cost, trust
  and foreground requirements. Read only the selected plan with the returned
  key and `plan_id` at a positive budget. Follow `next_body_offset` until null;
  every piece must share one `revision`. Inherited plans stay unverified even
  after their whole body is read.
- `remember(app, version, plan_id, summary, cost, body, uses_foreground)` —
  stores a named route under `app@version`. Its summary should distinguish the
  conditions, first registered call, what not to repeat, and what would justify
  a new attempt.
  For an update, send `overwrite=true` and the `expected_revision` read with
  that plan. A stale write is refused; read and reconcile intervening evidence
  instead of replacing the token and resending. Omitting it keeps legacy behavior.
  `version=null` means "not known yet": it is
  stored as `app@unversioned`, can never be marked reviewed or proven, and is
  never upgraded in place
- `approve(...)`, `confirm_proven(...)` — the two trust bits, kept separate.
  Reviewed means the user read the plan; proven means it repeated real successes.
  Both take the `expected_revision` you showed the user, so a plan that changed
  underneath returns `stale plan` instead of inheriting an old confirmation
- `forget(app, version, plan_id, expected_revision, confirm)` — deletes a plan
  that is no longer true. Errors are evidence and stay; a superseded fact does
  not, because `recall` would otherwise hand it to the next caller as current.
  Removing one plan needs its revision (the same guard `approve` uses); removing
  the last plan removes the record, and an empty `plan_id` deletes the whole
  record only with `confirm=true`. Inherited `see` records are pointers and are
  refused here

**A desktop you can look at**

- `private_desktop(action, name="", allow_foreground=false)` — creates a separate
  desktop for automation and, on request, brings it to your screen. `status` is
  read-only; `create` does not switch anything; `show`, `hide` and `close` change
  what you are looking at and need `allow_foreground=true`. Every result reports
  `visible_desktop` as the desktop that really receives input — a refused switch
  names where the screen actually is instead of claiming success. This is not a
  sandbox: a program on another desktop still runs with your rights.

### Exact target selectors

`click`, `type_text`, `scroll`, `invoke_pattern` and `find_items` accept a selector object:

```json
{"automation_id": "search", "control_type": "EditControl", "rect": [120, 80, 300, 28]}
```

The only fields are `name`, `automation_id`, `control_type` (strict strings),
`native_hwnd` (a positive strict integer), and `rect` (four strict integers in
screen `[x, y, width, height]` form, with positive width and height). Include at
least one nonempty string identity or `native_hwnd`; a rectangle alone is
refused. Unknown fields, `nth`, index selectors and substring selectors are
refused. Every supplied field must match exactly, with case preserved, on one
unique element in the current complete tree. Use `see.elements[].control_type`
for the control type. An unreadable required field, incomplete tree, changed
rectangle, missing control or ambiguity refuses the action before it starts.
Readable anonymous nodes remain candidates even when their seven common pattern
probes are empty; omitting them could make a type selector appear falsely unique.
Keeping those nodes can reach the tree limit sooner; an incomplete read still
refuses the action, and selectors do not imply an automatic speedup.

Structured click/type targets resolve all predicates first. A verified matching
native child HWND with an allowed control class can use the existing background
message route; other targets keep the UIA permission gate. Selectors carry plain
data across the worker boundary and retain no cached UIA objects. Existing
string matching stays unchanged, including `invoke_pattern`'s exact-only string
matching and its explicit `target=""` root-window form.

### Querying item containers

`find_items` uses `property_id=0,value=null` to enumerate a provider sequence;
positive property IDs accept a strict bool, int32, finite float or string up to
6000 characters. For example, after confirming the actual window/container:

```json
{"hwnd":123456,"target":{"automation_id":"members"},"property_id":0,"value":null,"start_index":0,"max_items":100,"timeout_ms":8000}
```

`start_index` skips matches, and each page rescans from NULL. Inspect `items`,
`read_errors`, `metadata_complete`, `result_truncated`, `has_more` and
`next_start_index`. `snapshot` is always false. `complete` requires offset zero,
an explicit provider end, and lossless metadata; a later page's `reached_end`
only describes that suffix. Compare overlapping pages and an independent
business total before claiming coverage. Provider order can change, equal data
items can be skipped, and runtime IDs are only evidence of identity/cycles in
the current enumeration, not stable cross-page keys. Duplicate names are kept.

When a later row exhausts the text budget, keep its partial data and re-read
that index with the next page's fresh budget; do not count it twice. A row
too long even at the start of a page stays partial. Only follow a cursor that
advances; `has_more=true` without one means the offset limit was reached.

The generic `invoke_pattern.args` contract still rejects null list items and
arbitrary Control references. `find_items` is the dedicated adaptation for this
container query. See the [implementation contract](docs/specs/2026-11-08-implementation-handoff.md)
for limits, result fields and failure semantics.

### What "success" means

`returned`, `queued`, `call_completed` and a pattern's `False` all mean only that
the call reached something. Verify the effect: read the text back, check the
control state, compare the scroll position. A worker timeout is
`execution_state="unknown"` — the action may have run, so look at the window
before doing anything else, and never resend a write or a click automatically.

### The companion skill

`skills/windows-app-automation/SKILL.md` is a single self-contained skill for
choosing a route across native controls, UIA/Legacy, Electron, UWP/WinUI,
self-drawn interfaces and virtualised lists — including the failure branches and
the directions nobody has tried yet. Its historical starting observations stay
explicitly labelled; new application facts belong in memory, per version.

The skill compares the current baseline with plausible alternatives using the
whole cost of locating, invoking and verifying an effect. Memory `rank` records
trust, not efficiency. If the user supplied an authorized export or interface
that covers the required scope, verify it without finding or launching a window.
For a desktop route, the skill covers native child text/status
queries, direct root-pattern reads when the root owns the content, Value/Text/
Legacy cross-checks, Selection/Grid metadata, list search/pagination/export,
official APIs/CLIs, UWP content hosts and controlled Electron launch comparisons.
Each route explains its trigger, operation, verification and permission or
adapter gap. An available route is checked against the actual task and total
cost; the skill does not claim an unmeasured speedup.

One stalled scrolling loop produces a partial result and ends that loop;
discovery continues through relevant remaining routes. Record the reason for
each untried, blocked or deferred alternative. This requires neither brute-force
experimentation nor automatic replay or unauthorized application restarts.

### The permission gate

When an action cannot be done without the foreground, or a generic member is
not on the read-only table:

```json
{
  "ok": false,
  "needs_permission": true,
  "reason": "no single native control matching 'X' that accepts a window message",
  "detail": "'Window title' can only be reached through UIA or the real cursor, and both may move the foreground to that window.",
  "execution_state": "not_started",
  "effect_verified": false,
  "retry_safe": true,
  "hint": "Show this to the user. Retry with allow_foreground=true only after they agree."
}
```

Where a tool reports `foreground_before`, `foreground_after` and
`foreground_changed`, those are two samples around a call. Matching samples
do not prove focus was never taken in between or provide permission to act.

## Install

DeskWeft was previously named `winmcp`. New installations use the `deskweft`
package, CLI and client registration, and the `deskweft-helper` scheduled task.
During migration, replace the old task and registration so only one service
writes the memory store.

Memory resolves `DESKWEFT_MEMORY_DIR`, then the legacy `WINMCP_MEMORY_DIR`, then
`%LOCALAPPDATA%\winmcp\memory`. The old default data path is intentional: this
rename does not move or rewrite existing records. Historical live reports keep
their original commands, paths and source hashes; naming changes require new
offline and deployment checks and do not repeat those GUI measurements.

```powershell
git clone https://github.com/abigaha/deskweft.git $env:LOCALAPPDATA\deskweft
cd $env:LOCALAPPDATA\deskweft
uv venv .venv --python 3.14
uv pip install --python .venv\Scripts\python.exe "windows-mcp==0.8.8"
uv pip install --python .venv\Scripts\python.exe -e .
pwsh -File .\install.ps1     # registers the logon task, starts the server
```

The installer waits up to 30 seconds for a single local listener and verifies
that it belongs to this installation. The server listens on
`http://127.0.0.1:8765/mcp`; task registration alone does not prove readiness.

Register it in a client, e.g. Codex `~/.codex/config.toml`:

```toml
[mcp_servers.deskweft]
url = "http://127.0.0.1:8765/mcp"
required = false
```

Reload existing client sessions to pick up the renamed registration and
synchronized skill.

### If `PrintWindow` returns blank frames

A blank frame is reported as `image_unavailable`, and the cause is not always
the same: a GPU overlay, protected content, a minimised window, a zero-sized
rectangle, a failed `GetWindowDC`/`PrintWindow`/`GetDIBits`, or a single-colour
image. Record which one applies before attributing it to the GPU — and note that
the tree is separate: a blank capture does not stop the semantic routes.

An earlier version of this README blamed directory ACLs and called
`S-1-4-*` "capability SIDs". Microsoft documents application package capability
SIDs with the prefix `S-1-15-3`, so that classification was wrong, and the
causal claim was never reproduced. If capture works from one interpreter and
fails from another, keep the full interpreter path, the ACL, the real API error
and a comparable environment rather than assuming a cause:

```powershell
(Get-Acl $path).Access | Select-Object IdentityReference, FileSystemRights, AccessControlType
```

Installing under `%LOCALAPPDATA%` remains a reasonable default; it is not a
diagnosis.

## Self-check

```powershell
cd $env:LOCALAPPDATA\deskweft
.venv\Scripts\python.exe -m deskweft.check
```

This interactive diagnostic launches a synthetic fixture and supported apps.
Cleanup is limited to windows whose ownership is verified; skipped or
unconfirmed cases are reported. The GUI self-check was not run as part of
the rename.

### Model-free deployment check

From the source checkout, run with the installed DeskWeft Python:

```powershell
$py = Join-Path $env:LOCALAPPDATA 'deskweft/.venv/Scripts/python.exe'
& $py -B tests/verify_clients.py --deployed
```

This reads the stored Codex, Claude, and DSH desktop registrations, then
uses MCP `tools/list` on the loopback service to compare all tool descriptors
with the source. One synthetic `tools/call` verifies a strict refusal without
opening an app. Without `--deployed`, the check is entirely in-process.
Neither mode starts an agent, uses model credentials, or calls a model.
Stored registrations do not prove that an already-open conversation reloaded
its tools. Model behavior replay is separate and may incur charges; it
requires explicit authorization and `--live-model` (PowerShell routing
replay: `-LiveModel`).

## Known limits

1. **Custom-rendered controls may have no native child HWND.** Inspect the actual
   target; without a unique supported native control, `click` needs permission.
2. **Some tested Electron versions needed launch flags for a usable tree.**
   Check the running process, app version and page before drawing a conclusion.
3. **Background UIA reads can exceed their budget.** Inspect tree diagnostics;
   a worker timeout reports `execution_state="unknown"` and must not cause replay.
4. **`PrintWindow` can fail or produce blank/stale frames.** Inspect capture
   diagnostics; an image does not establish business success or nonexecution.
5. **A UWP shell HWND may expose only shell controls.** Inspect the content host
   and child windows before concluding that the application has no semantic UI.
6. **ScrollPattern availability depends on the current container/provider.**
   Pattern lookup failures need their diagnostics; they do not rule out other routes.
7. **A Value getter may return `None` or fail after a write.** The write's effect
   remains unverified; use an independent read or business state, without replay.

### Historical QQ accessibility observations

An early QQ sample (reported at the time as 9.9.22) needed a launch flag for a
usable tree. These counts retain the original sample's traversal/filtering
conditions and are not current acceptance targets:

| Launch | Elements read | Named |
|---|---|---|
| plain | 9 | 0 |
| `--force-renderer-accessibility` | 128 | 126 |

The unflagged sample returned only unnamed `PaneControl` shells; that observation
does not prove every page or version has the same limitation.

A separate historical foreground/occlusion comparison recorded:

| Foreground | Elements |
|---|---|
| QQ | 132 |
| your editor | 0 |
| QQ again | 132 |

Two launch flags were tried against this observed occlusion behavior:

- `--disable-backgrounding-occluded-windows`
- `--disable-features=CalculateNativeWinOcclusion`

`open_app(..., accessibility=True)` appends all three flags. Verify adoption and
read the current target again; the old counts do not guarantee background
actions, complete lists or behavior across versions. Later observations and
their distinct conditions are in [the application report](docs/reports/2026-11-08-qq-wechat-live.md)
and [the packaged cases](skills/windows-app-automation/references/observed-cases.md).

### Historical QQ click routes

An early QQ sample compared these routes on one background window. It did not
establish provider internals or a general focus guarantee:

| Route | Effect landed | Cursor moved | Foreground moved |
|---|---|---|---|
| `LegacyIAccessible.DoDefaultAction` | yes | no | **no** |
| `InvokePattern` | no | no | **yes** |
| posted `WM_LBUTTONDOWN` to render host | no | no | no |

After native matching, `click()` tries the Legacy route only after
`allow_foreground` is authorized. The current default background route is a
verified native control message. The table is a historical QQ observation, not
a guarantee that Legacy never takes focus. Once an action may have run, failure
returns its actual state for verification; it does not automatically try another
write or click route.

### False successes this tool had to fix

Three separate times an API reported success while nothing happened. They are now
guarded, and the lesson is in the code:

- **`SetForegroundWindow` on a hidden window returns success** and
  `GetForegroundWindow` points at it, but the screen does not change. Guarded by
  also requiring `IsWindowVisible` and `not IsIconic`.
- **`ValuePattern.SetValue` on a Chromium input returns silently** and stores
  nothing. Guarded by reading the value back. A mismatch or unavailable read-back
  is reported for verification; it does not automatically replay the input.
- **`PostMessage(BM_CLICK)` to a render host returns 1** and does nothing. Guarded
  by only messaging real button classes.

The original ItemContainer gap came from `invoke_pattern` rejecting NULL and
Control-reference inputs. The dedicated `find_items` route now handles both
inside one call. Arbitrary Control inputs to other generic members remain
unsupported; projected metadata is not a reusable element handle.

## Real-world testing

Run `python tests/live_native_observation.py` for the hidden Win32 fixture.
`python tests/live_edge_field.py` opens an offline page in a fresh Edge profile
on a private desktop. It checks the native child windows and reads the
calculated stock count through UIA. The QQ and Edge results, deployed tool
signatures, and memory checks are in the [November 18 route audit](docs/reports/2026-11-18-route-audit.md).

With permission to launch QQ and use its normal auto-login, run
`python tests/live_qq_field.py --live` to read the public navigation button.
The probe needs the installed QQ executable and an available new instance.

On November 8, 2026, separate live `find_items` tests matched 300 synthetic WPF
items (including 12 duplicate labels) and 150 Explorer files against independent
fixture data, using overlapping pages. WPF preserved readable names and IDs
despite offscreen-property errors; Explorer returned all sampled metadata.
These used an in-process MCP client, a real worker and Windows providers, rather
than HTTP or the installed service. See the [ItemContainer live report](docs/reports/2026-11-08-itemcontainer-live.md)
for timings, the observed RuntimeId changes, timeout recovery and evidence limits.

The [QQ / WeChat live report](docs/reports/2026-11-08-qq-wechat-live.md)
separates successful navigation and search from foreground effects, failed
protection attempts, private-desktop experiments, and incomplete data coverage.
It records complete measured request costs and identifies unmeasured setup and
cleanup costs; the historical results below remain a separate record.

The [QQ 9.9.37 route report](docs/reports/2026-11-09-qq-9.9.37-routes.md) covers the
build after the app updated: which semantic routes still work (the app's own search,
result-row `Invoke`, group `ExpandCollapse`) and which do not (navigation buttons),
plus the measuring mistakes that produced a wrong verdict first — `PrintWindow`
returning cached frames, element counts moving while the screen did not. Those
measurements were taken with the window in the foreground; none of them is a
background result.

Historical report: 128 assertions, described at the time as seven suites,
against real applications — Notepad, Paint,
VS Code, Explorer, Calculator, Notepad++, and a live browser session.
The table actually lists nine suites. These results and the browser/form account
below are preserved history; this correction adds no new live measurements.

| Suite | Covers | Result |
|---|---|---|
| T1 | `windows()` completeness, accuracy, cost | 9/9 |
| T2 | `see()` across Win32 / WinUI / Electron / UWP / desktop | 5/5 |
| T3 | `click()` every route | 10/10 |
| T4 | `type_text()` every route plus encoding edges | 9/9 |
| T5 | `key()` notation and real keystrokes | 10/10 |
| T6 | `scroll()` capability and honest degradation | 1/1 |
| T7 | `open_app()` / `reveal()` | 30/30 |
| T8 | hostile input, concurrency, leaks | 31/31 |
| T9 | MCP protocol, schemas, error shapes | 23/23 |

Verified end to end: drove a real browser to a search page, read the results from
the UIA tree, and clicked through to a repository page; filled and submitted an
HTML form and confirmed every field arrived by reading the server's JSON response.

## Design notes worth keeping

**Key notation is translated, not passed through.** `SendKeys` wants `{Ctrl}s`;
a caller writing `^s` would get those characters typed literally into the
document. `_normalise_keys` accepts `^s`, `Ctrl+s`, `^{END}` and emits the right
form. A chord is only a chord when every part before the last is a modifier name
— otherwise `1+1` becomes `{1}{1}` and the plus disappears.

**Pattern getters are not universal.** `GroupControl` has no `GetInvokePattern`,
`WindowControl` has no `GetScrollPattern`. Every pattern access goes through one
guarded helper; a bare attribute access crashes on real UIs.

**Silent launch is a fight, not a race.** A launched app calls
`SetForegroundWindow` about 200 ms in, sooner than any hook can hide its window.
So the tool hides new windows every pass and takes the foreground back every pass
until the situation is stable. `foreground_contests` reports how often the app
tried.

**Verify the requested effect.** A read-back or business marker (for example,
which page is open) is stronger than a provider return value. A screenshot may
help, but a cached frame or incidental repaint cannot decide success.

**Credential dialogs stall git commands.** On Windows, `git push` / `git remote
add` can trigger Git Credential Manager's "Select an account" window (an
Avalonia top-level window, class `Avalonia-*`). It blocks the command until an
account is chosen. Its title has no "git" keyword, so a keyword-based window
scan misses it and the agent waits forever with no output. The rule is shipped
to connected clients in the server's MCP `instructions`: if a git command
stalls, `windows()` can help identify a credential dialog. Let the user choose
the account unless they authorize a specific choice. The dialog can belong
to a different process.

## License

MIT

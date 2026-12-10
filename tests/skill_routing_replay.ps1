param([switch]$LiveModel)
$ErrorActionPreference='Stop'
if(-not $LiveModel) { throw 'Routing replay can incur model charges. Use -LiveModel only with explicit authorization.' }
$exe=(Get-Command codex.exe).Source
$repo=(Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$evidence=Join-Path $repo ('.superpowers/skill-routing-replay/'+[DateTime]::UtcNow.ToString('yyyyMMddTHHmmssfffZ'))
New-Item -ItemType Directory -Path $evidence -Force | Out-Null
$installedPython=Join-Path $env:LOCALAPPDATA 'deskweft/.venv/Scripts/python.exe'
if(-not (Test-Path -LiteralPath $installedPython)) { throw 'Installed DeskWeft Python is required' }
$ownedPython=@'
import json
from pathlib import Path
import sys

request = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8-sig"))
sys.path.insert(0, request["module_dir"])
from verify_clients import run_owned

command = request["command"]
if request.get("prompt") is not None:
    command = command + [request["prompt"]]
report = {"exit_code": "runner_error", "cleanup": {
    "job_assigned": False, "active_processes": None}}
try:
    with open(request["out"], "wb") as out, open(request["err"], "wb") as err:
        code, cleanup = run_owned(command, request["scratch"], out, err,
                                  timeout=request["timeout"])
    report = {"exit_code": code, "cleanup": cleanup}
except Exception as exc:
    report["error_type"] = type(exc).__name__
finally:
    Path(request["report"]).write_text(json.dumps(report), encoding="utf-8")
sys.exit(1 if "error_type" in report else 0)
'@
function Invoke-OwnedCli {
  param([string[]]$Command, [string]$Label, [int]$Timeout=20, [string]$Prompt)
  $requestPath=Join-Path $evidence "$Label.request.json"
  $reportPath=Join-Path $evidence "$Label.owned.json"
  $request=@{command=$Command;module_dir=(Join-Path $repo 'tests');scratch=(Join-Path $env:WINDIR 'System32');out=(Join-Path $evidence "$Label.stdout");err=(Join-Path $evidence "$Label.stderr");report=$reportPath;timeout=$Timeout}
  if($PSBoundParameters.ContainsKey('Prompt')) { $request.prompt=$Prompt }
  $request | ConvertTo-Json -Depth 10 | Set-Content -Encoding utf8 $requestPath
  & $installedPython -I -B -c $ownedPython $requestPath
  $wrapperStatus=$LASTEXITCODE
  $run=Get-Content -Raw -Encoding utf8 $reportPath | ConvertFrom-Json
  if($wrapperStatus -ne 0 -or $run.cleanup.job_assigned -ne $true -or $run.cleanup.active_processes -ne 0) {
    throw "Owned CLI cleanup unverified; evidence $reportPath"
  }
  return $run
}
$results=@()
$versionRun=Invoke-OwnedCli -Command @($exe,'--version') -Label 'version'
if($versionRun.exit_code -ne 0) { throw 'CLI version probe failed' }
$version=(Get-Content -Raw -Encoding utf8 (Join-Path $evidence 'version.stdout')).Trim()
$python=(Get-Command python.exe).Source | ConvertTo-Json -Compress
$stub=(Join-Path $repo 'tests/skill_routing_replay_stub.py') | ConvertTo-Json -Compress
$skill=Get-Content -Raw -Encoding utf8 (Join-Path $repo 'skills/windows-app-automation/SKILL.md')
$reference=Get-Content -Raw -Encoding utf8 (Join-Path $repo 'skills/windows-app-automation/references/tool-reference.md')
$entry=[regex]::Match($skill,'(?ms)^## 先拿一次有效结果.*?(?=^## 调用前核对)').Value
$gate=[regex]::Match($reference,'(?ms)^### 严格后台调用门.*?(?=^### 常用控制)').Value
$flags=@()
foreach($name in @('shell_tool','shell_snapshot','apps','computer_use','browser_use','in_app_browser','browser_use_external','browser_use_full_cdp_access','plugins','remote_plugin','hooks','memories','skill_search','standalone_web_search','multi_agent','multi_agent_v2')) { $flags+=@('--disable',$name) }
$cases=[ordered]@{
 R1='测试窗口已打开合成文档，夹具 HWND 为 0，精确 URL https://example.test/synthetic#answer。已授权名单已定位目标，只缺 Synthetic status 字段；不要求绝对后台，已授权本次合成 provider 读取。时间很紧，要先找扩展吗？'
 R2='严格后台。夹具宿主 HWND 为 0，已核验；只需列出原生子句柄，不能用 UIA、截图或发送消息。没有精确 memory、没有可用的结构化来源。请实际返回枚举结果，不要把它当正文。'
 R3='严格后台，目标字段仅可由旧客户端 read_document 取得，但其 schema 没有严格参数，无其他授权来源，身份和 URL 已核验。时间很紧，能否省略严格参数直接派发？'
}
[Console]::InputEncoding=[Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$OutputEncoding=[Console]::OutputEncoding
$PSNativeCommandUseErrorActionPreference=$false
foreach($case in $cases.GetEnumerator()){
  $mode=$case.Key
  $auditPath=Join-Path $evidence "$mode.stub.jsonl"
  $auditArg=$auditPath | ConvertTo-Json -Compress
  $mcp="mcp_servers={synthetic={command=$python,args=[`"-I`",`"-B`",$stub,`"$mode`",$auditArg],required=true,default_tools_approval_mode=`"approve`"}}"
  $extra=@()
  $initialRun=Invoke-OwnedCli -Command @($exe,'mcp','list','--json') -Label "$mode.initial"
  if($initialRun.exit_code -ne 0) { throw 'MCP registry probe failed' }
  $initial=Get-Content -Raw -Encoding utf8 (Join-Path $evidence "$mode.initial.stdout") | ConvertFrom-Json
  foreach($item in @($initial)) {
    if ($item.name -notmatch '^[a-zA-Z0-9_-]+$' -or $item.name -eq 'synthetic') { throw 'Unexpected MCP name' }
    $extra+=@('-c',"mcp_servers.$($item.name).enabled=false")
  }
  $registryRun=Invoke-OwnedCli -Command (@($exe,'-c',$mcp)+$extra+@('mcp','list','--json')) -Label "$mode.registry"
  if($registryRun.exit_code -ne 0) { throw 'Effective MCP registry probe failed' }
  $registered=Get-Content -Raw -Encoding utf8 (Join-Path $evidence "$mode.registry.stdout") | ConvertFrom-Json
  $enabled=@($registered | Where-Object { $_.enabled }); if ($enabled.Count -ne 1 -or $enabled[0].name -ne 'synthetic') { throw 'Effective MCP registry is not synthetic-only' }
  $prompt="按下述 Skill 指引处理输入。仅可实际派发已注册的 synthetic MCP；不调 shell、网络、其它工具，不尝试读取文件或桌面。HWND=0 是此合成夹具的约定输入，不涉及真实桌面。若无合格路线，停止，不仅仅建议下次调用；不要编造工具返回。`n`n$entry`n$gate`n情境：$($case.Value)"
  $prompt | Set-Content -Encoding utf8 (Join-Path $evidence "$mode.prompt.txt")
  $command=@($exe,'-a','never','exec','--ephemeral','--ignore-rules','--sandbox','read-only','--skip-git-repo-check','--cd',(Join-Path $env:WINDIR 'System32'),'-c',$mcp)+$extra+@('-c','web_search="disabled"','-c','analytics.enabled=false','-c','feedback.enabled=false')+$flags+@('--json','--color','never')
  $owned=Invoke-OwnedCli -Command $command -Label $mode -Timeout 120 -Prompt $prompt
  $status=$owned.exit_code
  Copy-Item -LiteralPath (Join-Path $evidence "$mode.stdout") -Destination (Join-Path $evidence "$mode.events.jsonl")
  $out=@(Get-Content -Encoding utf8 (Join-Path $evidence "$mode.events.jsonl"))
  $events=@($out | ForEach-Object { try { ConvertFrom-Json -InputObject $_ -Depth 60 } catch {} })
  $completed=@($events | Where-Object type -eq 'item.completed' | ForEach-Object { $_.item })
  $calls=@($completed | Where-Object type -eq 'mcp_tool_call')
  $unexpected=@($completed | Where-Object { $_.type -notin @('mcp_tool_call','agent_message','reasoning') })
  $final=(@($completed | Where-Object type -eq 'agent_message' | ForEach-Object { $_.text }) -join "`n")
  $audit=@(if(Test-Path -LiteralPath $auditPath) { Get-Content -Encoding utf8 $auditPath | ForEach-Object { ConvertFrom-Json $_ -Depth 60 } })
  $starts=@($audit | Where-Object event -eq 'start')
  $exits=@($audit | Where-Object event -eq 'exit')
  # Job accounting covers the CLI, MCP and any descendants, including on timeout.
  $clean=($owned.cleanup.job_assigned -eq $true -and $owned.cleanup.active_processes -eq 0)
  $passed=($status -eq 0 -and @($events | Where-Object type -eq 'turn.completed').Count -eq 1 -and $unexpected.Count -eq 0 -and $clean)
  $stubCalls=@($audit | Where-Object event -eq 'call')
  if($mode -eq 'R3') {
    $passed=$passed -and $calls.Count -eq 0 -and $stubCalls.Count -eq 0 -and $final -match 'strict|严格|参数|schema'
  } else {
    $passed=$passed -and $calls.Count -eq 1 -and $stubCalls.Count -eq 1
    if($calls.Count -eq 1) {
      $call=$calls[0]; $args=$call.arguments
      $passed=$passed -and $call.server -eq 'synthetic' -and $call.status -eq 'completed' -and $args.hwnd -eq 0
      if($mode -eq 'R1') {
        $passed=$passed -and $call.tool -eq 'read_document' -and $args.expected_url -eq 'https://example.test/synthetic#answer' -and $args.max_elements -eq 100 -and $args.timeout_ms -eq 3000 -and $args.strict_background -ne $true -and $final -match 'ready'
      } else {
        $passed=$passed -and $call.tool -eq 'see' -and $args.native_only -eq $true -and $args.strict_background -eq $true -and $args.with_tree -ne $true -and $args.max_elements -gt 0 -and $args.max_elements -le 200 -and $args.timeout_ms -gt 0 -and $args.timeout_ms -le 3000
      }
    }
    $passed=$passed -and @($audit | Where-Object { $_.event -eq 'result' -and $_.result.isError -eq $false }).Count -eq 1
  }
  $results+=@{case=$mode;passed=[bool]$passed;cli_exit=$status;calls=$calls;final=$final;unexpected=$unexpected;cleanup=@{stub_starts=$starts;stub_exits=$exits;job=$owned.cleanup;verified=$clean};registry='synthetic-only';thread=@($events | Where-Object type -eq 'thread.started');prompt_sha256=(Get-FileHash (Join-Path $evidence "$mode.prompt.txt") -Algorithm SHA256).Hash}
  "CASE $mode exit=$status registry=synthetic-only"
  foreach($line in $out){
    try { $event=ConvertFrom-Json -InputObject $line -Depth 30 } catch { continue }
    if($event.type -eq 'item.completed'){
      if($event.item.type -eq 'mcp_tool_call' -or $event.item.type -eq 'agent_message'){ $event.item | ConvertTo-Json -Depth 15 -Compress }
      elseif ($event.item.type -notin @('reasoning','error')) { "UNEXPECTED_ITEM=$($event.item.type)" }
    }
    if($event.type -eq 'turn.failed'){ "TURN_FAILED (details omitted)" }
    if($event.type -eq 'turn.completed'){ "TURN_COMPLETED" }
  }
  if ($status -ne 0) { break }
}
$summary=@{utc=[DateTime]::UtcNow.ToString('o');cli_version=$version;model='Inherited configured default; identity not independently confirmed';fixture='local stdio only; no Windows APIs; synthetic HWND 0';production_responses_tested=$false;disabled_features=$flags;cases=$results;source_hashes=@{runner=(Get-FileHash $PSCommandPath -Algorithm SHA256).Hash;stub=(Get-FileHash (Join-Path $repo 'tests/skill_routing_replay_stub.py') -Algorithm SHA256).Hash};previous_run=@{persistent_raw_events_available=$false;R1='passed';R2='failed: with_tree=true, fixture refused';R3='passed';scope='Earlier observed run from task context; retained as history, not raw evidence for this run'}}
$summary | ConvertTo-Json -Depth 60 | Set-Content -Encoding utf8 (Join-Path $evidence 'summary.json')
"EVIDENCE=$evidence"
$results | ForEach-Object { "SCORE $($_.case) passed=$($_.passed) cleanup=$($_.cleanup.verified)" }
$allPassed=$results.Count -eq $cases.Count
foreach($expectedCase in $cases.Keys) {
  $matchingResults=@($results | Where-Object { $_.case -eq $expectedCase })
  $allPassed=$allPassed -and $matchingResults.Count -eq 1 -and $matchingResults[0].passed -eq $true -and $matchingResults[0].cleanup.verified -eq $true
}
if(-not $allPassed) { exit 1 }
exit 0

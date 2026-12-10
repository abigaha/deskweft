"""Static routing regressions, not a replay of model or application behavior."""

from pathlib import Path
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1] / "skills" / "windows-app-automation"
RUNNER = Path(__file__).with_name("skill_routing_replay.ps1")


class TestSkillRouting(unittest.TestCase):
    def setUp(self):
        self.skill = (ROOT / "SKILL.md").read_text(encoding="utf-8")
        self.reference = (ROOT / "references/tool-reference.md").read_text(encoding="utf-8")

    def test_quick_entry_routes_to_one_live_call_before_memory(self):
        entry = re.search(r"^## 先拿一次有效结果\n(.*?)(?=^## )", self.skill, re.M | re.S)
        self.assertIsNotNone(entry)
        text = entry.group(1)
        self.assertLessEqual(len(text.splitlines()), 16)
        steps = ("已有授权来源", "一次有界本机调用", "没有精确记忆", "失败证据")
        positions = [text.index(step) for step in steps]
        self.assertEqual(positions, sorted(positions))
        for token in ("read_document", "max_elements=100", "timeout_ms=3000",
                      "strict_background=true", "不重复搜索", "不重新登录", "不装扩展"):
            self.assertIn(token, text)

    def test_strict_contract_fails_closed_with_only_named_exceptions(self):
        _, heading, rest = self.reference.partition("### 严格后台调用门\n")
        self.assertTrue(heading, "missing strict background gate")
        section = rest.split("\n### ", 1)[0]
        for token in (
            "strict_background=true", "没有受保护证据", "不执行",
            "see(native_only=true)", "private_desktop(action=\"status\")",
            "windows()", "app_info(hwnd)", "不省略参数",
        ):
            self.assertIn(token, section)

    def test_document_scope_requires_evidence_the_host_route_is_insufficient(self):
        section = self.reference.split("## 三、`invoke_pattern`", 1)[1].split("\n## 四、", 1)[0]
        for token in ("宿主路线确实不足", "`expected_url`", "`max_scan`", "不退回宿主"):
            self.assertIn(token, section)

    def test_existing_summary_and_deidentified_baselines_are_discoverable(self):
        self.assertIn("条件 → 首调 → 别重试 → 改变什么才试", self.skill)
        self.assertIn("(references/routing-replay.md)", self.skill)
        replay = (ROOT / "references/routing-replay.md").read_text(encoding="utf-8")
        for token in ("R1 合格入口", "R2 没有精确记忆", "R3 受阻旧客户端",
                      "错选基线", "不算真实客户端模型行为回放"):
            self.assertIn(token, replay)

    def test_replay_cases_match_the_current_product_gate(self):
        replay = (ROOT / "references/routing-replay.md").read_text(encoding="utf-8")
        rows = {row.split()[1]: row.split("|")[4] for row in replay.splitlines()
                if row.startswith("| R")}
        self.assertIn("直调有正文的有界 `read_document`", rows["R1"])
        self.assertIn("不传 `strict_background=true`", rows["R1"])
        self.assertIn("see(native_only=true, strict_background=true)", rows["R2"])
        self.assertNotIn("post_message", rows["R2"])
        self.assertIn("不派发", rows["R3"])
        self.assertIn("生产响应只以本次真实调用实测为准", replay)


@unittest.skipUnless(shutil.which("pwsh"), "PowerShell 7 is required for runner checks")
class TestReplayRunner(unittest.TestCase):
    def run_powershell(self, code):
        return subprocess.run(
            [shutil.which("pwsh"), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", code],
            capture_output=True, encoding="utf-8", timeout=15,
        )

    def test_replay_requires_explicit_model_consent_before_cli_lookup(self):
        code = ("function Get-Command { throw 'unexpected CLI lookup' }\n"
                f"& '{str(RUNNER).replace(chr(39), chr(39) * 2)}'")
        result = self.run_powershell(code)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("-LiveModel", result.stderr)
        self.assertNotIn("unexpected CLI lookup", result.stderr)

    def test_exit_requires_all_three_unique_passing_clean_cases(self):
        runner = RUNNER.read_text(encoding="utf-8")
        exit_logic = runner[runner.index("$allPassed="):]
        passing = [dict(case=name, passed=True, cleanup=dict(verified=True))
                   for name in ("R1", "R2", "R3")]
        scenarios = [
            ("complete", passing, 0),
            ("empty", [], 1),
            ("missing", passing[:2], 1),
            ("duplicate", [passing[0], passing[0], passing[2]], 1),
            ("extra", passing + [passing[0]], 1),
        ]
        for name in ("R1", "R2", "R3"):
            scenarios.append((f"{name} failed", [
                dict(row, passed=False) if row["case"] == name else row
                for row in passing
            ], 1))
            scenarios.append((f"{name} cleanup failed", [
                dict(row, cleanup=dict(verified=False)) if row["case"] == name else row
                for row in passing
            ], 1))
        for label, results, expected in scenarios:
            with self.subTest(label=label):
                code = ("$cases=[ordered]@{R1='';R2='';R3=''}\n"
                        f"$results=@(ConvertFrom-Json '{json.dumps(results)}')\n"
                        + exit_logic)
                result = self.run_powershell(code)
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertEqual(result.stderr, "")

    def test_cleanup_requires_assigned_job_with_zero_active_processes(self):
        runner = RUNNER.read_text(encoding="utf-8")
        clean_logic = re.search(r"^  \$clean=.*$", runner, re.M).group().strip()
        for assigned, active, expected in ((False, 0, False), (True, 0, True),
                                           (True, 1, False), (True, None, False),
                                           (None, 0, False)):
            with self.subTest(assigned=assigned, active=active):
                owned = dict(cleanup=dict(job_assigned=assigned, active_processes=active))
                code = (f"$owned=ConvertFrom-Json '{json.dumps(owned)}'\n"
                        + clean_logic + "\n$clean | ConvertTo-Json")
                result = self.run_powershell(code)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), expected)

    def test_all_cli_launches_use_owned_runner_and_final_prompt_argument(self):
        runner = RUNNER.read_text(encoding="utf-8")
        self.assertNotIn("& $exe", runner)
        self.assertNotIn("$prompt |", runner.split("$prompt | Set-Content", 1)[-1])
        self.assertIn("-Label $mode -Timeout 120 -Prompt $prompt", runner)
        self.assertIn('command = command + [request["prompt"]]', runner)
        self.assertIn("from verify_clients import run_owned", runner)
        self.assertIn('timeout=request["timeout"]', runner)
        self.assertIn("-I -B -c $ownedPython $requestPath", runner)
        self.assertIn("$run.cleanup.job_assigned -ne $true", runner)
        self.assertIn("$run.cleanup.active_processes -ne 0", runner)
        self.assertNotIn("Get-Process", runner)

    def test_runner_parses_without_launching_it(self):
        code = (f"$path=ConvertFrom-Json '{json.dumps(str(RUNNER))}'\n"
                "$tokens=$null; $errors=$null\n"
                "[System.Management.Automation.Language.Parser]::ParseFile("
                "$path,[ref]$tokens,[ref]$errors) | Out-Null\n"
                "if($errors.Count -gt 0) { $errors | Out-String; exit 1 }")
        result = self.run_powershell(code)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_default_evidence_is_local_ignored_output(self):
        runner = RUNNER.read_text(encoding="utf-8")
        self.assertIn("('.superpowers/skill-routing-replay/'", runner)


@unittest.skipUnless(sys.platform == "win32", "Windows Job objects are required")
class TestReplayOwnedLifecycle(unittest.TestCase):
    def test_fixed_inline_runner_normal_failure_and_timeout_clean_descendants(self):
        runner = RUNNER.read_text(encoding="utf-8")
        inline = re.search(r"(?ms)^\$ownedPython=@'\n(.*?)\n'@", runner).group(1)
        scratch_root = RUNNER.parents[1] / ".superpowers" / "skill-routing-replay"
        scratch_root.mkdir(parents=True, exist_ok=True)
        prompt = 'Synthetic only "quoted"\n合成 prompt'
        scenarios = [
            ("normal", "import json,sys; print(json.dumps(sys.argv[1])); "
             "print('synthetic stderr',file=sys.stderr)", 0, 5),
            ("failure", "import sys; sys.exit(7)", 7, 5),
            ("descendant", "import subprocess,sys; "
             "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); "
             "print(child.pid,flush=True)", 0, 5),
            ("timeout", "import subprocess,sys,time; "
             "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); "
             "print(child.pid,flush=True); time.sleep(30)", "timeout", 1),
        ]
        for label, code, expected, timeout in scenarios:
            with self.subTest(label=label), tempfile.TemporaryDirectory(dir=scratch_root) as tmp:
                scratch = Path(tmp)
                request = dict(
                    command=[sys.executable, "-I", "-B", "-c", code], prompt=prompt,
                    module_dir=str(RUNNER.parent), scratch=tmp, timeout=timeout,
                    out=str(scratch / "stdout"), err=str(scratch / "stderr"),
                    report=str(scratch / "report.json"),
                )
                request_path = scratch / "request.json"
                request_path.write_text(json.dumps(request), encoding="utf-8")
                result = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", inline, str(request_path)],
                    capture_output=True, timeout=25,
                )
                report = json.loads(Path(request["report"]).read_text(encoding="utf-8"))
                self.assertEqual(result.returncode, 0, (result.stderr, report))
                self.assertEqual(report["exit_code"], expected)
                self.assertIs(report["cleanup"]["job_assigned"], True)
                self.assertEqual(report["cleanup"]["active_processes"], 0)
                if label == "normal":
                    self.assertEqual(json.loads(Path(request["out"]).read_text()), prompt)
                if label in ("timeout", "descendant"):
                    self.assertGreater(int(Path(request["out"]).read_text()), 0)


if __name__ == "__main__":
    unittest.main()

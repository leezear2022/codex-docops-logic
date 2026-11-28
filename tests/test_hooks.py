from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import dol  # noqa: E402


class HookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.temp.name)
        dol.init_docops("hook-demo", self.workspace)
        self.env = dict(os.environ)
        self.env["PLUGIN_ROOT"] = str(ROOT)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def enable_tool_trace(self, max_lines: int = 2000) -> None:
        projection = self.workspace / ".docops" / "projection.yaml"
        text = projection.read_text(encoding="utf-8")
        text = text.replace("tool_trace: false", "tool_trace: true")
        text = text.replace("tool_trace_max_lines: 2000", f"tool_trace_max_lines: {max_lines}")
        projection.write_text(text, encoding="utf-8")

    def run_hook(
        self,
        name: str,
        payload: dict,
        *,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(ROOT / "hooks" / name)],
            input=json.dumps(payload),
            text=True,
            encoding="utf-8",
            capture_output=True,
            env=env or self.env,
            check=False,
        )

    def test_hook_manifest_uses_current_event_shape(self) -> None:
        manifest = json.loads((ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(set(manifest), {"hooks"})
        self.assertEqual(set(manifest["hooks"]), {"SessionStart", "PostToolUse", "Stop"})
        for groups in manifest["hooks"].values():
            for group in groups:
                self.assertIsInstance(group["hooks"], list)
                self.assertEqual(group["hooks"][0]["type"], "command")
                self.assertIn("${PLUGIN_ROOT}", group["hooks"][0]["command"])
                self.assertIn('python "', group["hooks"][0]["command"])
                self.assertNotIn("python3", group["hooks"][0]["command"])
        matcher = manifest["hooks"]["PostToolUse"][0]["matcher"]
        for tool_name in ["Bash", "PowerShell", "exec_command", "apply_patch"]:
            self.assertIn(tool_name, matcher)

    def test_session_start_returns_compact_context(self) -> None:
        result = self.run_hook("session_start.py", {"cwd": str(self.workspace), "hook_event_name": "SessionStart"})
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        context = output["hookSpecificOutput"]["additionalContext"]
        self.assertIn("DOCOPS STATE", context)
        self.assertIn("tp=hook-demo", context)
        self.assertIn("DOCOPS KB (ACC)", context)
        self.assertIn("DOCOPS KB SUMMARY", context)
        # Default cand cards (L001, D001) are omitted from SessionStart
        self.assertNotIn('"id":"L001"', context)
        self.assertIn("cand_omitted=2", context)

        docops = self.workspace / ".docops"
        legacy = "\n".join([
            (docops / "s.md").read_text(encoding="utf-8"),
            (docops / "c.yaml").read_text(encoding="utf-8"),
            (docops / "k.jsonl").read_text(encoding="utf-8"),
        ])
        self.assertLess(dol.estimated_tokens(context), dol.estimated_tokens(legacy))

    def test_session_start_enforces_token_budget_and_omits_cand(self) -> None:
        # Populate 120 blocking rules + 200 long cand cards + 10 acc cards
        rules_lines = ["v: 1", "", "rule:"]
        for idx in range(1, 121):
            rules_lines.extend([
                f"  - id: R{idx:03d}",
                f"    if: synthetic.condition.gate_{idx:03d}",
                f"    req: deterministic_verification_gate_{idx:03d}",
                "    sev: b",
                "",
            ])
        (self.workspace / ".docops" / "c.yaml").write_text("\n".join(rules_lines), encoding="utf-8")

        for idx in range(200):
            dol.add_card(
                "L",
                f"cand.noisy.{idx}",
                f"cand-payload-{idx}-" + ("x" * 1180),
                self.workspace,
                st="cand",
                force_long=True,
            )
        for idx in range(10):
            card = dol.add_card(
                "C",
                f"acc.clean.{idx}",
                f"accepted concise rule {idx}",
                self.workspace,
                st="cand",
            )
            dol.run_promote(card["id"], "acc", self.workspace)

        result = self.run_hook("session_start.py", {"cwd": str(self.workspace), "hook_event_name": "SessionStart"})
        self.assertEqual(result.returncode, 0, result.stderr)
        context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(dol.estimated_tokens(context), 1500)
        self.assertNotIn("cand-payload-", context)
        self.assertIn("cand_omitted=202", context)
        self.assertIn("rules_shown=", context)

    def test_post_tool_use_default_noop_and_optin_trace_rotation(self) -> None:
        ev_file = self.workspace / ".docops" / "ev.jsonl"
        trace_file = self.workspace / ".docops" / "tool_trace.jsonl"
        before_ev = len(dol.read_jsonl(ev_file))

        # 1. Default telemetry.tool_trace=false -> strict no-op (zero writes to ev.jsonl or tool_trace.jsonl)
        noop_res = self.run_hook("post_tool_use.py", {
            "cwd": str(self.workspace),
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "python3 secret-script.py --token super-secret"},
        })
        self.assertEqual(noop_res.returncode, 0, noop_res.stderr)
        self.assertEqual(len(dol.read_jsonl(ev_file)), before_ev)
        self.assertFalse(trace_file.exists())

        # 2. Opt-in telemetry.tool_trace=true with max_lines=10 -> writes redacted signature & env-prefix stripped exe to tool_trace.jsonl
        self.enable_tool_trace(max_lines=10)
        env_res = self.run_hook("post_tool_use.py", {
            "cwd": str(self.workspace),
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "PYTHONNOUSERSITE=1 env FOO=bar python3 secret-script.py --token super-secret"},
        })
        self.assertEqual(env_res.returncode, 0, env_res.stderr)
        self.assertEqual(len(dol.read_jsonl(ev_file)), before_ev)
        traces = dol.read_jsonl(trace_file)
        self.assertEqual(len(traces), 1)
        self.assertEqual(traces[-1]["cmd"], "Bash:python3")
        self.assertNotIn("super-secret", json.dumps(traces[-1]))

        # 3. Ring rotation caps tool_trace.jsonl <= max_lines
        for i in range(24):
            self.run_hook("post_tool_use.py", {
                "cwd": str(self.workspace),
                "hook_event_name": "PostToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": f"pytest -k test_{i}"},
            })
        rotated = dol.read_jsonl(trace_file)
        self.assertLessEqual(len(rotated), 10)
        self.assertGreaterEqual(len(rotated), 5)
        self.assertEqual(len(dol.read_jsonl(ev_file)), before_ev)

    def test_post_tool_use_recognizes_windows_shell_tools(self) -> None:
        self.enable_tool_trace(max_lines=100)
        cases = [
            (
                "PowerShell",
                "& 'C:\\Program Files\\Python311\\python.exe' .\\script.py --token secret",
                "PowerShell:python.exe",
            ),
            (
                "exec_command",
                "C:\\Python311\\python.exe .\\script.py --token secret",
                "exec_command:python.exe",
            ),
            (
                "cmd",
                'cmd.exe /c "C:\\Tools\\runner.cmd" --secret value',
                "cmd:runner.cmd",
            ),
        ]
        for tool_name, command, expected in cases:
            with self.subTest(tool_name=tool_name):
                result = self.run_hook("post_tool_use.py", {
                    "cwd": str(self.workspace),
                    "hook_event_name": "PostToolUse",
                    "tool_name": tool_name,
                    "tool_input": {"command": command},
                })
                self.assertEqual(result.returncode, 0, result.stderr)
                event = dol.read_jsonl(self.workspace / ".docops" / "tool_trace.jsonl")[-1]
                self.assertEqual(event["cmd"], expected)
                self.assertNotIn("secret", json.dumps(event))

    def test_kimi_host_receives_plain_context_and_message(self) -> None:
        env = dict(self.env)
        env["KIMI_PLUGIN_ROOT"] = str(ROOT)
        start = self.run_hook(
            "session_start.py",
            {"cwd": str(self.workspace), "hook_event_name": "SessionStart"},
            env=env,
        )
        self.assertEqual(start.returncode, 0, start.stderr)
        self.assertIn("DOCOPS STATE", start.stdout)
        self.assertFalse(start.stdout.lstrip().startswith("{"))

        dol.append_event("ch", self.workspace, st="s01", slug="kimi-unvalidated")
        stop = self.run_hook(
            "stop.py",
            {"cwd": str(self.workspace), "hook_event_name": "Stop"},
            env=env,
        )
        self.assertEqual(stop.returncode, 0, stop.stderr)
        self.assertIn("DocOps lint reminder", stop.stdout)
        self.assertFalse(stop.stdout.lstrip().startswith("{"))

    def test_stop_surfaces_lint_reminder_without_blocking(self) -> None:
        dol.append_event("ch", self.workspace, st="s01", slug="unvalidated")
        result = self.run_hook("stop.py", {"cwd": str(self.workspace), "hook_event_name": "Stop"})
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        self.assertTrue(output["continue"])
        self.assertIn("DocOps lint reminder", output["systemMessage"])

    def test_stop_auto_compacts_only_when_opted_in(self) -> None:
        projection = self.workspace / ".docops/projection.yaml"
        projection.write_text(
            projection.read_text(encoding="utf-8").replace(
                "auto_compact_current: false", "auto_compact_current: true"
            ),
            encoding="utf-8",
        )
        current = self.workspace / "docs/current"
        current.mkdir(parents=True)
        (current / "status.md").write_text("# status\n" + "long detail\n" * 240, encoding="utf-8")
        (current / "next_steps.md").write_text("# next\n" + "long detail\n" * 240, encoding="utf-8")

        result = self.run_hook("stop.py", {"cwd": str(self.workspace), "hook_event_name": "Stop"})
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        self.assertIn("DocOps compacted 2 current document(s)", output["systemMessage"])
        self.assertEqual(dol.compact_budget_issues(self.workspace), [])
        self.assertEqual(len(dol.read_jsonl(self.workspace / ".docops/compact.jsonl")), 2)

    def test_hooks_are_noops_without_docops(self) -> None:
        empty = self.workspace / "empty"
        empty.mkdir()
        for name in ["session_start.py", "post_tool_use.py", "stop.py"]:
            with self.subTest(name=name):
                result = self.run_hook(name, {"cwd": str(empty)})
                self.assertEqual(result.returncode, 0, result.stderr)

        kimi_env = dict(self.env)
        kimi_env["KIMI_PLUGIN_ROOT"] = str(ROOT)
        result = self.run_hook("session_start.py", {"cwd": str(empty)}, env=kimi_env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()

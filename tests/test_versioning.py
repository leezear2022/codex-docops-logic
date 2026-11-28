from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import versioning


class VersioningTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = versioning.VersionStore(self.root)

    def request(self, **changes):
        args = dict(workstream="mmcm", scope="divider_source", purpose="计算分频并验证厂商差分",
                    owner="MMCM对话", request_id="mmcm-001", kind="conversion")
        args.update(changes)
        return self.store.request(**args)

    def test_retry_has_one_version_and_one_ledger_entry_even_after_finish(self):
        first = self.request()
        self.assertEqual(first["version"], "v1")
        self.assertFalse(first["replayed"])
        self.assertTrue(self.request()["replayed"])
        self.store.change("v1", "start", "MMCM对话")
        with self.assertRaises(ValueError):
            self.store.change("v1", "finish", "MMCM对话")
        receipt = self.root / first["receipt"]
        receipt.parent.mkdir(parents=True)
        receipt.write_text("# validated scope\n", encoding="utf-8")
        self.store.change("v1", "note", "MMCM对话", "预测已封存，完整设计待验证")
        self.store.change("v1", "finish", "MMCM对话")
        last = self.request()
        self.assertEqual(last["version"], "v1")
        self.assertEqual(last["status"], "complete")
        doc = self.store.load()
        self.assertEqual(doc["next_version"], 2)
        self.assertEqual([e["action"] for e in doc[versioning.LEDGER]["events"]],
                         ["request", "start", "note", "finish"])

    def test_request_id_cannot_be_reused_for_different_intent(self):
        self.request()
        before = self.store.path.read_bytes()
        for changes in ({"purpose": "别的工作"}, {"owner": "另一个对话"},
                        {"acceptance": ["different gate"]}, {"scope": "different_scope"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.request(**changes)
        self.assertEqual(before, self.store.path.read_bytes())

    def test_active_workstream_does_not_get_another_version(self):
        self.request()
        with self.assertRaisesRegex(ValueError, "already has v1"):
            self.request(request_id="mmcm-002", scope="other_scope")
        self.assertEqual(self.store.load()["next_version"], 2)

    def test_wrong_owner_cannot_accidentally_start_another_threads_request(self):
        self.request()
        with self.assertRaisesRegex(ValueError, "owner label"):
            self.store.change("v1", "start", "PLL对话")
        self.assertEqual(self.store.load()["reservations"][0]["status"], "reserved")

    def test_cancel_keeps_number_and_ledger_but_does_not_cancel_active_work(self):
        self.request()
        self.store.change("v1", "cancel", "MMCM对话", "任务尚未开始，撤销申请")
        self.assertEqual(self.request()["status"], "retired")
        new = self.request(request_id="mmcm-002", scope="new_scope")
        self.assertEqual(new["version"], "v2")
        self.store.change("v2", "start", "MMCM对话")
        with self.assertRaises(ValueError):
            self.store.change("v2", "cancel", "MMCM对话", "cannot cancel active")
        self.assertEqual([e["action"] for e in self.store.load()[versioning.LEDGER]["events"]],
                         ["request", "cancel", "request", "start"])

    def test_atomic_write_failure_never_commits_half_a_request(self):
        with patch.object(versioning.os, "replace", side_effect=OSError("injected before commit")):
            with self.assertRaises(OSError):
                self.request()
        self.assertFalse(self.store.path.exists())
        self.assertFalse(list(self.store.path.parent.glob("*.tmp")))
        self.assertFalse(self.store.path.with_suffix(".json.lock").exists())
        self.assertEqual(self.request()["version"], "v1")

    def test_retry_after_lost_acknowledgement_recovers_committed_version(self):
        original = versioning.atomic_write

        def write_then_fail(path, doc):
            original(path, doc)
            raise OSError("acknowledgement lost after commit")

        with patch.object(versioning, "atomic_write", side_effect=write_then_fail):
            with self.assertRaises(OSError):
                self.request()
        replay = self.request()
        self.assertEqual(replay["version"], "v1")
        self.assertTrue(replay["replayed"])
        self.assertEqual(len(self.store.load()[versioning.LEDGER]["events"]), 1)

    def test_existing_lock_is_not_stolen_on_timeout(self):
        self.store.path.parent.mkdir()
        contender = versioning.VersionStore(self.root, timeout=0.01)
        with versioning.transaction_lock(self.store.path):
            with self.assertRaisesRegex(RuntimeError, "lock timeout"):
                contender.request(workstream="pll", scope="pll_divider", purpose="PLL",
                                  owner="PLL", request_id="pll-001")
            self.assertTrue(self.store.path.with_suffix(".json.lock").exists())
        self.assertFalse(self.store.path.exists())

    def cli_request(self, number, same_id=False):
        suffix = "same" if same_id else str(number)
        cmd = [sys.executable, "-B", str(ROOT / "scripts/dol.py"), "version", "request",
               "--workstream", "thread_" + suffix, "--scope", "scope_" + suffix,
               "--purpose", "并发申请 " + suffix, "--owner", "thread-" + suffix,
               "--request-id", "request-" + suffix]
        process = subprocess.run(cmd, cwd=self.root, text=True, encoding="utf-8",
                                 capture_output=True, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        return json.loads(process.stdout)["result"]

    def test_24_concurrent_processes_allocate_unique_versions_with_complete_ledger(self):
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(self.cli_request, range(24)))
        self.assertEqual({r["version"] for r in results}, {f"v{i}" for i in range(1, 25)})
        doc = self.store.load()
        self.store.validate(doc)
        self.assertEqual(doc["next_version"], 25)
        self.assertEqual(len(doc[versioning.LEDGER]["requests"]), 24)
        self.assertEqual(len(doc[versioning.LEDGER]["events"]), 24)

    def test_16_concurrent_retries_allocate_exactly_once(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda n: self.cli_request(n, same_id=True), range(16)))
        self.assertEqual({r["version"] for r in results}, {"v1"})
        self.assertEqual(sum(not r["replayed"] for r in results), 1)
        self.assertEqual(len(self.store.load()[versioning.LEDGER]["events"]), 1)

    def test_unknown_existing_registry_requires_adapter_without_second_counter(self):
        directory = self.root / ".docops"
        directory.mkdir()
        existing = directory / "experiment_versions.json"
        existing.write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            versioning.VersionStore(self.root)
        self.assertFalse((directory / "versions.json").exists())
        self.assertEqual(existing.read_text(), "{}")

    def test_legacy_notes_do_not_invent_old_owner_or_allocate_a_version(self):
        self.request()
        doc = self.store.load()
        del doc[versioning.LEDGER]
        versioning.atomic_write(self.store.path, doc)
        self.store.change("v1", "note", "集成对话", "这是现有实验的用途说明")
        result = self.store.describe(self.store.load(), "v1")
        self.assertIsNone(result["owner"])
        self.assertIsNone(result["requested_at"])
        self.assertEqual(result["latest_note"]["owner"], "集成对话")
        self.assertEqual(self.store.load()["next_version"], 2)

    def test_version_stale_retire_and_configurable_adapter(self):
        # Configure custom registry + adapter + receipt_dir via .docops/projection.yaml (zero hardcoded repo paths)
        docops = self.root / ".docops"
        docops.mkdir(parents=True, exist_ok=True)
        adapter_file = self.root / "tools" / "custom_ver_adapter.py"
        adapter_file.parent.mkdir(parents=True, exist_ok=True)
        adapter_file.write_text(
            "RECEIPT_DIR = 'docs/custom_receipts'\n"
            "def validate_registry(doc, repo_root=None):\n"
            "    return [] if doc.get('schema_version') == 'custom_v1' else ['bad schema']\n"
            "def band_next_version(doc, workstream):\n"
            "    return int(doc['next_version'])\n"
            "def reserve_version(doc, *, version, scope, kind, receipt, workstream):\n"
            "    doc['reservations'].append({'version': version, 'scope': scope, 'kind': kind, "
            "'receipt': receipt, 'workstream': workstream, 'status': 'reserved', 'artifact_bindings': []})\n"
            "    doc['next_version'] = int(version[1:]) + 1\n"
            "def activate_version(doc, version):\n"
            "    for r in doc['reservations']:\n"
            "        if r['version'] == version: r['status'] = 'active'\n"
            "def complete_version(doc, *, version, repo_root):\n"
            "    for r in doc['reservations']:\n"
            "        if r['version'] == version: r['status'] = 'complete'\n",
            encoding="utf-8",
        )
        reg_file = docops / "custom_registry.json"
        reg_file.write_text(
            json.dumps({"schema_version": "custom_v1", "next_version": 10, "reservations": []}),
            encoding="utf-8",
        )
        (docops / "projection.yaml").write_text(
            "v: 1\nversioning:\n"
            "  registry: .docops/custom_registry.json\n"
            "  adapter: tools/custom_ver_adapter.py\n"
            "  receipt_dir: docs/custom_receipts\n"
            "  stale_days: 5\n",
            encoding="utf-8",
        )

        custom_store = versioning.VersionStore(self.root)
        res = custom_store.request(
            workstream="dsp",
            scope="vec_unroll",
            purpose="test configurable adapter",
            owner="dsp-agent",
            request_id="dsp-001",
        )
        self.assertEqual(res["version"], "v10")
        self.assertEqual(res["receipt"], "docs/custom_receipts/v10_vec_unroll.md")

        # Activate, bind artifact, and backdate by 8 days
        custom_store.change("v10", "start", "dsp-agent")
        doc = custom_store.load()
        old_ts = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat(timespec="seconds").replace("+00:00", "Z")
        doc["reservations"][0]["artifact_bindings"] = ["artifacts/v10_trace.bin"]
        for ev in doc[versioning.LEDGER]["events"]:
            ev["timestamp"] = old_ts
        versioning.atomic_write(reg_file, doc)

        # CLI stale inspection is read-only and detects v10
        stale_cli = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/dol.py"), "version", "stale", "--days", "5"],
            cwd=self.root,
            text=True,
            encoding="utf-8",
            capture_output=True,
            check=False,
        )
        self.assertEqual(stale_cli.returncode, 0, stale_cli.stdout + stale_cli.stderr)
        stale_out = json.loads(stale_cli.stdout)
        self.assertEqual(stale_out["count"], 1)
        self.assertEqual(stale_out["result"][0]["version"], "v10")

        # Retiring active version without --force-active fails; with --force-active succeeds and preserves bindings
        with self.assertRaisesRegex(ValueError, "--force-active"):
            custom_store.retire("v10", "lead-agent", "abandoned branch", force_active=False)

        retire_cli = subprocess.run(
            [
                sys.executable, "-B", str(ROOT / "scripts/dol.py"), "version", "retire", "v10",
                "--owner", "lead-agent", "--reason", "superseded by v11", "--force-active",
            ],
            cwd=self.root,
            text=True,
            encoding="utf-8",
            capture_output=True,
            check=False,
        )
        self.assertEqual(retire_cli.returncode, 0, retire_cli.stdout + retire_cli.stderr)
        retired_doc = custom_store.load()
        self.assertEqual(retired_doc["reservations"][0]["status"], "retired")
        self.assertEqual(retired_doc["reservations"][0]["artifact_bindings"], ["artifacts/v10_trace.bin"])
        self.assertEqual(retired_doc[versioning.LEDGER]["events"][-1]["action"], "retire")

        # Workstream is now unblocked to allocate v11
        nxt = custom_store.request(
            workstream="dsp",
            scope="vec_unroll_v2",
            purpose="next iteration",
            owner="dsp-agent",
            request_id="dsp-002",
        )
        self.assertEqual(nxt["version"], "v11")

    def test_readonly_registry_blocks_mutations_and_silences_r011(self):
        import dol
        dol.init_docops("readonly-clone", self.root)
        self.request()
        # Backdate v1 by 12 days so R011 would normally fire
        doc = self.store.load()
        old_ts = (datetime.now(timezone.utc) - timedelta(days=12)).isoformat(timespec="seconds").replace("+00:00", "Z")
        doc[versioning.LEDGER]["events"][0]["timestamp"] = old_ts
        doc[versioning.LEDGER]["requests"]["mmcm-001"]["requested_at"] = old_ts
        versioning.atomic_write(self.store.path, doc)
        self.assertIn("R011", dol.run_lint(self.root)["rule"])

        proj = self.root / ".docops" / "projection.yaml"
        proj.write_text(
            proj.read_text(encoding="utf-8")
            + "\nversioning:\n  readonly: true\n  upstream_hint: /home/lee/offline-bundle\n",
            encoding="utf-8",
        )
        ro_store = versioning.VersionStore(self.root)
        self.assertTrue(ro_store.readonly)
        self.assertEqual(len(ro_store.stale(days=7.0)), 1)
        with self.assertRaisesRegex(ValueError, "read-only.*/home/lee/offline-bundle"):
            ro_store.request(
                workstream="pll",
                scope="pll_lock",
                purpose="should fail on clone",
                owner="clone-agent",
                request_id="pll-ro-1",
            )
        with self.assertRaisesRegex(ValueError, "read-only"):
            ro_store.retire("v1", "lead", "should fail", force_active=True)

        # R011 is silenced on frozen readonly clones
        self.assertNotIn("R011", dol.run_lint(self.root)["rule"])


if __name__ == "__main__":
    unittest.main()

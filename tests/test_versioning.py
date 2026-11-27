from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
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


if __name__ == "__main__":
    unittest.main()

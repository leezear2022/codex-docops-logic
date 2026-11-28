from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import dol  # noqa: E402
import versioning  # noqa: E402


@contextmanager
def working_directory(path: Path):
    previous = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)


class DocOpsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def init(self, topic: str = "demo") -> dict:
        return dol.init_docops(topic, self.root)

    def write_long_current_docs(self) -> tuple[bytes, bytes]:
        current = self.root / "docs" / "current"
        current.mkdir(parents=True)
        status = ("# Status\r\n\r\n" + "historical status detail\r\n" * 240).encode("utf-8")
        next_steps = ("# Next\r\n\r\n" + "historical next detail\r\n" * 220).encode("utf-8")
        (current / "status.md").write_bytes(status)
        (current / "next_steps.md").write_bytes(next_steps)
        return status, next_steps

    def test_init_is_non_destructive_and_idempotent(self) -> None:
        first = self.init()
        state_before = (self.root / ".docops" / "s.md").read_text(encoding="utf-8")
        second = self.init("different")
        state_after = (self.root / ".docops" / "s.md").read_text(encoding="utf-8")

        self.assertEqual(first["agents"], "created")
        self.assertEqual(second["agents"], "kept")
        self.assertEqual(second["created"], [])
        self.assertEqual(state_before, state_after)
        self.assertEqual(len(dol.read_jsonl(self.root / ".docops" / "ev.jsonl")), 2)
        self.assertTrue(dol.validate_workspace(self.root)["ok"])

    def test_change_requires_later_validation(self) -> None:
        self.init()
        dol.append_event("ch", self.root, st="s01", slug="parser-fix")
        lint = dol.run_lint(self.root)
        self.assertFalse(lint["ok"])
        self.assertIn("R001", lint["rule"])

        dol.append_event("va", self.root, st="s01", result="pass")
        self.assertTrue(dol.run_lint(self.root)["ok"])

    def test_learning_and_append_only_promotion(self) -> None:
        self.init()
        for _ in range(2):
            dol.append_event("va", self.root, st="s01", result="fail")
        result = dol.run_learn(self.root)
        self.assertEqual(len(result["made"]), 1)
        card_id = result["made"][0]
        before = len(dol.read_jsonl(self.root / ".docops" / "k.jsonl"))

        promoted = dol.run_promote(card_id, "acc", self.root)
        after = len(dol.read_jsonl(self.root / ".docops" / "k.jsonl"))
        self.assertTrue(promoted["ok"])
        self.assertEqual(after, before + 1)
        self.assertEqual(dol.latest_cards(self.root)[card_id]["st"], "acc")
        self.assertTrue(dol.validate_workspace(self.root)["ok"])

    def test_promote_event_passes_validate_and_supports_acc_to_ret(self) -> None:
        self.init()
        # Seed L999 to verify 4-digit card ID scaling (L1000) and lifecycle transitions
        dol.append_jsonl(
            self.root / ".docops" / "k.jsonl",
            {"id": "L999", "ty": "L", "k": "seed.999", "sc": "repo", "v": "seed", "st": "acc"},
        )
        card = dol.add_card("L", "scale.four.digits", "verify L1000 card id and lifecycle", self.root)
        self.assertEqual(card["id"], "L1000")

        acc_res = dol.run_promote("L1000", "acc", self.root)
        self.assertTrue(acc_res["ok"])
        ev_acc = dol.read_jsonl(self.root / ".docops" / "ev.jsonl")[-1]
        self.assertEqual(ev_acc["ty"], "prom")
        self.assertEqual(ev_acc["card_st"], "acc")
        self.assertNotIn("st", ev_acc)
        self.assertTrue(dol.validate_workspace(self.root)["ok"], dol.validate_workspace(self.root)["errors"])

        ret_res = dol.run_promote("L1000", "ret", self.root, reason="superseded by L1001")
        self.assertTrue(ret_res["ok"])
        latest = dol.latest_cards(self.root)["L1000"]
        self.assertEqual(latest["st"], "ret")
        self.assertEqual(latest["reason"], "superseded by L1001")
        self.assertTrue(dol.validate_workspace(self.root)["ok"], dol.validate_workspace(self.root)["errors"])

    def test_kb_length_cap_dedup_and_prune(self) -> None:
        self.init()
        with self.assertRaisesRegex(ValueError, "exceeds 280 chars"):
            dol.add_card("L", "too.long", "x" * 300, self.root)

        long_ok = dol.add_card("L", "forced.long", "y" * 300, self.root, force_long=True)
        self.assertEqual(long_ok["st"], "cand")

        c1 = dol.add_card("C", "dedup.rule", "always check receipt hash", self.root, ws="mmcm")
        rows_after_first = len(dol.read_jsonl(self.root / ".docops" / "k.jsonl"))
        c2 = dol.add_card("C", "dedup.rule", "always check receipt hash", self.root, ws="mmcm")
        self.assertTrue(c2.get("_dedup"))
        self.assertEqual(c1["id"], c2["id"])
        self.assertEqual(len(dol.read_jsonl(self.root / ".docops" / "k.jsonl")), rows_after_first)

        listed = dol.list_cards(self.root, st="cand", ws="mmcm")
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["cards"][0]["id"], c1["id"])

        # Backdate one cand card by 20 days and verify prune dry-run + apply
        old_ts = (datetime.now(timezone.utc) - timedelta(days=20)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        dol.append_jsonl(
            self.root / ".docops" / "k.jsonl",
            {"id": "L050", "ty": "L", "k": "old.cand", "sc": "repo", "v": "stale hypothesis", "st": "cand", "ts": old_ts},
        )
        dry = dol.prune_cards(self.root, older_than_days=14.0, apply=False)
        self.assertEqual(dry["mode"], "dry-run")
        self.assertIn("L050", dry["cards"])
        self.assertEqual(dol.latest_cards(self.root)["L050"]["st"], "cand")

        applied = dol.prune_cards(self.root, older_than_days=14.0, apply=True, reason="biweekly cleanup")
        self.assertEqual(applied["mode"], "apply")
        self.assertIn("L050", applied["cards"])
        self.assertEqual(dol.latest_cards(self.root)["L050"]["st"], "ret")
        self.assertEqual(dol.latest_cards(self.root)[c1["id"]]["st"], "cand")
        self.assertTrue(dol.validate_workspace(self.root)["ok"])

    def test_concurrent_append_event_and_state_integrity(self) -> None:
        self.init("concurrency-test")
        worker_code = (
            "import sys; from pathlib import Path; "
            f"sys.path.insert(0, {str(ROOT / 'scripts')!r}); "
            "import dol; "
            "root = Path(sys.argv[1]); wid = int(sys.argv[2]);\n"
            "for i in range(20):\n"
            "    ev = dol.append_event('ch' if i % 2 == 0 else 'va', root, "
            "st='s01', ws=f'ws_{wid}', slug=f'w{wid}_{i}' if i % 2 == 0 else None, "
            "result='pass' if i % 2 == 1 else None)\n"
            "    dol.update_workstream(f'ws_{wid}', root, last_va=ev['id'])\n"
            "    if i % 5 == 0:\n"
            "        dol.update_state(root, next=f'worker-{wid}-step-{i}')\n"
        )

        def run_worker(wid: int) -> None:
            proc = subprocess.run(
                [sys.executable, "-B", "-c", worker_code, str(self.root), str(wid)],
                text=True,
                encoding="utf-8",
                capture_output=True,
                env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

        with ThreadPoolExecutor(max_workers=16) as pool:
            list(pool.map(run_worker, range(16)))

        epath = self.root / ".docops" / "ev.jsonl"
        raw = epath.read_bytes()
        self.assertNotIn(b"\x00", raw)
        rows = dol.read_jsonl(epath)
        # 1 init + 16 * 20 = 321 unique events
        self.assertEqual(len(rows), 321)
        ids = [r["id"] for r in rows]
        self.assertEqual(len(set(ids)), 321)
        val = dol.validate_workspace(self.root)
        self.assertTrue(val["ok"], val["errors"])
        self.assertTrue(dol.run_lint(self.root)["ok"])

    def test_append_event_is_o1_on_large_log(self) -> None:
        self.init("perf-o1")
        epath = self.root / ".docops" / "ev.jsonl"
        with epath.open("wb") as fh:
            for idx in range(1, 70001):
                fh.write(
                    f'{{"id":"ev{idx:06d}","ts":"2026-07-18T00:00:00Z","ty":"note","note":"seed-{idx}"}}\n'.encode("utf-8")
                )
        (self.root / ".docops" / ".ev_seq").write_text("70000\n", encoding="utf-8")
        # Warm import/filesystem metadata once, then time single append
        t0 = time.perf_counter()
        ev = dol.append_event("note", self.root, note="tail-probe")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(ev["id"], "ev070001")
        self.assertLess(elapsed_ms, 50.0, f"expected O(1) append < 50ms, took {elapsed_ms:.2f}ms")

    def test_health_lock_and_workstream_isolation(self) -> None:
        self.init("multi-ws")
        with working_directory(self.root):
            parser = dol.build_parser()
            # Lock global health red
            rc = dol.cmd_state_set(parser.parse_args(["state", "set", "--lock-health", "red:chip timing unclosed"]))
            self.assertEqual(rc, 0)
            self.assertEqual(dol.read_state(self.root)["health"], "red")

            # Change on ws_alpha requires validation on ws_alpha; ws_beta pass neither clears ws_alpha R001 nor unlocks global red
            dol.cmd_ch_add(parser.parse_args(["ch", "add", "--stage", "s02", "--slug", "alpha-edit", "--ws", "ws_alpha", "--ver", "v10"]))
            dol.cmd_va_add(parser.parse_args(["va", "add", "--stage", "s02", "--result", "pass", "--ws", "ws_beta", "--ver", "v11"]))

            lint_mid = dol.run_lint(self.root)
            self.assertFalse(lint_mid["ok"])
            self.assertIn("R001", lint_mid["rule"])
            self.assertIn("ws_alpha", lint_mid["why"])
            self.assertEqual(dol.read_state(self.root)["health"], "red")
            self.assertEqual(dol.read_workstream("ws_beta", self.root)["health"], "green")

            # Validating ws_alpha clears R001 while global s.md health stays locked red
            dol.cmd_va_add(parser.parse_args(["va", "add", "--stage", "s02", "--result", "pass", "--ws", "ws_alpha", "--ver", "v10"]))
            self.assertTrue(dol.run_lint(self.root)["ok"])
            self.assertEqual(dol.read_workstream("ws_alpha", self.root)["health"], "green")
            self.assertEqual(dol.read_state(self.root)["health"], "red")

            # Unlocking allows global health update
            dol.cmd_state_set(parser.parse_args(["state", "set", "--unlock-health", "--health", "green"]))
            self.assertEqual(dol.read_state(self.root)["health"], "green")
            self.assertEqual(dol.read_state(self.root).get("health_lock", ""), "")

    def test_lint_rules_r005_and_r009_to_r012(self) -> None:
        self.init("lint-v2")
        d = self.root / ".docops"

        # 1. R005 & R010: handoff older than 24h & health mismatch vs s.md
        old_hf_ts = (datetime.now(timezone.utc) - timedelta(days=3)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        (d / "handoff.md").write_text(
            f"# handoff\n\ntp: lint-v2\nrm: v01\nst: s01\nhealth: green\nnext: old\nblk: none\nupdated: {old_hf_ts}\n",
            encoding="utf-8",
        )
        dol.append_jsonl(d / "ev.jsonl", {"id": "ev000002", "ts": old_hf_ts, "ty": "hf", "path": ".docops/handoff.md"})
        dol.update_state(self.root, health="red", blk="timing fail")

        # 2. R011: stale active version (> 7 days old)
        stale_ver_ts = (datetime.now(timezone.utc) - timedelta(days=10)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        store = versioning.VersionStore(self.root)
        store.request(workstream="mmcm", scope="stale_div", purpose="stale test", owner="t1", request_id="req-stale-1")
        vdoc = store.load()
        vdoc[versioning.LEDGER]["events"][0]["timestamp"] = stale_ver_ts
        vdoc[versioning.LEDGER]["requests"]["req-stale-1"]["requested_at"] = stale_ver_ts
        versioning.atomic_write(store.path, vdoc)

        # 3. R012: > 8 markdown files in docs/current/ + > 50 cand cards (> 80%)
        cur_dir = self.root / "docs" / "current"
        cur_dir.mkdir(parents=True, exist_ok=True)
        for idx in range(10):
            (cur_dir / f"doc_{idx:02d}.md").write_text(f"# doc {idx}\nshort\n", encoding="utf-8")
        for idx in range(55):
            dol.append_jsonl(
                d / "k.jsonl",
                {"id": f"L{idx + 100:03d}", "ty": "L", "k": f"cand.bulk.{idx}", "sc": "repo", "v": "cand", "st": "cand"},
            )

        # 4. R009: duplicate event ID in ev.jsonl
        dol.append_jsonl(d / "ev.jsonl", {"id": "ev000002", "ts": dol.now_iso(), "ty": "note", "note": "dup id"})

        lint = dol.run_lint(self.root)
        self.assertFalse(lint["ok"])
        for expected_rule in ("R005", "R009", "R010", "R011", "R012"):
            self.assertIn(expected_rule, lint["rule"], f"missing {expected_rule} in {lint}")

        # Refreshing handoff with --sync-current resolves R005 and R010
        with working_directory(self.root):
            rc = dol.cmd_hf_upd(dol.build_parser().parse_args(["hf", "upd", "--sync-current"]))
            self.assertEqual(rc, 0)
        lint_after_hf = dol.run_lint(self.root)
        self.assertNotIn("R005", lint_after_hf["rule"])
        self.assertNotIn("R010", lint_after_hf["rule"])
        self.assertTrue((cur_dir / "status.md").is_file())

    def test_record_brief_and_migrate_roundtrip(self) -> None:
        self.init("migrate-demo")
        with working_directory(self.root):
            parser = dol.build_parser()
            rc = dol.cmd_record(
                parser.parse_args([
                    "record",
                    "--stage", "s02",
                    "--slug", "atomic-fix",
                    "--result", "pass",
                    "--ws", "core",
                    "--ver", "v3",
                    "--cmd", "pytest -q",
                    "--evidence", "docs/experiments/v3_core.md",
                ])
            )
            self.assertEqual(rc, 0)

        brief_res = dol.build_brief(self.root, workstream="core", max_tokens=900)
        self.assertTrue(brief_res["ok"])
        self.assertLessEqual(brief_res["estimated_tokens"], 900)
        self.assertIn("WS_FOCUS", brief_res["brief"])
        self.assertIn("DOCOPS READ ON DEMAND", brief_res["brief"])

        # Inject historical anomalies into ev.jsonl: NUL byte, 30 cmd noise events, duplicate ID, prom with st="acc", note event
        epath = self.root / ".docops" / "ev.jsonl"
        with epath.open("ab") as fh:
            fh.write(b"\x00\x00")
            for idx in range(30):
                fh.write(f'{{"id":"ev{9000 + idx:06d}","ts":"2026-07-18T00:00:00Z","ty":"cmd","cmd":"Bash:python3"}}\n'.encode("utf-8"))
            fh.write(b'{"id":"ev000001","ts":"2026-07-18T01:00:00Z","ty":"note","note":"colliding id"}\n')
            fh.write(b'{"id":"ev009999","ts":"2026-07-18T02:00:00Z","ty":"prom","card":"L001","st":"acc"}\n')

        self.assertFalse(dol.validate_workspace(self.root)["ok"])

        dry = dol.run_migrate(self.root, apply=False)
        self.assertEqual(dry["mode"], "dry-run")
        self.assertEqual(dry["cmd_events_to_archive"], 30)
        self.assertEqual(dry["nul_bytes_found"], 2)
        self.assertEqual(dry["prom_st_to_fix"], 1)
        self.assertEqual(dry["duplicate_ids_to_renumber"], 1)
        # Dry-run leaves ev.jsonl untouched
        self.assertFalse(dol.validate_workspace(self.root)["ok"])

        applied = dol.run_migrate(self.root, apply=True)
        self.assertTrue(applied["ok"])
        self.assertEqual(applied["validate_errors_after"], 0)
        self.assertEqual(applied["cmd_events_archived"], 30)
        self.assertTrue(dol.validate_workspace(self.root)["ok"], dol.validate_workspace(self.root)["errors"])

        mig_dir = self.root / applied["backup_dir"]
        manifest = json.loads((mig_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(
            dol.sha256_bytes((mig_dir / "ev.jsonl.bak").read_bytes()),
            manifest["ev_preimage_sha256"],
        )
        self.assertEqual(len(dol.read_jsonl(mig_dir / "cmd_events.jsonl")), 30)
        migrated_events = dol.read_jsonl(epath)
        self.assertTrue(all(e["ty"] != "cmd" for e in migrated_events))
        remapped = [e for e in migrated_events if e.get("legacy_id") == "ev000001"]
        self.assertEqual(len(remapped), 1)
        prom_rows = [e for e in migrated_events if e.get("ty") == "prom"]
        self.assertEqual(prom_rows[0]["card_st"], "acc")
        self.assertNotIn("st", prom_rows[0])

    def test_validate_reports_corrupt_and_invalid_rows(self) -> None:
        self.init()
        with (self.root / ".docops" / "ev.jsonl").open("a", encoding="utf-8") as handle:
            handle.write("not-json\n")
        result = dol.validate_workspace(self.root)
        self.assertFalse(result["ok"])
        self.assertTrue(any(item["path"] == ".docops/ev.jsonl" for item in result["errors"]))

    def test_document_filename_is_not_redundant(self) -> None:
        self.assertEqual(
            dol.doc_filename("demo", "demo-plan", "plan", "2026-07-18"),
            "DEMO_PLAN_2026_07_18.md",
        )
        self.assertEqual(
            dol.doc_filename("解析器", "恢复-plan", "plan", "2026-07-18"),
            "解析器_恢复_PLAN_2026_07_18.md",
        )

    def test_doc_refuses_overwrite_without_force(self) -> None:
        self.init()
        with working_directory(self.root):
            parser = dol.build_parser()
            args = parser.parse_args(["doc", "new", "--kind", "plan", "--slug", "demo-plan", "--date", "2026-07-18"])
            self.assertEqual(dol.cmd_doc_new(args), 0)
            self.assertEqual(dol.cmd_doc_new(args), 1)
            args.force = True
            self.assertEqual(dol.cmd_doc_new(args), 0)

    def test_stage_roadmap_and_date_arguments_are_strict(self) -> None:
        self.assertEqual(dol.stage_arg("s03"), "s03")
        self.assertEqual(dol.roadmap_arg("v02"), "v02")
        self.assertEqual(dol.date_arg("2026-07-18"), "2026-07-18")
        for function, bad in [(dol.stage_arg, "3"), (dol.roadmap_arg, "next"), (dol.date_arg, "2026-02-30")]:
            with self.assertRaises(argparse.ArgumentTypeError):
                function(bad)

    def test_event_schema_covers_every_emitted_event_type(self) -> None:
        schema = json.loads((ROOT / "schemas" / "ev.schema.json").read_text(encoding="utf-8"))
        schema_types = set(schema["properties"]["ty"]["enum"])
        self.assertEqual(schema_types, dol.EVENT_TYPES)

    def test_all_json_contracts_are_valid_json(self) -> None:
        for path in sorted((ROOT / "schemas").glob("*.json")):
            with self.subTest(path=path.name):
                json.loads(path.read_text(encoding="utf-8"))

    def test_compact_dry_run_is_read_only_and_reduces_tokens(self) -> None:
        self.init()
        originals = self.write_long_current_docs()
        result = dol.run_compact(self.root)

        self.assertEqual(result["mode"], "dry-run")
        self.assertEqual(result["changed"], 0)
        self.assertEqual(result["needs_compaction"], 2)
        self.assertGreater(result["estimated_token_reduction"], 0)
        self.assertEqual((self.root / "docs/current/status.md").read_bytes(), originals[0])
        self.assertFalse((self.root / ".docops/compact.jsonl").exists())

    def test_compact_apply_preserves_exact_history_and_is_idempotent(self) -> None:
        self.init()
        dol.update_state(self.root, next="Run the focused regression.", blk="None")
        originals = self.write_long_current_docs()
        result = dol.run_compact(self.root, apply=True)

        self.assertEqual(result["changed"], 2)
        rows = dol.read_jsonl(self.root / ".docops/compact.jsonl")
        self.assertEqual(len(rows), 2)
        for row, original in zip(rows, originals):
            snapshot = self.root / row["snapshot"]
            self.assertEqual(snapshot.read_bytes(), original)
            self.assertEqual(dol.sha256_bytes(original), row["sha256"])
        index = (self.root / "docs/archive/current_history_index.md").read_text(encoding="utf-8")
        self.assertIn("Current Projection History", index)
        self.assertIn("status.", index)
        self.assertEqual(dol.compact_budget_issues(self.root), [])
        second = dol.run_compact(self.root, apply=True)
        self.assertEqual(second["changed"], 0)
        self.assertEqual(len(dol.read_jsonl(self.root / ".docops/compact.jsonl")), 2)

    def test_compact_rejects_paths_outside_repository(self) -> None:
        self.init()
        with self.assertRaises(ValueError):
            dol.run_compact(self.root, status_path="../outside.md")

    def test_lint_enforces_current_document_budget(self) -> None:
        self.init()
        self.write_long_current_docs()
        result = dol.run_lint(self.root)
        self.assertIn("R008", result["rule"])
        dol.run_compact(self.root, apply=True)
        self.assertNotIn("R008", dol.run_lint(self.root)["rule"])

    def test_handoff_projects_state_and_read_order(self) -> None:
        self.init()
        dol.update_state(self.root, next="Run E2 comparison", blk="Missing resolver")
        with working_directory(self.root):
            args = dol.build_parser().parse_args(["hf", "upd"])
            self.assertEqual(dol.cmd_hf_upd(args), 0)
        handoff = (self.root / ".docops/handoff.md").read_text(encoding="utf-8")
        self.assertIn("next: Run E2 comparison", handoff)
        self.assertIn("blk: Missing resolver", handoff)
        self.assertIn("- docs/current/status.md", handoff)

    def test_migrate_handles_array_evidence_and_readonly_dry_run(self) -> None:
        self.init("array-evidence")
        epath = self.root / ".docops" / "ev.jsonl"
        # Append historical array evidence rows (list[str] and list[dict]) + cmd noise + duplicate ID
        dol.append_jsonl(epath, {
            "id": "ev000002",
            "ts": "2026-09-12T10:10:39Z",
            "ty": "va",
            "st": "s01",
            "result": "pass",
            "evidence": ["artifacts/wave01.json", "artifacts/wave02.json"],
        })
        dol.append_jsonl(epath, {
            "id": "ev000002",
            "ts": "2026-09-12T10:10:40Z",
            "ty": "va",
            "st": "s01",
            "result": "pass",
            "evidence": [{"arm": "serial", "path": "summary.json", "wall_seconds": 0.54}],
        })
        dol.append_jsonl(epath, {
            "id": "ev000003",
            "ts": "2026-09-12T10:10:41Z",
            "ty": "cmd",
            "cmd": "Bash:python",
        })

        # Verify dry-run works without creating lockfiles even on read-only .docops directory
        d = self.root / ".docops"
        if os.name != "nt":
            d.chmod(0o555)
        try:
            dry_prune = dol.prune_cards(self.root, older_than_days=14.0, apply=False)
            self.assertEqual(dry_prune["mode"], "dry-run")
            dry_mig = dol.run_migrate(self.root, apply=False)
            self.assertTrue(dry_mig["ok"])
            self.assertEqual(dry_mig["validate_errors_after_estimate"], 0)
            self.assertFalse((d / ".kb.lock").exists())
        finally:
            if os.name != "nt":
                d.chmod(0o755)

        applied = dol.run_migrate(self.root, apply=True)
        self.assertTrue(applied["ok"])
        self.assertEqual(applied["validate_errors_after"], 0)
        self.assertTrue(dol.validate_workspace(self.root)["ok"])

        # Also verify that if an unfixable semantic error exists, dry-run reports exact error count and apply creates no orphan backup dir
        dol.append_jsonl(epath, {
            "id": "ev900001",
            "ts": "2026-09-12T11:00:00Z",
            "ty": "va",
            "st": "s01",
            "result": "bogus_result",
        })
        mig_dirs_before = list((d / "archive" / "migrations").glob("*")) if (d / "archive" / "migrations").exists() else []
        bad_dry = dol.run_migrate(self.root, apply=False)
        self.assertFalse(bad_dry["ok"])
        self.assertEqual(bad_dry["validate_errors_after_estimate"], 1)
        with self.assertRaises(RuntimeError):
            dol.run_migrate(self.root, apply=True)
        mig_dirs_after = list((d / "archive" / "migrations").glob("*")) if (d / "archive" / "migrations").exists() else []
        self.assertEqual(len(mig_dirs_before), len(mig_dirs_after))

    def test_brief_clips_giant_pr_list_and_long_acc_cards(self) -> None:
        self.init("brief-fairness")
        pr_str = "[" + ", ".join(str(i) for i in range(60, 310)) + "]"
        dol.update_state(self.root, pr=pr_str, next="verify dyadic buckets")
        # Add 2 legacy ~1000-char acc cards + 8 concise acc cards
        for idx in range(8):
            c = dol.add_card("C", f"policy.concise.{idx}", f"concise repo rule {idx}", self.root)
            dol.run_promote(c["id"], "acc", self.root)
        for idx in (1, 2):
            big = dol.add_card("A", f"arch.long.{idx}", f"band-header-{idx}-" + ("z" * 980), self.root, force_long=True)
            dol.run_promote(big["id"], "acc", self.root)

        brief_res = dol.build_brief(self.root, max_tokens=1500)
        self.assertLessEqual(brief_res["estimated_tokens"], 1500)
        text = brief_res["brief"]
        self.assertIn("(count=250; see .docops/s.md)", text)
        self.assertIn("...(see .docops/k.jsonl#A001)", text)
        self.assertIn("policy.concise.0", text)
        self.assertIn("policy.concise.7", text)

    def test_handoff_auto_archives_unmanaged_preimage_and_supports_note(self) -> None:
        self.init("hf-archive")
        hf_path = self.root / ".docops" / "handoff.md"
        manual_note = "# Custom Milestone Handoff\n\nDetailed DSP timing closure context before stage switch.\n"
        hf_path.write_text(manual_note, encoding="utf-8")

        rc = dol.main(["-C", str(self.root), "hf", "upd", "--note", "stage s02 handoff"])
        self.assertEqual(rc, 0)
        arc_files = list((self.root / ".docops" / "archive" / "handoffs").glob("handoff.*.md"))
        self.assertEqual(len(arc_files), 1)
        self.assertEqual(arc_files[0].read_text(encoding="utf-8"), manual_note)
        updated_hf = hf_path.read_text(encoding="utf-8")
        self.assertIn("<!-- docops-managed-handoff:v1 -->", updated_hf)
        self.assertIn("note: stage s02 handoff", updated_hf)

        # Updating an already-managed handoff without --archive does not create extra snapshots
        self.assertEqual(dol.main(["-C", str(self.root), "hf", "upd"]), 0)
        self.assertEqual(len(list((self.root / ".docops" / "archive" / "handoffs").glob("handoff.*.md"))), 1)

    def test_learn_and_r007_ignore_generic_tool_signatures_and_r009_catches_partial_docops(self) -> None:
        self.init("learn-filter")
        epath = self.root / ".docops" / "ev.jsonl"
        for noisy in ("Bash:wc", "Bash:while", "Bash:python", "apply_patch"):
            for i in range(5):
                dol.append_jsonl(epath, {"id": f"ev9{hash(noisy) % 10000:04d}{i}", "ts": dol.now_iso(), "ty": "cmd", "cmd": noisy})
        # Fix duplicate/custom IDs via proper append_tool_trace too
        for _ in range(5):
            dol.append_tool_trace(self.root, cmd="Bash:wc", summary="PostToolUse")

        epath.write_text("", encoding="utf-8")
        dol.append_event("init", self.root, tp="learn-filter")
        for noisy in ("Bash:wc", "Bash:while", "apply_patch"):
            for _ in range(4):
                dol.append_event("cmd", self.root, cmd=noisy)

        self.assertNotIn("R007", dol.run_lint(self.root)["rule"])
        self.assertEqual(dol.run_learn(self.root)["made"], [])

        # Multi-token reproducible va.cmd DOES trigger R007 and learn
        for _ in range(3):
            dol.append_event("va", self.root, st="s01", result="pass", cmd="pytest -q tests/test_parser.py")
        self.assertIn("R007", dol.run_lint(self.root)["rule"])
        learned = dol.run_learn(self.root)
        self.assertEqual(len(learned["made"]), 1)
        self.assertTrue(learned["made"][0].startswith("S"))

        # Partial .docops directory (only s.md) is caught by R009
        partial = self.root / "partial_snapshot"
        (partial / ".docops").mkdir(parents=True)
        (partial / ".docops" / "s.md").write_text("# s\n\ntp: snap\nrm: v01\nst: s01\nstat: active\nhealth: green\nupdated: 2026-10-01T00:00:00Z\n", encoding="utf-8")
        partial_lint = dol.run_lint(partial)
        self.assertFalse(partial_lint["ok"])
        self.assertIn("R009", partial_lint["rule"])


if __name__ == "__main__":
    unittest.main()

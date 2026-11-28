---
name: docops-version
description: Allocate shared project experiment versions across concurrent conversations, audit stale reservations, retire abandoned versions, and inspect allocation history. Roadmap versions remain under docops-rm.
---

# Shared experiment versions

Use the plugin's `scripts/dol.py version` CLI from the project root.

```bash
python <plugin-root>/scripts/dol.py version request \
  --workstream mmcm --scope integer_divider_source \
  --purpose "Derive integer divider fields and validate a vendor differential" \
  --owner mmcm-thread --request-id mmcm-integer-divider-001 \
  --acceptance "Predicted data bits match the normal vendor control"
python <plugin-root>/scripts/dol.py version stale --days 7
python <plugin-root>/scripts/dol.py version retire v58 --owner lead --reason "superseded by v91" --force-active
```

- Do not read a next number and then reserve it yourself. Selection, reservation,
  purpose and journal commit happen inside one lock. Requests may queue briefly.
- Keep the request ID stable for retries of the same request. Same ID/same
  intent returns the original number; changed intent is rejected.
- An existing active/reserved scope in a workstream must be continued; do not
  mark it complete or invent another workstream merely to get a new number.
- `show VERSION` and `list --workstream NAME` show status and purpose;
  `history --version VERSION` shows allocation/lifecycle/notes made by this CLI.
- `stale [--days 7] [--workstream NAME]` inspects `active`/`reserved` versions
  without mutating or creating a registry.
- `retire VERSION --owner NAME --reason WHY [--force-active]` cleanly retires
  abandoned reservations (or abandoned active versions when `--force-active` is
  supplied), preserving consumed numbers, `artifact_bindings`, and ledger history.
- `start VERSION --owner NAME`, `note VERSION --owner NAME --message TEXT`, and
  `finish VERSION --owner NAME` record subsequent work. Finish requires the
  project's completion checks and receipt, not just a new number request.
- `cancel VERSION --owner NAME --message REASON` retires only an unstarted,
  unbound reservation. Its number stays consumed and its request remains logged.

Configure custom registries and adapters in `.docops/projection.yaml` under
`versioning:` (`registry`, `adapter`, `receipt_dir`, `stale_days`, `readonly`,
`upstream_hint`), or via CLI `--registry` / `--adapter`. Setting
`versioning.readonly: true` on publication or reproduction clones blocks
clone-local counter mutations while keeping `list`/`show`/`stale` read-only and
silencing `R011` warnings. Existing `.docops/experiment_versions.json` setups
(including `ise14-nph/workspace/ISE/scripts/experiment_version_registry.py`)
continue to work out of the box without a second counter or migration.

---
name: docops-lint
description: Run deterministic DocOps Logic symbolic consistency, drift, version-hygiene, and budget checks.
---

# lint

Use before handoff, after changes, or when checking evidence, projection sync, ledger integrity, and stale versions.

Read:
- .docops/s.md
- .docops/handoff.md
- .docops/workstreams/*.json
- .docops/c.yaml
- .docops/projection.yaml
- .docops/k.jsonl
- .docops/ev.jsonl
- .docops/experiment_versions.json or .docops/versions.json

Write:
- none

Prefer:
- On Windows, prefer `& "<plugin-root>\scripts\dol.ps1" ...`; use `dol.cmd` from Command Prompt.
- On Linux/macOS, use `python "<plugin-root>/scripts/dol.py" ...`.

```bash
python "<plugin-root>/scripts/dol.py" lint --soft
python "<plugin-root>/scripts/lint.py" --soft
```

Rules:
- Script output is source of truth; LLM must not invent compliance.
- `R001` checks unvalidated `ch` claims independently per workstream (`ws`).
- `R005` checks `hf` freshness against `s.md` / `handoff.md` timestamps (`> 24h` stale recurrence).
- `R006` / `R007` evaluate repeated failures and commands in bounded recent windows with exact keys.
- `R008` checks managed and unmanaged `docs/current/*.md` line/token budgets.
- `R009` flags missing core `.docops/` files, JSONL NUL bytes, corrupt rows, duplicate event IDs (`dol migrate --dry-run`), and invalid `.docops/exchange/` state.
- `R010` flags state/stage/health/next drift across `s.md`, `handoff.md`, and `docs/current/status.md` (`dol hf upd --sync-current`).
- `R011` warns on stale `active` / `reserved` versions (`dol version stale`; automatically skipped when `versioning.readonly: true`).
- `R012` warns on `cand` card bloat (`> 80%`) or `docs/current/` file-count sprawl (`> max_files`).
- `R013` warns on open `.docops/exchange/` tasks idle for `> 7` days (`dol exchange status`).

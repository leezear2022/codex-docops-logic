---
name: docops-hf
description: Update a compact handoff summary and optionally synchronize managed current projections.
---

# hf

Use before handoff, after long pauses, or when state/blockers change so `handoff.md` and `docs/current/` never drift from `s.md`.

Read:
- .docops/s.md
- .docops/workstreams/*.json
- .docops/projection.yaml
- .docops/ev.jsonl

Write:
- .docops/handoff.md
- .docops/archive/handoffs/handoff.*.md (auto-archived when replacing unmanaged handoff notes or `--archive`)
- .docops/ev.jsonl
- optional docs/current/status.md & next_steps.md (with `--sync-current`)

Prefer:
- On Windows, prefer `& "<plugin-root>\scripts\dol.ps1" ...`; use `dol.cmd` from Command Prompt.
- On Linux/macOS, use `"<plugin-root>/scripts/dol" ...` (or `python3 "<plugin-root>/scripts/dol.py" ...`).

```bash
"<plugin-root>/scripts/dol" hf upd --sync-current --note "stage s04 verified"
"<plugin-root>/scripts/dol" lint --soft
```

Rules:
- Keep handoff short; active workstreams from `.docops/workstreams/` are summarized automatically.
- Hand-edited `handoff.md` files (without `<!-- docops-managed-handoff:v1 -->`) or `--archive` runs are automatically preserved under `.docops/archive/handoffs/`—never create manual `handoff_before_*.md` files in `.docops/`.
- Run `hf upd --sync-current` (or enable `retention.sync_current_on_hf: true`) to prevent `R005` / `R010` drift warnings.

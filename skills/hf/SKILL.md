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
- .docops/ev.jsonl
- optional docs/current/status.md & next_steps.md (with `--sync-current`)

Prefer:
- On Windows, prefer `& "<plugin-root>\scripts\dol.ps1" ...`; use `dol.cmd` from Command Prompt.
- On Linux/macOS, use `python "<plugin-root>/scripts/dol.py" ...`.

```bash
python "<plugin-root>/scripts/dol.py" hf upd --sync-current
python "<plugin-root>/scripts/dol.py" lint --soft
```

Rules:
- Keep handoff short; active workstreams from `.docops/workstreams/` are summarized automatically.
- Run `hf upd --sync-current` (or enable `retention.sync_current_on_hf: true`) to prevent `R005` / `R010` drift warnings.

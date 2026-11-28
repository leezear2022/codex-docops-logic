---
name: docops-status
description: Inspect compact state, token-budgeted briefs, global health locks, and parallel workstreams.
---

# status

Use when reporting current topic, roadmap, stage, health, blockers, active workstreams, or a token-budgeted startup brief.

Read:
- .docops/s.md
- .docops/workstreams/*.json
- .docops/c.yaml
- .docops/k.jsonl

Write:
- .docops/s.md or .docops/workstreams/<ws>.json only when state changes

Prefer:
- On Windows, prefer `& "<plugin-root>\scripts\dol.ps1" ...`; use `dol.cmd` from Command Prompt.
- On Linux/macOS, use `python "<plugin-root>/scripts/dol.py" ...`.

```bash
python "<plugin-root>/scripts/dol.py" status
python "<plugin-root>/scripts/dol.py" brief --max-tokens 1500
python "<plugin-root>/scripts/dol.py" state set --lock-health "red:full chip timing unclosed"
python "<plugin-root>/scripts/dol.py" ws set mmcm --st s12 --ver v89 --stat active --health yellow --next "verify divider"
python "<plugin-root>/scripts/dol.py" ws list --stat active
```

Rules:
- Use `dol brief` for non-hook hosts or mid-session context refresh within a strict token ceiling.
- Lock global `health` with `state set --lock-health` when sub-module passes must not mask a top-level blocker.

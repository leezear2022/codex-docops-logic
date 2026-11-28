---
name: docops-kb
description: Add, list, deduplicate, or prune symbolic DocOps Logic knowledge cards in .docops/k.jsonl.
---

# kb

Use for rules, conventions, lessons, counterexamples, diagnosis, env facts, script candidates, preferences, assumptions, or questions.

Read:
- .docops/k.jsonl
- .docops/c.yaml

Write:
- .docops/k.jsonl
- .docops/ev.jsonl

Prefer:
- On Windows, prefer `& "<plugin-root>\scripts\dol.ps1" ...`; use `dol.cmd` from Command Prompt.
- On Linux/macOS, use `python "<plugin-root>/scripts/dol.py" ...`.

```bash
python "<plugin-root>/scripts/dol.py" kb add --ty L --k bench.noise --v "repeat benchmark before perf claim" --ws mmcm --src docs/experiments/v12.md
python "<plugin-root>/scripts/dol.py" kb list --st acc --limit 20
python "<plugin-root>/scripts/dol.py" kb prune --older-than-days 14 --dry-run
python "<plugin-root>/scripts/dol.py" kb prune --older-than-days 14 --apply
```

Rules:
- Types: R C L X D E S P A Q (`ID` scales beyond 999, e.g. `L1000`).
- Keep card values `<= 280` chars (reusable takeaway only; store raw experiment logs in `docs/experiments/` and pass `--src`). Pass `--force-long` only when strictly required.
- Duplicate active `(ty, k, v)` cards are deduplicated idempotently.
- `SessionStart` injects only `acc` cards by default; `cand` cards stay out of startup context until promoted with `dol prom`.
- `P` user preference is cost weight, not hard rule.

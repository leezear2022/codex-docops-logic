---
name: docops-prom
description: Promote candidate cards or retire outdated accepted/candidate cards append-only in .docops/k.jsonl.
---

# prom

Use when a candidate knowledge card is explicitly accepted or retired, or when an accepted card is superseded and should be retired.

Read:
- .docops/k.jsonl

Write:
- .docops/k.jsonl
- .docops/ev.jsonl

Prefer:
- On Windows, prefer `& "<plugin-root>\scripts\dol.ps1" ...`; use `dol.cmd` from Command Prompt.
- On Linux/macOS, use `python "<plugin-root>/scripts/dol.py" ...`.

```bash
python "<plugin-root>/scripts/dol.py" prom L002
python "<plugin-root>/scripts/dol.py" prom L002 --to ret --reason "superseded by L019"
```

Rules:
- Supports `cand -> acc`, `cand -> ret`, and `acc -> ret` (append-only row with `prom_ts` and optional `reason`).
- Promotion writes `card_st` (`acc` or `ret`) on `prom` events in `.docops/ev.jsonl` so `st` remains reserved for stage IDs (`sNN`).
- Do not turn user `P` cards into hard repo rules.

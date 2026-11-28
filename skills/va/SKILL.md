---
name: docops-va
description: Add deterministic validation evidence for a DocOps Logic change while respecting workstreams and global health locks.
---

# va

Use after tests, builds, reviews, benchmarks, or an explicit validation deferral. When recording change + validation together, prefer `dol record`.

Read:
- .docops/s.md
- .docops/workstreams/*.json
- .docops/ev.jsonl
- .docops/c.yaml

Write:
- .docops/ev.jsonl
- .docops/s.md
- optional .docops/workstreams/<ws>.json

Prefer:
- On Windows, prefer `& "<plugin-root>\scripts\dol.ps1" ...`; use `dol.cmd` from Command Prompt.
- On Linux/macOS, use `python "<plugin-root>/scripts/dol.py" ...`.

```bash
python "<plugin-root>/scripts/dol.py" va add --stage s03 --pr 128 --result pass --ws dsp-opt --ver v14 --cmd "pytest -q"
python "<plugin-root>/scripts/dol.py" record --stage s03 --slug parser-fix --result pass --cmd "python -m unittest"
```

Rules:
- Use result `pass`, `fail`, `mix`, or `def`.
- When `.docops/s.md` has `health_lock` set (via `dol state set --lock-health "red:reason"`), sub-workstream `va --result pass` updates the workstream health without overwriting global `health: red`.
- Performance claims need benchmark evidence.

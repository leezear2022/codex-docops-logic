---
name: docops-ch
description: Log a compact DocOps Logic change event (or atomic change+validation record) with optional workstream isolation.
---

# ch

Use after code, plan, schema, docs, or workflow changes. When validation has already run in the same turn, prefer `dol record` to log both `ch` and `va` atomically.

Read:
- .docops/s.md
- .docops/workstreams/*.json
- .docops/ev.jsonl

Write:
- .docops/ev.jsonl
- .docops/s.md
- optional .docops/workstreams/<ws>.json

Prefer:
- On Windows, prefer `& "<plugin-root>\scripts\dol.ps1" ...`; use `dol.cmd` from Command Prompt.
- On Linux/macOS, use `python "<plugin-root>/scripts/dol.py" ...`.

```bash
python "<plugin-root>/scripts/dol.py" ch add --stage s03 --pr 128 --slug simd-intrin-rewrite --ws dsp-opt --ver v14
python "<plugin-root>/scripts/dol.py" record --stage s03 --slug simd-intrin-rewrite --result pass --ws dsp-opt --ver v14 --cmd "pytest -q"
```

Rules:
- Every `ch` claim requires a subsequent `va` (`pass` or `def`) in the same workstream (`R001`).
- Passing `--ws <name>` updates `.docops/workstreams/<name>.json` without clobbering unrelated workstreams.
- Use short slugs.

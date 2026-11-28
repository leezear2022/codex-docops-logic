---
name: docops-init
description: Initialize DocOps Logic state for a topic with low-token .docops files and short AGENTS guidance.
---

# init

Use when starting DocOps Logic for a repo or new topic.

Read:
- AGENTS.md if present

Write:
- .docops/s.md
- .docops/k.jsonl
- .docops/c.yaml
- .docops/p.yaml
- .docops/projection.yaml
- .docops/ev.jsonl
- AGENTS.md only if missing or safely appendable

Prefer:
- On Windows, prefer `& "<plugin-root>\scripts\dol.ps1" ...`; use `dol.cmd` from Command Prompt.
- On Linux/macOS, use `"<plugin-root>/scripts/dol" ...` (or `python3 "<plugin-root>/scripts/dol.py" ...`). Pass `-C <repo>` when invoking outside the target repository.

```bash
"<plugin-root>/scripts/dol" init <topic>
"<plugin-root>/scripts/dol" brief --max-tokens 1500
"<plugin-root>/scripts/dol" lint --soft
```

Rules:
- Keep startup context within `.docops/projection.yaml` budgets via `dol brief` (injecting `.docops/s.md`, `.docops/c.yaml`, and accepted `st=="acc"` cards in `.docops/k.jsonl`).
- Do not create long docs unless explicitly enabled.

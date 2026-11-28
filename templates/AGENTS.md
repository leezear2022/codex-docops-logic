# AGENTS.md

Use DocOps Logic for long work.

Read first:
- run `dol brief` (or read `.docops/s.md`, `.docops/c.yaml`, and accepted `st=="acc"` cards in `.docops/k.jsonl`)
- docs/current/status.md and next_steps.md only after the compact control plane
- topic and archived evidence only when required

Rules:
- keep README static
- update s.md (or `dol ws set <ws>`) after work
- log ch + va (or `dol record`) for code/plan changes
- write each small plan and small changelog as a standalone doc
- claim fix only with va
- use short tokens; keep knowledge card values concise (`<= 280` chars)
- keep managed current docs within .docops/projection.yaml budgets
- run `dol compact --dry-run` before `dol compact --apply`

Before handoff:
- dol hf upd
- dol lint --soft

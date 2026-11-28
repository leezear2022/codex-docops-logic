# DocOps Logic

DocOps Logic (v0.4 / V2) is a low-token workflow plugin for **Codex**, **Kimi Code**, and **Antigravity** across long, multi-stage, multi-agent engineering projects. It keeps state, parallel workstreams, version locks, evidence, handoffs, and reusable knowledge in compact, deterministic, lock-protected files instead of repeatedly loading bloated planning logs.

## What it creates

Running `init` in a target repository creates:

```text
.docops/
├── s.md               # compact global state (topic, stage, health, health_lock, blocker, next)
├── workstreams/       # optional per-workstream isolated state (<ws>.json)
├── c.yaml             # deterministic symbolic rules (R001-R012+)
├── k.jsonl            # append-only knowledge cards (cand / acc / ret)
├── ev.jsonl           # append-only semantic workflow events (O(1) tail/.ev_seq indexed)
├── p.yaml             # compact user preferences
└── projection.yaml    # read order, SessionStart token budget, telemetry & versioning config
```

It also creates or safely appends a short DocOps section to `AGENTS.md`.

## V2 Architecture Highlights

- **Lock-Protected & Atomic Writes**: Mutating `.docops/` files (`ev.jsonl`, `k.jsonl`, `s.md`, `handoff.md`, `workstreams/*.json`) uses cross-platform `O_CREAT | O_EXCL` lockfiles and `tempfile + fsync + os.replace` atomic rewrites—preventing NUL-byte interleaving or duplicate event IDs under multi-agent concurrency.
- **`O(1)` Event Appends & Zero-Noise Default**: `append_event` uses `.docops/.ev_seq` + 64 KB tail scan (`ev000001`..`ev100000+` in `< 5 ms` even on 70k-line logs). `PostToolUse` defaults to a zero-write no-op (`telemetry.tool_trace: false`); when opted in, tool traces go to bounded `.docops/tool_trace.jsonl` instead of polluting `ev.jsonl`.
- **Hard-Budgeted `SessionStart` & `dol brief` (`<= 1500` tokens)**: Startup context injects global state, active workstreams, blocking rules, `DOCOPS KB SUMMARY`, and **only accepted (`acc`) knowledge cards** within a strict token ceiling (`cand` cards are never auto-injected until promoted).
- **Parallel Workstream Isolation & Global `health_lock`**: `dol ws {set,list,show,close}` tracks concurrent threads independently; `dol state set --lock-health "red:reason"` prevents sub-module `va --result pass` runs from falsely turning global repository health green.
- **Single-Call Atomic `dol record`**: Records `ch` + `va` + state/workstream update + soft lint summary in one command.
- **Lossless Legacy Migration (`dol migrate`)**: Archives legacy `cmd` noise out of `ev.jsonl`, repairs historical `prom` stage collisions (`st -> card_st`) and duplicate event IDs (preserving `legacy_id`), and writes SHA-256 verified preimage backups under `.docops/archive/migrations/`.

## Requirements

- Codex, Kimi Code, or Antigravity (or standalone CLI usage via `dol brief` / `dol record`)
- Python 3.11 or newer (pure standard library; zero third-party packages)
- Windows, Linux, and macOS supported

On Windows, verify `python --version` resolves to Python 3.11+, or set `DOCOPS_PYTHON=C:\path\to\python.exe` for `scripts\dol.ps1` and `scripts\dol.cmd`. See [Windows setup and troubleshooting](docs/WINDOWS.md).

## Install as a Codex plugin

### Windows PowerShell

```powershell
New-Item -ItemType Directory -Force "$HOME\plugins", "$HOME\.agents\plugins"
git clone https://github.com/leezear2022/codex-docops-logic.git "$HOME\plugins\docops-logic"
```

### Linux / macOS

```bash
mkdir -p ~/plugins ~/.agents/plugins
git clone https://github.com/leezear2022/codex-docops-logic.git ~/plugins/docops-logic
```

Ensure `~/.agents/plugins/marketplace.json` includes `docops-logic`:

```json
{
  "name": "personal",
  "interface": {"displayName": "Personal"},
  "plugins": [
    {
      "name": "docops-logic",
      "source": {"source": "local", "path": "./plugins/docops-logic"},
      "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
      "category": "Coding"
    }
  ]
}
```

Then install and confirm discovery:

```bash
codex plugin add docops-logic@personal
codex plugin list
```

## Install as a Kimi Code plugin

```text
/plugins install C:\path\to\codex-docops-logic
/reload
```

## Five-minute workflow

### Shared atomic version governance across conversations

```bash
python /path/to/plugin/scripts/dol.py version request \
  --workstream mmcm --scope integer_divider_source \
  --purpose "Derive divider fields and validate the vendor differential" \
  --owner mmcm-thread --request-id mmcm-divider-001 \
  --acceptance "Predicted data bits match the normal vendor control"
python /path/to/plugin/scripts/dol.py version stale --days 7
python /path/to/plugin/scripts/dol.py version retire v58 --owner lead --reason "superseded by v91" --force-active
python /path/to/plugin/scripts/dol.py version list --limit 10
```

Custom registries and adapters can be configured in `.docops/projection.yaml` under `versioning:` (`registry`, `adapter`, `receipt_dir`, `stale_days`). Existing `.docops/experiment_versions.json` setups remain 100% compatible without a second counter.

### Daily workflow (`dol record`, `dol brief`, `dol ws`, `dol hf`)

Windows PowerShell:

```powershell
$DOL = "C:\path\to\codex-docops-logic\scripts\dol.ps1"
& $DOL init rpc-7004
& $DOL brief --max-tokens 1500
& $DOL ws set parser --st s01 --ver v1 --stat active --next "fix tokenizer"
& $DOL record --stage s01 --slug parser-fix --result pass --ws parser --ver v1 --cmd "pytest -q"
& $DOL hf upd --sync-current
& $DOL lint
```

Linux / macOS:

```bash
DOCOPS_PLUGIN=/path/to/codex-docops-logic
"$DOCOPS_PLUGIN/scripts/dol" init rpc-7004
"$DOCOPS_PLUGIN/scripts/dol" brief --max-tokens 1500
"$DOCOPS_PLUGIN/scripts/dol" record --stage s01 --slug parser-fix --result pass --cmd "pytest -q"
"$DOCOPS_PLUGIN/scripts/dol" hf upd --sync-current --note "parser verified"
"$DOCOPS_PLUGIN/scripts/dol" lint
```

All commands also accept `-C /path/to/repo` (or `--root /path/to/repo`) when invoked outside the target repository.

## Commands

| Command | Purpose |
| --- | --- |
| `init <topic>` | Initialize compact state in the current repository |
| `status` | Print current global `.docops/s.md` state |
| `brief` | Render hard-budgeted (`<= 1500` tokens) startup context on demand |
| `state set` | Update global state or lock/unlock global health (`--lock-health` / `--unlock-health`) |
| `ws set/list/show/close` | Manage isolated parallel workstreams in `.docops/workstreams/` |
| `st act sNN` | Activate a stage |
| `rm bump vNN` | Bump the roadmap and record history |
| `ch add` | Record a change claim (`--ws`, `--ver`, `--summary`) |
| `va add` | Record validation evidence or deferral (`--ws`, `--ver`, `--cmd`, `--evidence`) |
| `record` | Atomically record `ch` + `va` + state/workstream update + soft lint |
| `note` | Append a semantic note or correction event (`ty="note"`) |
| `kb add/list/prune` | Add (`<= 280` chars, deduped), filter, or append-only prune knowledge cards |
| `learn` | Suggest candidate cards from recent repeated failures/commands |
| `prom` | Promote (`cand -> acc|ret`) or retire (`acc -> ret`) cards append-only |
| `version ...` | Atomic shared experiment version allocation, `stale` audit, and `retire` |
| `hf upd [--sync-current]` | Refresh handoff summary and optionally sync managed `docs/current/` |
| `compact --dry-run/--apply` | Archive preimages and compact oversized current projections |
| `migrate --dry-run/--apply` | Archive legacy `cmd` noise and repair historical `ev.jsonl` anomalies |
| `doc new` | Create one standalone plan or changelog |
| `exchange ...` | Cross-agent delivery, audit, `--attach` artifacts, response, and closure protocol |
| `validate` | Validate state, schemas, and JSONL rows (including duplicate IDs & NUL checks) |
| `lint` | Evaluate deterministic rules `R001`–`R013` |
| `solve --stub` | Legacy CLI repair stub (kept for CLI compatibility) |

## Development

```powershell
python -m unittest discover -s tests -v
python -m compileall -q scripts hooks
python scripts/dol.py --help
```

## License

[MIT](LICENSE)

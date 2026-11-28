#!/usr/bin/env python3
"""DocOps Logic V2 CLI.

Python standard library only. Writes stay below the target repository root,
state/projection rewrites are lock-protected and atomic, and JSONL ledgers
remain append-only (with SHA-256 backed archival migrations).
"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import threading
import time
from typing import Any


DOCOPS = ".docops"
STATE_ORDER = [
    "tp",
    "rm",
    "st",
    "stat",
    "health",
    "health_lock",
    "pr",
    "last_ch",
    "last_va",
    "blk",
    "next",
    "updated",
]
CARD_TYPES = {"R", "C", "L", "X", "D", "E", "S", "P", "A", "Q"}
VA_RESULTS = {"pass", "fail", "mix", "def"}
SOLVE_MODES = {"check", "repair", "plan", "conflict"}
DOC_KINDS = {"plan", "changelog"}
EVENT_TYPES = {
    "init",
    "tp",
    "rm",
    "st",
    "pr",
    "ss",
    "ch",
    "va",
    "rk",
    "dc",
    "hf",
    "ls",
    "kb",
    "learn",
    "prom",
    "cmd",
    "doc",
    "compact",
    "note",
}
STATE_STATUSES = {"active", "blocked", "done", "paused"}
HEALTH_STATUSES = {"green", "yellow", "red"}
CARD_STATUSES = {"cand", "acc", "ret", "blk", "pass", "fail", "mix", "def"}
STAGE_RE = re.compile(r"^s[0-9]{2}$")
ROADMAP_RE = re.compile(r"^v[0-9]{2}$")
EVENT_ID_RE = re.compile(r"^ev[0-9]{6,}$")
EVENT_ID_SCAN_RE = re.compile(rb'"id"\s*:\s*"ev([0-9]+)"')
CARD_ID_RE = re.compile(r"^[RCLXDESPAQ][0-9]{3,}$")
WORKSTREAM_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
GENERIC_TOOL_CMDS = {
    "apply_patch",
    "command",
    "edit",
    "exec_command",
    "read",
    "tool",
    "write",
    "write_stdin",
}
BARE_TOOL_SIG_RE = re.compile(r"^[A-Za-z0-9_.-]+:[A-Za-z0-9_.+-]+$")

_TLS = threading.local()


def _caller_cwd() -> Path:
    saved = getattr(_TLS, "caller_cwd", None)
    return saved if isinstance(saved, Path) else Path.cwd().resolve()


def _is_learnable_command(cmd: str) -> bool:
    s = cmd.strip()
    if not s or s.casefold() in GENERIC_TOOL_CMDS:
        return False
    if BARE_TOOL_SIG_RE.fullmatch(s):
        return False
    return True


def _held_locks() -> set[Path]:
    held = getattr(_TLS, "held_locks", None)
    if held is None:
        held = set()
        _TLS.held_locks = held
    return held


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def plugin_root() -> Path:
    return Path(__file__).resolve().parents[1]


def repo_root() -> Path:
    return Path.cwd().resolve()


def docops_dir(root: Path | None = None) -> Path:
    return (root or repo_root()) / DOCOPS


def compact_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def print_json(data: Any) -> None:
    print(compact_json(data))


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _fsync_parent(path: Path) -> None:
    if os.name != "posix":
        return
    try:
        fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _replace_atomic(src: Path, dst: Path) -> None:
    if os.name != "nt":
        os.replace(src, dst)
        return
    for attempt in range(20):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.005 * (attempt + 1))


def write_bytes_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        _replace_atomic(tmp_path, path)
        _fsync_parent(path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def write_file_atomic(path: Path, text: str) -> None:
    write_bytes_atomic(path, text.encode("utf-8"))


def write_json_atomic(path: Path, obj: dict[str, Any]) -> None:
    write_file_atomic(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def write_text(path: Path, text: str) -> None:
    write_file_atomic(path, text)


def append_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())


def write_if_missing(path: Path, text: str) -> bool:
    if path.exists():
        return False
    write_file_atomic(path, text)
    return True


@contextmanager
def docops_lock(lock_path: Path, timeout: float = 15.0):
    """Cross-process exclusive lock using O_CREAT|O_EXCL. Never steals an existing lock."""
    resolved = lock_path.resolve()
    held = _held_locks()
    if resolved in held:
        yield
        return
    resolved.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    contended_errors: tuple[type[OSError], ...] = (
        (FileExistsError, PermissionError) if os.name == "nt" else (FileExistsError,)
    )
    open_mode = 0o666 if os.name == "nt" else 0o600
    while True:
        try:
            fd = os.open(resolved, os.O_CREAT | os.O_EXCL | os.O_WRONLY, open_mode)
            break
        except contended_errors as exc:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"docops lock timeout: {resolved}; existing owner was not removed") from exc
            time.sleep(min(0.02, max(0.001, deadline - time.monotonic())))
    held.add(resolved)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(f"pid={os.getpid()} ts={now_iso()}\n")
            stream.flush()
            os.fsync(stream.fileno())
        yield
    finally:
        held.discard(resolved)
        for attempt in range(6):
            try:
                resolved.unlink()
                break
            except FileNotFoundError:
                break
            except PermissionError:
                if os.name != "nt" or attempt == 5:
                    raise
                time.sleep(0.003 * (attempt + 1))


def _append_jsonl_unlocked(path: Path, obj: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (compact_json(obj) + "\n").encode("utf-8")
    mode = "r+b" if path.exists() else "w+b"
    with path.open(mode) as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        if size > 0:
            fh.seek(size - 1, os.SEEK_SET)
            if fh.read(1) != b"\n":
                fh.seek(0, os.SEEK_END)
                fh.write(b"\n")
            else:
                fh.seek(0, os.SEEK_END)
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())


def append_jsonl(path: Path, obj: dict[str, Any]) -> None:
    with docops_lock(path.with_suffix(path.suffix + ".lock")):
        _append_jsonl_unlocked(path, obj)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            rows.append(json.loads(line))
    return rows


def _tail_max_event_num(epath: Path) -> int:
    """Extract highest numeric event ID from tail of ev.jsonl in O(1) without full parse."""
    if not epath.is_file():
        return 0
    size = epath.stat().st_size
    if size == 0:
        return 0
    chunk_size = 65536
    offset = size
    with epath.open("rb") as fh:
        while offset > 0:
            read_len = min(chunk_size, offset)
            offset -= read_len
            fh.seek(offset, os.SEEK_SET)
            buf = fh.read(read_len)
            matches = EVENT_ID_SCAN_RE.findall(buf)
            if matches:
                return max(int(m) for m in matches)
    return 0


def _next_event_id_unlocked(root: Path) -> str:
    d = docops_dir(root)
    seq_path = d / ".ev_seq"
    epath = d / "ev.jsonl"
    seq_val = 0
    if seq_path.is_file():
        try:
            seq_val = int(seq_path.read_text(encoding="utf-8").strip())
        except ValueError:
            seq_val = 0
    tail_max = _tail_max_event_num(epath)
    nxt = max(seq_val, tail_max) + 1
    write_file_atomic(seq_path, f"{nxt}\n")
    return f"ev{nxt:06d}"


def event_path(root: Path | None = None) -> Path:
    return docops_dir(root) / "ev.jsonl"


def tool_trace_path(root: Path | None = None) -> Path:
    return docops_dir(root) / "tool_trace.jsonl"


def card_path(root: Path | None = None) -> Path:
    return docops_dir(root) / "k.jsonl"


def workstreams_dir(root: Path | None = None) -> Path:
    return docops_dir(root) / "workstreams"


def append_event(ty: str, root: Path | None = None, **fields: Any) -> dict[str, Any]:
    root_path = (root or repo_root()).resolve()
    d = docops_dir(root_path)
    d.mkdir(parents=True, exist_ok=True)
    with docops_lock(d / ".ev.lock"):
        ev_id = _next_event_id_unlocked(root_path)
        obj: dict[str, Any] = {
            "id": ev_id,
            "ts": now_iso(),
            "ty": ty,
        }
        obj.update({k: v for k, v in fields.items() if v is not None and v != ""})
        _append_jsonl_unlocked(event_path(root_path), obj)
        return obj


def append_tool_trace(root: Path | None = None, **fields: Any) -> dict[str, Any]:
    root_path = (root or repo_root()).resolve()
    d = docops_dir(root_path)
    d.mkdir(parents=True, exist_ok=True)
    values = parse_projection_scalars(root_path)
    max_lines = _positive_int(values.get("telemetry.tool_trace_max_lines"), 2000)
    max_bytes = _positive_int(values.get("telemetry.tool_trace_max_bytes"), 262144)
    tpath = tool_trace_path(root_path)
    obj: dict[str, Any] = {"ts": now_iso(), "ty": "cmd"}
    obj.update({k: v for k, v in fields.items() if v is not None and v != ""})
    with docops_lock(d / ".tool_trace.lock"):
        _append_jsonl_unlocked(tpath, obj)
        try:
            raw = tpath.read_bytes()
        except OSError:
            return obj
        lines = [ln for ln in raw.splitlines() if ln.strip()]
        if len(lines) > max_lines or len(raw) > max_bytes:
            keep = lines[-max(1, max_lines // 2):]
            while len(keep) > 1 and sum(len(x) + 1 for x in keep) > max_bytes:
                keep = keep[len(keep) // 2:]
            write_bytes_atomic(tpath, b"\n".join(keep) + b"\n")
    return obj


def read_state(root: Path | None = None) -> dict[str, str]:
    path = docops_dir(root) / "s.md"
    state: dict[str, str] = {}
    if not path.exists():
        return state
    for line in read_text(path).splitlines():
        if ":" not in line or line.startswith("#"):
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        if key:
            state[key] = value.strip()
    return state


def render_state(state: dict[str, str]) -> str:
    values = {
        "tp": state.get("tp", ""),
        "rm": state.get("rm", "v01"),
        "st": state.get("st", "s01"),
        "stat": state.get("stat", "active"),
        "health": state.get("health", "green"),
        "health_lock": state.get("health_lock", ""),
        "pr": state.get("pr", "[]"),
        "last_ch": state.get("last_ch", ""),
        "last_va": state.get("last_va", ""),
        "blk": state.get("blk", ""),
        "next": state.get("next", ""),
        "updated": state.get("updated", now_iso()),
    }
    lines = ["# s", ""]
    for key in STATE_ORDER:
        if key == "health_lock" and not values["health_lock"]:
            continue
        value = values.get(key, "")
        lines.append(f"{key}: {value}".rstrip())
    return "\n".join(lines) + "\n"


def write_state(state: dict[str, str], root: Path | None = None) -> None:
    root_path = (root or repo_root()).resolve()
    s_path = docops_dir(root_path) / "s.md"
    with docops_lock(docops_dir(root_path) / ".state.lock"):
        write_file_atomic(s_path, render_state(state))


def update_state(root: Path | None = None, **fields: Any) -> dict[str, str]:
    root_path = (root or repo_root()).resolve()
    with docops_lock(docops_dir(root_path) / ".state.lock"):
        state = read_state(root_path)
        for key, value in fields.items():
            if value is None:
                continue
            state[key] = str(value)
        state["updated"] = now_iso()
        write_file_atomic(docops_dir(root_path) / "s.md", render_state(state))
        return state


def workstream_arg(value: str) -> str:
    if not WORKSTREAM_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("workstream must match ^[a-z0-9][a-z0-9._-]{0,63}$")
    return value


def ws_file_path(ws: str, root: Path | None = None) -> Path:
    if not WORKSTREAM_RE.fullmatch(ws):
        raise ValueError(f"invalid workstream name: {ws}")
    base = workstreams_dir(root).resolve()
    target = (base / f"{ws}.json").resolve()
    if target.parent != base:
        raise ValueError(f"workstream escapes directory: {ws}")
    return target


def read_workstream(ws: str, root: Path | None = None) -> dict[str, str]:
    path = ws_file_path(ws, root)
    if not path.is_file():
        return {}
    data = json.loads(read_text(path))
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def list_workstreams(root: Path | None = None, *, stat: str | None = None) -> list[dict[str, str]]:
    base = workstreams_dir(root)
    if not base.is_dir():
        return []
    items: list[dict[str, str]] = []
    for path in sorted(base.glob("*.json")):
        try:
            data = json.loads(read_text(path))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        row = {str(k): str(v) for k, v in data.items()}
        row.setdefault("ws", path.stem)
        if stat and row.get("stat") != stat:
            continue
        items.append(row)
    return items


def update_workstream(ws: str, root: Path | None = None, **fields: Any) -> dict[str, str]:
    root_path = (root or repo_root()).resolve()
    path = ws_file_path(ws, root_path)
    with docops_lock(docops_dir(root_path) / ".ws.lock"):
        cur = read_workstream(ws, root_path)
        if not cur:
            st_global = read_state(root_path)
            cur = {
                "ws": ws,
                "stat": "active",
                "health": "green",
                "st": st_global.get("st", "s01"),
                "ver": "",
                "last_ch": "",
                "last_va": "",
                "blk": "",
                "next": "",
                "owner": "",
                "updated": now_iso(),
            }
        for k, v in fields.items():
            if v is None:
                continue
            cur[k] = str(v)
        cur["ws"] = ws
        cur["updated"] = now_iso()
        write_json_atomic(path, cur)
        return cur


def load_template(name: str) -> str:
    return read_text(plugin_root() / "templates" / name)


def render_template(name: str, **values: str) -> str:
    text = load_template(name)
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    return text


def default_cards() -> list[dict[str, Any]]:
    return [
        {"id": "R001", "ty": "R", "k": "fix.needs.va", "sc": "repo", "if": "claim.fix", "req": "va.pass|va.def", "sev": "b", "st": "acc"},
        {"id": "C001", "ty": "C", "k": "readme.static", "sc": "repo", "v": "README is nav only", "st": "acc"},
        {"id": "L001", "ty": "L", "k": "bench.noise", "sc": "repo", "if": "claim.perf", "req": "va.bench.runs>=3", "conf": 0.8, "st": "cand"},
        {"id": "X001", "ty": "X", "k": "unit.not.perf", "sc": "repo", "if": "claim.perf", "bad": "unit.only", "req": "bench", "st": "acc"},
        {"id": "D001", "ty": "D", "k": "fixture.fail", "sc": "repo", "seq": "env->fixture->parser", "st": "cand"},
        {"id": "P001", "ty": "P", "k": "token.mode", "sc": "user", "v": "short", "cost": "long_doc:+2", "st": "acc"},
        {"id": "C002", "ty": "C", "k": "doc.separate.microdocs", "sc": "repo", "v": "small plans and small changelogs require standalone docs", "st": "acc"},
    ]


def default_c_yaml() -> str:
    return """v: 1

rule:
  - id: R001
    if: claim.fix
    req: va.pass|va.def
    sev: b

  - id: R002
    if: claim.perf
    req: va.bench.runs>=3
    sev: b

  - id: R003
    if: rm.bump
    req: rm.hist
    sev: b

  - id: R004
    if: st.close
    req: va.final&ls
    sev: b

  - id: R005
    if: pause.days>1
    req: hf
    sev: w

  - id: R006
    if: fail.same>=2
    make: L.cand
    sev: s

  - id: R007
    if: cmd.same>=3
    make: S.cand
    sev: s

  - id: R008
    if: docs.current
    req: configured_line_and_token_budget
    sev: b

  - id: R009
    if: docops.ledger
    req: no_nul_or_duplicate_ids_or_corrupt_jsonl
    sev: b

  - id: R010
    if: state.projections
    req: consistent_health_and_fresh_handoff
    sev: w

  - id: R011
    if: version.open_days>7
    req: finish_or_retire_or_note
    sev: w

  - id: R012
    if: kb_or_current_dir_bloat
    req: prune_cand_and_bound_current_files
    sev: w

  - id: R013
    if: exchange.open_days>7
    req: audit_or_close_exchange_task
    sev: w
"""


def default_projection_yaml() -> str:
    return """v: 1
mode: managed_projection

layers:
  current:
    path: docs/current
  archive:
    path: docs/archive

read_order:
  - .docops/s.md
  - .docops/c.yaml
  - .docops/k.jsonl:acc
  - docs/current/status.md
  - docs/current/next_steps.md
  - relevant_topic
  - relevant_evidence_on_demand

retention:
  long_docs: false
  session_context_max_tokens: 1500
  current_status_max_lines: 120
  current_next_steps_max_lines: 120
  current_status_max_tokens: 1600
  current_next_steps_max_tokens: 1600
  current_max_files: 8
  current_other_max_lines: 120
  max_handoff_skew_hours: 24
  max_current_skew_days: 7
  auto_compact_current: false
  sync_current_on_hf: false

telemetry:
  tool_trace: false
  tool_trace_max_lines: 2000
"""


def default_p_yaml() -> str:
    return """u:
  lang: zh
  tok: low
  style: direct
  prefer:
    - tree
    - table
    - cp_ready
  avoid:
    - generic
    - long_readme
    - duplicate_docs
"""


def ensure_agents(root: Path) -> str:
    path = root / "AGENTS.md"
    if not path.exists():
        write_text(path, load_template("AGENTS.md"))
        return "created"
    text = read_text(path)
    if "DocOps Logic" in text or ".docops/s.md" in text:
        return "kept"
    section = """

## DocOps Logic

Read first:
- run `dol brief` (or `.docops/s.md`, `.docops/c.yaml`, and `.docops/k.jsonl` accepted `acc` cards)
- compact current docs, then relevant topics/evidence on demand

Before handoff:
- dol hf upd
- dol lint --soft
- dol compact --dry-run
"""
    append_text(path, section)
    return "appended"


def init_docops(topic: str, root: Path | None = None) -> dict[str, Any]:
    root = (root or repo_root()).resolve()
    d = docops_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    created: list[str] = []
    state = {
        "tp": topic,
        "rm": "v01",
        "st": "s01",
        "stat": "active",
        "health": "green",
        "health_lock": "",
        "pr": "[]",
        "last_ch": "",
        "last_va": "",
        "blk": "",
        "next": "",
        "updated": now_iso(),
    }
    if write_if_missing(d / "s.md", render_state(state)):
        created.append(".docops/s.md")
    if not (d / "k.jsonl").exists():
        with docops_lock(d / ".kb.lock"):
            if not (d / "k.jsonl").exists():
                for card in default_cards():
                    _append_jsonl_unlocked(d / "k.jsonl", card)
                created.append(".docops/k.jsonl")
    if write_if_missing(d / "c.yaml", default_c_yaml()):
        created.append(".docops/c.yaml")
    if write_if_missing(d / "p.yaml", default_p_yaml()):
        created.append(".docops/p.yaml")
    if write_if_missing(d / "projection.yaml", default_projection_yaml()):
        created.append(".docops/projection.yaml")
    if write_if_missing(d / "ev.jsonl", ""):
        created.append(".docops/ev.jsonl")
    agents = ensure_agents(root)
    event = append_event("init", root, tp=topic)
    return {"ok": True, "created": created, "agents": agents, "event": event["id"]}


def parse_rules(root: Path | None = None) -> dict[str, dict[str, str]]:
    path = docops_dir(root) / "c.yaml"
    rules: dict[str, dict[str, str]] = {}
    if not path.exists():
        return rules
    current: dict[str, str] | None = None
    for raw in read_text(path).splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("- id:"):
            rid = line.split(":", 1)[1].strip()
            current = {"id": rid}
            rules[rid] = current
            continue
        if current is not None and ":" in line:
            key, value = line.split(":", 1)
            current[key.strip()] = value.strip().strip('"').strip("'")
    return rules


def parse_projection_scalars(root: Path | None = None) -> dict[str, str]:
    """Parse the scalar subset of projection.yaml without adding a YAML dependency."""
    path = docops_dir(root) / "projection.yaml"
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    stack: list[tuple[int, str]] = []
    for raw in read_text(path).splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("-"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        while stack and stack[-1][0] >= indent:
            stack.pop()
        if ":" not in stripped:
            continue
        key, value = stripped.split(":", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        dotted = ".".join([item[1] for item in stack] + [key])
        if value:
            values[dotted] = value
        else:
            stack.append((indent, key))
    return values


def projection_read_order(root: Path | None = None) -> list[str]:
    path = docops_dir(root) / "projection.yaml"
    if not path.is_file():
        return []
    values: list[str] = []
    list_indent: int | None = None
    for raw in read_text(path).splitlines():
        stripped = raw.strip()
        indent = len(raw) - len(raw.lstrip(" "))
        if stripped == "read_order:":
            list_indent = indent
            continue
        if list_indent is None:
            continue
        if stripped and indent <= list_indent:
            break
        if stripped.startswith("-"):
            value = stripped[1:].strip().strip('"').strip("'")
            if value:
                values.append(value)
    return values


def projection_bool(root: Path | None, key: str, default: bool = False) -> bool:
    raw = parse_projection_scalars(root).get(key)
    if raw is None:
        return default
    return raw.casefold() in {"1", "true", "yes", "on"}


def safe_repo_path(root: Path, value: str) -> Path:
    raw = Path(value)
    if raw.is_absolute():
        raise ValueError(f"managed path must be relative to the repository: {value}")
    resolved = (root / raw).resolve()
    if resolved != root and root not in resolved.parents:
        raise ValueError(f"managed path escapes repository: {value}")
    return resolved


def estimated_tokens(text: str) -> int:
    """Return a deterministic dependency-free estimate for mixed CJK/ASCII text."""
    total = 0
    for token in re.findall(
        r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]|[A-Za-z0-9_]+|[^\sA-Za-z0-9_]",
        text,
    ):
        if len(token) == 1 and ord(token) >= 0x3400:
            total += 1
        elif token[0].isalnum() or token[0] == "_":
            total += max(1, math.ceil(len(token) / 4))
        else:
            total += 1
    return total


def document_metrics(text: str) -> dict[str, int]:
    return {
        "lines": len(text.splitlines()),
        "chars": len(text),
        "utf8_bytes": len(text.encode("utf-8")),
        "estimated_tokens": estimated_tokens(text),
    }


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest().upper()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().upper()


def _positive_int(value: str | None, default: int) -> int:
    if value is None:
        return default
    parsed = int(value)
    if parsed <= 0:
        raise ValueError("document budgets must be positive integers")
    return parsed


def _non_negative_int(value: str | None, default: int) -> int:
    if value is None:
        return default
    parsed = int(value)
    if parsed < 0:
        raise ValueError("budget must be a non-negative integer")
    return parsed


def compact_configuration(
    root: Path | None = None,
    *,
    status_path: str | None = None,
    next_path: str | None = None,
    archive_index: str | None = None,
    max_lines: int | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    root = (root or repo_root()).resolve()
    values = parse_projection_scalars(root)
    current_dir = values.get("layers.current.path", "docs/current")
    archive_dir = values.get("layers.archive.path", "docs/archive")
    status_value = status_path or f"{current_dir}/status.md"
    next_value = next_path or f"{current_dir}/next_steps.md"
    index_value = archive_index or f"{archive_dir}/current_history_index.md"
    shared_lines = max_lines
    shared_tokens = max_tokens
    targets = [
        {
            "kind": "status",
            "path": safe_repo_path(root, status_value),
            "max_lines": shared_lines or _positive_int(
                values.get("retention.current_status_max_lines"), 120
            ),
            "max_tokens": shared_tokens or _positive_int(
                values.get("retention.current_status_max_tokens"), 1600
            ),
        },
        {
            "kind": "next_steps",
            "path": safe_repo_path(root, next_value),
            "max_lines": shared_lines or _positive_int(
                values.get("retention.current_next_steps_max_lines"), 120
            ),
            "max_tokens": shared_tokens or _positive_int(
                values.get("retention.current_next_steps_max_tokens"), 1600
            ),
        },
    ]
    return {
        "root": root,
        "current_dir": safe_repo_path(root, current_dir),
        "current_max_files": _non_negative_int(values.get("retention.current_max_files"), 8),
        "current_other_max_lines": _non_negative_int(values.get("retention.current_other_max_lines"), 120),
        "archive_dir": safe_repo_path(root, archive_dir),
        "archive_index": safe_repo_path(root, index_value),
        "manifest": docops_dir(root) / "compact.jsonl",
        "targets": targets,
    }


def _markdown_value(value: str) -> str:
    return value.replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _relative_link(source: Path, target: Path) -> str:
    return Path(os.path.relpath(target, source.parent)).as_posix()


def render_compact_current(kind: str, state: dict[str, str], archive_link: str | None = None, root: Path | None = None) -> str:
    updated = now_iso()
    topic = _markdown_value(state.get("tp", ""))
    next_action = state.get("next", "").strip() or "No next action recorded in `.docops/s.md`."
    blocker = state.get("blk", "").strip() or "None recorded."
    ws_rows = list_workstreams(root, stat="active") if root is not None else []
    ws_block = ""
    if ws_rows:
        ws_lines = [
            "",
            "## Active workstreams",
            "",
            "| Workstream | Stage | Version | Health | Next |",
            "|---|---|---|---|---|",
        ]
        for row in ws_rows:
            ws_lines.append(
                f"| `{_markdown_value(row.get('ws', ''))}` | `{_markdown_value(row.get('st', ''))}` | "
                f"`{_markdown_value(row.get('ver', '-'))}` | `{_markdown_value(row.get('health', ''))}` | "
                f"{_markdown_value(row.get('next', '')[:120])} |"
            )
        ws_block = "\n".join(ws_lines) + "\n"

    if kind == "status":
        title = "Current Status"
        purpose = "Expose the compact machine-backed handoff state without repeating run history."
        conclusion = "\n".join([
            "| Field | Value |",
            "|---|---|",
            f"| topic | `{topic}` |",
            f"| roadmap / stage | `{_markdown_value(state.get('rm', ''))}` / `{_markdown_value(state.get('st', ''))}` |",
            f"| status / health | `{_markdown_value(state.get('stat', ''))}` / `{_markdown_value(state.get('health', ''))}` |",
            f"| last change / validation | `{_markdown_value(state.get('last_ch', ''))}` / `{_markdown_value(state.get('last_va', ''))}` |",
            f"| blocker | {_markdown_value(blocker)} |",
        ])
    else:
        title = "Next Steps"
        purpose = "Expose only the immediate machine-backed action and blocker."
        conclusion = (
            f"Current topic is `{topic}`. Historical execution details are archived and indexed."
        )
    archive_bullet = (
        f"- Exact archived preimage: [{archive_link}]({archive_link})\n"
        if archive_link
        else "- Projected directly from `.docops/s.md`.\n"
    )
    return (
        f"# {title}\n\n"
        f"Last updated: {updated}\n\n"
        "<!-- docops-managed-current:v1 -->\n\n"
        "## Purpose\n\n"
        f"{purpose}\n\n"
        "## Current conclusion\n\n"
        f"{conclusion}\n"
        f"{ws_block}\n"
        "## Evidence\n\n"
        "- Machine state: `.docops/s.md`\n"
        f"{archive_bullet}"
        "- Historical details remain in immutable evidence documents linked by the archive index.\n\n"
        "## Next action\n\n"
        f"{next_action}\n"
    )


def _render_compact_index(rows: list[dict[str, Any]], index_path: Path, root: Path) -> str:
    lines = [
        "# Current Projection History",
        "",
        "<!-- docops-compact-index:v1 -->",
        "",
        "Exact preimages archived by `dol compact`. Current projections may change; snapshots do not.",
        "",
        "| ID | Archived at | Source | Before | Snapshot | SHA256 |",
        "|---|---|---|---:|---|---|",
    ]
    for row in rows:
        snapshot_path = root / str(row["snapshot"])
        link = _relative_link(index_path, snapshot_path.resolve())
        before = row.get("before", {})
        lines.append(
            f"| {row['id']} | {row['ts']} | `{row['source']}` | "
            f"{before.get('lines', '')} lines / {before.get('estimated_tokens', '')} tokens | "
            f"[{snapshot_path.name}]({link}) | `{row['sha256']}` |"
        )
    lines.extend(["", "Open only the snapshot needed for the current question.", ""])
    return "\n".join(lines)


def _clip_state_field(key: str, val: str, limit: int = 320) -> str:
    if key == "pr" and len(val) > 120:
        stripped = val.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            items = [x.strip() for x in stripped[1:-1].split(",") if x.strip()]
            if len(items) > 8:
                head = ", ".join(items[:3])
                tail = ", ".join(items[-3:])
                return f"[{head}, ..., {tail}](count={len(items)}; see .docops/s.md)"
        return val[:120] + "...(see .docops/s.md)"
    if len(val) > limit:
        return val[:limit] + "...(see .docops/s.md)"
    return val


def deduplicated_cards_ordered(root: Path | None = None) -> list[dict[str, Any]]:
    rows = read_jsonl(card_path(root))
    latest: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for card in rows:
        card_id = str(card.get("id", ""))
        if not card_id:
            continue
        if card_id in order:
            order.remove(card_id)
        order.append(card_id)
        latest[card_id] = card
    return [latest[cid] for cid in order]


def render_session_context(
    root: Path | None = None,
    *,
    max_tokens: int | None = None,
    workstream: str | None = None,
    include_cand: bool = False,
    card_limit: int = 50,
) -> str:
    """Render token-budgeted startup context injecting accepted (`acc`) cards by default."""
    root = (root or repo_root()).resolve()
    values = parse_projection_scalars(root)
    budget = max_tokens if max_tokens is not None else _positive_int(
        values.get("retention.session_context_max_tokens"), 1500
    )

    state = read_state(root)
    state_parts = [
        f"{key}={_clip_state_field(key, state[key])}"
        for key in STATE_ORDER
        if state.get(key)
    ]
    state_lines = ["DOCOPS STATE", " ".join(state_parts)]

    ws_rows = list_workstreams(root)
    if workstream:
        ws_cur = read_workstream(workstream, root)
        if ws_cur:
            ws_summary = " ".join(
                f"{k}={_clip_state_field(k, ws_cur[k], 200)}"
                for k in ("ws", "stat", "health", "st", "ver", "last_ch", "last_va", "blk", "next")
                if ws_cur.get(k)
            )
            state_lines.append(f"WS_FOCUS {ws_summary}")
    elif ws_rows:
        active_ws = [w for w in ws_rows if w.get("stat") in {"active", "blocked"}]
        if active_ws:
            compact_ws = " ".join(
                f"{w.get('ws')}({w.get('ver') or w.get('st') or '-'},{w.get('health', 'green')})"
                for w in active_ws[:8]
            )
            state_lines.append(f"WS_ACTIVE {compact_ws}")

    parsed_rules = parse_rules(root)
    blocking_rules: list[str] = []
    other_rules: list[str] = []
    for rule_id, rule in parsed_rules.items():
        if str(rule.get("disabled", "")).casefold() in {"1", "true", "yes"}:
            continue
        fields = [f"if={rule.get('if', '')}"]
        if rule.get("req"):
            fields.append(f"req={rule['req']}")
        if rule.get("make"):
            fields.append(f"make={rule['make']}")
        sev = rule.get("sev", "")
        fields.append(f"sev={sev}")
        rendered_rule = f"{rule_id} " + " ".join(fields)
        if sev == "b":
            blocking_rules.append(rendered_rule)
        else:
            other_rules.append(rendered_rule)

    all_rule_candidates = blocking_rules + other_rules
    rule_token_cap = max(80, int(budget * 0.38))
    selected_rules: list[str] = []
    used_rule_tokens = 0
    for rline in all_rule_candidates:
        rtok = estimated_tokens(rline)
        if selected_rules and used_rule_tokens + rtok > rule_token_cap:
            break
        selected_rules.append(rline)
        used_rule_tokens += rtok
    if len(selected_rules) < len(all_rule_candidates):
        selected_rules.append(
            f"rules_shown={len(selected_rules)} rules_total={len(all_rule_candidates)} (see .docops/c.yaml)"
        )

    ordered_cards = deduplicated_cards_ordered(root)
    non_ret = [c for c in ordered_cards if c.get("st") != "ret"]
    acc_cards = [c for c in non_ret if c.get("st") == "acc"]
    cand_cards = [c for c in non_ret if c.get("st") == "cand"]

    eligible = list(acc_cards)
    if include_cand:
        eligible.extend(cand_cards)
    if workstream:
        eligible.sort(key=lambda c: 1 if c.get("ws") == workstream else 0)

    context_fields = (
        "id", "ty", "k", "sc", "ws", "if", "req", "make", "sev", "st", "v",
        "bad", "seq", "conf", "cost",
    )
    eligible_tail = list(reversed(eligible[-card_limit:]))

    base_lines = [*state_lines, "DOCOPS RULES", *selected_rules, "DOCOPS KB (ACC)"]
    selected_card_lines: list[str] = []
    acc_shown = 0
    cand_shown = 0

    for card in eligible_tail:
        card_obj = {key: card[key] for key in context_fields if key in card}
        if isinstance(card_obj.get("v"), str) and len(card_obj["v"]) > 200:
            cid_ref = card_obj.get("id", "card")
            card_obj["v"] = card_obj["v"][:200] + f"...(see .docops/k.jsonl#{cid_ref})"
        cline = compact_json(card_obj)
        next_acc = acc_shown + (1 if card.get("st") == "acc" else 0)
        next_cand = cand_shown + (1 if card.get("st") == "cand" else 0)
        summary_line = (
            f"acc_shown={next_acc} acc_total={len(acc_cards)} "
            f"cand_omitted={max(0, len(cand_cards) - next_cand)} (run 'dol kb list --st cand')"
        )
        probe = "\n".join([*base_lines, *reversed(selected_card_lines), cline, "DOCOPS KB SUMMARY", summary_line])
        if estimated_tokens(probe) > budget:
            continue
        selected_card_lines.append(cline)
        acc_shown = next_acc
        cand_shown = next_cand

    selected_card_lines.reverse()
    summary_footer = (
        f"acc_shown={acc_shown} acc_total={len(acc_cards)} "
        f"cand_omitted={max(0, len(cand_cards) - cand_shown)} (run 'dol kb list --st cand')"
    )
    out_lines = [*base_lines, *selected_card_lines, "DOCOPS KB SUMMARY", summary_footer]
    rendered = "\n".join(out_lines)

    # Strict budget guard even when rules/state alone approach tiny custom max_tokens
    while estimated_tokens(rendered) > budget and len(selected_rules) > 1:
        selected_rules.pop(-2 if selected_rules[-1].startswith("rules_shown=") else -1)
        out_lines = [*state_lines, "DOCOPS RULES", *selected_rules, "DOCOPS KB (ACC)", *selected_card_lines, "DOCOPS KB SUMMARY", summary_footer]
        rendered = "\n".join(out_lines)
    if estimated_tokens(rendered) > budget:
        # Final character-level hard cap for tiny budgets
        words = rendered.splitlines()
        trimmed: list[str] = []
        for w in words:
            cand_txt = "\n".join([*trimmed, w])
            if estimated_tokens(cand_txt) <= budget:
                trimmed.append(w)
            else:
                break
        rendered = "\n".join(trimmed) if trimmed else rendered[: max(32, budget * 2)]
    return rendered


def current_directory_issues(root: Path | None = None) -> list[dict[str, Any]]:
    config = compact_configuration(root)
    root_path = Path(config["root"])
    cur_dir = Path(config["current_dir"])
    if not cur_dir.is_dir():
        return []
    managed_paths = {Path(t["path"]).resolve() for t in config["targets"]}
    md_files = sorted(cur_dir.glob("*.md"))
    issues: list[dict[str, Any]] = []

    max_files = int(config["current_max_files"])
    if max_files > 0 and len(md_files) > max_files:
        ranked = sorted(
            ((p, len(read_text(p).splitlines())) for p in md_files),
            key=lambda item: item[1],
            reverse=True,
        )
        top_desc = ", ".join(f"{p.name}({ln}L)" for p, ln in ranked[:5])
        issues.append({
            "kind": "file_count",
            "miss": "docs.current.file_count",
            "path": str(cur_dir.relative_to(root_path)).replace("\\", "/"),
            "count": len(md_files),
            "max_files": max_files,
            "why": f"{cur_dir.relative_to(root_path)} has {len(md_files)} markdown files (limit {max_files}): {top_desc}",
            "fix": "move topic/experiment docs out of docs/current/ into docs/topics/, docs/experiments/, or docs/archive/",
        })

    other_max_lines = int(config["current_other_max_lines"])
    if other_max_lines > 0:
        for md in md_files:
            if md.resolve() in managed_paths:
                continue
            metrics = document_metrics(read_text(md))
            if metrics["lines"] > other_max_lines:
                rel = str(md.relative_to(root_path)).replace("\\", "/")
                issues.append({
                    "kind": "other_budget",
                    "miss": "docs.current.other_budget",
                    "path": rel,
                    "metrics": metrics,
                    "max_lines": other_max_lines,
                    "why": f"{rel} has {metrics['lines']} lines (unmanaged current doc limit {other_max_lines})",
                    "fix": f"relocate {rel} to docs/topics/, docs/experiments/, or docs/archive/",
                })
    return issues


def compact_budget_issues(root: Path | None = None, *, include_directory: bool = False) -> list[dict[str, Any]]:
    config = compact_configuration(root)
    issues: list[dict[str, Any]] = []
    root_path = Path(config["root"])
    for target in config["targets"]:
        path = Path(target["path"])
        if not path.is_file():
            continue
        metrics = document_metrics(read_text(path))
        over = metrics["lines"] > int(target["max_lines"]) or metrics["estimated_tokens"] > int(target["max_tokens"])
        if over:
            issues.append({
                "kind": str(target["kind"]),
                "miss": "docs.current.budget",
                "path": str(path.relative_to(root_path)).replace("\\", "/"),
                "metrics": metrics,
                "max_lines": int(target["max_lines"]),
                "max_tokens": int(target["max_tokens"]),
            })
    if include_directory:
        issues.extend(current_directory_issues(root_path))
    return issues


def run_compact(
    root: Path | None = None,
    *,
    apply: bool = False,
    force: bool = False,
    status_path: str | None = None,
    next_path: str | None = None,
    archive_index: str | None = None,
    max_lines: int | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    config = compact_configuration(
        root,
        status_path=status_path,
        next_path=next_path,
        archive_index=archive_index,
        max_lines=max_lines,
        max_tokens=max_tokens,
    )
    root_path = Path(config["root"])
    state = read_state(root_path)
    if not state:
        raise FileNotFoundError(docops_dir(root_path) / "s.md")
    existing_rows = read_jsonl(Path(config["manifest"]))
    pending: list[dict[str, Any]] = []
    reports: list[dict[str, Any]] = []
    for target in config["targets"]:
        path = Path(target["path"])
        if not path.is_file():
            reports.append({"path": str(path.relative_to(root_path)), "status": "missing"})
            continue
        original_bytes = path.read_bytes()
        original = original_bytes.decode("utf-8")
        before = document_metrics(original)
        needs = force or before["lines"] > int(target["max_lines"]) or before["estimated_tokens"] > int(target["max_tokens"])
        if not needs:
            reports.append({
                "path": str(path.relative_to(root_path)),
                "status": "within_budget",
                "before": before,
                "budget": {"max_lines": target["max_lines"], "max_tokens": target["max_tokens"]},
            })
            continue
        digest = sha256_bytes(original_bytes)
        snapshot = Path(config["archive_dir"]) / "current-snapshots" / f"{path.stem}.{digest[:12]}.md"
        archive_link = _relative_link(path, snapshot)
        compacted = render_compact_current(str(target["kind"]), state, archive_link, root=root_path)
        after = document_metrics(compacted)
        if after["lines"] > int(target["max_lines"]) or after["estimated_tokens"] > int(target["max_tokens"]):
            raise ValueError(f"generated compact projection exceeds configured budget: {path}")
        row = {
            "id": f"cmp{len(existing_rows) + len(pending) + 1:06d}",
            "ts": now_iso(),
            "source": str(path.relative_to(root_path)).replace("\\", "/"),
            "snapshot": str(snapshot.relative_to(root_path)).replace("\\", "/"),
            "sha256": digest,
            "before": before,
            "after": after,
        }
        pending.append({"row": row, "path": path, "snapshot": snapshot, "original_bytes": original_bytes, "compacted": compacted})
        reports.append({
            "path": row["source"],
            "status": "would_compact" if not apply else "compacted",
            "snapshot": row["snapshot"],
            "before": before,
            "after": after,
            "estimated_token_reduction": before["estimated_tokens"] - after["estimated_tokens"],
        })
    dir_warnings = current_directory_issues(root_path)
    if apply and pending:
        with docops_lock(docops_dir(root_path) / ".compact.lock"):
            index_path = Path(config["archive_index"])
            if index_path.exists() and "<!-- docops-compact-index:v1 -->" not in read_text(index_path):
                raise ValueError(f"refusing to overwrite unmanaged archive index: {index_path}")
            for item in pending:
                snapshot = Path(item["snapshot"])
                if snapshot.exists() and sha256_bytes(snapshot.read_bytes()) != item["row"]["sha256"]:
                    raise ValueError(f"snapshot hash collision: {snapshot}")
            for item in pending:
                snapshot = Path(item["snapshot"])
                if not snapshot.exists():
                    write_bytes_atomic(snapshot, bytes(item["original_bytes"]))
                write_file_atomic(Path(item["path"]), str(item["compacted"]))
                append_jsonl(Path(config["manifest"]), dict(item["row"]))
            all_rows = existing_rows + [dict(item["row"]) for item in pending]
            write_file_atomic(index_path, _render_compact_index(all_rows, index_path, root_path))
            event = append_event(
                "compact",
                root_path,
                action="apply",
                path=str(index_path.relative_to(root_path)).replace("\\", "/"),
                summary=f"{len(pending)} current projections compacted",
            )
            event_id: str | None = str(event["id"])
    else:
        event_id = None
    before_tokens = sum(int(report.get("before", {}).get("estimated_tokens", 0)) for report in reports)
    after_tokens = sum(int(report.get("after", report.get("before", {})).get("estimated_tokens", 0)) for report in reports)
    out: dict[str, Any] = {
        "ok": True,
        "mode": "apply" if apply else "dry-run",
        "changed": len(pending) if apply else 0,
        "needs_compaction": len(pending),
        "targets": reports,
        "estimated_tokens_before": before_tokens,
        "estimated_tokens_after": after_tokens,
        "estimated_token_reduction": before_tokens - after_tokens,
        "event": event_id,
    }
    if dir_warnings:
        out["directory_warnings"] = dir_warnings
    return out


def cmd_compact(args: argparse.Namespace) -> int:
    result = run_compact(
        apply=bool(args.apply),
        force=bool(args.force),
        status_path=args.status_path,
        next_path=args.next_path,
        archive_index=args.archive_index,
        max_lines=args.max_lines,
        max_tokens=args.max_tokens,
    )
    print_json(result)
    return 0


def long_docs_enabled(root: Path | None = None) -> bool:
    if os.environ.get("DOCOPS_LONG_DOCS") in {"1", "true", "yes"}:
        return True
    path = docops_dir(root) / "p.yaml"
    if not path.exists():
        return False
    for line in read_text(path).splitlines():
        if line.strip().lower() == "long_docs: true":
            return True
    return False


def slugify(value: str) -> str:
    value = value.strip().lower()
    value = re.sub(r"[^\w]+", "-", value, flags=re.UNICODE).replace("_", "-")
    return value.strip("-") or "item"


def current_topic(root: Path | None = None) -> str:
    return read_state(root).get("tp", "topic") or "topic"


def maybe_write_long_doc(kind: str, event: dict[str, Any], root: Path | None = None) -> str | None:
    if not long_docs_enabled(root):
        return None
    root = root or repo_root()
    topic = slugify(current_topic(root))
    mapping = {
        "ch": ("execution/changes", "change.md"),
        "va": ("evidence/validation", "validation.md"),
        "st": ("control/stages", "stage.md"),
        "rm": ("control/roadmap/versions", "roadmap.md"),
    }
    if kind not in mapping:
        return None
    subdir, template = mapping[kind]
    name = event.get("slug") or event.get("st") or event.get("rm") or event["id"]
    path = root / "docs" / "workstreams" / topic / subdir / f"{slugify(str(name))}.md"
    text = render_template(
        template,
        id=str(event["id"]),
        topic=current_topic(root),
        stage=str(event.get("st", "")),
        roadmap=str(event.get("rm", "")),
        result=str(event.get("result", "")),
        slug=str(event.get("slug", "")),
        updated=now_iso(),
    )
    write_if_missing(path, text)
    return str(path.relative_to(root))


def upper_slug(value: str) -> str:
    slug = slugify(value)
    return slug.replace("-", "_").upper()


def doc_filename(topic: str, slug: str, kind: str, doc_date: str) -> str:
    suffix = "PLAN" if kind == "plan" else "CHANGELOG"
    topic_slug = slugify(topic)
    item_slug = slugify(slug)
    if item_slug == topic_slug:
        item_slug = ""
    elif item_slug.startswith(topic_slug + "-"):
        item_slug = item_slug[len(topic_slug) + 1:]
    kind_slug = slugify(kind)
    if item_slug == kind_slug:
        item_slug = ""
    elif item_slug.endswith("-" + kind_slug):
        item_slug = item_slug[: -(len(kind_slug) + 1)]
    parts = [upper_slug(topic_slug)]
    if item_slug:
        parts.append(upper_slug(item_slug))
    parts.extend([suffix, doc_date.replace("-", "_")])
    return "_".join(parts) + ".md"


def stage_arg(value: str) -> str:
    if not STAGE_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("stage must match sNN (for example s03)")
    return value


def roadmap_arg(value: str) -> str:
    if not ROADMAP_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("roadmap must match vNN (for example v02)")
    return value


def date_arg(value: str) -> str:
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise argparse.ArgumentTypeError("date must be a real YYYY-MM-DD date") from exc
    return value


def positive_int_arg(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def cmd_doc_new(args: argparse.Namespace) -> int:
    root = repo_root()
    topic = args.topic or current_topic(root)
    doc_date = args.date or now_iso()[:10]
    title = args.title or f"{topic} {args.slug} {args.kind}"
    directory = root / args.dir if args.dir else root / "docs" / "planning" / slugify(topic)
    path = directory / doc_filename(topic, args.slug, args.kind, doc_date)
    if path.exists() and not args.force:
        print_json({
            "ok": False,
            "miss": ["path.exists"],
            "path": str(path.relative_to(root)),
            "fix": ["use --force or a new --slug"],
        })
        return 1

    template = "small-plan.md" if args.kind == "plan" else "small-changelog.md"
    text = render_template(
        template,
        title=title,
        topic=topic,
        slug=args.slug,
        stage=args.stage or read_state(root).get("st", ""),
        status=args.status,
        updated=now_iso(),
    )
    write_text(path, text)
    event = append_event(
        "doc",
        root,
        kind=args.kind,
        topic=slugify(topic),
        slug=slugify(args.slug),
        path=str(path.relative_to(root)),
    )
    print_json({
        "ok": True,
        "doc": str(path.relative_to(root)),
        "kind": args.kind,
        "event": event["id"],
    })
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    state = read_state()
    if not state:
        print_json({"ok": False, "miss": [".docops/s.md"], "fix": ["dol init <topic>"]})
        return 1
    print(render_state(state).strip())
    return 0


def _read_jsonl_tolerant(path: Path, rel_label: str, issue_fn) -> list[dict[str, Any]]:
    if not path.exists():
        issue_fn(rel_label, f"missing file: {rel_label}")
        return []
    try:
        raw = path.read_bytes()
    except OSError as exc:
        issue_fn(rel_label, str(exc))
        return []
    if b"\x00" in raw:
        issue_fn(rel_label, f"contains NUL bytes at offset {raw.index(0)}")
        raw = raw.replace(b"\x00", b"")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        issue_fn(rel_label, f"invalid UTF-8: {exc}")
        text = raw.decode("utf-8", errors="replace")
    rows: list[dict[str, Any]] = []
    for idx, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            issue_fn(rel_label, f"line {idx}: {exc}")
            continue
        if not isinstance(parsed, dict):
            issue_fn(f"{rel_label}:{idx}", "row must be a JSON object")
            continue
        rows.append(parsed)
    return rows


def validate_workspace(root: Path | None = None) -> dict[str, Any]:
    root = (root or repo_root()).resolve()
    errors: list[dict[str, str]] = []

    def issue(path: str, why: str) -> None:
        errors.append({"path": path, "why": why})

    state = read_state(root)
    required_state = {"tp", "rm", "st", "stat", "health", "updated"}
    for key in sorted(required_state - set(state)):
        issue(".docops/s.md", f"missing state field: {key}")
    if state.get("rm") and not ROADMAP_RE.fullmatch(state["rm"]):
        issue(".docops/s.md", "rm must match vNN")
    if state.get("st") and not STAGE_RE.fullmatch(state["st"]):
        issue(".docops/s.md", "st must match sNN")
    if state.get("stat") and state["stat"] not in STATE_STATUSES:
        issue(".docops/s.md", "invalid stat")
    if state.get("health") and state["health"] not in HEALTH_STATUSES:
        issue(".docops/s.md", "invalid health")

    cards = _read_jsonl_tolerant(card_path(root), ".docops/k.jsonl", issue)
    for index, card in enumerate(cards, 1):
        label = f".docops/k.jsonl:{index}"
        if not {"id", "ty", "k", "st"}.issubset(card):
            issue(label, "missing required card field")
            continue
        if not CARD_ID_RE.fullmatch(str(card["id"])):
            issue(label, "invalid card id")
        if card["ty"] not in CARD_TYPES or not str(card["id"]).startswith(str(card["ty"])):
            issue(label, "card id/type mismatch")
        if card["st"] not in CARD_STATUSES:
            issue(label, "invalid card status")
        if card.get("sev") is not None and card["sev"] not in {"b", "w", "s", "i"}:
            issue(label, "invalid card severity")
        if card.get("conf") is not None and not isinstance(card["conf"], (int, float)):
            issue(label, "card confidence must be numeric")
        for key in ["k", "sc", "if", "req", "bad", "seq", "v", "cost", "ws", "src", "ts", "prom_ts", "reason"]:
            if card.get(key) is not None and not isinstance(card[key], str):
                issue(label, f"card field must be a string: {key}")

    events = _read_jsonl_tolerant(event_path(root), ".docops/ev.jsonl", issue)
    seen_event_ids: set[str] = set()
    for index, event in enumerate(events, 1):
        label = f".docops/ev.jsonl:{index}"
        if not {"id", "ts", "ty"}.issubset(event):
            issue(label, "missing required event field")
            continue
        event_id = str(event["id"])
        if not EVENT_ID_RE.fullmatch(event_id):
            issue(label, "invalid event id")
        if event_id in seen_event_ids:
            issue(label, "duplicate event id")
        seen_event_ids.add(event_id)
        if event["ty"] not in EVENT_TYPES:
            issue(label, "invalid event type")
        if event.get("result") is not None and event["result"] not in VA_RESULTS:
            issue(label, "invalid validation result")
        if event.get("st") is not None and not STAGE_RE.fullmatch(str(event["st"])):
            issue(label, "invalid stage")
        if event.get("card_st") is not None and event["card_st"] not in {"acc", "ret"}:
            issue(label, "invalid card_st")
        if event.get("rm") is not None and not ROADMAP_RE.fullmatch(str(event["rm"])):
            issue(label, "invalid roadmap")
        if event.get("pr") is not None and (isinstance(event["pr"], bool) or not isinstance(event["pr"], int)):
            issue(label, "pr must be an integer")
        if event.get("count") is not None and (isinstance(event["count"], bool) or not isinstance(event["count"], int)):
            issue(label, "count must be an integer")
        if event.get("hist") is not None and not isinstance(event["hist"], bool):
            issue(label, "hist must be boolean")
        for key in ["ts", "slug", "action", "cmd", "card", "ws", "ver", "owner", "summary", "note", "ref", "legacy_id"]:
            if event.get(key) is not None and not isinstance(event[key], str):
                issue(label, f"event field must be a string: {key}")
        ev_field = event.get("evidence")
        if ev_field is not None:
            if isinstance(ev_field, str):
                pass
            elif isinstance(ev_field, list) and all(isinstance(x, (str, dict)) for x in ev_field):
                pass
            else:
                issue(label, "event field must be a string or list of strings/objects: evidence")

    rules_path = docops_dir(root) / "c.yaml"
    if not rules_path.exists():
        issue(".docops/c.yaml", "missing constraint file")
    else:
        rules = parse_rules(root)
        if not rules:
            issue(".docops/c.yaml", "no rules parsed")
        for rule_id, rule in rules.items():
            if not re.fullmatch(r"R[0-9]{3}", rule_id):
                issue(".docops/c.yaml", f"invalid rule id: {rule_id}")
            if not {"if", "sev"}.issubset(rule):
                issue(".docops/c.yaml", f"incomplete rule: {rule_id}")
            if rule.get("sev") not in {"b", "w", "s", "i"}:
                issue(".docops/c.yaml", f"invalid severity: {rule_id}")

    profile_path = docops_dir(root) / "p.yaml"
    if not profile_path.exists():
        issue(".docops/p.yaml", "missing profile file")
    else:
        profile_text = read_text(profile_path)
        if not any(line.strip() == "u:" for line in profile_text.splitlines()):
            issue(".docops/p.yaml", "missing user profile root")
        for line in profile_text.splitlines():
            stripped = line.strip()
            if stripped.startswith("tok:"):
                token_mode = stripped.split(":", 1)[1].strip()
                if token_mode not in {"low", "med", "high"}:
                    issue(".docops/p.yaml", "invalid token mode")

    return {"ok": not errors, "errors": errors, "checked": ["s", "c", "k", "ev", "p"]}


def cmd_validate(args: argparse.Namespace) -> int:
    result = validate_workspace()
    print_json(result)
    return 0 if result["ok"] else 1


def cmd_init(args: argparse.Namespace) -> int:
    print_json(init_docops(args.topic))
    return 0


def cmd_st_act(args: argparse.Namespace) -> int:
    state = update_state(st=args.stage, stat="active")
    event = append_event("st", st=args.stage, action="act")
    doc = maybe_write_long_doc("st", event)
    print_json({"ok": True, "st": state["st"], "event": event["id"], "doc": doc})
    return 0


def cmd_rm_bump(args: argparse.Namespace) -> int:
    state = update_state(rm=args.version)
    event = append_event("rm", rm=args.version, action="bump", hist=True)
    doc = maybe_write_long_doc("rm", event)
    print_json({"ok": True, "rm": state["rm"], "hist": True, "event": event["id"], "doc": doc})
    return 0


def cmd_state_set(args: argparse.Namespace) -> int:
    root = repo_root()
    if not (docops_dir(root) / "s.md").is_file():
        print_json({"ok": False, "miss": [".docops/s.md"], "fix": ["dol init <topic>"]})
        return 1
    updates: dict[str, Any] = {}
    if args.health:
        updates["health"] = args.health
    if args.stat:
        updates["stat"] = args.stat
    if args.stage:
        updates["st"] = args.stage
    if args.blk is not None:
        updates["blk"] = args.blk
    if args.next_step is not None:
        updates["next"] = args.next_step
    if args.unlock_health:
        updates["health_lock"] = ""
    elif args.lock_health:
        lock_val = args.lock_health.strip()
        updates["health_lock"] = lock_val
        prefix = lock_val.split(":", 1)[0].strip()
        if prefix in HEALTH_STATUSES and not args.health:
            updates["health"] = prefix
    state = update_state(root, **updates)
    print_json({
        "ok": True,
        "health": state.get("health"),
        "health_lock": state.get("health_lock", ""),
        "stat": state.get("stat"),
        "st": state.get("st"),
        "updated": state.get("updated"),
    })
    return 0


def cmd_ws_set(args: argparse.Namespace) -> int:
    root = repo_root()
    row = update_workstream(
        args.ws,
        root,
        stat=args.stat,
        health=args.health,
        st=args.stage,
        ver=args.ver,
        blk=args.blk,
        next=args.next_step,
        owner=args.owner,
    )
    update_state(root)  # touch s.md updated timestamp
    print_json({"ok": True, "workstream": row})
    return 0


def cmd_ws_list(args: argparse.Namespace) -> int:
    rows = list_workstreams(repo_root(), stat=args.stat)
    print_json({"ok": True, "count": len(rows), "workstreams": rows})
    return 0


def cmd_ws_show(args: argparse.Namespace) -> int:
    row = read_workstream(args.ws, repo_root())
    if not row:
        print_json({"ok": False, "miss": [args.ws], "fix": [f"dol ws set {args.ws} ..."]})
        return 1
    print_json({"ok": True, "workstream": row})
    return 0


def cmd_ws_close(args: argparse.Namespace) -> int:
    root = repo_root()
    cur = read_workstream(args.ws, root)
    if not cur:
        print_json({"ok": False, "miss": [args.ws], "fix": ["dol ws list"]})
        return 1
    row = update_workstream(args.ws, root, stat="done", next="")
    ev = None
    if args.note:
        ev = append_event("note", root, ws=args.ws, note=args.note, action="ws_close")
    update_state(root)
    print_json({"ok": True, "workstream": row, "event": ev["id"] if ev else None})
    return 0


def cmd_note(args: argparse.Namespace) -> int:
    ev = append_event(
        "note",
        repo_root(),
        note=args.msg,
        owner=args.owner,
        ws=args.ws,
        ref=args.ref,
    )
    print_json({"ok": True, "event": ev["id"], "ty": "note"})
    return 0


def cmd_ch_add(args: argparse.Namespace) -> int:
    root = repo_root()
    state = read_state(root)
    ws = getattr(args, "ws", None)
    ws_state = read_workstream(ws, root) if ws else {}
    stage = args.stage or ws_state.get("st") or state.get("st") or "s01"
    event = append_event(
        "ch",
        root,
        st=stage,
        pr=args.pr,
        slug=args.slug or "change",
        ws=ws,
        ver=getattr(args, "ver", None),
        summary=getattr(args, "summary", None),
    )
    if ws:
        update_workstream(ws, root, last_ch=event["id"], st=stage, ver=getattr(args, "ver", None))
        update_state(root)
    else:
        update_state(root, last_ch=event["id"], st=stage)
    doc = maybe_write_long_doc("ch", event, root)
    out: dict[str, Any] = {"ok": True, "ch": event["id"], "st": stage, "pr": args.pr, "doc": doc}
    if ws:
        out["ws"] = ws
    return _print_and_zero(out)


def _print_and_zero(payload: dict[str, Any]) -> int:
    print_json(payload)
    return 0


def cmd_va_add(args: argparse.Namespace) -> int:
    root = repo_root()
    state = read_state(root)
    ws = getattr(args, "ws", None)
    ws_state = read_workstream(ws, root) if ws else {}
    stage = args.stage or ws_state.get("st") or state.get("st") or "s01"
    target_health = {"pass": "green", "fail": "red", "mix": "yellow", "def": "yellow"}[args.result]
    event = append_event(
        "va",
        root,
        st=stage,
        pr=args.pr,
        result=args.result,
        ws=ws,
        ver=getattr(args, "ver", None),
        cmd=getattr(args, "cmd", None),
        evidence=getattr(args, "evidence", None),
        summary=getattr(args, "summary", None),
    )
    locked = bool(state.get("health_lock", "").strip())
    if ws:
        update_workstream(
            ws,
            root,
            last_va=event["id"],
            st=stage,
            health=target_health,
            ver=getattr(args, "ver", None),
        )
        # Isolated workstream pass never flips global locked/red health to green
        if not locked and target_health == "red":
            state = update_state(root, health="red")
        else:
            state = update_state(root)
    else:
        if locked and target_health == "green":
            state = update_state(root, last_va=event["id"], st=stage)
        else:
            state = update_state(root, last_va=event["id"], st=stage, health=target_health)
    doc = maybe_write_long_doc("va", event, root)
    out: dict[str, Any] = {
        "ok": True,
        "va": event["id"],
        "result": args.result,
        "health": state.get("health"),
        "global_health_locked": locked,
        "doc": doc,
    }
    if ws:
        out["ws"] = ws
        out["ws_health"] = target_health
    print_json(out)
    return 0


def cmd_record(args: argparse.Namespace) -> int:
    root = repo_root()
    with docops_lock(docops_dir(root) / ".ctl.lock"):
        state = read_state(root)
        ws = args.ws
        ws_state = read_workstream(ws, root) if ws else {}
        stage = args.stage or ws_state.get("st") or state.get("st") or "s01"
        target_health = {"pass": "green", "fail": "red", "mix": "yellow", "def": "yellow"}[args.result]
        ch_ev = append_event(
            "ch",
            root,
            st=stage,
            pr=args.pr,
            slug=args.slug,
            ws=ws,
            ver=args.ver,
            summary=args.summary,
        )
        va_ev = append_event(
            "va",
            root,
            st=stage,
            pr=args.pr,
            result=args.result,
            ws=ws,
            ver=args.ver,
            cmd=args.cmd,
            evidence=args.evidence,
            summary=args.summary,
        )
        locked = bool(state.get("health_lock", "").strip())
        if ws:
            update_workstream(
                ws,
                root,
                last_ch=ch_ev["id"],
                last_va=va_ev["id"],
                st=stage,
                health=target_health,
                ver=args.ver,
            )
            if not locked and target_health == "red":
                state = update_state(root, health="red")
            else:
                state = update_state(root)
        else:
            if locked and target_health == "green":
                state = update_state(root, last_ch=ch_ev["id"], last_va=va_ev["id"], st=stage)
            else:
                state = update_state(
                    root,
                    last_ch=ch_ev["id"],
                    last_va=va_ev["id"],
                    st=stage,
                    health=target_health,
                )
        lint_res = run_lint(root, soft=True)
    print_json({
        "ok": True,
        "ch": ch_ev["id"],
        "va": va_ev["id"],
        "st": stage,
        "result": args.result,
        "ws": ws,
        "ver": args.ver,
        "health": state.get("health"),
        "global_health_locked": locked,
        "lint": lint_res,
    })
    return 0


def cmd_hf_upd(args: argparse.Namespace) -> int:
    root = repo_root()
    state = read_state(root)
    ts = now_iso()
    note_val = (getattr(args, "note", None) or "").strip()
    active_ws = list_workstreams(root, stat="active")
    summary = render_template(
        "handoff.md",
        id="hf",
        topic=state.get("tp", ""),
        stage=state.get("st", ""),
        roadmap=state.get("rm", ""),
        result=state.get("health", ""),
        slug="handoff",
        next=state.get("next", ""),
        blocker=state.get("blk", ""),
        read="\n".join(f"- {item}" for item in projection_read_order(root)),
        updated=ts,
    )
    if note_val:
        summary = summary.rstrip() + f"\nnote: {_markdown_value(note_val)}\n"
    if active_ws:
        ws_lines = ["", "workstreams:"]
        for row in active_ws:
            ws_lines.append(
                f"- {row.get('ws')}: st={row.get('st', '')} ver={row.get('ver', '-')} "
                f"health={row.get('health', '')} next={row.get('next', '')}"
            )
        summary = summary.rstrip() + "\n" + "\n".join(ws_lines) + "\n"

    path = docops_dir(root) / "handoff.md"
    archived_handoff: str | None = None
    with docops_lock(docops_dir(root) / ".hf.lock"):
        if path.is_file():
            prev_bytes = path.read_bytes()
            prev_text = prev_bytes.decode("utf-8", errors="replace")
            is_unmanaged = "<!-- docops-managed-handoff:v1 -->" not in prev_text
            if prev_bytes.strip() and (bool(getattr(args, "archive", False)) or is_unmanaged):
                digest = sha256_bytes(prev_bytes)[:12].lower()
                h_arc_dir = docops_dir(root) / "archive" / "handoffs"
                h_arc_dir.mkdir(parents=True, exist_ok=True)
                existing_arc = sorted(h_arc_dir.glob(f"*.{digest}.md"))
                if existing_arc:
                    arc_target = existing_arc[0]
                else:
                    ts_slug = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                    arc_target = h_arc_dir / f"handoff.{ts_slug}.{digest}.md"
                    write_bytes_atomic(arc_target, prev_bytes)
                archived_handoff = str(arc_target.relative_to(root)).replace("\\", "/")
        write_file_atomic(path, summary)

    synced_current: list[str] = []
    sync_flag = bool(getattr(args, "sync_current", False)) or projection_bool(root, "retention.sync_current_on_hf", False)
    if sync_flag:
        cfg = compact_configuration(root)
        for target in cfg["targets"]:
            tpath = Path(target["path"])
            if not tpath.exists() or "<!-- docops-managed-current:v1 -->" in read_text(tpath):
                write_file_atomic(tpath, render_compact_current(str(target["kind"]), state, None, root=root))
                synced_current.append(str(tpath.relative_to(root)).replace("\\", "/"))
            else:
                comp = run_compact(
                    root,
                    apply=True,
                    force=True,
                    status_path=str(tpath.relative_to(root)) if target["kind"] == "status" else None,
                    next_path=str(tpath.relative_to(root)) if target["kind"] == "next_steps" else None,
                )
                if comp.get("changed"):
                    synced_current.append(str(tpath.relative_to(root)).replace("\\", "/"))

    long_doc = None
    if long_docs_enabled(root):
        topic = slugify(current_topic(root))
        long_path = root / "docs" / "workstreams" / topic / "transfer" / "handoff.md"
        write_file_atomic(long_path, summary)
        long_doc = str(long_path.relative_to(root))
    event = append_event("hf", root, path=str(path.relative_to(root)), summary=note_val or None)
    out: dict[str, Any] = {"ok": True, "hf": str(path.relative_to(root)), "doc": long_doc, "event": event["id"]}
    if archived_handoff:
        out["archived_handoff"] = archived_handoff
    if synced_current:
        out["synced_current"] = synced_current
    print_json(out)
    return 0


def cmd_ev_add(args: argparse.Namespace) -> int:
    target = getattr(args, "target", "auto")
    if args.ty == "cmd" and target != "ev":
        trace = append_tool_trace(cmd=args.cmd, path=args.path, summary=args.summary)
        print_json({"ok": True, "target": "tool_trace", "ty": trace["ty"], "ts": trace["ts"]})
        return 0
    event = append_event(
        args.ty,
        cmd=args.cmd,
        path=args.path,
        summary=args.summary,
    )
    print_json({"ok": True, "target": "ev", "event": event["id"], "ty": event["ty"]})
    return 0


def latest_cards(root: Path | None = None) -> dict[str, dict[str, Any]]:
    cards: dict[str, dict[str, Any]] = {}
    for card in read_jsonl(card_path(root)):
        cid = str(card.get("id", ""))
        if cid:
            cards[cid] = card
    return cards


def _next_card_id_unlocked(ty: str, root: Path | None = None) -> str:
    max_num = 0
    for cid in latest_cards(root):
        if cid.startswith(ty):
            tail = cid[len(ty):]
            if tail.isdigit():
                max_num = max(max_num, int(tail))
    return f"{ty}{max_num + 1:03d}"


def next_card_id(ty: str, root: Path | None = None) -> str:
    return _next_card_id_unlocked(ty, root)


def add_card(
    ty: str,
    key: str,
    value: str,
    root: Path | None = None,
    st: str = "cand",
    *,
    ws: str | None = None,
    src: str | None = None,
    max_value_len: int = 280,
    force_long: bool = False,
) -> dict[str, Any]:
    if ty not in CARD_TYPES:
        raise ValueError(f"bad card type: {ty}")
    if not force_long and len(value) > max_value_len:
        raise ValueError(
            f"knowledge card value exceeds {max_value_len} chars; "
            "put detailed logs in docs/experiments/ and keep only reusable takeaway in k.jsonl "
            "(or pass --force-long)"
        )
    root_path = (root or repo_root()).resolve()
    with docops_lock(docops_dir(root_path) / ".kb.lock"):
        for existing in latest_cards(root_path).values():
            if (
                existing.get("ty") == ty
                and existing.get("k") == key
                and existing.get("st") != "ret"
                and existing.get("v") == value
            ):
                dup = dict(existing)
                dup["_dedup"] = True
                return dup
        card: dict[str, Any] = {
            "id": _next_card_id_unlocked(ty, root_path),
            "ty": ty,
            "k": key,
            "sc": "user" if ty == "P" else "repo",
            "v": value,
            "st": st,
            "ts": now_iso(),
        }
        if ws:
            card["ws"] = ws
        if src:
            card["src"] = src
        _append_jsonl_unlocked(card_path(root_path), card)
    append_event("kb", root_path, card=card["id"], action="add", k=key, ws=ws)
    return card


def cmd_kb_add(args: argparse.Namespace) -> int:
    card = add_card(
        args.ty,
        args.k,
        args.v,
        ws=args.ws,
        src=args.src,
        force_long=bool(args.force_long),
    )
    print_json({
        "ok": True,
        "card": card["id"],
        "st": card["st"],
        "dedup": bool(card.get("_dedup", False)),
    })
    return 0


def list_cards(
    root: Path | None = None,
    *,
    st: str = "all",
    ty: str | None = None,
    ws: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    ordered = deduplicated_cards_ordered(root)
    filtered: list[dict[str, Any]] = []
    for c in ordered:
        cst = str(c.get("st", ""))
        if st == "active" and cst == "ret":
            continue
        if st not in {"all", "active"} and cst != st:
            continue
        if ty and c.get("ty") != ty:
            continue
        if ws and c.get("ws") != ws:
            continue
        filtered.append(c)
    sliced = filtered[-limit:] if limit > 0 else filtered
    return {"ok": True, "total": len(filtered), "shown": len(sliced), "cards": sliced}


def cmd_kb_list(args: argparse.Namespace) -> int:
    print_json(list_cards(st=args.st, ty=args.ty, ws=args.ws, limit=args.limit))
    return 0


def prune_cards(
    root: Path | None = None,
    *,
    older_than_days: float = 14.0,
    st: str = "cand",
    apply: bool = False,
    include_undated: bool = False,
    reason: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    root_path = (root or repo_root()).resolve()
    ref_now = now or datetime.now(timezone.utc)
    ev_ts_by_card: dict[str, str] = {}
    if event_path(root_path).is_file():
        for ev in _read_jsonl_tolerant(event_path(root_path), ".docops/ev.jsonl", lambda *_: None):
            if ev.get("ty") == "kb" and isinstance(ev.get("card"), str) and isinstance(ev.get("ts"), str):
                ev_ts_by_card.setdefault(ev["card"], ev["ts"])

    def _select_targets() -> list[dict[str, Any]]:
        ordered = deduplicated_cards_ordered(root_path)
        matched: list[dict[str, Any]] = []
        for card in ordered:
            if card.get("st") != st:
                continue
            cid = str(card.get("id", ""))
            raw_ts = card.get("ts") or card.get("prom_ts") or ev_ts_by_card.get(cid)
            dt = parse_dt(str(raw_ts)) if raw_ts else None
            if dt is None:
                if include_undated:
                    matched.append(card)
                continue
            age_days = (ref_now - dt).total_seconds() / 86400.0
            if age_days >= older_than_days:
                matched.append(card)
        return matched

    if not apply:
        targets = _select_targets()
        return {
            "ok": True,
            "mode": "dry-run",
            "count": len(targets),
            "cards": [str(c["id"]) for c in targets],
            "event": None,
        }

    with docops_lock(docops_dir(root_path) / ".kb.lock"):
        targets = _select_targets()
        pruned_ids = [str(c["id"]) for c in targets]
        ev_id: str | None = None
        if targets:
            ts = now_iso()
            why = reason or f"pruned {st} older than {older_than_days}d"
            for card in targets:
                retired = dict(card)
                retired["st"] = "ret"
                retired["prom_ts"] = ts
                retired["reason"] = why
                _append_jsonl_unlocked(card_path(root_path), retired)
            ev = append_event(
                "prom",
                root_path,
                action="prune",
                card_st="ret",
                count=len(targets),
                summary=why,
            )
            ev_id = str(ev["id"])
    return {
        "ok": True,
        "mode": "apply" if apply else "dry-run",
        "count": len(pruned_ids),
        "cards": pruned_ids,
        "event": ev_id,
    }


def cmd_kb_prune(args: argparse.Namespace) -> int:
    res = prune_cards(
        older_than_days=args.older_than_days,
        st=args.st,
        apply=bool(args.apply),
        include_undated=bool(args.include_undated),
        reason=args.reason,
    )
    print_json(res)
    return 0


def event_key(event: dict[str, Any]) -> str:
    parts = [str(event.get("st", "")), str(event.get("pr", "")), str(event.get("slug", ""))]
    return ".".join(p for p in parts if p) or str(event.get("ty", "event"))


def run_learn(root: Path | None = None) -> dict[str, Any]:
    root_path = (root or repo_root()).resolve()
    events = read_jsonl(event_path(root_path))
    trace_events = read_jsonl(tool_trace_path(root_path)) if tool_trace_path(root_path).is_file() else []
    cards_by_key = {str(c.get("k")) for c in latest_cards(root_path).values() if c.get("st") != "ret"}
    made: list[str] = []

    fail_counts: Counter[str] = Counter()
    for event in events[-200:]:
        if event.get("ty") == "va" and event.get("result") == "fail":
            fail_counts[event_key(event)] += 1
    for key, count in sorted(fail_counts.items()):
        card_key = "fail." + slugify(key).replace("-", ".")
        if count >= 2 and card_key not in cards_by_key:
            card = add_card("L", card_key, f"same failure repeated {count} times", root_path, st="cand")
            if not card.get("_dedup"):
                made.append(card["id"])
            cards_by_key.add(card_key)

    cmd_counts: Counter[str] = Counter()
    for event in [*events[-200:], *trace_events[-500:]]:
        if event.get("ty") in {"cmd", "va"} and event.get("cmd"):
            raw_cmd = str(event["cmd"])
            if _is_learnable_command(raw_cmd):
                cmd_counts[raw_cmd] += 1
    for cmd, count in sorted(cmd_counts.items()):
        card_key = "cmd." + slugify(cmd).replace("-", ".")
        if count >= 3 and card_key not in cards_by_key:
            card = add_card("S", card_key, cmd[:260], root_path, st="cand")
            if not card.get("_dedup"):
                made.append(card["id"])
            cards_by_key.add(card_key)

    append_event("learn", root_path, made=",".join(made))
    return {"ok": True, "made": made}


def cmd_learn(args: argparse.Namespace) -> int:
    print_json(run_learn())
    return 0


def run_promote(
    card_id: str,
    to_status: str = "acc",
    root: Path | None = None,
    *,
    reason: str | None = None,
) -> dict[str, Any]:
    if to_status not in {"acc", "ret"}:
        return {"ok": False, "miss": ["status"], "fix": ["use acc or ret"]}
    root_path = (root or repo_root()).resolve()
    with docops_lock(docops_dir(root_path) / ".kb.lock"):
        cards = latest_cards(root_path)
        card = cards.get(card_id)
        if not card:
            return {"ok": False, "miss": [card_id], "fix": ["dol kb add"]}
        cur_st = str(card.get("st", ""))
        if cur_st == to_status:
            return {"ok": False, "miss": ["noop"], "why": f"{card_id} is already {to_status}", "fix": ["choose another card or status"]}
        allowed = (cur_st == "cand" and to_status in {"acc", "ret"}) or (cur_st == "acc" and to_status == "ret")
        if not allowed:
            return {"ok": False, "miss": [cur_st], "fix": ["promote cand->acc|ret or retire acc->ret"]}
        promoted = dict(card)
        promoted["st"] = to_status
        promoted["prom_ts"] = now_iso()
        if reason:
            promoted["reason"] = reason
        _append_jsonl_unlocked(card_path(root_path), promoted)
    event = append_event("prom", root_path, card=card_id, card_st=to_status, summary=reason)
    return {"ok": True, "card": card_id, "st": to_status, "event": event["id"]}


def cmd_prom(args: argparse.Namespace) -> int:
    result = run_promote(args.id, args.to, reason=getattr(args, "reason", None))
    print_json(result)
    return 0 if result.get("ok") else 1


def event_index(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    indexed = []
    for idx, event in enumerate(events):
        item = dict(event)
        item["_idx"] = idx
        indexed.append(item)
    return indexed


def is_perf_claim(event: dict[str, Any]) -> bool:
    claim = str(event.get("claim", ""))
    slug = str(event.get("slug", ""))
    text = f"{claim} {slug}".lower()
    return any(token in text for token in ["claim.perf", "perf", "benchmark", "latency", "speedup"])


def parse_dt(value: str) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def add_issue(issues: list[dict[str, Any]], rid: str, sev: str, miss: str, why: str, fix: str) -> None:
    issues.append({"rule": rid, "sev": sev, "miss": miss, "why": why, "fix": fix})


def _parse_kv_md(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    out: dict[str, str] = {}
    for line in read_text(path).splitlines():
        if ":" not in line or line.startswith("#") or line.startswith("-"):
            continue
        k, v = line.split(":", 1)
        k = k.strip()
        if k:
            out[k] = v.strip()
    return out


def _extract_last_updated_md(path: Path) -> datetime | None:
    if not path.is_file():
        return None
    for line in read_text(path).splitlines()[:10]:
        if line.lower().startswith("last updated:"):
            return parse_dt(line.split(":", 1)[1].strip())
    return None


def run_lint(root: Path | None = None, soft: bool = False) -> dict[str, Any]:
    root_path = (root or repo_root()).resolve()
    rules = parse_rules(root_path)
    disabled = {
        rid for rid, r in rules.items()
        if str(r.get("disabled", "")).casefold() in {"1", "true", "yes"}
    }
    base_rules = set(rules) if rules else {"R001", "R002", "R003", "R004", "R005", "R006", "R007"}
    enabled = (base_rules | {"R009", "R010", "R011", "R012", "R013"}) - disabled
    values = parse_projection_scalars(root_path)
    issues: list[dict[str, Any]] = []

    def rule_sev(rid: str, default_sev: str) -> str:
        return rules.get(rid, {}).get("sev", default_sev)

    # R009: Data integrity fast scan (missing core files, NUL bytes, corrupt JSONL, duplicate event IDs, invalid prom.st, exchange integrity)
    integrity_errors: list[str] = []
    missing_core_files = [
        f".docops/{fname}"
        for fname in ("s.md", "c.yaml", "k.jsonl", "ev.jsonl", "p.yaml")
        if not (docops_dir(root_path) / fname).is_file()
    ]
    for mpath in missing_core_files:
        integrity_errors.append(f"missing required file: {mpath}")
    raw_events = _read_jsonl_tolerant(
        event_path(root_path),
        ".docops/ev.jsonl",
        lambda p, w: integrity_errors.append(f"{p}: {w}"),
    ) if event_path(root_path).exists() else []
    raw_cards = _read_jsonl_tolerant(
        card_path(root_path),
        ".docops/k.jsonl",
        lambda p, w: integrity_errors.append(f"{p}: {w}"),
    ) if card_path(root_path).exists() else []

    seen_ids: set[str] = set()
    dup_count = 0
    bad_prom_st = 0
    for ev in raw_events:
        eid = str(ev.get("id", ""))
        if eid:
            if eid in seen_ids:
                dup_count += 1
            seen_ids.add(eid)
        if ev.get("ty") == "prom" and ev.get("st") in {"acc", "ret"}:
            bad_prom_st += 1

    ex_errors_count = 0
    if exchange_root(root_path).is_dir():
        ex_val = validate_exchange(root_path)
        if not ex_val["ok"]:
            ex_errors_count = len(ex_val["errors"])
            first_ex = ex_val["errors"][0]
            integrity_errors.append(
                f"{ex_errors_count} exchange error(s) (first: {first_ex['why']})"
            )

    if "R009" in enabled and (integrity_errors or dup_count > 0 or bad_prom_st > 0):
        parts = list(integrity_errors[:3])
        if dup_count:
            parts.append(f"{dup_count} duplicate event ID(s)")
        if bad_prom_st:
            parts.append(f"{bad_prom_st} legacy prom.st row(s)")
        fixes_r009: list[str] = []
        if missing_core_files:
            fixes_r009.append("dol init <topic>")
        if dup_count or bad_prom_st or (integrity_errors and not missing_core_files and not ex_errors_count):
            fixes_r009.append("dol migrate --dry-run, then dol migrate --apply")
        if ex_errors_count:
            fixes_r009.append("dol exchange validate --all")
        add_issue(
            issues,
            "R009",
            rule_sev("R009", "b"),
            "docops.integrity",
            "; ".join(parts),
            "; ".join(fixes_r009) or "dol migrate --dry-run, then dol migrate --apply",
        )

    events = event_index(raw_events)
    state = read_state(root_path)

    # R008: Managed current document budgets
    if (docops_dir(root_path) / "projection.yaml").is_file():
        try:
            for item in compact_budget_issues(root_path, include_directory=False):
                metrics = item["metrics"]
                add_issue(
                    issues,
                    "R008",
                    rule_sev("R008", "b"),
                    "docs.current.budget",
                    (
                        f"{item['path']} has {metrics['lines']} lines and "
                        f"about {metrics['estimated_tokens']} tokens; limits are "
                        f"{item['max_lines']} lines/{item['max_tokens']} tokens"
                    ),
                    "dol compact --dry-run, then dol compact --apply",
                )
        except ValueError as exc:
            add_issue(
                issues,
                "R008",
                rule_sev("R008", "b"),
                "docs.current.config",
                str(exc),
                "fix .docops/projection.yaml compact paths and budgets",
            )

    # R001: Change requires subsequent validation per workstream
    if "R001" in enabled:
        last_ch_by_ws: dict[str, int] = {}
        last_va_by_ws: dict[str, int] = {}
        for e in events:
            ws = str(e.get("ws") or "default")
            if e.get("ty") == "ch":
                last_ch_by_ws[ws] = int(e["_idx"])
            elif e.get("ty") == "va" and e.get("result") in {"pass", "def"}:
                last_va_by_ws[ws] = int(e["_idx"])
        unvalidated_ws = [
            ws for ws, ch_idx in sorted(last_ch_by_ws.items())
            if last_va_by_ws.get(ws, -1) < ch_idx
        ]
        if unvalidated_ws:
            ws_note = "" if unvalidated_ws == ["default"] else f" (workstreams: {', '.join(unvalidated_ws)})"
            add_issue(
                issues,
                "R001",
                rule_sev("R001", "b"),
                "va",
                f"ch exists but no later va.pass or va.def{ws_note}",
                "dol va add or dol record",
            )

    if "R002" in enabled:
        perf_ch = [e for e in events if e.get("ty") == "ch" and is_perf_claim(e)]
        if perf_ch:
            bench_runs = sum(1 for e in events if e.get("ty") == "va" and e.get("bench") is True)
            if bench_runs < 3:
                add_issue(issues, "R002", rule_sev("R002", "b"), "bench", "claim.perf needs va.bench.runs>=3", "run bench 3 times")

    if "R003" in enabled:
        bad_rm = [e for e in events if e.get("ty") == "rm" and e.get("action") == "bump" and not e.get("hist")]
        if bad_rm:
            add_issue(issues, "R003", rule_sev("R003", "b"), "rm.hist", "rm.bump requires rm.hist", "record roadmap history")

    if "R004" in enabled:
        st_close = [e for e in events if e.get("ty") == "st" and e.get("action") == "close"]
        if st_close:
            has_final = any(e.get("ty") == "va" and e.get("final") is True for e in events)
            has_lesson = any(e.get("ty") in {"ls", "learn"} for e in events)
            if not (has_final and has_lesson):
                add_issue(issues, "R004", rule_sev("R004", "b"), "va.final&ls", "st.close requires va.final and lesson", "add final va and lesson")

    # R005: Compare latest semantic activity vs latest handoff timestamp
    now_utc = datetime.now(timezone.utc)
    s_updated = parse_dt(state.get("updated", ""))
    hf_file = docops_dir(root_path) / "handoff.md"
    hf_meta = _parse_kv_md(hf_file)
    hf_file_dt = parse_dt(hf_meta.get("updated", ""))
    hf_ev_dts = [parse_dt(str(e.get("ts", ""))) for e in events if e.get("ty") == "hf"]
    valid_hf_dts = [dt for dt in [*hf_ev_dts, hf_file_dt] if dt is not None]
    last_hf_dt = max(valid_hf_dts) if valid_hf_dts else None

    sem_dts = [
        parse_dt(str(e.get("ts", "")))
        for e in events
        if e.get("ty") not in {"cmd", "hf"}
    ]
    valid_sem_dts = [dt for dt in [*sem_dts, s_updated] if dt is not None]
    last_sem_dt = max(valid_sem_dts) if valid_sem_dts else None

    if "R005" in enabled and last_sem_dt is not None:
        if last_hf_dt is None:
            if (now_utc - last_sem_dt).total_seconds() > 86400:
                add_issue(issues, "R005", rule_sev("R005", "w"), "hf", "pause.days>1 requires hf", "dol hf upd")
        elif last_sem_dt > last_hf_dt:
            if (now_utc - last_hf_dt).total_seconds() > 86400 or (last_sem_dt - last_hf_dt).total_seconds() > 86400:
                add_issue(issues, "R005", rule_sev("R005", "w"), "hf", "handoff predates latest state/semantic events by >24h", "dol hf upd")

    cards: dict[str, dict[str, Any]] = {}
    for c in raw_cards:
        cid = str(c.get("id", ""))
        if cid:
            cards[cid] = c
    active_keys = {str(c.get("k")) for c in cards.values() if c.get("st") != "ret"}

    # R006: Windowed repeated failure check with exact card_key matching
    if "R006" in enabled:
        sem_window = [e for e in events if e.get("ty") != "cmd"][-100:]
        fail_counts: Counter[str] = Counter()
        for e in sem_window:
            if e.get("ty") == "va" and e.get("result") == "fail":
                fail_counts[event_key(e)] += 1
        missing_fail = [
            key for key, cnt in fail_counts.items()
            if cnt >= 2 and ("fail." + slugify(key).replace("-", ".")) not in active_keys
        ]
        if missing_fail:
            add_issue(issues, "R006", rule_sev("R006", "s"), "L.cand", "fail.same>=2 suggests lesson", "dol learn")

    # R007: Windowed repeated command check across tool_trace.jsonl and recent cmd/va events (excluding bare tool signatures)
    if "R007" in enabled:
        trace_rows = _read_jsonl_tolerant(tool_trace_path(root_path), ".docops/tool_trace.jsonl", lambda *_: None) if tool_trace_path(root_path).is_file() else []
        recent_cmds = [e for e in events if e.get("ty") in {"cmd", "va"}][-150:] + trace_rows[-500:]
        cmd_counts = Counter(
            str(e.get("cmd"))
            for e in recent_cmds
            if e.get("cmd") and _is_learnable_command(str(e.get("cmd")))
        )
        missing_cmd = [
            cmd for cmd, cnt in cmd_counts.items()
            if cnt >= 3 and ("cmd." + slugify(cmd).replace("-", ".")) not in active_keys
        ]
        if missing_cmd:
            add_issue(issues, "R007", rule_sev("R007", "s"), "S.cand", "cmd.same>=3 suggests script", "dol learn")

    # R010: State / handoff / current status consistency & freshness
    if "R010" in enabled and state:
        max_hf_skew_h = float(values.get("retention.max_handoff_skew_hours", "24"))
        max_cur_skew_d = float(values.get("retention.max_current_skew_days", "7"))
        s_health = state.get("health", "")
        h_lock = state.get("health_lock", "").strip()
        blk_low = state.get("blk", "").lower()
        next_low = state.get("next", "").lower()

        if h_lock:
            lock_color = h_lock.split(":", 1)[0].strip()
            if lock_color in HEALTH_STATUSES and s_health != lock_color:
                add_issue(
                    issues,
                    "R010",
                    rule_sev("R010", "w"),
                    "state.health.conflict",
                    f"s.md health={s_health} contradicts health_lock={h_lock}",
                    f"dol state set --health {lock_color}",
                )
        elif s_health == "green" and ("quarantin" in blk_low or "healthred" in next_low):
            add_issue(
                issues,
                "R010",
                rule_sev("R010", "w"),
                "state.health.conflict",
                "s.md health is green while blk/next indicates quarantine or healthred",
                "dol state set --lock-health 'red:quarantined' (or clear stale blk/next)",
            )

        if hf_file.is_file():
            hf_health = hf_meta.get("health", "")
            if hf_health and s_health and hf_health != s_health:
                add_issue(
                    issues,
                    "R010",
                    rule_sev("R010", "w"),
                    "state.handoff.drift",
                    f"s.md health={s_health} differs from handoff.md health={hf_health}",
                    "dol hf upd",
                )
            elif s_updated and hf_file_dt and (s_updated - hf_file_dt).total_seconds() > max_hf_skew_h * 3600:
                skew_h = int((s_updated - hf_file_dt).total_seconds() // 3600)
                add_issue(
                    issues,
                    "R010",
                    rule_sev("R010", "w"),
                    "state.handoff.drift",
                    f"handoff.md lags s.md by {skew_h}h (limit {int(max_hf_skew_h)}h)",
                    "dol hf upd",
                )

        try:
            cfg = compact_configuration(root_path)
            status_target = Path(cfg["targets"][0]["path"])
            st_dt = _extract_last_updated_md(status_target)
            if s_updated and st_dt and (s_updated - st_dt).total_seconds() > max_cur_skew_d * 86400:
                skew_d = int((s_updated - st_dt).total_seconds() // 86400)
                add_issue(
                    issues,
                    "R010",
                    rule_sev("R010", "w"),
                    "docs.current.stale",
                    f"{status_target.relative_to(root_path)} lags s.md by {skew_d}d (limit {int(max_cur_skew_d)}d)",
                    "dol hf upd --sync-current (or dol compact --apply --force)",
                )
        except ValueError:
            pass

    # R011: Stale open experiment versions (read-only; skipped on frozen readonly clone registries)
    if "R011" in enabled and not projection_bool(root_path, "versioning.readonly", False):
        _scripts_dir = str(Path(__file__).resolve().parent)
        if _scripts_dir not in sys.path:
            sys.path.insert(0, _scripts_dir)
        try:
            import versioning as _ver_mod
            stale_days = float(values.get("versioning.stale_days", "7"))
            stale_list = _ver_mod.inspect_stale_versions(root_path, days=stale_days)
            if stale_list:
                sample_vers = ", ".join(str(x["version"]) for x in stale_list[:6])
                more = f" (+{len(stale_list) - 6} more)" if len(stale_list) > 6 else ""
                add_issue(
                    issues,
                    "R011",
                    rule_sev("R011", "w"),
                    "version.stale",
                    f"{len(stale_list)} open version(s) older than {int(stale_days)}d or untracked: {sample_vers}{more}",
                    "dol version stale, then finish or retire abandoned versions",
                )
        except (ImportError, OSError, ValueError, json.JSONDecodeError):
            pass

    # R012: Knowledge-base cand backlog & docs/current/ directory sprawl
    if "R012" in enabled:
        non_ret_cards = [c for c in cards.values() if c.get("st") != "ret"]
        cand_only = [c for c in non_ret_cards if c.get("st") == "cand"]
        if len(cand_only) > 50 and (len(cand_only) / max(1, len(non_ret_cards))) > 0.80:
            pct = round(100.0 * len(cand_only) / max(1, len(non_ret_cards)), 1)
            add_issue(
                issues,
                "R012",
                rule_sev("R012", "w"),
                "kb.cand.backlog",
                f"k.jsonl has {len(cand_only)}/{len(non_ret_cards)} ({pct}%) unreviewed cand cards",
                "dol kb prune --older-than-days 14 --dry-run",
            )
        if (docops_dir(root_path) / "projection.yaml").is_file():
            try:
                for ditem in current_directory_issues(root_path):
                    add_issue(
                        issues,
                        "R012",
                        rule_sev("R012", "w"),
                        str(ditem["miss"]),
                        str(ditem["why"]),
                        str(ditem["fix"]),
                    )
            except ValueError:
                pass

    # R013: Stale unclosed cross-agent exchange tasks
    if "R013" in enabled and exchange_root(root_path).is_dir():
        ex_stale_days = float(values.get("retention.exchange_stale_days", "7"))
        stale_ex: list[str] = []
        for tdir in sorted(p for p in exchange_root(root_path).glob("*") if p.is_dir()):
            sp = tdir / "state.json"
            if not sp.is_file():
                continue
            try:
                tstate = json.loads(read_text(sp))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(tstate, dict):
                continue
            tstatus = str(tstate.get("status", ""))
            if not tstatus or tstatus == "closed":
                continue
            tdt = parse_dt(str(tstate.get("updated") or tstate.get("created") or ""))
            age_d = (now_utc - tdt).total_seconds() / 86400.0 if tdt is not None else None
            if age_d is None or age_d >= ex_stale_days:
                stale_ex.append(f"{tstate.get('task', tdir.name)}({tstatus})")
        if stale_ex:
            sample_ex = ", ".join(stale_ex[:5])
            more_ex = f" (+{len(stale_ex) - 5} more)" if len(stale_ex) > 5 else ""
            add_issue(
                issues,
                "R013",
                rule_sev("R013", "w"),
                "exchange.stale",
                f"{len(stale_ex)} open exchange task(s) older than {int(ex_stale_days)}d: {sample_ex}{more_ex}",
                "dol exchange status, then audit, respond, or close stale tasks",
            )

    block = any(i["sev"] == "b" for i in issues)
    miss = []
    rule = []
    fix = []
    why = []
    for item in issues:
        if item["miss"] not in miss:
            miss.append(item["miss"])
        if item["rule"] not in rule:
            rule.append(item["rule"])
        if item["fix"] not in fix:
            fix.append(item["fix"])
        if item["why"] not in why:
            why.append(item["why"])
    return {
        "ok": not block,
        "miss": miss,
        "rule": rule,
        "why": "; ".join(why) if why else "ok",
        "fix": fix,
        "issues": issues,
        "soft": bool(soft),
    }


def cmd_lint(args: argparse.Namespace) -> int:
    result = run_lint(soft=args.soft)
    print_json(result)
    return 0 if args.soft or result.get("ok") else 1


def build_brief(
    root: Path | None = None,
    *,
    workstream: str | None = None,
    max_tokens: int | None = None,
    include_cand: bool = False,
) -> dict[str, Any]:
    root_path = (root or repo_root()).resolve()
    values = parse_projection_scalars(root_path)
    budget = max_tokens if max_tokens is not None else _positive_int(
        values.get("retention.session_context_max_tokens"), 1500
    )
    _scripts_dir = str(Path(__file__).resolve().parent)
    if _scripts_dir not in sys.path:
        sys.path.insert(0, _scripts_dir)
    active_versions: list[dict[str, Any]] = []
    try:
        import versioning as _ver_mod
        active_versions = _ver_mod.inspect_active_versions(root_path, workstream=workstream)
    except Exception:
        active_versions = []

    read_order = projection_read_order(root_path)
    ver_lines: list[str] = []
    if active_versions:
        ver_lines = [
            "DOCOPS OPEN VERSIONS",
            " ".join(
                f"{v['version']}({v['workstream']}:{v['status']})"
                for v in active_versions[:8]
            ),
        ]
        if len(active_versions) > 8:
            ver_lines.append(f"open_versions_total={len(active_versions)} (run 'dol version list --status active')")
    open_exchange: list[str] = []
    if exchange_root(root_path).is_dir():
        for tdir in sorted(p for p in exchange_root(root_path).glob("*") if p.is_dir()):
            sp = tdir / "state.json"
            if not sp.is_file():
                continue
            try:
                tstate = json.loads(read_text(sp))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(tstate, dict) and tstate.get("status") not in {None, "", "closed"}:
                open_exchange.append(f"{tstate.get('task', tdir.name)}({tstate.get('status')})")

    ex_lines: list[str] = []
    if open_exchange:
        ex_lines = [
            "DOCOPS EXCHANGE OPEN",
            " ".join(open_exchange[:6])
            + (f" (+{len(open_exchange) - 6} more)" if len(open_exchange) > 6 else ""),
        ]

    ptr_lines: list[str] = []
    if read_order:
        ptr_cap = max(60, min(180, budget // 6))
        chosen_ptrs: list[str] = []
        for item in read_order[:8]:
            probe_ptr = " ".join([*chosen_ptrs, item])
            if chosen_ptrs and estimated_tokens(probe_ptr) > ptr_cap:
                break
            chosen_ptrs.append(item)
        omitted_ptrs = len(read_order) - len(chosen_ptrs)
        suffix_ptr = f" (+{omitted_ptrs} more in .docops/projection.yaml)" if omitted_ptrs > 0 else ""
        ptr_lines = ["DOCOPS READ ON DEMAND", " ".join(chosen_ptrs) + suffix_ptr]

    extra_block = "\n".join([*ver_lines, *ex_lines, *ptr_lines]).strip()
    extra_toks = estimated_tokens(extra_block) + 4 if extra_block else 0
    core_budget = max(64, budget - extra_toks)
    core_ctx = render_session_context(
        root_path,
        max_tokens=core_budget,
        workstream=workstream,
        include_cand=include_cand,
    )
    full_text = f"{core_ctx}\n{extra_block}".strip() if extra_block else core_ctx
    if estimated_tokens(full_text) > budget:
        full_text = render_session_context(
            root_path,
            max_tokens=budget,
            workstream=workstream,
            include_cand=include_cand,
        )
    return {
        "ok": True,
        "workstream": workstream,
        "max_tokens": budget,
        "estimated_tokens": estimated_tokens(full_text),
        "open_version_count": len(active_versions),
        "open_versions": active_versions[:10],
        "open_exchange_count": len(open_exchange),
        "read_order": read_order,
        "brief": full_text,
    }


def cmd_brief(args: argparse.Namespace) -> int:
    res = build_brief(
        workstream=args.ws,
        max_tokens=args.max_tokens,
        include_cand=bool(args.include_cand),
    )
    if args.json:
        print_json(res)
    else:
        print(res["brief"])
    return 0


def run_migrate(
    root: Path | None = None,
    *,
    apply: bool = False,
    prune_cand_days: float | None = None,
) -> dict[str, Any]:
    root_path = (root or repo_root()).resolve()
    d = docops_dir(root_path)
    epath = event_path(root_path)
    kpath = card_path(root_path)
    if not epath.is_file():
        raise FileNotFoundError(epath)

    before_val = validate_workspace(root_path)
    raw_ev_bytes = epath.read_bytes()
    nul_bytes_removed = raw_ev_bytes.count(b"\x00")
    cleaned_ev_bytes = raw_ev_bytes.replace(b"\x00", b"")

    parsed_events: list[dict[str, Any]] = []
    corrupt_lines: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(cleaned_ev_bytes.decode("utf-8", errors="replace").splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                parsed_events.append(obj)
            else:
                corrupt_lines.append({"line": line_no, "raw": stripped[:200]})
        except json.JSONDecodeError:
            corrupt_lines.append({"line": line_no, "raw": stripped[:200]})

    cmd_events: list[dict[str, Any]] = []
    semantic_raw: list[dict[str, Any]] = []
    for ev in parsed_events:
        if ev.get("ty") == "cmd":
            cmd_events.append(ev)
        else:
            semantic_raw.append(dict(ev))

    # Compute max numeric ID across all semantic events so duplicate collisions get fresh monotonic IDs
    max_num = 0
    for ev in semantic_raw:
        eid = str(ev.get("id", ""))
        if eid.startswith("ev") and eid[2:].isdigit():
            max_num = max(max_num, int(eid[2:]))

    seen_ids: set[str] = set()
    duplicate_ids_fixed = 0
    prom_st_fixed = 0
    id_remaps: list[dict[str, str]] = []
    normalized_semantic: list[dict[str, Any]] = []
    last_ch_id: str | None = None
    last_va_id: str | None = None

    for ev in semantic_raw:
        row = dict(ev)
        if row.get("ty") == "prom" and row.get("st") in {"acc", "ret"}:
            row["card_st"] = row.pop("st")
            prom_st_fixed += 1
        eid = str(row.get("id", ""))
        if not EVENT_ID_RE.fullmatch(eid) or eid in seen_ids:
            max_num += 1
            new_id = f"ev{max_num:06d}"
            if eid:
                row["legacy_id"] = eid
            row["id"] = new_id
            duplicate_ids_fixed += 1
            id_remaps.append({"old_id": eid, "new_id": new_id, "ts": str(row.get("ts", "")), "ty": str(row.get("ty", ""))})
            eid = new_id
        seen_ids.add(eid)
        if row.get("ty") == "ch" and not row.get("ws"):
            last_ch_id = eid
        elif row.get("ty") == "va" and not row.get("ws"):
            last_va_id = eid
        normalized_semantic.append(row)

    new_ev_bytes = (
        ("\n".join(compact_json(r) for r in normalized_semantic) + "\n").encode("utf-8")
        if normalized_semantic
        else b""
    )

    def _stage_validate_migration() -> dict[str, Any]:
        with tempfile.TemporaryDirectory() as tmp_sbx:
            sbx_root = Path(tmp_sbx)
            sbx_docops = sbx_root / DOCOPS
            sbx_docops.mkdir(parents=True)
            for fname in ("s.md", "c.yaml", "p.yaml", "k.jsonl"):
                src_f = d / fname
                if src_f.is_file():
                    shutil.copy2(src_f, sbx_docops / fname)
            write_bytes_atomic(sbx_docops / "ev.jsonl", new_ev_bytes)
            return validate_workspace(sbx_root)

    cand_preview = prune_cards(
        root_path,
        older_than_days=prune_cand_days if prune_cand_days is not None else 14.0,
        st="cand",
        apply=False,
    )

    if not apply:
        staged_preview = _stage_validate_migration()
        post_err_count = len(corrupt_lines) + len(staged_preview["errors"])
        out_dry: dict[str, Any] = {
            "ok": post_err_count == 0,
            "mode": "dry-run",
            "ev_bytes_before": len(raw_ev_bytes),
            "ev_bytes_after_estimate": len(new_ev_bytes),
            "ev_lines_before": len(parsed_events),
            "semantic_events_kept": len(normalized_semantic),
            "cmd_events_to_archive": len(cmd_events),
            "nul_bytes_found": nul_bytes_removed,
            "corrupt_lines_found": len(corrupt_lines),
            "prom_st_to_fix": prom_st_fixed,
            "duplicate_ids_to_renumber": duplicate_ids_fixed,
            "stale_cand_cards_14d": cand_preview["count"],
            "validate_errors_before": len(before_val["errors"]),
            "validate_errors_after_estimate": post_err_count,
        }
        if staged_preview["errors"]:
            out_dry["post_validate_sample_errors"] = staged_preview["errors"][:10]
        return out_dry

    with docops_lock(d / ".migrate.lock"), docops_lock(d / ".ev.lock"), docops_lock(d / ".kb.lock"), docops_lock(d / ".state.lock"):
        # 1. Validate in staging directory BEFORE creating backup directories or touching live files
        check = _stage_validate_migration()
        if not check["ok"]:
            raise RuntimeError(f"post-migration validation failed; live files untouched: {check['errors'][:5]}")

        ts_slug = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        mig_dir = d / "archive" / "migrations" / ts_slug
        suffix = 1
        while mig_dir.exists():
            mig_dir = d / "archive" / "migrations" / f"{ts_slug}_{suffix:02d}"
            suffix += 1
        mig_dir.mkdir(parents=True, exist_ok=True)

        # 2. Exact preimage backups + SHA-256 manifest
        ev_backup = mig_dir / "ev.jsonl.bak"
        write_bytes_atomic(ev_backup, raw_ev_bytes)
        raw_kb_bytes = kpath.read_bytes() if kpath.is_file() else b""
        kb_backup = mig_dir / "k.jsonl.bak"
        if kpath.is_file():
            write_bytes_atomic(kb_backup, raw_kb_bytes)

        cmd_archive = mig_dir / "cmd_events.jsonl"
        cmd_bytes = (
            ("\n".join(compact_json(r) for r in cmd_events) + "\n").encode("utf-8")
            if cmd_events
            else b""
        )
        if cmd_events:
            write_bytes_atomic(cmd_archive, cmd_bytes)
        if corrupt_lines:
            write_json_atomic(mig_dir / "corrupt_lines.json", {"lines": corrupt_lines})
        if id_remaps:
            write_json_atomic(mig_dir / "id_remaps.json", {"remaps": id_remaps})

        manifest = {
            "ts": now_iso(),
            "ev_preimage_sha256": sha256_bytes(raw_ev_bytes),
            "ev_preimage_bytes": len(raw_ev_bytes),
            "kb_preimage_sha256": sha256_bytes(raw_kb_bytes) if kpath.is_file() else None,
            "cmd_archive_sha256": sha256_bytes(cmd_bytes) if cmd_events else None,
            "cmd_archived_count": len(cmd_events),
            "semantic_kept_count": len(normalized_semantic),
            "prom_st_fixed": prom_st_fixed,
            "duplicate_ids_fixed": duplicate_ids_fixed,
            "nul_bytes_removed": nul_bytes_removed,
        }
        write_json_atomic(mig_dir / "manifest.json", manifest)

        # 3. Commit live ev.jsonl, .ev_seq, and state pointers if needed
        write_bytes_atomic(epath, new_ev_bytes)
        write_file_atomic(d / ".ev_seq", f"{max_num}\n")

        state = read_state(root_path)
        state_changed = False
        if state.get("last_ch") and state["last_ch"] not in seen_ids and last_ch_id:
            state["last_ch"] = last_ch_id
            state_changed = True
        if state.get("last_va") and state["last_va"] not in seen_ids and last_va_id:
            state["last_va"] = last_va_id
            state_changed = True
        if state_changed:
            write_file_atomic(d / "s.md", render_state(state))

        pruned_res = None
        if prune_cand_days is not None:
            pruned_res = prune_cards(root_path, older_than_days=prune_cand_days, st="cand", apply=True, reason="migrated cand prune")

        after_val = validate_workspace(root_path)

    return {
        "ok": after_val["ok"],
        "mode": "apply",
        "backup_dir": str(mig_dir.relative_to(root_path)).replace("\\", "/"),
        "manifest_sha256": manifest["ev_preimage_sha256"],
        "ev_bytes_before": len(raw_ev_bytes),
        "ev_bytes_after": epath.stat().st_size,
        "ev_lines_before": len(parsed_events),
        "semantic_events_kept": len(normalized_semantic),
        "cmd_events_archived": len(cmd_events),
        "prom_st_fixed": prom_st_fixed,
        "duplicate_ids_renumbered": duplicate_ids_fixed,
        "nul_bytes_removed": nul_bytes_removed,
        "pruned_cand": pruned_res["count"] if pruned_res else 0,
        "validate_errors_before": len(before_val["errors"]),
        "validate_errors_after": len(after_val["errors"]),
    }


def cmd_migrate(args: argparse.Namespace) -> int:
    res = run_migrate(
        apply=bool(args.apply),
        prune_cand_days=args.prune_cand_days,
    )
    print_json(res)
    return 0 if res.get("ok") else 1


def run_solve_stub(mode: str, root: Path | None = None) -> dict[str, Any]:
    lint = run_lint(root, soft=True)
    fix_map = {
        "va": "va.add",
        "bench": "va.bench",
        "rm.hist": "rm.hist",
        "va.final&ls": "va.final+learn",
        "hf": "hf.upd",
        "L.cand": "learn",
        "S.cand": "learn",
        "docops.integrity": "migrate",
        "state.handoff.drift": "hf.upd",
        "state.health.conflict": "state.set",
        "version.stale": "version.stale",
        "kb.cand.backlog": "kb.prune",
        "exchange.stale": "exchange.status",
    }
    fixes = [fix_map.get(m, str(m)) for m in lint.get("miss", [])]
    if mode == "check":
        status = "ok" if lint.get("ok") else "violated"
    elif mode == "conflict":
        status = "none" if lint.get("ok") else "conflict"
    else:
        status = "feasible"
    return {
        "solver": "stub",
        "mode": mode,
        "status": status,
        "fix": fixes,
        "cost": len(fixes),
        "rules": lint.get("rule", []),
    }


def cmd_solve(args: argparse.Namespace) -> int:
    if not args.stub:
        print_json({"ok": False, "miss": ["--stub"], "fix": ["use --stub in Phase 1"]})
        return 2
    print_json(run_solve_stub(args.mode))
    return 0


# --- cross-agent exchange (executor delivery -> auditor report) -----------
#
# Asynchronous document protocol living in .docops/exchange/<task-id>/.
# Structured fields live in *.json sidecars (stdlib json only); Markdown
# files carry the human narrative. Every round gets its own rNNN/ directory
# so history is append-only by construction.

EXCHANGE = "exchange"
EXCHANGE_STATUSES = [
    "requested",
    "in_progress",
    "ready_for_audit",
    "auditing",
    "changes_requested",
    "disputed",
    "approved",
    "closed",
]
EXCHANGE_TRANSITIONS = {
    "requested": {"in_progress", "closed"},
    "in_progress": {"ready_for_audit", "closed"},
    "ready_for_audit": {"auditing"},
    "auditing": {"approved", "changes_requested"},
    "changes_requested": {"changes_requested", "disputed", "ready_for_audit"},
    "disputed": {"disputed", "ready_for_audit"},
    "approved": {"closed"},
    "closed": set(),
}
EXCHANGE_DOC_TYPES = {"request", "delivery", "audit", "response", "closure"}
EXCHANGE_REQUIRED = {
    "request": ["doc", "type", "task", "round", "from", "to", "executor", "auditor", "ts", "title", "request", "scope", "acceptance", "base_commit", "md_sha256"],
    "delivery": ["doc", "type", "task", "round", "from", "to", "ts", "base_commit", "result_commit", "changed_files", "claims", "validation", "limitations", "risks", "open_questions", "md_sha256"],
    "audit": ["doc", "type", "task", "round", "from", "to", "ts", "verdict", "delivery", "findings", "summary", "md_sha256"],
    "response": ["doc", "type", "task", "round", "from", "to", "ts", "audit", "finding", "action", "note", "md_sha256"],
    "closure": ["doc", "type", "task", "round", "from", "ts", "resolution", "approved_round", "note", "md_sha256"],
}
EXCHANGE_STATE_REQUIRED = ["task", "title", "status", "round", "executor", "auditor", "approved_round", "docs", "created", "updated"]
FINDING_SEVERITIES = {"blocker", "major", "minor", "info"}
BLOCKING_SEVERITIES = {"blocker", "major"}
AUDIT_VERDICTS = {"approve", "request_changes"}
RESPONSE_ACTIONS = {"accept", "dispute"}
EXCHANGE_VA_RESULTS = {"pass", "fail", "mix", "not_applicable"}
FAILED_VA_RESULTS = {"fail", "mix"}
CLOSURE_RESOLUTIONS = {"approved", "cancelled"}
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
ROUND_RE = re.compile(r"^r[0-9]{3}$")
RESPONSE_DOC_RE = re.compile(r"^response-F[0-9]+$")
MAX_FIELD = 8192


class ExchangeError(Exception):
    """Actionable exchange protocol failure."""

    def __init__(self, why: str, miss: list[str] | None = None, fix: list[str] | None = None):
        super().__init__(why)
        self.why = why
        self.miss = miss or []
        self.fix = fix or []


def clip(value: str) -> str:
    value = str(value)
    return value if len(value) <= MAX_FIELD else value[:MAX_FIELD] + "...(truncated)"


def exchange_root(root: Path | None = None) -> Path:
    return docops_dir(root) / EXCHANGE


def task_path(task_id: str, root: Path | None = None) -> Path:
    base = exchange_root(root).resolve()
    path = (base / task_id).resolve()
    if path.parent != base:
        raise ExchangeError("task id escapes the exchange directory", miss=[task_id])
    return path


def task_id_arg(value: str) -> str:
    if not TASK_ID_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("task id must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    return value


@contextmanager
def task_lock(tdir: Path, timeout: float | None = None):
    wait_s = timeout if timeout is not None else float(os.environ.get("DOCOPS_EXCHANGE_LOCK_TIMEOUT", "0.35"))
    lock = tdir / ".lock"
    try:
        with docops_lock(lock, timeout=wait_s):
            yield
    except RuntimeError as exc:
        raise ExchangeError(
            "task is locked by another writer",
            miss=[str(lock)],
            fix=["retry in a few seconds; delete a stale .lock only if no writer is active"],
        ) from exc


def _resolve_input_file(raw_path: str) -> Path:
    cand = Path(raw_path)
    if cand.is_absolute():
        return cand
    caller_cand = _caller_cwd() / cand
    if caller_cand.is_file():
        return caller_cand
    return repo_root() / cand


def _copy_exchange_attachments(tdir: Path, rnd: int, raw_paths: list[str]) -> list[dict[str, Any]]:
    if not raw_paths:
        return []
    att_dir = tdir / f"r{rnd:03d}" / "attachments"
    seen_names: set[str] = set()
    staged: list[tuple[Path, str, bytes, str]] = []
    for raw in raw_paths:
        src = _resolve_input_file(raw)
        if not src.is_file():
            raise ExchangeError("attachment file not found", miss=[raw])
        name = Path(raw).name
        if not name or name in {".", ".."} or "/" in name or "\\" in name:
            raise ExchangeError("invalid attachment filename", miss=[raw])
        if name in seen_names:
            raise ExchangeError("duplicate attachment filename in same submission", miss=[name])
        seen_names.add(name)
        data = src.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        dest = att_dir / name
        if dest.exists() and hashlib.sha256(dest.read_bytes()).hexdigest() != digest:
            raise ExchangeError("attachment already exists with different content", miss=[str(dest)])
        staged.append((dest, name, data, digest))

    records: list[dict[str, Any]] = []
    for dest, name, data, digest in staged:
        if not dest.exists():
            write_bytes_atomic(dest, data)
        records.append({
            "name": name,
            "path": f"r{rnd:03d}/attachments/{name}",
            "bytes": len(data),
            "sha256": digest,
        })
    return records


def _append_attachments_md(body: str, attachments: list[dict[str, Any]]) -> str:
    if not attachments:
        return body
    lines = ["", "## Attachments", ""]
    for item in attachments:
        lines.append(f"- `{item['path']}` (`{item['bytes']}` bytes, sha256 `{item['sha256'][:16]}...`)")
    return body.rstrip() + "\n" + "\n".join(lines) + "\n"


def read_task_state(tdir: Path) -> dict[str, Any]:
    path = tdir / "state.json"
    if not path.is_file():
        raise ExchangeError("exchange task not found", miss=[str(path)], fix=["dol exchange new --id <task> ..."])
    try:
        return json.loads(read_text(path))
    except json.JSONDecodeError as exc:
        raise ExchangeError(f"corrupt state.json: {exc}", miss=[str(path)]) from exc


def write_task_state(tdir: Path, state: dict[str, Any]) -> None:
    state["updated"] = now_iso()
    state["rev"] = int(state.get("rev", 0)) + 1
    write_json_atomic(tdir / "state.json", state)


def transition(state: dict[str, Any], target: str) -> None:
    current = state.get("status", "")
    if target not in EXCHANGE_TRANSITIONS.get(current, set()):
        allowed = sorted(EXCHANGE_TRANSITIONS.get(current, set()))
        raise ExchangeError(
            f"illegal transition {current} -> {target}",
            miss=[f"status:{current}"],
            fix=[f"allowed targets from {current}: {allowed or 'none (terminal state)'}"],
        )
    state["status"] = target


def doc_sidecar(tdir: Path, doc_id: str, ext: str) -> Path | None:
    parts = doc_id.split("/")
    if len(parts) == 2 and parts[1] in {"request", "closure"}:
        return tdir / f"{parts[1]}.{ext}"
    if len(parts) == 3 and ROUND_RE.fullmatch(parts[1]) and (
        parts[2] in {"delivery", "audit"} or RESPONSE_DOC_RE.fullmatch(parts[2])
    ):
        return tdir / parts[1] / f"{parts[2]}.{ext}"
    return None


def write_exchange_doc(tdir: Path, state: dict[str, Any], doc_type: str, rnd: int,
                       meta: dict[str, Any], md_text: str) -> None:
    json_path = doc_sidecar(tdir, meta["doc"], "json")
    md_path = doc_sidecar(tdir, meta["doc"], "md")
    assert json_path is not None and md_path is not None
    if json_path.exists() or md_path.exists():
        raise ExchangeError(
            "document already exists; exchange history is append-only",
            miss=[str(json_path)],
            fix=["open a new round with dol exchange deliver"],
        )
    meta["md_sha256"] = hashlib.sha256(md_text.encode("utf-8")).hexdigest()
    write_json_atomic(json_path, meta)
    write_file_atomic(md_path, md_text)
    if meta["doc"] not in state["docs"]:
        state["docs"].append(meta["doc"])


def md_list(items: list[str]) -> str:
    return "\n".join(f"- {item}" for item in items) if items else "- (none)"


def parse_va(entries: list[str]) -> list[dict[str, str]]:
    va: list[dict[str, str]] = []
    for entry in entries or []:
        if "=" not in entry:
            raise ExchangeError(
                "validation must be 'cmd=result'",
                miss=[entry],
                fix=["--va 'python -m unittest discover -s tests=pass'"],
            )
        command, result = entry.rsplit("=", 1)
        result = result.strip()
        if result not in EXCHANGE_VA_RESULTS:
            raise ExchangeError(f"invalid validation result: {result}", fix=[f"use one of {sorted(EXCHANGE_VA_RESULTS)}"])
        va.append({"cmd": clip(command.strip()), "result": result})
    return va


def parse_findings(specs: list[str]) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    for index, spec in enumerate(specs or [], 1):
        parts = [part.strip() for part in spec.split("|", 3)]
        if len(parts) != 4:
            raise ExchangeError("finding must be 'severity|path|evidence|advice'", miss=[spec])
        severity, fpath, evidence, advice = parts
        if severity not in FINDING_SEVERITIES:
            raise ExchangeError(f"invalid severity: {severity}", fix=[f"use one of {sorted(FINDING_SEVERITIES)}"])
        findings.append({
            "id": f"F{index}",
            "severity": severity,
            "path": clip(fpath),
            "evidence": clip(evidence),
            "advice": clip(advice),
        })
    return findings


def render_findings_md(findings: list[dict[str, str]]) -> str:
    if not findings:
        return "(no findings)"
    blocks = []
    for finding in findings:
        blocks.append(
            f"### {finding['id']} [{finding['severity']}] {finding['path']}\n\n"
            f"- evidence: {finding['evidence']}\n"
            f"- advice: {finding['advice']}"
        )
    return "\n\n".join(blocks)


def cmd_exchange_new(args: argparse.Namespace) -> int:
    root = repo_root()
    tdir = task_path(args.id, root)
    if tdir.exists():
        raise ExchangeError("task already exists", miss=[str(tdir)], fix=["choose another --id"])
    request_text = clip(args.request)
    if args.request_file:
        rfile = _resolve_input_file(args.request_file)
        if not rfile.is_file():
            raise ExchangeError("request file not found", miss=[args.request_file])
        request_text = clip(read_text(rfile))
    tdir.mkdir(parents=True)
    ts = now_iso()
    state: dict[str, Any] = {
        "task": args.id,
        "title": clip(args.title),
        "status": "requested",
        "round": 0,
        "executor": args.executor,
        "auditor": args.auditor,
        "approved_round": None,
        "docs": [],
        "rev": 0,
        "created": ts,
        "updated": ts,
    }
    meta = {
        "doc": f"{args.id}/request",
        "type": "request",
        "task": args.id,
        "round": 0,
        "from": args.from_agent,
        "to": args.to_agent,
        "executor": args.executor,
        "auditor": args.auditor,
        "ts": ts,
        "title": clip(args.title),
        "request": request_text,
        "scope": clip(args.scope),
        "acceptance": [clip(item) for item in args.acc],
        "base_commit": args.base_commit,
    }
    body = render_template(
        "exchange-request.md",
        title=meta["title"],
        task=args.id,
        doc=meta["doc"],
        from_agent=meta["from"],
        to_agent=meta["to"],
        executor=meta["executor"],
        auditor=meta["auditor"],
        base_commit=meta["base_commit"] or "(not recorded)",
        ts=ts,
        request=meta["request"] or "(see conversation)",
        scope=meta["scope"] or "(unspecified)",
        acceptance=md_list(meta["acceptance"]),
    )
    with task_lock(tdir):
        write_exchange_doc(tdir, state, "request", 0, meta, body)
        write_task_state(tdir, state)
    print_json({"ok": True, "task": args.id, "status": "requested", "doc": meta["doc"]})
    return 0


def cmd_exchange_start(args: argparse.Namespace) -> int:
    tdir = task_path(args.task, repo_root())
    with task_lock(tdir):
        state = read_task_state(tdir)
        transition(state, "in_progress")
        write_task_state(tdir, state)
    print_json({"ok": True, "task": args.task, "status": "in_progress"})
    return 0


def cmd_exchange_deliver(args: argparse.Namespace) -> int:
    tdir = task_path(args.task, repo_root())
    files = [item.strip() for item in args.files.split(",") if item.strip()]
    va = parse_va(args.va)
    with task_lock(tdir):
        state = read_task_state(tdir)
        if state.get("status") in {"changes_requested", "disputed"}:
            current = int(state["round"])
            audit_path = tdir / f"r{current:03d}" / "audit.json"
            if audit_path.is_file():
                audit = json.loads(read_text(audit_path))
                missing = [
                    finding["id"]
                    for finding in audit.get("findings", [])
                    if not (tdir / f"r{current:03d}" / f"response-{finding['id']}.json").is_file()
                ]
                if missing:
                    raise ExchangeError(
                        "unanswered findings block a new round",
                        miss=missing,
                        fix=[f"dol exchange respond {args.task} --finding <id> --action accept|dispute --note <evidence>"],
                    )
        transition(state, "ready_for_audit")
        rnd = int(state["round"]) + 1
        attachments = _copy_exchange_attachments(tdir, rnd, list(getattr(args, "attach", None) or []))
        meta: dict[str, Any] = {
            "doc": f"{args.task}/r{rnd:03d}/delivery",
            "type": "delivery",
            "task": args.task,
            "round": rnd,
            "from": state["executor"],
            "to": state["auditor"],
            "ts": now_iso(),
            "base_commit": args.base_commit,
            "result_commit": args.result_commit,
            "changed_files": files,
            "claims": [clip(item) for item in args.claims],
            "validation": va,
            "limitations": [clip(item) for item in args.limits],
            "risks": [clip(item) for item in args.risks],
            "open_questions": [clip(item) for item in args.question],
        }
        if attachments:
            meta["attachments"] = attachments
        va_lines = "\n".join(f"- `{v['cmd']}` -> {v['result']}" for v in va) or "- (none recorded)"
        body = render_template(
            "exchange-delivery.md",
            doc=meta["doc"],
            round=str(rnd),
            from_agent=meta["from"],
            to_agent=meta["to"],
            base_commit=meta["base_commit"] or "(not recorded)",
            result_commit=meta["result_commit"] or "(not recorded)",
            ts=meta["ts"],
            changed_files=md_list(files),
            claims=md_list(meta["claims"]),
            validation=va_lines,
            limitations=md_list(meta["limitations"]),
            risks=md_list(meta["risks"]),
            open_questions=md_list(meta["open_questions"]),
        )
        body = _append_attachments_md(body, attachments)
        write_exchange_doc(tdir, state, "delivery", rnd, meta, body)
        state["round"] = rnd
        write_task_state(tdir, state)
    print_json({"ok": True, "task": args.task, "status": "ready_for_audit", "round": rnd, "doc": meta["doc"]})
    return 0


def cmd_exchange_audit_start(args: argparse.Namespace) -> int:
    tdir = task_path(args.task, repo_root())
    with task_lock(tdir):
        state = read_task_state(tdir)
        if int(state.get("round", 0)) < 1:
            raise ExchangeError("no delivery to audit", fix=[f"dol exchange deliver {args.task} ..."])
        transition(state, "auditing")
        write_task_state(tdir, state)
    print_json({"ok": True, "task": args.task, "status": "auditing", "round": state["round"]})
    return 0


def cmd_exchange_audit_submit(args: argparse.Namespace) -> int:
    tdir = task_path(args.task, repo_root())
    findings = parse_findings(args.finding)
    with task_lock(tdir):
        state = read_task_state(tdir)
        if state.get("status") != "auditing":
            raise ExchangeError(
                f"cannot submit an audit from status {state.get('status')}",
                fix=[f"dol exchange audit-start {args.task}"],
            )
        rnd = int(state["round"])
        delivery_path = tdir / f"r{rnd:03d}" / "delivery.json"
        if not delivery_path.is_file():
            raise ExchangeError("no delivery for the current round", miss=[str(delivery_path)])
        delivery = json.loads(read_text(delivery_path))
        if args.verdict == "approve":
            if not delivery.get("validation"):
                raise ExchangeError(
                    "approve requires recorded validation evidence",
                    miss=["delivery.validation"],
                    fix=["use --verdict request_changes, or redeliver with --va cmd=result"],
                )
            failed = [v for v in delivery["validation"] if v.get("result") in FAILED_VA_RESULTS]
            if failed:
                raise ExchangeError(
                    "approve requires every validation result to pass",
                    miss=[f"{v.get('cmd')}={v.get('result')}" for v in failed],
                    fix=["use --verdict request_changes, or redeliver with passing --va results"],
                )
            blocking = [f["id"] for f in findings if f["severity"] in BLOCKING_SEVERITIES]
            if blocking:
                raise ExchangeError(
                    "approve cannot carry blocker/major findings",
                    miss=blocking,
                    fix=["use --verdict request_changes, or downgrade to minor/info with justification"],
                )
        if args.verdict == "request_changes" and not findings:
            raise ExchangeError(
                "request_changes requires at least one --finding",
                fix=["--finding 'severity|path|evidence|advice'"],
            )
        attachments = _copy_exchange_attachments(tdir, rnd, list(getattr(args, "attach", None) or []))
        meta: dict[str, Any] = {
            "doc": f"{args.task}/r{rnd:03d}/audit",
            "type": "audit",
            "task": args.task,
            "round": rnd,
            "from": state["auditor"],
            "to": state["executor"],
            "ts": now_iso(),
            "verdict": args.verdict,
            "delivery": delivery["doc"],
            "findings": findings,
            "summary": clip(args.summary),
        }
        if attachments:
            meta["attachments"] = attachments
        body = render_template(
            "exchange-audit.md",
            doc=meta["doc"],
            round=str(rnd),
            delivery=meta["delivery"],
            verdict=args.verdict,
            from_agent=meta["from"],
            to_agent=meta["to"],
            ts=meta["ts"],
            findings=render_findings_md(findings),
            summary=meta["summary"] or "(none)",
        )
        body = _append_attachments_md(body, attachments)
        target = "approved" if args.verdict == "approve" else "changes_requested"
        transition(state, target)
        if target == "approved":
            state["approved_round"] = rnd
        write_exchange_doc(tdir, state, "audit", rnd, meta, body)
        write_task_state(tdir, state)
    print_json({"ok": True, "task": args.task, "status": target, "round": rnd, "doc": meta["doc"], "findings": len(findings)})
    return 0


def cmd_exchange_respond(args: argparse.Namespace) -> int:
    tdir = task_path(args.task, repo_root())
    if not args.note.strip():
        raise ExchangeError(
            "a response requires a non-empty --note with evidence",
            fix=["--note 'fixed in <commit>' or '--note <why the finding is wrong, with evidence>'"],
        )
    with task_lock(tdir):
        state = read_task_state(tdir)
        if state.get("status") not in {"changes_requested", "disputed"}:
            raise ExchangeError(
                f"cannot respond from status {state.get('status')}",
                fix=["responses are only allowed after an audit requested changes"],
            )
        rnd = int(state["round"])
        audit_path = tdir / f"r{rnd:03d}" / "audit.json"
        if not audit_path.is_file():
            raise ExchangeError("no audit for the current round", miss=[str(audit_path)])
        audit = json.loads(read_text(audit_path))
        known = {finding["id"] for finding in audit.get("findings", [])}
        if args.finding not in known:
            raise ExchangeError(f"unknown finding: {args.finding}", fix=[f"known findings: {sorted(known)}"])
        resp_path = tdir / f"r{rnd:03d}" / f"response-{args.finding}.json"
        if resp_path.exists():
            raise ExchangeError(
                f"finding {args.finding} already has an immutable response",
                miss=[str(resp_path)],
                fix=["address it again in the next round delivery claims"],
            )
        meta = {
            "doc": f"{args.task}/r{rnd:03d}/response-{args.finding}",
            "type": "response",
            "task": args.task,
            "round": rnd,
            "from": state["executor"],
            "to": state["auditor"],
            "ts": now_iso(),
            "audit": audit["doc"],
            "finding": args.finding,
            "action": args.action,
            "note": clip(args.note),
        }
        body = render_template(
            "exchange-response.md",
            doc=meta["doc"],
            round=str(rnd),
            audit=meta["audit"],
            finding=args.finding,
            action=args.action,
            from_agent=meta["from"],
            to_agent=meta["to"],
            ts=meta["ts"],
            note=meta["note"],
        )
        write_exchange_doc(tdir, state, "response", rnd, meta, body)
        transition(state, "disputed" if args.action == "dispute" else state["status"])
        write_task_state(tdir, state)
    print_json({"ok": True, "task": args.task, "status": state["status"], "doc": meta["doc"]})
    return 0


def cmd_exchange_close(args: argparse.Namespace) -> int:
    tdir = task_path(args.task, repo_root())
    with task_lock(tdir):
        state = read_task_state(tdir)
        resolution = "approved" if state.get("status") == "approved" else "cancelled"
        transition(state, "closed")
        meta = {
            "doc": f"{args.task}/closure",
            "type": "closure",
            "task": args.task,
            "round": int(state["round"]),
            "from": state["executor"],
            "ts": now_iso(),
            "resolution": resolution,
            "approved_round": state.get("approved_round"),
            "note": clip(args.note),
        }
        body = render_template(
            "exchange-closure.md",
            doc=meta["doc"],
            resolution=resolution,
            approved_round=str(meta["approved_round"] if meta["approved_round"] is not None else "-"),
            from_agent=meta["from"],
            ts=meta["ts"],
            note=meta["note"] or "(none)",
        )
        write_exchange_doc(tdir, state, "closure", int(state["round"]), meta, body)
        write_task_state(tdir, state)
    print_json({"ok": True, "task": args.task, "status": "closed", "resolution": resolution, "doc": meta["doc"]})
    return 0


def cmd_exchange_status(args: argparse.Namespace) -> int:
    root = repo_root()
    if args.task:
        print_json(read_task_state(task_path(args.task, root)))
        return 0
    base = exchange_root(root)
    tasks: list[dict[str, Any]] = []
    if base.exists():
        for path in sorted(base.glob("*")):
            state_path = path / "state.json"
            if not state_path.is_file():
                continue
            try:
                state = json.loads(read_text(state_path))
            except json.JSONDecodeError:
                tasks.append({"task": path.name, "status": "corrupt"})
                continue
            tasks.append({
                "task": state.get("task", path.name),
                "status": state.get("status"),
                "round": state.get("round"),
                "updated": state.get("updated"),
            })
    print_json({"ok": True, "tasks": tasks})
    return 0


def validate_exchange(root: Path | None = None, task_id: str | None = None) -> dict[str, Any]:
    root = root or repo_root()
    errors: list[dict[str, str]] = []

    def issue(path: Any, why: str) -> None:
        errors.append({"path": str(path), "why": why})

    base = exchange_root(root)
    if task_id:
        if not TASK_ID_RE.fullmatch(task_id):
            issue(base / task_id, "invalid task id")
            return {"ok": False, "errors": errors, "tasks": 0}
        names = [task_id]
    elif base.exists():
        names = sorted(path.name for path in base.glob("*") if path.is_dir())
    else:
        names = []

    def is_int(value: Any) -> bool:
        return isinstance(value, int) and not isinstance(value, bool)

    for name in names:
        tdir = base / name
        state_path = tdir / "state.json"
        if not state_path.is_file():
            issue(tdir, "orphan task directory without state.json")
            continue
        try:
            state = json.loads(read_text(state_path))
        except json.JSONDecodeError as exc:
            issue(state_path, f"invalid json: {exc}")
            continue
        for key in EXCHANGE_STATE_REQUIRED:
            if key not in state:
                issue(state_path, f"missing state field: {key}")
        status = state.get("status")
        if status not in EXCHANGE_STATUSES:
            issue(state_path, f"invalid status: {status}")
        state_round = state.get("round")
        if not is_int(state_round) or state_round < 0:
            issue(state_path, "round must be a non-negative integer")
            state_round = 0
        docs = state.get("docs", [])
        if not isinstance(docs, list) or not all(isinstance(doc, str) for doc in docs):
            issue(state_path, "doc index must be a list of strings")
            docs = []
        elif len(docs) != len(set(docs)):
            issue(state_path, "doc index contains duplicate ids")
        if f"{name}/request" not in docs:
            issue(state_path, "missing request doc in index")

        indexed = set(docs)
        for json_file in sorted(tdir.rglob("*.json")):
            if json_file.name in {"state.json"} or json_file.name.endswith(".tmp"):
                continue
            rel_parts = json_file.relative_to(tdir).parts
            if "attachments" in rel_parts:
                continue
            stem = json_file.stem
            disk_id: str | None = None
            if len(rel_parts) == 1 and stem in {"request", "closure"}:
                disk_id = f"{name}/{stem}"
            elif (
                len(rel_parts) == 2
                and ROUND_RE.fullmatch(rel_parts[0])
                and (stem in {"delivery", "audit"} or RESPONSE_DOC_RE.fullmatch(stem))
            ):
                disk_id = f"{name}/{rel_parts[0]}/{stem}"
            if disk_id is not None and disk_id not in indexed:
                issue(json_file, "unindexed document not present in state docs")

        deliveries: dict[int, dict[str, Any]] = {}
        audits: dict[int, dict[str, Any]] = {}
        responses: dict[tuple[int, str], dict[str, Any]] = {}
        for doc_id in docs:
            if not doc_id.startswith(name + "/"):
                issue(state_path, f"doc id outside task: {doc_id}")
                continue
            json_path = doc_sidecar(tdir, doc_id, "json")
            md_path = doc_sidecar(tdir, doc_id, "md")
            if json_path is None or md_path is None:
                issue(state_path, f"malformed doc id: {doc_id}")
                continue
            if not json_path.is_file():
                issue(json_path, "missing doc sidecar")
                continue
            md_text: str | None = None
            if not md_path.is_file():
                issue(md_path, "missing doc markdown")
            else:
                md_text = read_text(md_path)
            try:
                meta = json.loads(read_text(json_path))
            except json.JSONDecodeError as exc:
                issue(json_path, f"invalid json: {exc}")
                continue
            if not isinstance(meta, dict):
                issue(json_path, "sidecar must be a json object")
                continue
            dtype = meta.get("type")
            if dtype not in EXCHANGE_DOC_TYPES:
                issue(json_path, f"invalid doc type: {dtype}")
                continue
            if meta.get("doc") != doc_id:
                issue(json_path, "doc field does not match the index id")
            for key in EXCHANGE_REQUIRED[dtype]:
                if key not in meta:
                    issue(json_path, f"missing field: {key}")
            if md_text is not None and isinstance(meta.get("md_sha256"), str):
                actual = hashlib.sha256(md_text.encode("utf-8")).hexdigest()
                if meta["md_sha256"] != actual:
                    issue(md_path, "markdown hash mismatch; document was modified after writing")
            meta_round = meta.get("round")
            if not is_int(meta_round) or meta_round < 0:
                issue(json_path, "round must be a non-negative integer")
                meta_round = None
            parts = doc_id.split("/")
            if len(parts) == 3 and meta_round is not None and meta_round != int(parts[1][1:]):
                issue(json_path, "round does not match the round directory")
            if dtype == "request" and meta_round not in (0, None):
                issue(json_path, "request round must be 0")
            if dtype == "delivery":
                if meta_round is not None:
                    deliveries[meta_round] = meta
                validation = meta.get("validation", [])
                if not isinstance(validation, list):
                    issue(json_path, "validation must be a list")
                else:
                    for va in validation:
                        if not isinstance(va, dict) or not isinstance(va.get("cmd"), str):
                            issue(json_path, "validation entries must be objects with a string cmd")
                            continue
                        if va.get("result") not in EXCHANGE_VA_RESULTS:
                            issue(json_path, f"invalid validation result: {va.get('result')}")
                for key in ["changed_files", "claims", "limitations", "risks", "open_questions"]:
                    if key in meta and not isinstance(meta[key], list):
                        issue(json_path, f"{key} must be a list")
            elif dtype == "audit":
                if meta_round is not None:
                    audits[meta_round] = meta
                if meta.get("verdict") not in AUDIT_VERDICTS:
                    issue(json_path, f"invalid verdict: {meta.get('verdict')}")
                findings = meta.get("findings", [])
                if not isinstance(findings, list):
                    issue(json_path, "findings must be a list")
                else:
                    for finding in findings:
                        if not isinstance(finding, dict):
                            issue(json_path, "finding must be an object")
                            continue
                        for key in ["id", "severity", "path", "evidence", "advice"]:
                            if key not in finding:
                                issue(json_path, f"finding missing field: {key}")
                        if finding.get("severity") not in FINDING_SEVERITIES:
                            issue(json_path, f"invalid finding severity: {finding.get('severity')}")
            elif dtype == "response":
                if meta_round is not None and isinstance(meta.get("finding"), str):
                    responses[(meta_round, meta["finding"])] = meta
                if meta.get("action") not in RESPONSE_ACTIONS:
                    issue(json_path, f"invalid response action: {meta.get('action')}")
                if not str(meta.get("note", "")).strip():
                    issue(json_path, "response note must be non-empty evidence")
                expected_id = f"{name}/r{(meta_round or 0):03d}/response-{meta.get('finding')}"
                if meta_round is not None and meta.get("finding") and doc_id != expected_id:
                    issue(json_path, "response doc id does not match its finding")
            elif dtype == "closure" and meta.get("resolution") not in CLOSURE_RESOLUTIONS:
                issue(json_path, f"invalid closure resolution: {meta.get('resolution')}")

            if dtype in {"delivery", "audit"} and "attachments" in meta:
                atts = meta.get("attachments")
                if not isinstance(atts, list):
                    issue(json_path, "attachments must be a list")
                else:
                    for att in atts:
                        if not isinstance(att, dict) or not {"name", "path", "sha256"}.issubset(att):
                            issue(json_path, "attachment entry must contain name, path, and sha256")
                            continue
                        att_rel = str(att["path"])
                        att_path = (tdir / att_rel).resolve()
                        if tdir.resolve() not in att_path.parents or not att_path.is_file():
                            issue(att_path, f"missing or invalid attachment: {att_rel}")
                            continue
                        actual_att_sha = hashlib.sha256(att_path.read_bytes()).hexdigest()
                        if actual_att_sha != att.get("sha256"):
                            issue(att_path, "attachment hash mismatch; file was modified after writing")

        for rnd, audit in audits.items():
            audit_file = tdir / f"r{rnd:03d}" / "audit.json"
            delivery = deliveries.get(rnd)
            if delivery is None:
                issue(audit_file, "audit without a delivery in the same round")
                continue
            if str(delivery.get("ts", "")) > str(audit.get("ts", "")):
                issue(audit_file, "audit predates its delivery")
            if audit.get("delivery") != delivery.get("doc"):
                issue(audit_file, "audit does not reference the round delivery")
            if audit.get("verdict") == "approve":
                validation = delivery.get("validation")
                if not validation:
                    issue(audit_file, "approved without validation evidence")
                elif any(va.get("result") in FAILED_VA_RESULTS for va in validation if isinstance(va, dict)):
                    issue(audit_file, "approved despite failing validation evidence")
                findings = audit.get("findings", [])
                if any(isinstance(f, dict) and f.get("severity") in BLOCKING_SEVERITIES for f in findings):
                    issue(audit_file, "approved despite blocker/major findings")
        for (rnd, finding_id), response in responses.items():
            response_file = tdir / f"r{rnd:03d}" / f"response-{finding_id}.json"
            audit = audits.get(rnd)
            if audit is None:
                issue(response_file, "response without an audit in the same round")
                continue
            if response.get("audit") != audit.get("doc"):
                issue(response_file, "response does not reference the round audit")
            known = {f.get("id") for f in audit.get("findings", []) if isinstance(f, dict)}
            if finding_id not in known:
                issue(response_file, f"unknown finding: {finding_id}")

        if status == "requested" and state_round != 0:
            issue(state_path, "requested task must be at round 0")
        if status in {"ready_for_audit", "auditing", "changes_requested", "disputed", "approved"}:
            if state_round not in deliveries:
                issue(state_path, f"status {status} requires a delivery in round {state_round}")
        if status == "approved":
            approved_round = state.get("approved_round")
            if not is_int(approved_round) or audits.get(approved_round, {}).get("verdict") != "approve":
                issue(state_path, "approved without a matching approve audit round")
        if status == "changes_requested" and audits.get(state_round, {}).get("verdict") != "request_changes":
            issue(state_path, "changes_requested without a request_changes audit in the current round")
        if status == "closed" and f"{name}/closure" not in docs:
            issue(state_path, "closed without a closure doc")

    return {"ok": not errors, "errors": errors, "tasks": len(names)}


def cmd_exchange_validate(args: argparse.Namespace) -> int:
    result = validate_exchange(repo_root(), args.task if args.task else None)
    print_json(result)
    return 0 if result["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dol", description="DocOps Logic Phase 1 CLI")
    parser.add_argument("-C", "--root", dest="repo_root", help="run as if dol was started in <path>")
    sub = parser.add_subparsers(dest="cmd", required=True)

    _scripts_dir = str(Path(__file__).resolve().parent)
    if _scripts_dir not in sys.path:
        sys.path.insert(0, _scripts_dir)
    if (Path(_scripts_dir) / "versioning.py").is_file():
        from versioning import add_parser as add_version_parser
        add_version_parser(sub)

    p = sub.add_parser("init", help="initialize .docops for a topic")
    p.add_argument("topic")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("status", help="print short .docops/s.md state")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("brief", help="render token-budgeted startup brief on demand")
    p.add_argument("--ws", type=workstream_arg, help="focus on a specific workstream")
    p.add_argument("--max-tokens", type=positive_int_arg, help="override token budget (default 1500)")
    p.add_argument("--include-cand", action="store_true", help="also consider candidate cards within budget")
    p.add_argument("--json", action="store_true", help="emit structured JSON")
    p.set_defaults(func=cmd_brief)

    p = sub.add_parser("validate", help="validate .docops files against repository contracts")
    p.set_defaults(func=cmd_validate)

    p_state = sub.add_parser("state", help="update or lock global .docops/s.md state")
    state_sub = p_state.add_subparsers(dest="state_cmd", required=True)
    p = state_sub.add_parser("set", help="set state fields or global health lock")
    p.add_argument("--health", choices=sorted(HEALTH_STATUSES))
    p.add_argument("--stat", choices=sorted(STATE_STATUSES))
    p.add_argument("--stage", type=stage_arg)
    p.add_argument("--blk")
    p.add_argument("--next", dest="next_step")
    lock_grp = p.add_mutually_exclusive_group()
    lock_grp.add_argument("--lock-health", help="lock global health, e.g. 'red:reason'")
    lock_grp.add_argument("--unlock-health", action="store_true", help="clear health_lock")
    p.set_defaults(func=cmd_state_set)

    p_ws = sub.add_parser("ws", help="manage isolated parallel workstream states")
    ws_sub = p_ws.add_subparsers(dest="ws_cmd", required=True)
    p = ws_sub.add_parser("set", help="create or update a workstream state")
    p.add_argument("ws", type=workstream_arg)
    p.add_argument("--stat", choices=sorted(STATE_STATUSES))
    p.add_argument("--health", choices=sorted(HEALTH_STATUSES))
    p.add_argument("--st", "--stage", dest="stage", type=stage_arg)
    p.add_argument("--ver")
    p.add_argument("--blk")
    p.add_argument("--next", dest="next_step")
    p.add_argument("--owner")
    p.set_defaults(func=cmd_ws_set)

    p = ws_sub.add_parser("list", help="list workstream states")
    p.add_argument("--stat", choices=sorted(STATE_STATUSES))
    p.set_defaults(func=cmd_ws_list)

    p = ws_sub.add_parser("show", help="show one workstream state")
    p.add_argument("ws", type=workstream_arg)
    p.set_defaults(func=cmd_ws_show)

    p = ws_sub.add_parser("close", help="mark a workstream done")
    p.add_argument("ws", type=workstream_arg)
    p.add_argument("--note")
    p.set_defaults(func=cmd_ws_close)

    p_st = sub.add_parser("st", help="stage commands")
    st_sub = p_st.add_subparsers(dest="st_cmd", required=True)
    p = st_sub.add_parser("act", help="activate stage")
    p.add_argument("stage", type=stage_arg)
    p.set_defaults(func=cmd_st_act)

    p_rm = sub.add_parser("rm", help="roadmap commands")
    rm_sub = p_rm.add_subparsers(dest="rm_cmd", required=True)
    p = rm_sub.add_parser("bump", help="bump roadmap version")
    p.add_argument("version", type=roadmap_arg)
    p.set_defaults(func=cmd_rm_bump)

    p_ch = sub.add_parser("ch", help="change commands")
    ch_sub = p_ch.add_subparsers(dest="ch_cmd", required=True)
    p = ch_sub.add_parser("add", help="add change event")
    p.add_argument("--stage", type=stage_arg)
    p.add_argument("--pr", type=int)
    p.add_argument("--slug")
    p.add_argument("--ws", type=workstream_arg)
    p.add_argument("--ver")
    p.add_argument("--summary")
    p.set_defaults(func=cmd_ch_add)

    p_va = sub.add_parser("va", help="validation commands")
    va_sub = p_va.add_subparsers(dest="va_cmd", required=True)
    p = va_sub.add_parser("add", help="add validation event")
    p.add_argument("--stage", type=stage_arg)
    p.add_argument("--pr", type=int)
    p.add_argument("--result", choices=sorted(VA_RESULTS), default="pass")
    p.add_argument("--ws", type=workstream_arg)
    p.add_argument("--ver")
    p.add_argument("--cmd")
    p.add_argument("--evidence")
    p.add_argument("--summary")
    p.set_defaults(func=cmd_va_add)

    p = sub.add_parser("record", help="atomically record change + validation + state update")
    p.add_argument("--stage", type=stage_arg)
    p.add_argument("--pr", type=int)
    p.add_argument("--slug", required=True)
    p.add_argument("--result", choices=sorted(VA_RESULTS), required=True)
    p.add_argument("--ws", type=workstream_arg)
    p.add_argument("--ver")
    p.add_argument("--cmd")
    p.add_argument("--evidence")
    p.add_argument("--summary")
    p.set_defaults(func=cmd_record)

    p = sub.add_parser("note", help="append a semantic note or correction event")
    p.add_argument("--msg", required=True)
    p.add_argument("--owner")
    p.add_argument("--ws", type=workstream_arg)
    p.add_argument("--ref")
    p.set_defaults(func=cmd_note)

    p_hf = sub.add_parser("hf", help="handoff commands")
    hf_sub = p_hf.add_subparsers(dest="hf_cmd", required=True)
    p = hf_sub.add_parser("upd", help="update handoff summary")
    p.add_argument("--sync-current", action="store_true", help="also refresh managed docs/current projections")
    p.add_argument("--note", help="optional milestone note recorded in handoff and event log")
    p.add_argument("--archive", action="store_true", help="archive existing handoff.md preimage before updating")
    p.set_defaults(func=cmd_hf_upd)

    p = sub.add_parser("compact", help="archive and compact managed current docs")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="preview only; default")
    mode.add_argument("--apply", action="store_true", help="archive exact preimages and rewrite")
    p.add_argument("--force", action="store_true", help="compact even when documents are within budget")
    p.add_argument("--status-path", help="managed status path relative to the repository")
    p.add_argument("--next-path", help="managed next-steps path relative to the repository")
    p.add_argument("--archive-index", help="history index path relative to the repository")
    p.add_argument("--max-lines", type=positive_int_arg, help="shared line budget override")
    p.add_argument("--max-tokens", type=positive_int_arg, help="shared estimated-token budget override")
    p.set_defaults(func=cmd_compact)

    p = sub.add_parser("migrate", help="safely archive legacy cmd noise and repair event ledger anomalies")
    mmode = p.add_mutually_exclusive_group()
    mmode.add_argument("--dry-run", action="store_true", help="preview migration report only; default")
    mmode.add_argument("--apply", action="store_true", help="backup with SHA-256 and apply lossless migration")
    p.add_argument("--prune-cand-days", type=float, default=None, help="optionally retire cand cards older than N days")
    p.set_defaults(func=cmd_migrate)

    p_doc = sub.add_parser("doc", help="standalone small plan/changelog docs")
    doc_sub = p_doc.add_subparsers(dest="doc_cmd", required=True)
    p = doc_sub.add_parser("new", help="create a standalone small plan or changelog")
    p.add_argument("--kind", required=True, choices=sorted(DOC_KINDS))
    p.add_argument("--topic", help="topic directory; defaults to .docops tp")
    p.add_argument("--slug", required=True, help="short stable slug for filename")
    p.add_argument("--title", help="document title")
    p.add_argument("--dir", help="output directory relative to repo root")
    p.add_argument("--stage", type=stage_arg)
    p.add_argument("--status", default="active")
    p.add_argument("--date", type=date_arg, help="YYYY-MM-DD; defaults to today UTC")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_doc_new)

    p_ev = sub.add_parser("ev", help="event commands for hooks")
    ev_sub = p_ev.add_subparsers(dest="ev_cmd", required=True)
    p = ev_sub.add_parser("add", help="append a hook event")
    p.add_argument("--ty", default="cmd", choices=["cmd"])
    p.add_argument("--cmd")
    p.add_argument("--path")
    p.add_argument("--summary")
    p.add_argument("--target", choices=["auto", "trace", "ev"], default="auto")
    p.set_defaults(func=cmd_ev_add)

    p_kb = sub.add_parser("kb", help="knowledge card commands")
    kb_sub = p_kb.add_subparsers(dest="kb_cmd", required=True)
    p = kb_sub.add_parser("add", help="append a knowledge card")
    p.add_argument("--ty", required=True, choices=sorted(CARD_TYPES))
    p.add_argument("--k", required=True)
    p.add_argument("--v", required=True)
    p.add_argument("--ws", type=workstream_arg)
    p.add_argument("--src")
    p.add_argument("--force-long", action="store_true", help="allow value longer than 280 chars")
    p.set_defaults(func=cmd_kb_add)

    p = kb_sub.add_parser("list", help="list deduplicated knowledge cards")
    p.add_argument("--st", choices=["cand", "acc", "ret", "active", "all"], default="all")
    p.add_argument("--ty", choices=sorted(CARD_TYPES))
    p.add_argument("--ws", type=workstream_arg)
    p.add_argument("--limit", type=positive_int_arg, default=20)
    p.set_defaults(func=cmd_kb_list)

    p = kb_sub.add_parser("prune", help="append-only retire stale candidate cards")
    pmode = p.add_mutually_exclusive_group()
    pmode.add_argument("--dry-run", action="store_true", help="preview cards to retire; default")
    pmode.add_argument("--apply", action="store_true", help="append ret rows for matched cards")
    p.add_argument("--older-than-days", type=float, default=14.0)
    p.add_argument("--st", choices=["cand", "acc"], default="cand")
    p.add_argument("--include-undated", action="store_true")
    p.add_argument("--reason")
    p.set_defaults(func=cmd_kb_prune)

    p = sub.add_parser("learn", help="create candidate cards from events")
    p.set_defaults(func=cmd_learn)

    p = sub.add_parser("prom", help="promote or retire a knowledge card")
    p.add_argument("id")
    p.add_argument("--to", choices=["acc", "ret"], default="acc")
    p.add_argument("--reason")
    p.set_defaults(func=cmd_prom)

    p = sub.add_parser("lint", help="check symbolic DocOps rules")
    p.add_argument("--soft", action="store_true")
    p.set_defaults(func=cmd_lint)

    p = sub.add_parser("solve", help="Phase 1 solver stub")
    p.add_argument("--stub", action="store_true")
    p.add_argument("--mode", choices=sorted(SOLVE_MODES), default="check")
    p.set_defaults(func=cmd_solve)

    p_x = sub.add_parser("exchange", help="cross-agent delivery and audit protocol")
    x_sub = p_x.add_subparsers(dest="x_cmd", required=True)

    p = x_sub.add_parser("new", help="create an exchange task and request doc")
    p.add_argument("--id", required=True, type=task_id_arg)
    p.add_argument("--title", required=True)
    p.add_argument("--from", dest="from_agent", required=True)
    p.add_argument("--to", dest="to_agent", required=True)
    p.add_argument("--executor", default="codex")
    p.add_argument("--auditor", default="kimi")
    p.add_argument("--base-commit", default="")
    p.add_argument("--request", default="")
    p.add_argument("--request-file")
    p.add_argument("--scope", default="")
    p.add_argument("--acc", action="append", default=[], help="acceptance criterion; repeatable")
    p.set_defaults(func=cmd_exchange_new)

    p = x_sub.add_parser("start", help="mark a task in progress")
    p.add_argument("task", type=task_id_arg)
    p.set_defaults(func=cmd_exchange_start)

    p = x_sub.add_parser("deliver", help="submit an executor delivery for the next round")
    p.add_argument("task", type=task_id_arg)
    p.add_argument("--result-commit", default="")
    p.add_argument("--base-commit", default="")
    p.add_argument("--files", default="", help="comma-separated changed files")
    p.add_argument("--claims", action="append", default=[])
    p.add_argument("--va", action="append", default=[], help="'cmd=result' with result in pass|fail|mix")
    p.add_argument("--limits", action="append", default=[])
    p.add_argument("--risks", action="append", default=[])
    p.add_argument("--question", action="append", default=[])
    p.add_argument("--attach", action="append", default=[], help="copy supplemental file into rNNN/attachments/; repeatable")
    p.set_defaults(func=cmd_exchange_deliver)

    p = x_sub.add_parser("audit-start", help="begin auditing the current round")
    p.add_argument("task", type=task_id_arg)
    p.set_defaults(func=cmd_exchange_audit_start)

    p = x_sub.add_parser("audit-submit", help="submit an audit report for the current round")
    p.add_argument("task", type=task_id_arg)
    p.add_argument("--verdict", required=True, choices=sorted(AUDIT_VERDICTS))
    p.add_argument("--finding", action="append", default=[], help="'severity|path|evidence|advice'; repeatable")
    p.add_argument("--summary", default="")
    p.add_argument("--attach", action="append", default=[], help="copy supplemental file into rNNN/attachments/; repeatable")
    p.set_defaults(func=cmd_exchange_audit_submit)

    p = x_sub.add_parser("respond", help="respond to one audit finding")
    p.add_argument("task", type=task_id_arg)
    p.add_argument("--finding", required=True)
    p.add_argument("--action", required=True, choices=sorted(RESPONSE_ACTIONS))
    p.add_argument("--note", default="")
    p.set_defaults(func=cmd_exchange_respond)

    p = x_sub.add_parser("close", help="close an approved task or cancel an unstarted one")
    p.add_argument("task", type=task_id_arg)
    p.add_argument("--note", default="")
    p.set_defaults(func=cmd_exchange_close)

    p = x_sub.add_parser("status", help="show one task or list all exchange tasks")
    p.add_argument("task", nargs="?", type=task_id_arg)
    p.set_defaults(func=cmd_exchange_status)

    p = x_sub.add_parser("validate", help="validate exchange docs and the state machine")
    p.add_argument("task", nargs="?", type=task_id_arg)
    p.add_argument("--all", action="store_true")
    p.set_defaults(func=cmd_exchange_validate)

    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = build_parser()
    args = parser.parse_args(argv)
    caller_cwd = Path.cwd().resolve()
    _TLS.caller_cwd = caller_cwd
    target_root: Path | None = None
    if getattr(args, "repo_root", None):
        target_root = Path(args.repo_root).expanduser().resolve()
        if not target_root.is_dir():
            print_json({"ok": False, "miss": [str(args.repo_root)], "why": "target repository directory does not exist", "fix": ["pass an existing directory to -C / --root"]})
            return 1
    try:
        if target_root is not None:
            os.chdir(target_root)
        return int(args.func(args))
    except ExchangeError as exc:
        print_json({"ok": False, "miss": exc.miss, "why": exc.why, "fix": exc.fix})
        return 1
    except FileNotFoundError as exc:
        print_json({"ok": False, "miss": [str(exc.filename)], "fix": ["dol init <topic>"]})
        return 1
    except json.JSONDecodeError as exc:
        print_json({"ok": False, "miss": ["jsonl"], "why": str(exc), "fix": ["check .docops/*.jsonl"]})
        return 1
    except ValueError as exc:
        print_json({"ok": False, "miss": ["arg"], "why": str(exc), "fix": ["dol --help"]})
        return 2
    except RuntimeError as exc:
        print_json({"ok": False, "miss": ["lock"], "why": str(exc), "fix": ["wait for active writer or inspect stale lock"]})
        return 1
    finally:
        if target_root is not None:
            os.chdir(caller_cwd)
        _TLS.caller_cwd = None


if __name__ == "__main__":
    raise SystemExit(main())

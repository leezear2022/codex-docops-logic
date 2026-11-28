"""Project-wide version allocation and bookkeeping in one locked transaction.

Reuse an existing experiment registry when present. Requests and journal events
live in that SAME JSON document, so a version cannot commit without its ledger.
No daemon, network service, or second authoritative counter is introduced.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any


SLUG = re.compile(r"^[a-z0-9]+(?:_[a-z0-9]+)*$")
REQUEST_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,160}$")
VERSION = re.compile(r"^v([1-9][0-9]*)$")
LEDGER = "version_ledger"
KINDS = ("conversion", "infrastructure", "docs")
STATUSES = ("reserved", "active", "complete", "retired")
LEGACY_ISE_ADAPTER_REL = "ise14-nph/workspace/ISE/scripts/experiment_version_registry.py"
LEGACY_ISE_EXPERIMENTS_REL = "ise14-nph/workspace/ISE/docs/experiments"


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def text_field(value: Any, name: str, limit: int = 2048) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{name} must be nonempty and at most {limit} characters")
    return value.strip()


def _parse_projection_scalars(root: Path) -> dict[str, str]:
    path = root / ".docops" / "projection.yaml"
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    stack: list[tuple[int, str]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("-"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        while stack and stack[-1][0] >= indent:
            stack.pop()
        if ":" not in stripped:
            continue
        key, val = stripped.split(":", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        dotted = ".".join([item[1] for item in stack] + [key])
        if val:
            values[dotted] = val
        else:
            stack.append((indent, key))
    return values


def _resolve_maybe_relative(root: Path, raw: str | Path) -> Path:
    p = Path(raw)
    return p.resolve() if p.is_absolute() else (root / p).resolve()


@contextmanager
def transaction_lock(path: Path, timeout: float = 15.0):
    """Compatible with the repository O_EXCL registry lock. Never steal it."""
    lock = path.with_suffix(path.suffix + ".lock")
    deadline = time.monotonic() + timeout
    contended_errors: tuple[type[OSError], ...] = (
        (FileExistsError, PermissionError) if os.name == "nt" else (FileExistsError,)
    )
    open_mode = 0o666 if os.name == "nt" else 0o600
    while True:
        try:
            descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, open_mode)
            break
        except contended_errors as exc:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"registry lock timeout: {lock}; existing owner was not removed") from exc
            time.sleep(min(0.05, max(0.001, deadline - time.monotonic())))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(f"pid={os.getpid()} ts={timestamp()}\n")
            stream.flush()
            os.fsync(stream.fileno())
        yield
    finally:
        for attempt in range(6):
            try:
                lock.unlink()
                break
            except FileNotFoundError:
                break
            except PermissionError:
                if os.name != "nt" or attempt == 5:
                    raise
                time.sleep(0.003 * (attempt + 1))


def atomic_write(path: Path, document: Any) -> None:
    """Commit counter, request record and journal together; preserve old on error."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(document, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == "nt":
            for attempt in range(20):
                try:
                    os.replace(temporary, path)
                    break
                except PermissionError:
                    if attempt == 19:
                        raise
                    time.sleep(0.005 * (attempt + 1))
        else:
            os.replace(temporary, path)
        if os.name == "posix":
            descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    finally:
        if temporary.exists():
            temporary.unlink()


def resolve_registry_path(
    root: Path,
    registry: str | Path | None = None,
    proj: dict[str, str] | None = None,
) -> Path:
    root = Path(root).resolve()
    proj = proj if proj is not None else _parse_projection_scalars(root)
    if registry:
        return _resolve_maybe_relative(root, registry)
    if proj.get("versioning.registry"):
        return _resolve_maybe_relative(root, proj["versioning.registry"])
    legacy = root / ".docops" / "experiment_versions.json"
    return legacy if legacy.exists() else (root / ".docops" / "versions.json")


def inspect_stale_versions(
    root: Path,
    *,
    days: float = 7.0,
    workstream: str | None = None,
    registry: str | Path | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Read-only inspection of stale reserved/active versions without requiring adapter execution."""
    root = Path(root).resolve()
    proj = _parse_projection_scalars(root)
    reg_path = resolve_registry_path(root, registry=registry, proj=proj)
    if not reg_path.is_file():
        return []
    doc = json.loads(reg_path.read_text(encoding="utf-8"))
    if not isinstance(doc, dict) or not isinstance(doc.get("reservations"), list):
        return []

    ref_now = now or datetime.now(timezone.utc)
    ledger = doc.get(LEDGER) if isinstance(doc.get(LEDGER), dict) else {}
    events = ledger.get("events") if isinstance(ledger.get("events"), list) else []
    requests = ledger.get("requests") if isinstance(ledger.get("requests"), dict) else {}

    last_event_by_ver: dict[str, str] = {}
    for ev in events:
        if isinstance(ev, dict) and isinstance(ev.get("version"), str) and isinstance(ev.get("timestamp"), str):
            last_event_by_ver[ev["version"]] = ev["timestamp"]

    req_by_ver: dict[str, dict[str, Any]] = {}
    for req_id, rec in requests.items():
        if isinstance(rec, dict) and isinstance(rec.get("version"), str):
            req_by_ver[rec["version"]] = {"request_id": req_id, **rec}

    stale_rows: list[dict[str, Any]] = []
    for row in doc["reservations"]:
        if not isinstance(row, dict):
            continue
        status = str(row.get("status", ""))
        if status not in ("reserved", "active"):
            continue
        ws = str(row.get("workstream", "mainline"))
        if workstream and ws != workstream:
            continue
        ver = str(row.get("version", ""))
        receipt_rel = str(row.get("receipt", ""))
        req_rec = req_by_ver.get(ver)
        owner = (
            req_rec.get("intent", {}).get("owner")
            if isinstance(req_rec, dict) and isinstance(req_rec.get("intent"), dict)
            else None
        )

        last_ts = last_event_by_ver.get(ver)
        activity_source = "ledger_event" if last_ts else None
        if not last_ts and req_rec and isinstance(req_rec.get("requested_at"), str):
            last_ts = req_rec["requested_at"]
            activity_source = "ledger_request"
        if not last_ts and receipt_rel:
            rfile = root / receipt_rel
            if rfile.is_file():
                mtime = datetime.fromtimestamp(rfile.stat().st_mtime, tz=timezone.utc)
                last_ts = mtime.isoformat(timespec="seconds").replace("+00:00", "Z")
                activity_source = "receipt_mtime"

        dt = parse_iso(last_ts)
        age_days = (ref_now - dt).total_seconds() / 86400.0 if dt is not None else None
        if age_days is None or age_days >= days:
            stale_rows.append({
                "version": ver,
                "scope": row.get("scope"),
                "workstream": ws,
                "status": status,
                "owner": owner,
                "receipt": receipt_rel,
                "artifact_binding_count": len(row.get("artifact_bindings", [])),
                "last_activity": last_ts,
                "activity_source": activity_source or "untracked_legacy",
                "age_days": round(age_days, 2) if age_days is not None else None,
            })
    return stale_rows


def inspect_active_versions(
    root: Path,
    *,
    workstream: str | None = None,
    registry: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Read-only helper returning currently reserved/active versions without creating files."""
    return inspect_stale_versions(root, days=-1.0, workstream=workstream, registry=registry)


def is_readonly_config(proj: dict[str, str]) -> tuple[bool, str | None]:
    raw = proj.get("versioning.readonly", "")
    readonly = raw.casefold() in {"1", "true", "yes", "on"}
    hint = proj.get("versioning.upstream_hint") or None
    return readonly, hint


class VersionStore:
    def __init__(self, root, registry=None, adapter=None, receipt_dir=None, timeout=15):
        self.root = Path(root).resolve()
        proj = _parse_projection_scalars(self.root)
        self.readonly, self.upstream_hint = is_readonly_config(proj)
        legacy = self.root / ".docops" / "experiment_versions.json"
        self.path = resolve_registry_path(self.root, registry=registry, proj=proj)
        self.timeout = timeout
        self.adapter = None

        configured_adapter = adapter or proj.get("versioning.adapter")
        if configured_adapter:
            adapter_path: Path | None = _resolve_maybe_relative(self.root, configured_adapter)
        elif self.path == legacy:
            adapter_path = self.root / LEGACY_ISE_ADAPTER_REL
        else:
            adapter_path = None

        if adapter_path:
            if not adapter_path.is_file():
                if not self.readonly:
                    raise ValueError("existing experiment registry requires its adapter; no second counter created")
            else:
                spec = importlib.util.spec_from_file_location("docops_version_registry_adapter", adapter_path)
                if spec is None or spec.loader is None:
                    raise ValueError(f"cannot load registry adapter: {adapter_path}")
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                self.adapter = module

        configured_receipt_dir = receipt_dir or proj.get("versioning.receipt_dir")
        if configured_receipt_dir:
            self.receipt_dir = str(configured_receipt_dir).strip("/")
        elif self.adapter and getattr(self.adapter, "RECEIPT_DIR", None):
            self.receipt_dir = str(getattr(self.adapter, "RECEIPT_DIR")).strip("/")
        elif self.adapter and self.path == legacy:
            self.receipt_dir = LEGACY_ISE_EXPERIMENTS_REL
        else:
            self.receipt_dir = ".docops/experiments"

    def load(self):
        if self.path.exists():
            return json.loads(self.path.read_text(encoding="utf-8"))
        if self.adapter:
            raise ValueError("configured experiment registry does not exist")
        return {"schema_version": "docops_versions_v1", "next_version": 1, "reservations": []}

    def validate(self, doc):
        if self.adapter:
            errors = self.adapter.validate_registry(doc, repo_root=self.root)
            if errors:
                raise ValueError(f"invalid existing registry: {errors}")
        else:
            if doc.get("schema_version") != "docops_versions_v1":
                raise ValueError("unsupported registry schema; supply its adapter")
            versions, scopes, active = [], set(), set()
            for row in doc.get("reservations", []):
                if not VERSION.fullmatch(row.get("version", "")):
                    raise ValueError("invalid version")
                versions.append(int(row["version"][1:]))
                if row.get("scope") in scopes or not SLUG.fullmatch(row.get("scope", "")):
                    raise ValueError("duplicate/invalid scope")
                scopes.add(row["scope"])
                if row.get("status") not in STATUSES or row.get("kind") not in KINDS:
                    raise ValueError("invalid status/kind")
                if not SLUG.fullmatch(row.get("workstream", "")):
                    raise ValueError("invalid workstream")
                if row["status"] in ("reserved", "active"):
                    if row["workstream"] in active:
                        raise ValueError("multiple open scopes in one workstream")
                    active.add(row["workstream"])
            if versions != sorted(set(versions)) or doc.get("next_version") != max(versions, default=0) + 1:
                raise ValueError("duplicate/out-of-order versions or invalid counter")
        ledger = doc.get(LEDGER, {"schema_version": 1, "requests": {}, "events": []})
        if ledger.get("schema_version") != 1 or not isinstance(ledger.get("requests"), dict):
            raise ValueError("invalid version ledger")
        rows = {r["version"]: r for r in doc["reservations"]}
        claimed = set()
        for request_id, record in ledger["requests"].items():
            version = record["version"]
            if not REQUEST_ID.fullmatch(request_id) or version not in rows or version in claimed:
                raise ValueError("invalid/duplicate allocation request")
            claimed.add(version)
            intent = record["intent"]
            row = rows[version]
            if any(intent[k] != row[k] for k in ("scope", "kind", "workstream")):
                raise ValueError("request intent no longer matches reservation")
        events = ledger.get("events")
        if not isinstance(events, list) or [e.get("sequence") for e in events] != list(range(1, len(events) + 1)):
            raise ValueError("invalid ledger event sequence")
        if any(e.get("version") not in rows for e in events):
            raise ValueError("ledger event refers to missing reservation")

    def receipt(self, version: str, scope: str) -> str:
        return f"{self.receipt_dir}/{version}_{scope}.md"

    @staticmethod
    def ledger(doc):
        return doc.setdefault(LEDGER, {"schema_version": 1, "requests": {}, "events": []})

    @staticmethod
    def event(ledger, version, action, owner, **details):
        ledger["events"].append(dict(
            sequence=len(ledger["events"]) + 1,
            timestamp=timestamp(),
            version=version,
            action=action,
            owner=owner,
            **details,
        ))

    def _ensure_writable(self) -> None:
        if self.readonly:
            suffix = f" ({self.upstream_hint})" if self.upstream_hint else ""
            raise ValueError(
                f"version registry is read-only in this checkout{suffix}; "
                "allocate or mutate versions in the canonical repository"
            )

    def request(self, *, workstream, scope, purpose, owner, request_id, kind="conversion", acceptance=()):
        self._ensure_writable()
        if not SLUG.fullmatch(workstream) or not SLUG.fullmatch(scope):
            raise ValueError("workstream/scope must use lowercase underscore slugs")
        if not REQUEST_ID.fullmatch(request_id) or kind not in KINDS:
            raise ValueError("invalid request ID or kind")
        intent = dict(
            workstream=workstream,
            scope=scope,
            purpose=text_field(purpose, "purpose"),
            owner=text_field(owner, "owner", 256),
            kind=kind,
            acceptance=[text_field(v, "acceptance") for v in acceptance],
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with transaction_lock(self.path, self.timeout):
            doc = self.load()
            self.validate(doc)
            ledger = self.ledger(doc)
            old = ledger["requests"].get(request_id)
            if old:
                if old["intent"] != intent:
                    raise ValueError("request ID already used with a different purpose/owner/scope")
                return self.describe(doc, old["version"], replayed=True)
            open_rows = [
                r for r in doc["reservations"]
                if r.get("workstream", "mainline") == workstream and r["status"] in ("reserved", "active")
            ]
            if open_rows:
                raise ValueError(
                    f"workstream already has {open_rows[0]['version']}: "
                    f"{open_rows[0]['scope']}; continue it, do not allocate another"
                )
            if self.adapter:
                number = self.adapter.band_next_version(doc, workstream)
            else:
                number = doc["next_version"]
            version = f"v{number}"
            if self.adapter:
                self.adapter.reserve_version(
                    doc,
                    version=version,
                    scope=scope,
                    kind=kind,
                    receipt=self.receipt(version, scope),
                    workstream=workstream,
                )
            else:
                doc["reservations"].append(dict(
                    version=version,
                    scope=scope,
                    kind=kind,
                    receipt=self.receipt(version, scope),
                    workstream=workstream,
                    status="reserved",
                    artifact_bindings=[],
                ))
                doc["next_version"] = number + 1
            ledger["requests"][request_id] = dict(version=version, intent=intent, requested_at=timestamp())
            self.event(ledger, version, "request", intent["owner"], request_id=request_id, purpose=intent["purpose"])
            self.validate(doc)
            atomic_write(self.path, doc)
            return self.describe(doc, version, replayed=False)

    def describe(self, doc, version, *, include_bindings=False, **extra):
        row = next((r for r in doc["reservations"] if r["version"] == version), None)
        if row is None:
            raise ValueError(f"unknown version: {version}")
        requests = doc.get(LEDGER, {}).get("requests", {})
        found = next(((key, r) for key, r in requests.items() if r["version"] == version), None)
        notes = [
            e for e in doc.get(LEDGER, {}).get("events", [])
            if e["version"] == version and e["action"] == "note"
        ]
        result = dict(
            version=version,
            scope=row["scope"],
            workstream=row.get("workstream", "mainline"),
            kind=row["kind"],
            status=row["status"],
            receipt=row["receipt"],
            artifact_binding_count=len(row.get("artifact_bindings", [])),
            request_id=found[0] if found else None,
            purpose=found[1]["intent"]["purpose"] if found else None,
            owner=found[1]["intent"]["owner"] if found else None,
            requested_at=found[1]["requested_at"] if found else None,
            acceptance=found[1]["intent"]["acceptance"] if found else [],
            latest_note=notes[-1] if notes else None,
            registry=str(self.path),
            **extra,
        )
        if include_bindings:
            result["artifact_bindings"] = row.get("artifact_bindings", [])
        return result

    def change(self, version, action, owner, message=None):
        self._ensure_writable()
        owner = text_field(owner, "owner", 256)
        if action in ("note", "cancel"):
            message = text_field(message, "message")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with transaction_lock(self.path, self.timeout):
            doc = self.load()
            self.validate(doc)
            row = next((r for r in doc["reservations"] if r["version"] == version), None)
            if row is None:
                raise ValueError(f"unknown version: {version}")
            allocation = next(
                (r for r in doc.get(LEDGER, {}).get("requests", {}).values() if r["version"] == version),
                None,
            )
            if action != "note" and allocation and allocation["intent"]["owner"] != owner:
                raise ValueError("owner label differs from the recorded applicant")
            if action == "start":
                if self.adapter:
                    self.adapter.activate_version(doc, version)
                else:
                    if row["status"] != "reserved":
                        raise ValueError("only reserved versions can start")
                    row["status"] = "active"
            elif action == "finish":
                if self.adapter:
                    self.adapter.complete_version(doc, version=version, repo_root=self.root)
                else:
                    if row["status"] != "active" or not (self.root / row["receipt"]).is_file():
                        raise ValueError("finish requires an active version and an existing receipt")
                    row["status"] = "complete"
            elif action == "cancel":
                if row["status"] != "reserved" or row.get("artifact_bindings"):
                    raise ValueError("only unstarted, unbound reservations can be cancelled")
                row["status"] = "retired"
            elif action != "note":
                raise ValueError("unsupported ledger action")
            self.event(self.ledger(doc), version, action, owner, message=message)
            self.validate(doc)
            atomic_write(self.path, doc)
            return self.describe(doc, version)

    def retire(self, version: str, owner: str, reason: str, *, force_active: bool = False) -> dict[str, Any]:
        self._ensure_writable()
        owner = text_field(owner, "owner", 256)
        reason = text_field(reason, "reason")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with transaction_lock(self.path, self.timeout):
            doc = self.load()
            self.validate(doc)
            row = next((r for r in doc["reservations"] if r["version"] == version), None)
            if row is None:
                raise ValueError(f"unknown version: {version}")
            prev_status = str(row.get("status", ""))
            if prev_status == "complete":
                raise ValueError("completed versions cannot be retired")
            if prev_status == "retired":
                raise ValueError("version is already retired")
            if prev_status == "active" and not force_active:
                raise ValueError("retiring an active version requires --force-active")
            allocation = next(
                (r for r in doc.get(LEDGER, {}).get("requests", {}).values() if r["version"] == version),
                None,
            )
            if not force_active and allocation and allocation["intent"]["owner"] != owner:
                raise ValueError("owner label differs from the recorded applicant (use --force-active to override)")
            if self.adapter and hasattr(self.adapter, "retire_version"):
                self.adapter.retire_version(doc, version)
            else:
                row["status"] = "retired"
            self.event(
                self.ledger(doc),
                version,
                "retire",
                owner,
                reason=reason,
                previous_status=prev_status,
                force_active=bool(force_active),
            )
            self.validate(doc)
            atomic_write(self.path, doc)
            return self.describe(doc, version, include_bindings=True)

    def stale(self, *, days: float = 7.0, workstream: str | None = None, now: datetime | None = None) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        doc = self.load()
        self.validate(doc)
        return inspect_stale_versions(self.root, days=days, workstream=workstream, registry=self.path, now=now)


def command(args) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        cwd = Path.cwd().resolve()
        if args.version_action == "stale":
            proj = _parse_projection_scalars(cwd)
            days = args.days if args.days is not None else float(proj.get("versioning.stale_days", "7"))
            reg_path = resolve_registry_path(cwd, registry=args.registry, proj=proj)
            if not reg_path.is_file():
                result: Any = []
            else:
                try:
                    store = VersionStore(cwd, args.registry, args.adapter, timeout=args.lock_timeout)
                    result = store.stale(days=days, workstream=args.workstream)
                except ValueError:
                    # Allow read-only stale inspection on standalone .docops snapshots without adapter script
                    if args.adapter:
                        raise
                    result = inspect_stale_versions(cwd, days=days, workstream=args.workstream, registry=reg_path)
            print(json.dumps({"ok": True, "days": days, "count": len(result), "result": result}, ensure_ascii=False))
            return 0

        store = VersionStore(cwd, args.registry, args.adapter, timeout=args.lock_timeout)
        if args.version_action == "request":
            result = store.request(
                workstream=args.workstream,
                scope=args.scope,
                purpose=args.purpose,
                owner=args.owner,
                request_id=args.request_id,
                kind=args.kind,
                acceptance=args.acceptance,
            )
        elif args.version_action == "retire":
            result = store.retire(
                args.version,
                args.owner,
                args.reason,
                force_active=bool(args.force_active),
            )
        elif args.version_action in ("start", "finish", "note", "cancel"):
            result = store.change(args.version, args.version_action, args.owner, getattr(args, "message", None))
        else:
            doc = store.load()
            if not store.readonly or store.adapter or doc.get("schema_version") == "docops_versions_v1":
                store.validate(doc)
            if args.version_action == "show":
                result = store.describe(doc, args.version, include_bindings=True)
            elif args.version_action == "history":
                result = [
                    e for e in doc.get(LEDGER, {}).get("events", [])
                    if not args.version or e["version"] == args.version
                ]
            else:
                rows = [
                    r for r in doc["reservations"]
                    if (not args.workstream or r.get("workstream", "mainline") == args.workstream)
                    and (not args.status or r["status"] == args.status)
                ]
                result = [store.describe(doc, r["version"]) for r in rows[-args.limit:]]
        print(json.dumps({"ok": True, "result": result}, ensure_ascii=False))
        return 0
    except (ValueError, RuntimeError, OSError, json.JSONDecodeError) as error:
        print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False))
        return 2


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def non_negative_float(value: str) -> float:
    number = float(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be non-negative")
    return number


def add_parser(subparsers) -> None:
    root = subparsers.add_parser("version", help="allocate shared versions and inspect their ledger")
    commands = root.add_subparsers(dest="version_action", required=True)
    for name in ("request", "list", "show", "history", "stale", "start", "finish", "note", "cancel", "retire"):
        parser = commands.add_parser(name)
        parser.add_argument("--registry", help="override the shared project registry path")
        parser.add_argument("--adapter", help="existing registry's Python adapter")
        parser.add_argument("--lock-timeout", type=positive_int, default=15)
        parser.set_defaults(func=command)
        if name == "request":
            for field in ("workstream", "scope", "purpose", "owner", "request-id"):
                parser.add_argument("--" + field, required=True)
            parser.add_argument("--kind", choices=KINDS, default="conversion")
            parser.add_argument("--acceptance", action="append", default=[])
        elif name == "list":
            parser.add_argument("--workstream")
            parser.add_argument("--status", choices=STATUSES)
            parser.add_argument("--limit", type=positive_int, default=20)
        elif name == "stale":
            parser.add_argument("--days", type=non_negative_float, default=None)
            parser.add_argument("--workstream")
        elif name == "history":
            parser.add_argument("--version")
        elif name == "retire":
            parser.add_argument("version")
            parser.add_argument("--owner", required=True)
            parser.add_argument("--reason", required=True)
            parser.add_argument("--force-active", action="store_true")
        else:
            parser.add_argument("version")
            if name != "show":
                parser.add_argument("--owner", required=True)
            if name in ("note", "cancel"):
                parser.add_argument("--message", required=True)

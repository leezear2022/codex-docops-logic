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
import tempfile
import time


SLUG = re.compile(r"^[a-z0-9]+(?:_[a-z0-9]+)*$")
REQUEST_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,160}$")
VERSION = re.compile(r"^v([1-9][0-9]*)$")
LEDGER = "version_ledger"
KINDS = ("conversion", "infrastructure", "docs")
STATUSES = ("reserved", "active", "complete", "retired")


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def text_field(value, name, limit=2048):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{name} must be nonempty and at most {limit} characters")
    return value.strip()


@contextmanager
def transaction_lock(path, timeout=15.0):
    """Compatible with the repository O_EXCL registry lock. Never steal it."""
    lock = path.with_suffix(path.suffix + ".lock")
    deadline = time.monotonic() + timeout
    while True:
        try:
            descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"registry lock timeout: {lock}; existing owner was not removed")
            time.sleep(min(0.05, max(0, deadline - time.monotonic())))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(f"pid={os.getpid()}\n")
            stream.flush()
            os.fsync(stream.fileno())
        yield
    finally:
        lock.unlink()


def atomic_write(path, document):
    """Commit counter, request record and journal together; preserve old on error."""
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(document, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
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


class VersionStore:
    def __init__(self, root, registry=None, adapter=None, timeout=15):
        self.root = Path(root).resolve()
        existing = self.root / ".docops/experiment_versions.json"
        self.path = Path(registry).resolve() if registry else (
            existing if existing.exists() else self.root / ".docops/versions.json")
        self.timeout = timeout
        self.adapter = None
        if adapter:
            adapter_path = Path(adapter).resolve()
        elif self.path == existing:
            adapter_path = self.root / "ise14-nph/workspace/ISE/scripts/experiment_version_registry.py"
        else:
            adapter_path = None
        if adapter_path:
            if not adapter_path.is_file():
                raise ValueError("existing experiment registry requires its adapter; no second counter created")
            spec = importlib.util.spec_from_file_location("docops_version_registry_adapter", adapter_path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            self.adapter = module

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

    def receipt(self, version, scope):
        directory = ("ise14-nph/workspace/ISE/docs/experiments" if self.adapter
                     else ".docops/experiments")
        return f"{directory}/{version}_{scope}.md"

    @staticmethod
    def ledger(doc):
        return doc.setdefault(LEDGER, {"schema_version": 1, "requests": {}, "events": []})

    @staticmethod
    def event(ledger, version, action, owner, **details):
        ledger["events"].append(dict(sequence=len(ledger["events"]) + 1,
            timestamp=timestamp(), version=version, action=action, owner=owner, **details))

    def request(self, *, workstream, scope, purpose, owner, request_id, kind="conversion", acceptance=()):
        if not SLUG.fullmatch(workstream) or not SLUG.fullmatch(scope):
            raise ValueError("workstream/scope must use lowercase underscore slugs")
        if not REQUEST_ID.fullmatch(request_id) or kind not in KINDS:
            raise ValueError("invalid request ID or kind")
        intent = dict(workstream=workstream, scope=scope,
            purpose=text_field(purpose, "purpose"), owner=text_field(owner, "owner", 256),
            kind=kind, acceptance=[text_field(v, "acceptance") for v in acceptance])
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
            open_rows = [r for r in doc["reservations"] if r.get("workstream", "mainline") == workstream
                         and r["status"] in ("reserved", "active")]
            if open_rows:
                raise ValueError(f"workstream already has {open_rows[0]['version']}: "
                                 f"{open_rows[0]['scope']}; continue it, do not allocate another")
            if self.adapter:
                number = self.adapter.band_next_version(doc, workstream)
            else:
                number = doc["next_version"]
            version = f"v{number}"
            if self.adapter:
                self.adapter.reserve_version(doc, version=version, scope=scope, kind=kind,
                    receipt=self.receipt(version, scope), workstream=workstream)
            else:
                doc["reservations"].append(dict(version=version, scope=scope, kind=kind,
                    receipt=self.receipt(version, scope), workstream=workstream,
                    status="reserved", artifact_bindings=[]))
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
        notes = [e for e in doc.get(LEDGER, {}).get("events", [])
                 if e["version"] == version and e["action"] == "note"]
        result = dict(version=version, scope=row["scope"], workstream=row.get("workstream", "mainline"),
            kind=row["kind"], status=row["status"], receipt=row["receipt"],
            artifact_binding_count=len(row.get("artifact_bindings", [])),
            request_id=found[0] if found else None,
            purpose=found[1]["intent"]["purpose"] if found else None,
            owner=found[1]["intent"]["owner"] if found else None,
            requested_at=found[1]["requested_at"] if found else None,
            acceptance=found[1]["intent"]["acceptance"] if found else [],
            latest_note=notes[-1] if notes else None, registry=str(self.path), **extra)
        if include_bindings:
            result["artifact_bindings"] = row.get("artifact_bindings", [])
        return result

    def change(self, version, action, owner, message=None):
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
            allocation = next((r for r in doc.get(LEDGER, {}).get("requests", {}).values()
                               if r["version"] == version), None)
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


def command(args):
    try:
        store = VersionStore(Path.cwd(), args.registry, args.adapter, args.lock_timeout)
        if args.version_action == "request":
            result = store.request(workstream=args.workstream, scope=args.scope,
                purpose=args.purpose, owner=args.owner, request_id=args.request_id,
                kind=args.kind, acceptance=args.acceptance)
        elif args.version_action in ("start", "finish", "note", "cancel"):
            result = store.change(args.version, args.version_action, args.owner, getattr(args, "message", None))
        else:
            doc = store.load()
            store.validate(doc)
            if args.version_action == "show":
                result = store.describe(doc, args.version, include_bindings=True)
            elif args.version_action == "history":
                result = [e for e in doc.get(LEDGER, {}).get("events", [])
                          if not args.version or e["version"] == args.version]
            else:
                rows = [r for r in doc["reservations"]
                        if (not args.workstream or r.get("workstream", "mainline") == args.workstream)
                        and (not args.status or r["status"] == args.status)]
                result = [store.describe(doc, r["version"]) for r in rows[-args.limit:]]
        print(json.dumps({"ok": True, "result": result}, ensure_ascii=False))
        return 0
    except (ValueError, RuntimeError, OSError, json.JSONDecodeError) as error:
        print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False))
        return 2


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def add_parser(subparsers):
    root = subparsers.add_parser("version", help="allocate shared versions and inspect their ledger")
    commands = root.add_subparsers(dest="version_action", required=True)
    for name in ("request", "list", "show", "history", "start", "finish", "note", "cancel"):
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
        elif name == "history":
            parser.add_argument("--version")
        else:
            parser.add_argument("version")
            if name != "show":
                parser.add_argument("--owner", required=True)
            if name in ("note", "cancel"):
                parser.add_argument("--message", required=True)

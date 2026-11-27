---
name: docops-version
description: Allocate shared project experiment versions across concurrent conversations, record purpose and owner, and inspect allocation history. Roadmap versions remain under docops-rm.
---

# Shared experiment versions

Use the plugin's `scripts/dol.py version` CLI from the project root.

```bash
python <plugin-root>/scripts/dol.py version request \
  --workstream mmcm --scope integer_divider_source \
  --purpose "Derive integer divider fields and validate a vendor differential" \
  --owner mmcm-thread --request-id mmcm-integer-divider-001 \
  --acceptance "Predicted data bits match the normal vendor control"
```

- Do not read a next number and then reserve it yourself. Selection, reservation,
  purpose and journal commit happen inside one lock. Requests may queue briefly.
- Keep the request ID stable for retries of the same request. Same ID/same
  intent returns the original number; changed intent is rejected.
- An existing active/reserved scope in a workstream must be continued; do not
  mark it complete or invent another workstream merely to get a new number.
- `show VERSION` and `list --workstream NAME` show status and purpose;
  `history --version VERSION` shows allocation/lifecycle/notes made by this CLI.
- `start VERSION --owner NAME`, `note VERSION --owner NAME --message TEXT`, and
  `finish VERSION --owner NAME` record subsequent work. Finish requires the
  project's completion checks and receipt, not just a new number request.
- `cancel VERSION --owner NAME --message REASON` retires only an unstarted,
  unbound reservation. Its number stays consumed and its request remains logged.
- Owner is a recorded caller label, not an authentication mechanism.

An existing `.docops/experiment_versions.json` is reused with its repository
adapter; it is never duplicated into another counter. This includes the
offline-bundle adapter at `ise14-nph/workspace/ISE/scripts/experiment_version_registry.py`.
Other projects use `.docops/versions.json`; custom existing registries require
`--registry` and `--adapter`. Existing allocation-band policies are preserved.
Historical records are displayed without invented owner/time/purpose. Notes can
describe them now; lifecycle actions performed outside this CLI have no invented
journal history. Never delete a lock automatically or reset a counter on error.

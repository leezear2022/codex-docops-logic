#!/usr/bin/env python3
"""Opt-in bounded tool signature trace after supported tool calls.

By default (`telemetry.tool_trace: false`), PostToolUse is a fast zero-write no-op
and never appends `cmd` noise into semantic `.docops/ev.jsonl`.
"""

from __future__ import annotations

from hook_common import command_signature, has_docops, load_dol, read_hook_input, workspace


def main() -> int:
    data = read_hook_input()
    root = workspace(data)
    if not has_docops(root):
        return 0
    dol = load_dol()
    if not dol.projection_bool(root, "telemetry.tool_trace", False):
        return 0
    dol.append_tool_trace(
        root,
        cmd=command_signature(data),
        summary="PostToolUse",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

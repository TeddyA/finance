"""Shared contract for every pipeline tool (marketdata, news, ...).

Rules every tool follows, so an LLM or script can drive them all the same way:
  * stdout is exactly one JSON document; logs go to stderr.
  * Success: {"ok": true, "command", "data", "warnings"}.
    Failure: {"ok": false, "command", "error": {"code", "message", "hint"}}.
  * Exit codes: 0 ok, 2 usage/input, 3 provider/network error, 4 budget or rate limit.
  * Network commands support --dry-run (plan only, no calls).
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

EXIT_OK, EXIT_USAGE, EXIT_PROVIDER, EXIT_BUDGET = 0, 2, 3, 4


class ToolError(Exception):
    def __init__(self, code, message, hint="", exit_code=EXIT_USAGE):
        super().__init__(message)
        self.code, self.message, self.hint, self.exit_code = code, message, hint, exit_code


def log(msg):
    print(msg, file=sys.stderr)


def load_json(path, what):
    try:
        with open(path) as f:
            return json.load(f)
    except OSError as e:
        raise ToolError("FILE", f"cannot read {what}: {path} ({e.strerror})", "Check the path.")
    except ValueError as e:
        raise ToolError("FILE", f"{what} is not valid JSON: {e}", "Fix the file.")


def write_json_atomic(path, obj):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def _err(command, code, message, hint=""):
    print(json.dumps({"ok": False, "command": command,
                      "error": {"code": code, "message": message, "hint": hint}}))


def run_cli(build_parser, commands, argv=None, max_per_minute=None):
    """Parse args, run the chosen command, print the envelope, return the exit code."""
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as e:
        if e.code in (0, None):
            return EXIT_OK
        _err(None, "USAGE", "invalid arguments", "Run the tool with: describe")
        return EXIT_USAGE
    if max_per_minute is not None and getattr(args, "per_minute", 0) > max_per_minute:
        _err(args.command, "USAGE", f"--per-minute above provider limit of {max_per_minute}")
        return EXIT_USAGE
    try:
        data = commands[args.command](args)
        print(json.dumps({"ok": True, "command": args.command, "data": data, "warnings": []}))
        return EXIT_OK
    except ToolError as e:
        _err(args.command, e.code, e.message, e.hint)
        return e.exit_code

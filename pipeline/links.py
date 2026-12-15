#!/usr/bin/env python3
"""links: ticker -> https URL registry, kept out of the model's context.

The advisor never sees or writes URLs. The renderer attaches links after the model answers, and an
agent that wants one calls `get` (read-only, local, no network, no tokens spent on a registry dump).

Registry file (JSON):
  {"template": "https://finance.yahoo.com/quote/{ticker}",
   "links": {"ASML": "https://finance.yahoo.com/quote/ASML.AS"}}
`links` overrides the template per ticker. Only https is accepted. The registry lists tickers you
follow, so keep your real one outside the repo; config/links.example.json is synthetic.
"""
from __future__ import annotations

import argparse
import os
import sys
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from toolkit import ToolError, load_json, run_cli  # noqa: E402

DEFAULT_TEMPLATE = "https://finance.yahoo.com/quote/{ticker}"


def validate_template(template):
    if not str(template).startswith("https://") or "{ticker}" not in str(template):
        raise ToolError("INPUT", "template must start with https:// and contain {ticker}", "")
    return template


def load_registry(path):
    """Return (template, overrides). A missing path means defaults, not an error."""
    if not path:
        return DEFAULT_TEMPLATE, {}
    d = load_json(path, "links registry")
    template = validate_template(d.get("template", DEFAULT_TEMPLATE))
    overrides = d.get("links") or {}
    if not isinstance(overrides, dict):
        raise ToolError("INPUT", "'links' must be an object of ticker -> url", "")
    for t, u in overrides.items():
        if not str(u).startswith("https://"):
            raise ToolError("INPUT", f"link for {t} must be https", "Fix the registry.")
    return template, overrides


def resolve(tickers, template, overrides):
    """ticker -> URL. Tickers are URL-quoted in the template so they cannot alter the path."""
    return {t: overrides.get(t) or template.format(ticker=quote(t, safe="")) for t in tickers}


def cmd_describe(args):
    return {"tool": "links", "version": 1, "output": "single JSON envelope on stdout; logs on stderr",
            "exit_codes": {"0": "ok", "2": "usage or input error"},
            "commands": [
                {"name": "describe", "side_effects": "none", "network": False, "description": "Print this manifest."},
                {"name": "get", "side_effects": "none", "network": False,
                 "description": "Return URLs for the given tickers. Read-only and local. Call it only when a link is needed.",
                 "input_schema": {"type": "object", "required": ["tickers"],
                                  "properties": {"tickers": {"type": "string", "description": "comma-separated"},
                                                 "registry": {"type": "string"}}}},
                {"name": "check", "side_effects": "none", "network": False,
                 "description": "Validate the registry file (https only, template placeholder).",
                 "input_schema": {"type": "object", "properties": {"registry": {"type": "string"}}}}],
            "agent_notes": ["Never write a URL yourself. Ask this tool, or leave the link to the renderer."]}


def cmd_get(args):
    tickers = [t.strip() for t in args.tickers.split(",") if t.strip()]
    if not tickers:
        raise ToolError("INPUT", "no tickers given", "Pass --tickers A,B")
    template, overrides = load_registry(args.registry)
    return {"links": resolve(tickers, template, overrides),
            "from_override": sorted(t for t in tickers if t in overrides)}


def cmd_check(args):
    template, overrides = load_registry(args.registry)
    return {"template": template, "overrides": len(overrides), "valid": True}


COMMANDS = {"describe": cmd_describe, "get": cmd_get, "check": cmd_check}


def build_parser():
    p = argparse.ArgumentParser(prog="links", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("describe")
    sp = sub.add_parser("get")
    sp.add_argument("--tickers", required=True)
    sp.add_argument("--registry")
    sp = sub.add_parser("check")
    sp.add_argument("--registry")
    return p


def main(argv=None):
    return run_cli(build_parser, COMMANDS, argv)


if __name__ == "__main__":
    sys.exit(main())

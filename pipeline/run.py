#!/usr/bin/env python3
"""run: end-to-end advice pipeline. Market + portfolio + news -> privacy-checked payload -> advisor -> Signal.

Stages (each writes an artifact to runs/<run_id>/):
  snapshot  read the bank export, map to tickers, assign private P-refs         -> local_snapshot.json
  market    marketdata.py analyze (optionally fetch first)                       -> analysis.json
  news      news.py digest (optionally fetch first)                              -> digest.json
  payload   allowlist + rounding + privacy check (the ONLY thing the model sees) -> payload.json
  advise    advisor adapter, then schema validation                              -> advice_raw.json, advice.json
  render    short Signal text (tickers, never refs)                              -> message.txt
  notify    dryrun outbox or signal-cli                                          -> status.json

--dry-run: no network fetch, no model call (fake advisor), no message sent (outbox only).
Same JSON envelope contract as the other tools. See pipeline/README.md.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from toolkit import ToolError, load_json, log, run_cli, write_json_atomic  # noqa: E402
from payload import assign_refs, build_payload, check_payload, render_messages, validate_advice  # noqa: E402
from links import load_registry, resolve  # noqa: E402
from advisors import make_advisor  # noqa: E402
from notify import make_notifier, send_many  # noqa: E402

DEFAULT_CONFIG = os.path.expanduser("~/.config/bourso-pipeline/pipeline.local.json")
BENCHMARKS = ["SPY", "QQQ", "SMH", "URTH"]
ACCOUNT_TAG = {"PEA": "PEA", "PEA-PME": "PEA-PME", "CTO": "CTO"}


class StageError(ToolError):
    def __init__(self, code, message, hint=""):
        super().__init__(code, message, hint, exit_code=3)


def call_tool(script, args):
    """Run a sibling tool and return its `data`. The tool's stdout is one JSON envelope."""
    cmd = [sys.executable, os.path.join(HERE, script)] + args
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    try:
        env = json.loads(out.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise StageError("TOOL_OUTPUT", f"{script} produced no JSON envelope", out.stderr[-200:])
    if not env.get("ok"):
        e = env.get("error", {})
        raise StageError(f"{script}:{e.get('code')}", e.get("message", ""), e.get("hint", ""))
    return env["data"]


def load_config(path):
    cfg = load_json(path, "pipeline config")
    for k in ("instruments", "portfolio", "market_cache", "news_cache", "feeds", "runs_dir"):
        if not cfg.get(k):
            raise ToolError("CONFIG", f"config missing '{k}'", "See config/pipeline.example.json")
    return cfg


def load_instruments(path):
    return load_json(path, "instruments file").get("instruments", [])


def snapshot(cfg, run_id):
    """Map bank holdings to tickers. Bank symbols stay in the local snapshot only."""
    port = load_json(cfg["portfolio"], "portfolio export")
    inst = {i["bank_symbol"]: i for i in load_instruments(cfg["instruments"]) if i.get("bank_symbol")}
    rows, unmapped = [], 0
    for acc in port.get("investment_accounts", []):
        for pos in acc.get("positions", []):
            i = inst.get(pos.get("symbol"))
            if not i:
                unmapped += 1
                continue
            rows.append({"ticker": i["ticker"], "bank_symbol": pos["symbol"], "account": ACCOUNT_TAG.get(acc.get("kind"), "other"),
                         "value_eur": pos.get("value_eur", 0), "weight_pct": pos.get("weight_pct", 0),
                         "return_since_buy_pct": pos.get("gain_loss_pct"), "day_pct": pos.get("day_change_pct")})
    refs = assign_refs([r["ticker"] for r in rows], seed=run_id)
    for r in rows:
        r["ref"] = refs[r["ticker"]]
    inv = port.get("investments_value_eur") or 0
    cash_pct = 100 * port.get("cash_in_investment_accounts_eur", 0) / inv if inv else 0.0
    return {"as_of": dt.datetime.fromtimestamp(port.get("generated_at", 0), dt.timezone.utc).isoformat(),
            "positions": rows, "cash_pct": cash_pct, "unmapped_holdings": unmapped}


def link_tickers(instruments, overrides):
    """Tickers that get a link: skipped instruments (no real quote page) only when an override exists."""
    return [i["ticker"] for i in instruments if not i.get("skip") or i["ticker"] in overrides]


def keepalive_if_due(cfg, notifier, force=False):
    """Run `signal-cli receive` when the last one is older than notify.keepalive_hours (default 20).

    Signal can drop accounts that never fetch messages. Incoming content is discarded: the bot does not
    read or act on replies. A failure is reported but never blocks sending.
    """
    if getattr(notifier, "name", "") != "signal":
        return {"skipped": "notifier is not signal"}
    state = os.path.join(cfg["runs_dir"], "_signal_keepalive.json")
    hours = cfg.get("notify", {}).get("keepalive_hours", 20)
    try:
        with open(state) as f:
            last = json.load(f).get("last", 0)
    except (OSError, ValueError):
        last = 0
    if not force and time.time() - last < hours * 3600:
        return {"skipped": f"done {round((time.time() - last) / 3600, 1)}h ago"}
    try:
        res = notifier.receive()
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "error": str(e)[:120]}
    write_json_atomic(state, {"last": time.time()})
    return {"ok": True, **res}


def run_pipeline(cfg, *, advisor_name=None, notify_name=None, refresh=False, dry_run=False):
    run_id = dt.datetime.now().strftime("%Y%m%dT%H%M%S")
    run_dir = os.path.join(cfg["runs_dir"], run_id)
    os.makedirs(run_dir, exist_ok=True)
    stages = {}

    # snapshot
    snap = snapshot(cfg, run_id)
    write_json_atomic(os.path.join(run_dir, "local_snapshot.json"), snap)
    stages["snapshot"] = {"positions": len(snap["positions"]), "unmapped": snap["unmapped_holdings"]}
    if not snap["positions"]:
        raise StageError("SNAPSHOT", "no mapped holdings", "Check the instruments file bank_symbol entries.")

    # market
    cache = cfg["market_cache"]
    if refresh and not dry_run:
        fetch = call_tool("marketdata.py", ["fetch", "--instruments", cfg["instruments"], "--cache", cache])
        stages["market_fetch"] = {"fetched": len(fetch.get("fetched", [])), "failed": fetch.get("failed", [])}
    analysis = call_tool("marketdata.py", ["analyze", "--instruments", cfg["instruments"], "--cache", cache,
                                           "--portfolio", cfg["portfolio"], "--window", "250"])
    analysis["skipped_tickers"] = [s["ticker"] for s in analysis.get("skipped", [])]
    write_json_atomic(os.path.join(run_dir, "analysis.json"), analysis)
    stages["market"] = {"observations": analysis["observations"], "skipped": analysis["skipped_tickers"]}

    # news
    if refresh and not dry_run:
        nf = call_tool("news.py", ["fetch", "--feeds", cfg["feeds"], "--instruments", cfg["instruments"],
                                   "--cache", cfg["news_cache"]])
        stages["news_fetch"] = {"fetched": len(nf.get("fetched", [])), "failed": len(nf.get("failed", []))}
    digest = call_tool("news.py", ["digest", "--instruments", cfg["instruments"], "--cache", cfg["news_cache"],
                                   "--portfolio", cfg["portfolio"]])
    write_json_atomic(os.path.join(run_dir, "digest.json"), digest)
    stages["news"] = {"items": digest["items_after_dedupe"], "tokens_est": digest["llm_text_tokens_est"]}

    # payload
    inst = load_instruments(cfg["instruments"])
    labels = {i["ticker"]: i.get("label", i["ticker"]) for i in inst}
    watch_tickers = {i["ticker"] for i in inst if i.get("watch")}
    flags = {i["ticker"]: i["flags"] for i in inst if i.get("flags")}
    held = []
    total = sum(r["value_eur"] for r in snap["positions"]) or 1
    for r in snap["positions"]:
        held.append({**r, "weight_pct": 100 * r["value_eur"] / total})
    payload = build_payload(as_of=dt.datetime.now(dt.timezone.utc).isoformat(), profile=cfg.get("profile", {}),
                            positions=held, analysis=analysis, digest=digest, cash_pct=snap["cash_pct"],
                            benchmarks=BENCHMARKS, watch_labels=labels, watch_tickers=watch_tickers,
                            unlisted=snap["unmapped_holdings"], flags=flags, holdings_as_of=snap["as_of"])
    problems = check_payload(payload, cfg.get("redact_terms", []))
    if problems:
        raise StageError("PRIVACY", "payload blocked: " + ", ".join(problems),
                         "Nothing was sent. Fix the source data or the redact list.")
    write_json_atomic(os.path.join(run_dir, "payload.json"), payload)
    stages["payload"] = {"bytes": len(json.dumps(payload)), "positions": len(payload["positions"]),
                         "watchlist": len(payload["watchlist"])}

    # advise
    adv_cfg = dict(cfg.get("advisor", {}))
    if advisor_name:
        adv_cfg["adapter"] = advisor_name
    if dry_run:
        adv_cfg["adapter"] = "fake"
    lang = cfg.get("message_language", "en")
    adv_cfg.setdefault("language", {"en": "English", "fr": "French"}.get(lang, "English"))
    advisor = make_advisor(adv_cfg)
    raw = advisor.advise(payload, cfg.get("profile", {}))
    write_json_atomic(os.path.join(run_dir, "advice_raw.json"), raw)
    advice, problems = validate_advice(raw, payload)
    if advice is None:
        raise StageError("ADVICE", "model output rejected: " + "; ".join(problems))
    write_json_atomic(os.path.join(run_dir, "advice.json"), {**advice, "problems": problems})
    stages["advise"] = {"adapter": advisor.name, "ideas": len(advice["ideas"]), "problems": problems}
    if getattr(advisor, "last_usage", None):
        stages["advise"]["usage"] = advisor.last_usage

    # render and notify
    template, overrides = load_registry(cfg.get("links_file"))
    links = resolve(link_tickers(inst, overrides), template, overrides)
    msgs = render_messages(advice, lang=lang, links=links, max_chars=cfg.get("message_max_chars", 400))
    with open(os.path.join(run_dir, "message.txt"), "w") as f:
        f.write("\n\n--- next message ---\n\n".join(msgs))
    nt_cfg = dict(cfg.get("notify", {}))
    if notify_name:
        nt_cfg["adapter"] = notify_name
    if dry_run:
        nt_cfg["adapter"] = "dryrun"
    notifier = make_notifier(nt_cfg, os.path.join(run_dir, "outbox"))
    stages["keepalive"] = keepalive_if_due(cfg, notifier)
    sent = send_many(notifier, msgs, {"run_id": run_id})
    stages["notify"] = {"adapter": notifier.name, **sent}
    status = {"run_id": run_id, "dry_run": dry_run, "stages": stages, "run_dir": run_dir}
    write_json_atomic(os.path.join(run_dir, "status.json"), status)
    return status


def cmd_describe(args):
    return {"tool": "run", "version": 1, "output": "single JSON envelope on stdout; logs on stderr",
            "exit_codes": {"0": "ok", "2": "usage or config error", "3": "tool or provider error",
                           "4": "budget"},
            "commands": [
                {"name": "run", "side_effects": "reads local data; may fetch market/news; may call advisor; may send Signal",
                 "network": True, "description": "Run the whole pipeline once. Use --dry-run first.",
                 "input_schema": {"type": "object", "properties": {
                     "config": {"type": "string"}, "advisor": {"type": "string", "enum": ["fake", "claude_cli"]},
                     "notify": {"type": "string", "enum": ["dryrun", "signal"]},
                     "refresh": {"type": "boolean"}, "dry_run": {"type": "boolean"}}}},
                {"name": "keepalive", "side_effects": "runs signal-cli receive, discards content", "network": True,
                 "description": "Fetch pending Signal messages so the bot account is not dropped. Safe to run daily from a timer.",
                 "input_schema": {"type": "object", "properties": {"config": {"type": "string"}, "force": {"type": "boolean"}}}}],
            "agent_notes": ["The model only receives runs/<id>/payload.json. Never send local_snapshot.json anywhere.",
                            "Advice is suggestions for a human; nothing places orders."]}


def cmd_keepalive(args):
    cfg = load_config(args.config or DEFAULT_CONFIG)
    nt_cfg = dict(cfg.get("notify", {}))
    nt_cfg["adapter"] = "signal"
    notifier = make_notifier(nt_cfg, os.path.join(cfg["runs_dir"], "_outbox"))
    res = keepalive_if_due(cfg, notifier, force=args.force)
    if res.get("ok") is False:
        raise StageError("KEEPALIVE", res.get("error", "receive failed"), "Check signal-cli registration.")
    return res


def cmd_run(args):
    cfg = load_config(args.config or DEFAULT_CONFIG)
    log(f"run start (dry_run={args.dry_run})")
    return run_pipeline(cfg, advisor_name=args.advisor, notify_name=args.notify,
                        refresh=args.refresh, dry_run=args.dry_run)


def build_parser():
    import argparse
    p = argparse.ArgumentParser(prog="run", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("describe")
    sp = sub.add_parser("keepalive", help="fetch pending Signal messages so the account stays active")
    sp.add_argument("--config")
    sp.add_argument("--force", action="store_true", help="ignore the keepalive_hours interval")
    sp = sub.add_parser("run")
    sp.add_argument("--config")
    sp.add_argument("--advisor", choices=["fake", "claude_cli"])
    sp.add_argument("--notify", choices=["dryrun", "signal"])
    sp.add_argument("--refresh", action="store_true", help="fetch market and news first (uses API budget)")
    sp.add_argument("--dry-run", action="store_true", help="no fetch, fake advisor, outbox only")
    return p


COMMANDS = {"describe": cmd_describe, "run": cmd_run, "keepalive": cmd_keepalive}


def main(argv=None):
    return run_cli(build_parser, COMMANDS, argv)


if __name__ == "__main__":
    sys.exit(main())

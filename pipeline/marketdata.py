#!/usr/bin/env python3
"""marketdata: market-data and portfolio-risk tool, built to be driven by an LLM or script.

Design rules (for humans and agents):
  * stdout is ALWAYS exactly one JSON document. Logs go to stderr. Never parse stderr.
  * Envelope: {"ok": true, "command": ..., "data": {...}, "warnings": [...]}
              {"ok": false, "command": ..., "error": {"code", "message", "hint"}}
  * Exit codes: 0 ok, 2 bad usage or input, 3 provider error, 4 budget or rate limit.
  * Every command that calls the network supports --dry-run (no calls, no credits).
  * Calls are rate limited (default 6 per minute, below the provider's 8) and capped per
    day (default 600 of 800). The limiter state is shared by all processes via a lock file.
  * Secrets are read from env TWELVEDATA_API_KEY or ~/.config/bourso-pipeline/twelvedata.key
    and never printed.
  * Only public identifiers (tickers) are sent to the provider. Amounts never leave the
    machine; weights are read locally from the portfolio file.

Run `marketdata.py describe` for a machine-readable tool manifest.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import math
import os
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from toolkit import (EXIT_BUDGET, EXIT_OK, EXIT_PROVIDER, EXIT_USAGE, ToolError,  # noqa: E402
                     load_json, log, run_cli)

KEY_FILE = os.path.expanduser("~/.config/bourso-pipeline/twelvedata.key")
DEFAULT_CACHE = os.path.expanduser("~/.cache/bourso-pipeline")
FX_SYMBOL = "EUR/USD"


# ------------------------------------------------------------------ rate limiting
class Limiter:
    """Sliding-window per-minute limiter plus a daily cap, persisted and process-safe."""

    def __init__(self, cache_dir, per_minute=6, daily_cap=600):
        self.dir, self.per_minute, self.daily_cap = cache_dir, per_minute, daily_cap
        os.makedirs(cache_dir, exist_ok=True)
        self.state_path = os.path.join(cache_dir, "_limiter.json")
        self.lock_path = os.path.join(cache_dir, "_limiter.lock")

    def _load(self):
        try:
            with open(self.state_path) as f:
                s = json.load(f)
        except (OSError, ValueError):
            s = {}
        today = dt.date.today().isoformat()
        if s.get("day") != today:
            s = {"day": today, "day_calls": 0, "calls": []}
        s.setdefault("calls", [])
        return s

    def _save(self, s):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(s, f)
        os.replace(tmp, self.state_path)

    def status(self):
        s = self._load()
        now = time.time()
        recent = [t for t in s["calls"] if now - t < 60]
        return {"day": s["day"], "calls_today": s["day_calls"], "daily_cap": self.daily_cap,
                "calls_last_minute": len(recent), "per_minute_cap": self.per_minute}

    def acquire(self):
        """Block until a call is allowed, then record it. Raises ToolError on daily cap."""
        with open(self.lock_path, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            while True:
                s = self._load()
                if s["day_calls"] >= self.daily_cap:
                    raise ToolError("DAILY_BUDGET", f"daily cap of {self.daily_cap} calls reached",
                                    "Retry tomorrow or raise --daily-cap (provider limit is 800).", EXIT_BUDGET)
                now = time.time()
                s["calls"] = [t for t in s["calls"] if now - t < 60]
                if len(s["calls"]) < self.per_minute:
                    s["calls"].append(now)
                    s["day_calls"] += 1
                    self._save(s)
                    return
                wait = 60 - (now - min(s["calls"])) + 0.5
                log(f"rate limit: waiting {wait:.0f}s")
                time.sleep(max(wait, 1))


# ------------------------------------------------------------------ providers
class TwelveData:
    name = "twelvedata"
    base = "https://api.twelvedata.com/"

    def __init__(self, limiter):
        self.limiter = limiter
        self.key = os.environ.get("TWELVEDATA_API_KEY")
        if not self.key and os.path.exists(KEY_FILE):
            with open(KEY_FILE) as f:
                self.key = f.read().strip()

    def require_key(self):
        if not self.key:
            raise ToolError("NO_KEY", "no API key found",
                            f"Set TWELVEDATA_API_KEY or write the key to {KEY_FILE} (mode 600).")

    def _get(self, path, **params):
        self.require_key()
        params["apikey"] = self.key
        url = self.base + path + "?" + urllib.parse.urlencode(params)
        for attempt in (1, 2):
            self.limiter.acquire()
            try:
                with urllib.request.urlopen(url, timeout=30) as r:
                    body = json.load(r)
            except urllib.error.HTTPError as e:
                try:
                    body = json.loads(e.read().decode())
                except ValueError:
                    body = {"status": "error", "code": e.code, "message": str(e.reason)}
            except (urllib.error.URLError, TimeoutError) as e:
                raise ToolError("NETWORK", f"network error: {e}", "Check connectivity.", EXIT_PROVIDER)
            if body.get("status") == "error":
                code = int(body.get("code", 0) or 0)
                if code == 429 and attempt == 1:
                    log("provider returned 429; backing off 65s")
                    time.sleep(65)
                    continue
                msg = str(body.get("message", ""))[:200].replace(self.key, "***")
                if code == 429:
                    raise ToolError("RATE_LIMIT", msg, "Wait a minute and retry.", EXIT_BUDGET)
                if "plan" in msg.lower() or "upgrad" in msg.lower():
                    raise ToolError("PLAN", msg, "Symbol needs a paid plan. Use a US-listed proxy or upgrade.", EXIT_PROVIDER)
                if code in (400, 404):
                    raise ToolError("NOT_FOUND", msg, "Check ticker and mic_code.", EXIT_PROVIDER)
                if code in (401, 403):
                    raise ToolError("AUTH_OR_PLAN", msg, "Key invalid or symbol not on this plan.", EXIT_PROVIDER)
                raise ToolError("PROVIDER", msg or f"provider error {code}", "", EXIT_PROVIDER)
            return body
        raise ToolError("RATE_LIMIT", "rate limited twice", "Wait and retry.", EXIT_BUDGET)

    def history(self, symbol, mic=None, outputsize=260):
        q = dict(symbol=symbol, interval="1day", outputsize=outputsize, order="ASC")
        if mic:
            q["mic_code"] = mic
        body = self._get("time_series", **q)
        meta = body.get("meta", {})
        bars = [[v["datetime"][:10], float(v["close"])] for v in body.get("values", [])]
        bars.sort()
        return {"symbol": symbol, "mic": mic, "currency": meta.get("currency"),
                "exchange": meta.get("exchange"), "bars": bars}


PROVIDERS = {"twelvedata": TwelveData}


# ------------------------------------------------------------------ cache
def cache_path(cache_dir, symbol, mic):
    safe = (symbol + "_" + (mic or "")).replace("/", "-").replace(":", "-")
    return os.path.join(cache_dir, "series", safe + ".json")


def read_series(cache_dir, symbol, mic):
    try:
        with open(cache_path(cache_dir, symbol, mic)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write_series(cache_dir, series):
    p = cache_path(cache_dir, series["symbol"], series.get("mic"))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    series["fetched_on"] = dt.date.today().isoformat()
    with open(p, "w") as f:
        json.dump(series, f)


# ------------------------------------------------------------------ instruments
def load_instruments(path):
    d = load_json(path, "instruments file")
    items = d.get("instruments")
    if not isinstance(items, list) or not items:
        raise ToolError("INPUT", "instruments file needs a non-empty 'instruments' list", "See config/instruments.example.json.")
    for i in items:
        for k in ("ticker", "currency"):
            if not i.get(k):
                raise ToolError("INPUT", f"instrument missing '{k}': {i}", "")
    return items, d.get("benchmarks", [])


def targets(items, benchmarks, only=None):
    """All (label, symbol, mic) series needed, including FX and benchmarks."""
    out = {}
    for i in items:
        if i.get("skip"):
            continue
        out[i["ticker"] + "|" + (i.get("mic") or "")] = (i["ticker"], i.get("mic"))
    for b in benchmarks:
        out[b["ticker"] + "|" + (b.get("mic") or "")] = (b["ticker"], b.get("mic"))
    if any(i["currency"] == "USD" and not i.get("skip") for i in items):
        out[FX_SYMBOL + "|"] = (FX_SYMBOL, None)
    res = list(out.values())
    if only:
        res = [t for t in res if t[0] in only]
    return res


# ------------------------------------------------------------------ analytics (pure)
def to_returns(bars):
    out = {}
    for (d0, p0), (d1, p1) in zip(bars, bars[1:]):
        if p0 > 0 and p1 > 0:
            out[d1] = math.log(p1 / p0)
    return out


def to_eur(bars, fx_bars):
    fx = dict(fx_bars)
    return [[d, p / fx[d]] for d, p in bars if d in fx]


def price_metrics(bars):
    """Trend and momentum from a price series (oldest first). Fractions, not percents; None if too short."""
    px = [p for _, p in bars]
    if len(px) < 64:
        return {}
    last = px[-1]
    out = {"ret_1m": round(last / px[-22] - 1, 4), "ret_3m": round(last / px[-64] - 1, 4)}
    hi = max(px[-252:])
    out["dd_52w"] = round(last / hi - 1, 4)
    if len(px) >= 200:
        ma = sum(px[-200:]) / 200
        out["vs_ma200"] = round(last / ma - 1, 4)
    return out


def cov(a, b):
    return statistics.covariance(a, b)


def analyze_returns(rets, weights, bench_names, min_obs=60):
    """rets: {name: {date: logret}}. weights: {name: weight} (sums to ~1 on analysed set)."""
    names = sorted(rets)
    dates = sorted(set.intersection(*[set(rets[n]) for n in names])) if names else []
    if len(dates) < min_obs:
        raise ToolError("DATA", f"only {len(dates)} common trading days (< {min_obs})",
                        "Fetch more history or drop short-history instruments.")
    cols = {n: [rets[n][d] for d in dates] for n in names}
    ann = math.sqrt(252)
    vol = {n: statistics.stdev(cols[n]) * ann for n in names}
    corr = {a: {b: round(statistics.correlation(cols[a], cols[b]), 3) for b in names} for a in names}
    beta = {}
    for b in bench_names:
        if b in cols:
            vb = statistics.variance(cols[b])
            beta[b] = {n: round(cov(cols[n], cols[b]) / vb, 3) for n in names}
    held = [n for n in names if n in weights]
    wsum = sum(weights[n] for n in held)
    w = {n: weights[n] / wsum for n in held} if wsum else {}
    result = {"observations": len(dates), "from": dates[0], "to": dates[-1],
              "annualized_vol": {n: round(vol[n], 3) for n in names}}
    if w:
        sigma_w = {i: sum(w[j] * cov(cols[i], cols[j]) for j in held) for i in held}
        var_p = sum(w[i] * sigma_w[i] for i in held)
        result["portfolio"] = {"annualized_vol": round(math.sqrt(var_p) * ann, 3),
                               "weights_normalised_over_analysed_set": {n: round(w[n], 4) for n in held}}
        result["risk_contribution_pct"] = {i: round(100 * w[i] * sigma_w[i] / var_p, 1) for i in held}
        result["portfolio"]["beta"] = {b: round(sum(w[n] * beta[b][n] for n in held), 3) for b in beta}
        port = [sum(w[n] * cols[n][k] for n in held) for k in range(len(dates))]
        result["watchlist_corr_to_portfolio"] = {
            n: round(statistics.correlation(cols[n], port), 3) for n in names if n not in w}
    result["beta"] = beta
    result["correlation"] = corr
    return result


# ------------------------------------------------------------------ commands
def cmd_describe(args):
    return {"tool": "marketdata", "version": 1, "output": "single JSON envelope on stdout; logs on stderr",
            "exit_codes": {"0": "ok", "2": "usage or input error", "3": "provider error", "4": "budget or rate limit"},
            "commands": [
                {"name": "describe", "side_effects": "none", "network": False,
                 "description": "Print this manifest."},
                {"name": "budget", "side_effects": "none", "network": False,
                 "description": "Show API calls used today and in the last minute.",
                 "input_schema": {"type": "object", "properties": {"cache": {"type": "string"}}}},
                {"name": "probe", "side_effects": "1 provider call", "network": True,
                 "description": "Check that one ticker is available from the provider.",
                 "input_schema": {"type": "object", "required": ["symbol"],
                                  "properties": {"symbol": {"type": "string"}, "mic": {"type": "string"}}}},
                {"name": "fetch", "side_effects": "provider calls, writes cache", "network": True,
                 "description": "Download daily closes for all instruments, benchmarks and EUR/USD. Skips fresh cache. Use --dry-run first.",
                 "input_schema": {"type": "object", "required": ["instruments"],
                                  "properties": {"instruments": {"type": "string"}, "days": {"type": "integer", "default": 380},
                                                 "only": {"type": "array", "items": {"type": "string"}},
                                                 "dry_run": {"type": "boolean"}, "force": {"type": "boolean"}}}},
                {"name": "analyze", "side_effects": "none", "network": False,
                 "description": "Correlation matrix, beta to benchmarks, volatility and risk contribution in EUR from cached data.",
                 "input_schema": {"type": "object", "required": ["instruments"],
                                  "properties": {"instruments": {"type": "string"}, "portfolio": {"type": "string"},
                                                 "window": {"type": "integer", "default": 250}}}}]}


def cmd_budget(args):
    return Limiter(args.cache, args.per_minute, args.daily_cap).status()


def cmd_probe(args):
    prov = PROVIDERS[args.provider](Limiter(args.cache, args.per_minute, args.daily_cap))
    if args.dry_run:
        return {"dry_run": True, "calls": 1}
    s = prov.history(args.symbol, args.mic, outputsize=2)
    return {"symbol": args.symbol, "exchange": s["exchange"], "currency": s["currency"], "last": s["bars"][-1] if s["bars"] else None}


def cmd_fetch(args):
    items, benches = load_instruments(args.instruments)
    only = set(args.only.split(",")) if args.only else None
    want = targets(items, benches, only)
    today = dt.date.today().isoformat()
    todo, fresh = [], []
    for sym, mic in want:
        s = read_series(args.cache, sym, mic)
        (fresh if (s and s.get("fetched_on") == today and not args.force) else todo).append((sym, mic))
    lim = Limiter(args.cache, args.per_minute, args.daily_cap)
    minutes = math.ceil(len(todo) / args.per_minute)
    plan = {"to_fetch": [f"{s}:{m}" if m else s for s, m in todo], "fresh_in_cache": len(fresh),
            "calls": len(todo), "estimated_minutes": minutes, "limiter": lim.status()}
    if args.dry_run or not todo:
        plan["dry_run"] = bool(args.dry_run)
        return plan
    prov = PROVIDERS[args.provider](lim)
    prov.require_key()
    ok, failed = [], []
    for sym, mic in todo:
        try:
            write_series(args.cache, prov.history(sym, mic, outputsize=args.days))
            ok.append(sym)
            log(f"fetched {sym}")
        except ToolError as e:
            if e.code in ("DAILY_BUDGET", "RATE_LIMIT", "NO_KEY"):
                raise
            failed.append({"symbol": sym, "mic": mic, "code": e.code, "message": e.message})
    plan.update({"fetched": ok, "failed": failed})
    return plan


def cmd_analyze(args):
    items, benches = load_instruments(args.instruments)
    held_w = {}
    if args.portfolio:
        p = load_json(args.portfolio, "portfolio file")
        for acc in p.get("investment_accounts", []):
            for pos in acc.get("positions", []):
                sym = pos.get("symbol")
                if sym:
                    held_w[sym] = held_w.get(sym, 0) + pos.get("value_eur", 0)
    fx = read_series(args.cache, FX_SYMBOL, None)
    rets, weights, skipped, bench_names, px = {}, {}, [], [], {}
    for i in items:
        if i.get("skip"):
            skipped.append({"ticker": i["ticker"], "reason": i.get("skip_reason", "flagged skip")})
            continue
        s = read_series(args.cache, i["ticker"], i.get("mic"))
        if not s or not s["bars"]:
            skipped.append({"ticker": i["ticker"], "reason": "no cached data; run fetch"})
            continue
        bars = s["bars"][-(args.window + 1):]
        if i["currency"] == "USD":
            if not fx:
                skipped.append({"ticker": i["ticker"], "reason": "USD instrument but EUR/USD not cached"})
                continue
            bars = to_eur(bars, fx["bars"])
        rets[i["ticker"]] = to_returns(bars)
        px[i["ticker"]] = bars
        if i.get("bank_symbol") and held_w.get(i["bank_symbol"]):
            weights[i["ticker"]] = held_w[i["bank_symbol"]]
    for b in benches:
        s = read_series(args.cache, b["ticker"], b.get("mic"))
        if not s or not s["bars"]:
            skipped.append({"ticker": b["ticker"], "reason": "benchmark not cached"})
            continue
        bars = s["bars"][-(args.window + 1):]
        if b["currency"] == "USD":
            if not fx:
                skipped.append({"ticker": b["ticker"], "reason": "EUR/USD not cached"})
                continue
            bars = to_eur(bars, fx["bars"])
        rets[b["ticker"]] = to_returns(bars)
        px[b["ticker"]] = bars
        bench_names.append(b["ticker"])
    if not rets:
        raise ToolError("DATA", "no cached series to analyse", "Run fetch first.")
    res = analyze_returns(rets, weights, bench_names, min_obs=args.min_obs)
    res["skipped"] = skipped
    res["price_metrics"] = {n: price_metrics(b) for n, b in px.items()}
    res["currency_note"] = "Returns are log returns in EUR (USD series converted with EUR/USD)."
    return res


COMMANDS = {"describe": cmd_describe, "budget": cmd_budget, "probe": cmd_probe,
            "fetch": cmd_fetch, "analyze": cmd_analyze}


def build_parser():
    p = argparse.ArgumentParser(prog="marketdata", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp):
        sp.add_argument("--cache", default=DEFAULT_CACHE)
        sp.add_argument("--provider", default="twelvedata", choices=sorted(PROVIDERS))
        sp.add_argument("--per-minute", type=int, default=6)
        sp.add_argument("--daily-cap", type=int, default=600)
        sp.add_argument("--dry-run", action="store_true")

    sub.add_parser("describe")
    common(sub.add_parser("budget"))
    sp = sub.add_parser("probe"); common(sp)
    sp.add_argument("symbol"); sp.add_argument("--mic")
    sp = sub.add_parser("fetch"); common(sp)
    sp.add_argument("--instruments", required=True)
    sp.add_argument("--days", type=int, default=380)
    sp.add_argument("--only"); sp.add_argument("--force", action="store_true")
    sp = sub.add_parser("analyze"); common(sp)
    sp.add_argument("--instruments", required=True)
    sp.add_argument("--portfolio")
    sp.add_argument("--window", type=int, default=250)
    sp.add_argument("--min-obs", type=int, default=60)
    return p


def main(argv=None):
    return run_cli(build_parser, COMMANDS, argv, max_per_minute=8)


if __name__ == "__main__":
    sys.exit(main())

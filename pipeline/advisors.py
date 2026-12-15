"""Advisor adapters. Each takes the payload and returns the raw model output (a dict).

The rest of the pipeline only sees `advise(payload, profile) -> dict`. Swapping the model is a
config change. `fake` is deterministic and makes no network call, for dry runs and tests.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile

PROMPT_VERSION = "advisor_v2"
PROMPT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompts", PROMPT_VERSION + ".md")


class FakeAdvisor:
    """Rule-based stand-in (no network). Reads the deterministic signals and writes short French ideas."""
    name = "fake"

    def advise(self, payload, profile=None):
        pos, watch = payload["positions"], payload["watchlist"]
        ideas = []
        for p in sorted(pos, key=lambda p: p.get("risk_share_pct") or 0, reverse=True)[:2]:
            if "high_risk_share" in p.get("signals", []):
                ideas.append({"kind": "review", "ref": p["ref"], "ticker": None, "confidence": "high",
                              "text": f"{p['risk_share_pct']}% of portfolio risk from {p['weight_pct']}% of weight. "
                                      f"Worth reviewing whether the thesis still holds."})
        for p in sorted(pos, key=lambda p: p["dd_52w_pct"] if p.get("dd_52w_pct") is not None else 0):
            if len(ideas) >= 3:
                break
            if "leveraged" in p.get("signals", []):
                ideas.append({"kind": "review", "ref": p["ref"], "ticker": None, "confidence": "high",
                              "text": "Leveraged product with daily reset: multi-week performance drifts from the index."})
            elif "deep_drawdown" in p.get("signals", []):
                ideas.append({"kind": "review", "ref": p["ref"], "ticker": None, "confidence": "medium",
                              "text": f"{abs(p['dd_52w_pct'])}% below its 52-week high. Worth reviewing whether the original thesis holds."})
        good = ("negative_corr", "diversifier", "pullback_in_uptrend", "strong_momentum")
        cand = [w for w in watch if any(s in good for s in w["signals"])]
        cand.sort(key=lambda w: -sum(s in good for s in w["signals"]))
        for w in cand[:3]:
            why = []
            if "negative_corr" in w["signals"] or "diversifier" in w["signals"]:
                why.append(f"correlation {w['corr_to_portfolio']} with the portfolio")
            if "pullback_in_uptrend" in w["signals"]:
                why.append("pullback inside an uptrend")
            if "strong_momentum" in w["signals"]:
                why.append(f"{w['ret_3m_pct']}% over 3 months, above its 200-day average")
            ideas.append({"kind": "opportunity", "ref": None, "ticker": w["ticker"], "confidence": "low",
                          "text": "; ".join(why).capitalize() + ". Could complement a concentrated portfolio."})
        top = max((p.get("risk_share_pct") or 0 for p in pos), default=0)
        n = len(cand)
        return {"overall": "review" if top >= 20 else "hold",
                "summary": f"Beta {payload['portfolio']['beta_spy']} vs S&P 500, volatility {payload['portfolio']['annual_vol_pct']}%. "
                           f"Top 3 holdings carry {payload['portfolio']['top3_risk_share_pct']}% of risk. "
                           f"{n} diversification or trend candidate(s) flagged.",
                "ideas": ideas[:4],
                "risk_flags": ["concentration"] if top >= 20 else []}


class ClaudeCliAdvisor:
    """Runs `claude -p` (Claude Code, non-interactive) on the local Claude login; no API key needed.

    lean=True (default) keeps the call small and isolated: it runs from an empty temp folder (no
    CLAUDE.md, no project memory), replaces the default Claude Code system prompt with ours, disables
    tools, slash commands and session files, and asks for JSON so real token usage is recorded.
    `--bare` is not used: it needs an API key and cannot use a Pro login.
    """
    name = "claude_cli"

    def __init__(self, model=None, timeout=240, language="English", lean=True, effort=None):
        self.model, self.timeout, self.language, self.lean, self.effort = model, timeout, language, lean, effort
        self.last_usage = None

    def _system(self):
        with open(PROMPT_PATH) as f:
            return f.read() + f"\nWrite every text field in {self.language}.\n"

    def build_prompt(self, payload, profile):
        """Single-string prompt (system + input), used when lean=False."""
        data = json.dumps({"profile": profile, **{k: v for k, v in payload.items() if k != "profile"}},
                          ensure_ascii=False, separators=(",", ":"))
        return self._system() + "\nINPUT:\n" + data

    def advise(self, payload, profile=None):
        if not shutil.which("claude"):
            raise RuntimeError("claude CLI not found on PATH")
        profile = profile if profile is not None else payload.get("profile", {})
        data = json.dumps({"profile": profile, **{k: v for k, v in payload.items() if k != "profile"}},
                          ensure_ascii=False, separators=(",", ":"))
        cmd = ["claude", "-p", "--output-format", "json"]
        if self.model:
            cmd += ["--model", self.model]
        if self.effort:
            cmd += ["--effort", self.effort]
        kw = {}
        if self.lean:
            cmd += ["--tools", "", "--disable-slash-commands", "--no-session-persistence",
                    "--system-prompt", self._system()]
            stdin = "INPUT:\n" + data
            tmp = tempfile.TemporaryDirectory()
            kw["cwd"] = tmp.name
        else:
            stdin = self.build_prompt(payload, profile)
            tmp = None
        try:
            out = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=self.timeout, **kw)
        finally:
            if tmp:
                tmp.cleanup()
        if out.returncode != 0:
            raise RuntimeError(f"claude -p exited {out.returncode}: {out.stderr[:200]}")
        text = out.stdout
        try:
            env = json.loads(out.stdout)
            text = env.get("result", "")
            u = env.get("usage", {}) or {}
            self.last_usage = {"input_tokens": u.get("input_tokens"), "output_tokens": u.get("output_tokens"),
                               "cache_creation_tokens": u.get("cache_creation_input_tokens"),
                               "cache_read_tokens": u.get("cache_read_input_tokens"),
                               "cost_usd": env.get("total_cost_usd"), "duration_ms": env.get("duration_ms"),
                               "turns": env.get("num_turns")}
        except ValueError:
            self.last_usage = None
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            raise ValueError("no JSON object in model output")
        return json.loads(m.group(0))


def make_advisor(cfg):
    kind = (cfg or {}).get("adapter", "fake")
    if kind == "fake":
        return FakeAdvisor()
    if kind == "claude_cli":
        return ClaudeCliAdvisor(model=cfg.get("model"), language=cfg.get("language", "English"),
                                lean=cfg.get("lean", True), effort=cfg.get("effort"))
    raise ValueError(f"unknown advisor adapter: {kind}")

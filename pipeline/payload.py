"""Build, privacy-check and validate the data exchanged with the advisor. Pure functions, no I/O.

Privacy contract (see docs/PIPELINE.md section 5):
  * Only the allowlisted fields below reach the model. Net worth, account totals, cash in euros,
    quantities, average buy prices, bank symbols, account ids and names are never included.
  * Amounts are per position only, rounded to 100 EUR (owner decision: option C).
  * check_payload() refuses any payload that contains an IBAN-like string, a 32-hex account id,
    a forbidden field name, or a term from the local redact list.

Signals (compute_signals) are plain threshold rules on price metrics. They are not sentiment and
not forecasts: they tell the model where to look, so it spends tokens on explaining, not scanning.
"""
from __future__ import annotations

import datetime as dt
import json
import random
import re

SCHEMA = "advice.payload.v1"
ADVICE_SCHEMA = "advice.v1"
OVERALL = {"hold", "review", "act_soon"}
KINDS = {"review", "opportunity", "watch"}
CONFIDENCE = {"low", "medium", "high"}
DISCLAIMER = "not financial advice"

_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,8}\b")
_HEX32 = re.compile(r"\b[0-9a-f]{32}\b")

# Signal thresholds (fractions). Tuned for daily data over about one year.
T_LOW_CORR, T_PULLBACK_MIN, T_PULLBACK_MAX = 0.30, -0.15, -0.05
T_MOMENTUM_3M, T_DEEP_DD, T_HIGH_RISK = 0.10, -0.25, 15.0


def _pct(x, nd=1):
    return None if x is None else round(100 * x, nd)


def _eur100(x):
    return int(round(x / 100.0) * 100)


def assign_refs(tickers, seed):
    """Random but reproducible P-refs for held positions, so order does not reveal size."""
    order = list(tickers)
    random.Random(seed).shuffle(order)
    return {t: f"P{i + 1}" for i, t in enumerate(order)}


def compute_signals(metrics, *, corr=None, risk_share=None, flags=(), has_data=True, held=False):
    """Deterministic labels from price metrics. metrics values are fractions; risk_share is a percent."""
    sig = list(flags)
    if not has_data:
        return sig + ["no_market_data"]
    m = metrics or {}
    dd, vs, r1, r3 = m.get("dd_52w"), m.get("vs_ma200"), m.get("ret_1m"), m.get("ret_3m")
    if held:
        if dd is not None and dd <= T_DEEP_DD:
            sig.append("deep_drawdown")
        if vs is not None and vs < 0:
            sig.append("below_ma200")
        if risk_share is not None and risk_share >= T_HIGH_RISK:
            sig.append("high_risk_share")
    else:
        if corr is not None and corr < 0:
            sig.append("negative_corr")
        elif corr is not None and corr < T_LOW_CORR:
            sig.append("diversifier")
        if vs is not None and vs > 0 and dd is not None and T_PULLBACK_MIN <= dd <= T_PULLBACK_MAX \
                and r1 is not None and r1 < 0:
            sig.append("pullback_in_uptrend")
        if r3 is not None and r3 > T_MOMENTUM_3M and vs is not None and vs > 0:
            sig.append("strong_momentum")
        if vs is not None and vs < 0:
            sig.append("downtrend")
    return sig


MAX_WATCH = 6
MAX_IDEAS = 4


def build_payload(*, as_of, profile, positions, analysis, digest, cash_pct, benchmarks, watch_labels,
                  watch_tickers, unlisted=0, flags=None, holdings_as_of=None):
    """positions: [{ticker, account, value_eur, return_since_buy_pct, day_pct, ref}] (local, already mapped)."""
    flags = flags or {}
    av = analysis.get("annualized_vol", {})
    beta_spy = analysis.get("beta", {}).get("SPY", {})
    risk = analysis.get("risk_contribution_pct", {})
    pm = analysis.get("price_metrics", {})

    def metrics_out(t):
        m = pm.get(t) or {}
        return {"ret_1m_pct": _pct(m.get("ret_1m")), "ret_3m_pct": _pct(m.get("ret_3m")),
                "dd_52w_pct": _pct(m.get("dd_52w")), "vs_ma200_pct": _pct(m.get("vs_ma200"))}

    def drop_none(d):
        return {k: v for k, v in d.items() if v is not None and v != []}

    pos_out = []
    for p in sorted(positions, key=lambda p: p["ref"]):
        t = p["ticker"]
        sig = compute_signals(pm.get(t), risk_share=risk.get(t), flags=flags.get(t, ()),
                              has_data=t in av, held=True)
        row = {"ref": p["ref"], "ticker": t, "weight_pct": round(p["weight_pct"], 1)}
        if sig:   # detail only for positions that carry a signal; the rest cost almost nothing
            m = metrics_out(t)
            row.update(risk_share_pct=round(risk[t], 1) if t in risk else None,
                       ret_3m_pct=m["ret_3m_pct"], dd_52w_pct=m["dd_52w_pct"], vs_ma200_pct=m["vs_ma200_pct"],
                       day_pct=round(p["day_pct"], 1) if "no_market_data" in sig and p.get("day_pct") is not None else None,
                       signals=sig)
        pos_out.append(drop_none(row))
    watch_out = []
    corr = analysis.get("watchlist_corr_to_portfolio", {})
    for t, c in sorted(corr.items(), key=lambda kv: kv[1]):
        if t not in watch_tickers:
            continue
        sig = compute_signals(pm.get(t), corr=c, flags=flags.get(t, ()), held=False)
        if not sig:
            continue          # no signal, nothing to propose: keep it out of the prompt
        m = metrics_out(t)
        watch_out.append(drop_none({"ticker": t, "label": watch_labels.get(t, t), "corr_to_portfolio": round(c, 2),
                                    "vol_pct": _pct(av.get(t)), "ret_3m_pct": m["ret_3m_pct"],
                                    "vs_ma200_pct": m["vs_ma200_pct"], "signals": sig}))
    watch_out = watch_out[:MAX_WATCH]
    port = analysis.get("portfolio", {})
    top3 = sorted(risk.values(), reverse=True)[:3]
    return drop_none({
        "schema": SCHEMA,
        "as_of": as_of,
        "profile": {k: v for k, v in profile.items() if v != "unset"},
        "portfolio": {"invested_pct": round(100 - cash_pct, 1),
                      "annual_vol_pct": _pct(port.get("annualized_vol")),
                      "beta_spy": round(port["beta"]["SPY"], 2) if port.get("beta", {}).get("SPY") is not None else None,
                      "top3_risk_share_pct": round(sum(top3), 1) if top3 else None,
                      "holdings_without_quote": unlisted or None,
                      "holdings_as_of": holdings_as_of},
        "positions": pos_out,
        "watchlist": watch_out,
        "news": compact_news(digest.get("llm_text", "")),
        "data_gaps": sorted(analysis.get("skipped_tickers", [])),
    })


def compact_news(text):
    """Drop count-only lines ('ASML: 93 headlines in window'); keep real headlines. '' when none."""
    lines = [l for l in str(text).splitlines() if l.strip() and "headlines in window" not in l]
    body = [l for l in lines if not l.startswith(("NEWS DIGEST", "window="))]
    return "\n".join(lines) if body else ""


def check_payload(payload, redact_terms=()):
    """Return a list of privacy violations. Empty list means the payload may be sent."""
    text = json.dumps(payload, ensure_ascii=False)
    problems = []
    if _IBAN.search(text):
        problems.append("iban-like string")
    if _HEX32.search(text):
        problems.append("32-hex identifier")
    low = text.lower()
    for term in redact_terms:
        if term and term.lower() in low:
            problems.append("redacted term present")
    for bad in ("net_worth", "customer", "iban", "account_id", "bank_symbol", "quantity", "avg_buy"):
        if bad in low:
            problems.append(f"forbidden field: {bad}")
    return problems


_URL = re.compile(r"(?:https?://|www\.)\S+|\b[\w.-]+\.(?:com|net|org|io|fr|co|app|xyz|ru|cn)/\S*", re.I)


def _clip(s, n):
    """Collapse whitespace, drop any URL (links come only from config, never from model text), cap length."""
    s = " ".join(_URL.sub(" ", str(s or "")).split())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def validate_advice(raw, payload):
    """Check model output against the schema and the payload. Returns (advice, problems)."""
    problems = []
    if not isinstance(raw, dict):
        return None, ["output is not a JSON object"]
    overall = raw.get("overall")
    if overall not in OVERALL:
        return None, [f"overall must be one of {sorted(OVERALL)}"]
    refs = {p["ref"]: p["ticker"] for p in payload["positions"]}
    watch = {w["ticker"]: w.get("label") for w in payload["watchlist"]}
    ideas = []
    for i, idea in enumerate(raw.get("ideas") or []):
        if not isinstance(idea, dict):
            problems.append(f"idea {i}: not an object"); continue
        kind = idea.get("kind")
        conf = idea.get("confidence")
        ref, tick = idea.get("ref"), idea.get("ticker")
        conf = conf or "medium"
        if kind not in KINDS or conf not in CONFIDENCE:
            problems.append(f"idea {i}: bad kind or confidence"); continue
        if ref is not None and ref not in refs:
            problems.append(f"idea {i}: unknown ref {ref}"); continue
        if ref is not None:
            tick = refs[ref]
        elif tick not in watch and tick not in set(refs.values()):
            problems.append(f"idea {i}: ticker not in payload"); continue
        text = re.sub(r"^\s*" + re.escape(tick or "") + r"\s*[:\-–—]\s*", "", str(idea.get("text") or "")) if tick else str(idea.get("text") or "")
        text = _clip(text, 160)
        if not text:
            problems.append(f"idea {i}: empty text"); continue
        if _ORDER_WORDS.search(text):
            problems.append(f"idea {i}: reads like an order, dropped"); continue
        ideas.append({"kind": kind, "ticker": tick, "ref": ref, "confidence": conf, "text": text,
                      "label": watch.get(tick)})
    if len(ideas) > MAX_IDEAS:
        ideas = ideas[:MAX_IDEAS]
        problems.append(f"more than {MAX_IDEAS} ideas, truncated")
    flags = [_clip(f, 60) for f in (raw.get("risk_flags") or [])][:5]
    advice = {"schema": ADVICE_SCHEMA, "as_of": payload["as_of"], "overall": overall,
              "holdings_as_of": payload["portfolio"].get("holdings_as_of"),
              "summary": _clip(raw.get("summary"), 160), "ideas": ideas, "risk_flags": flags,
              "disclaimer": DISCLAIMER}
    if not advice["summary"]:
        problems.append("empty summary")
    return advice, problems


LANGS = {
    "en": {
        "overall": {"hold": "NO ACTION", "review": "REVIEW", "act_soon": "ACT SOON"},
        "conf": {"high": "high confidence", "medium": "medium confidence", "low": "low confidence"},
        "sections": [("opportunity", "💡 Opportunities"), ("review", "⚠️ To review"), ("watch", "👀 Watch")],
        "header": "📊 {day}", "portfolio": "Portfolio", "flags": "Signals",
        "holdings": "Holdings as of {day}", "old": "{n}d old",
        "footer": "Suggestions only, no order placed.",
    },
    "fr": {
        "overall": {"hold": "RAS", "review": "À EXAMINER", "act_soon": "À TRAITER RAPIDEMENT"},
        "conf": {"high": "confiance élevée", "medium": "confiance moyenne", "low": "confiance faible"},
        "sections": [("opportunity", "💡 Opportunités"), ("review", "⚠️ À examiner"), ("watch", "👀 À surveiller")],
        "header": "📊 {day}", "portfolio": "Portefeuille", "flags": "Signaux",
        "holdings": "Positions au {day}", "old": "{n} j",
        "footer": "Suggestions uniquement. Aucun ordre passé.",
    },
}
_RANK = {"high": 0, "medium": 1, "low": 2}
DEFAULT_LINK_TEMPLATE = "https://finance.yahoo.com/quote/{ticker}"


_ICON = {"opportunity": "💡", "review": "⚠️", "watch": "👀"}
_ORDER_WORDS = re.compile(r"\b(buy|sell|trim|short|liquidate|dump|reduce|add to|acheter|vendre|alléger|réduire)\b", re.I)


def _holdings_note(advice, L):
    ho = advice.get("holdings_as_of")
    if not ho:
        return ""
    try:
        hd = dt.datetime.fromisoformat(ho)
        age = (dt.datetime.fromisoformat(advice["as_of"]).date() - hd.date()).days
    except ValueError:
        return ""
    return L["holdings"].format(day=hd.strftime("%d/%m")) + (f" ({L['old'].format(n=age)})" if age >= 1 else "")


def render_messages(advice, lang="en", links=None, max_chars=400):
    """Several short Signal messages so none needs expanding: a header, then one per idea with its link.

    Order: opportunities, reviews, watch. Tickers only, never refs. Links come from the caller, not the model.
    A message over max_chars is cut at a word boundary (ideas are already capped, so this is a safety net).
    """
    L = LANGS.get(lang, LANGS["en"])
    links = links or {}
    try:
        day = dt.datetime.fromisoformat(advice["as_of"]).strftime("%d/%m")
    except ValueError:
        day = advice["as_of"][:10]
    head = [f"{L['header'].format(day=day)} · {L['overall'][advice['overall']]}", advice["summary"]]
    note = _holdings_note(advice, L)
    if note:
        head.append(note)
    head.append(L["footer"])
    msgs = ["\n".join(head)]
    rank = {k: n for n, (k, _) in enumerate(L["sections"])}
    for i in sorted(advice["ideas"], key=lambda i: (rank[i["kind"]], _RANK[i["confidence"]])):
        name = i["ticker"] or L["portfolio"]
        if i.get("label"):
            name += f" ({i['label']})"
        body = f"{_ICON[i['kind']]} {name}: {i['text']}"
        url = links.get(i["ticker"]) if i["ticker"] else None
        link = f"\n🔗 {url}" if url else ""
        room = max_chars - len(link)
        if len(body) > room:
            body = body[:room].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"
        msgs.append(body + link)
    return msgs


def render_message(advice, max_chars=900, lang="en", links=None):
    """Readable Signal text: header, summary, then sections. Restores tickers, never refs.

    Sections are filled round-robin by confidence so one kind cannot crowd out the others.
    Whole bullets are dropped when space runs out; nothing is cut mid-sentence.
    `links` maps ticker -> https URL, built by the caller (never by the model). A bullet and its link
    are kept or dropped together, and the link sits on its own line so Signal makes it tappable.
    """
    L = LANGS.get(lang, LANGS["en"])
    links = links or {}
    try:
        day = dt.datetime.fromisoformat(advice["as_of"]).strftime("%d/%m")
    except ValueError:
        day = advice["as_of"][:10]
    head = [f"{L['header'].format(day=day)} · {L['overall'][advice['overall']]}", "", advice["summary"]]
    ho = advice.get("holdings_as_of")
    if ho:
        try:
            hd = dt.datetime.fromisoformat(ho)
            age = (dt.datetime.fromisoformat(advice["as_of"]).date() - hd.date()).days
            note = L["holdings"].format(day=hd.strftime("%d/%m")) + (f" ({L['old'].format(n=age)})" if age >= 1 else "")
            head.append(note)
        except ValueError:
            pass
    tail = ["", L["footer"]]
    by_kind = {k: sorted([i for i in advice["ideas"] if i["kind"] == k], key=lambda i: _RANK[i["confidence"]])
               for k, _ in L["sections"]}

    def bullet(i):
        name = i["ticker"] or L["portfolio"]
        if i.get("label"):
            name += f" ({i['label']})"
        line = f"• {name}: {i['text']}"
        url = links.get(i["ticker"]) if i["ticker"] else None
        return line + f"\n  🔗 {url}" if url else line

    chosen = {k: [] for k in by_kind}

    def render(sel):
        lines = list(head)
        for k, title in L["sections"]:
            if sel[k]:
                lines += ["", title] + [bullet(i) for i in sel[k]]
        return "\n".join(lines + tail)

    pending = True
    while pending:
        pending = False
        for k, _ in L["sections"]:
            nxt = len(chosen[k])
            if nxt < len(by_kind[k]):
                trial = {kk: list(v) for kk, v in chosen.items()}
                trial[k].append(by_kind[k][nxt])
                if len(render(trial)) <= max_chars:
                    chosen = trial
                    pending = True
                else:
                    by_kind[k] = by_kind[k][:nxt]   # no room for this one or later ones in this section
    msg = render(chosen)
    return msg if len(msg) <= max_chars else "\n".join(head + tail)[:max_chars]

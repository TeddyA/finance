# Investment advice pipeline: specification

Status: v0.2, 2026-12-15. First version built and working end to end; see section 14 for what changed against this spec. Resume guide: `docs/HANDOFF.md`. Next step: `docs/MULTI_AGENT.md`.

## 1. Goal

Review the investment accounts (PEA, PEA-PME, CTO) at least twice a day and send short, actionable advice to the owner through a Signal bot.

Hard rules:

- **Advice only.** The system never places, modifies or cancels orders. The `bourso-api` `trade` code is never called from this pipeline.
- **Minimal data to the model.** The LLM receives only what it needs to reason. See section 5.
- **Model-agnostic.** No part of the pipeline depends on a specific model or vendor. Swapping the model is a configuration change.
- **Cheap to run.** Deterministic code does the arithmetic and the triggering. The model is called only when there is something to judge.

## 2. Decisions so far

| Topic | Decision |
|---|---|
| Model access | Start with `claude -p` (Claude Code, non-interactive, on the Pro plan). Keep an Anthropic API adapter as a drop-in option. |
| Model choice | Behind an adapter interface. Default model names live in config, not in code. |
| Frequency | At least twice a day, Europe/Paris time. Proposed default: 09:05 (Euronext open, reflects the overnight US session) and 17:50 (Euronext close, US session under way). Monday to Friday, exchange holidays skipped. Proposal, to confirm. |
| Markets followed | Euronext Paris and US exchanges (NASDAQ/NYSE). Current holdings span both. |
| Currencies | EUR and USD. Weights and returns are computed in EUR, using an FX rate recorded with each run. |
| Notification | Signal, from a dedicated bot number to the owner's number, via `signal-cli`. |
| Bank data | `bourso-api serve` exposes `GET /portfolio`. The pipeline reads that endpoint or the `data/` files. Login and MFA are handled later, outside this spec. |
| Market data | Needed. Source still to choose (section 6). |
| News | Yes. Injected into the model prompt by scripts, with hard caps on count and length (section 5.5). |
| Instruments | Identify every instrument by ISIN. Tickers are derived from ISIN through a mapping table. The bank's internal symbols are not market tickers and must not be used as keys. |
| Special instruments | A leveraged ETF, a warrant and an unlisted holding exist in the current portfolio. Each gets an explicit flag (section 6.4). |
| Claude access | `claude -p` on the Pro plan, confirmed by the owner for an unattended scheduled job. Terms not re-checked by this spec. |

## 3. Components

```
[bourso-api serve] --> snapshot  --\
                                    >--> [rules engine] --(nothing new)--> stop
[market data provider] -> cache  --/            |
                                                 | (triggers fired or scheduled review)
                                                 v
                                   [redaction] -> [advisor adapter] -> [validator]
                                                                            |
                                                                            v
                                                       [notifier: signal-cli] -> owner
                                                       [store: advice log]
```

| Component | Responsibility | Uses LLM |
|---|---|---|
| Ingest | Read the portfolio snapshot from bourso-api. Store it with a timestamp. | No |
| Market data | Fetch quotes and history for held ISINs. Cache with TTL. | No |
| Analytics | Compute returns, volatility, drawdown, moving averages, concentration, cash ratio. | No |
| Rules engine | Decide whether anything changed enough to need judgment. Dedupe alerts. | No |
| Redaction | Build the minimal, pseudonymised payload (section 5). | No |
| Advisor | Call the model through an adapter and return structured output. | Yes |
| Validator | Check output against the schema. Reject and retry or drop invalid output. | No |
| Notifier | Format a short Signal message and send it. | No |
| Store | SQLite: snapshots, market cache, advice log, sent-alert log. | No |

### 3.1 Advisor adapter interface

The rest of the system only sees this interface:

```
advise(payload: AdvisorInput, profile: Profile) -> AdvisorOutput
```

Adapters to implement, in order:

1. `claude_cli`: runs `claude -p` with the prompt on stdin and the output schema requested. Default for now.
2. `anthropic_api`: Messages API with the same schema. Enables prompt caching for the static system prompt.
3. `openai_compatible`: any endpoint that speaks the OpenAI chat format (covers many hosted and local models).

Requirements for every adapter:

- Output must be JSON matching the schema in section 4.3. Anything else is rejected.
- The prompt template is versioned. The advice log records the template version and the model id.
- Model and adapter are set in config. Changing them needs no code change.

## 4. Data

### 4.1 Snapshot (internal, never sent as-is)

From `portfolio.json` (schema `bourso.portfolio.v1`). Stored with a timestamp. Contains full account detail, account names, IBAN-like identifiers, customer ID and absolute balances. It stays local.

### 4.2 Analytics output (internal)

Per instrument: last price, day change, return since purchase, weight in portfolio, 1-month and 3-month return, 1-year volatility, drawdown from 52-week high, distance from 200-day average. Per portfolio: total weight of top 3 holdings, cash ratio, number of positions, count of instruments with a rule fired.

### 4.3 Advisor output (schema, validated)

```json
{
  "as_of": "2026-12-13T09:05:00+01:00",
  "overall": "hold | review | act_soon",
  "summary": "string, max 280 characters",
  "positions": [
    {
      "ref": "P3",
      "verdict": "hold | watch | review",
      "confidence": "low | medium | high",
      "reason": "string, max 200 characters",
      "data_used": ["price", "volatility", "news"]
    }
  ],
  "risk_flags": ["concentration", "cash_drag", "drawdown", "event"],
  "disclaimer": "not financial advice"
}
```

Rules:

- `ref` is a pseudonymous position reference (section 5). Real identifiers are restored locally, after validation.
- The model never returns an order, a quantity or a price target that reads as an instruction.
- Output that fails validation is dropped and logged. No retry loop that can burn tokens; at most one retry.

## 5. What the LLM may see

### 5.1 Principle

Send the minimum needed to reason about the holdings. Assume the prompt may be logged by the provider.

### 5.2 Allowlist

| Field | Sent? | Form |
|---|---|---|
| Instrument identity | Yes, as ticker and instrument type (ETF, stock, fund) | Real ticker, not ISIN, not account-linked |
| Instrument name | Yes | Public name only |
| Weight in portfolio | Yes | Percentage, 1 decimal |
| Weight in account | No | Only if needed later |
| Quantity, average buy price | No | Replaced by return since purchase (percentage). Quantity is never sent. |
| Absolute EUR values | Yes, per position only, rounded to 100 EUR (5.6) | Net worth and account totals are never sent. |
| Day change, 1m/3m return, volatility, drawdown, MA distance | Yes | Percentages, 1 decimal |
| Market news headlines | Yes, if the market source provides them | Public text |
| Account type (PEA, PEA-PME, CTO) | Yes, as a tag, no account names | Tag only |
| Account number, IBAN, customer ID, bank name, owner name | Never | Stripped at source |
| Cash | Yes, as a percentage of the portfolio | Cash ratio only |
| Loans | No, unless relevant to a decision | Not sent by default |
| Transaction history | No | Not sent |

### 5.3 Pseudonymisation

- Positions are referenced as `P1`, `P2`, ... in a random order that changes each run.
- The mapping `P1 -> ISIN` stays local and is used to restore results.
- Each payload is built by one function, and a unit test asserts that the payload contains no forbidden field or pattern (IBAN, account number, customer ID, owner name).

### 5.4 Profile (owner-provided, sent every call)

Risk tolerance (low / medium / high), horizon (years), goals in one line, constraints (for example, no leverage, ethical exclusions). Entered once, kept in local config, and sent in short form. It is not sent in full with every analysis.

### 5.5 News injection (scripted, capped)

News is selected and trimmed by code. The model never browses.

- **Sources (proposed, to verify before use):**
  - US: MarketWatch top stories (`feeds.marketwatch.com/marketwatch/topstories`), CNBC top news (`cnbc.com/id/100003114/device/rss/rss.html`).
  - Global and macro: FT markets section feed (`ft.com/markets?format=rss`), ECB press releases feed.
  - French: not yet confirmed. Reuters and Les Echos feeds were not found in search, and no Euronext company news URL was found. Check the publishers' sites directly before adding.
  - Market data provider headlines, if the chosen provider includes them.
  - Sources that require a paid login are excluded. Headline-only feeds are fine.
- **Selection:** a headline is kept if it names a held instrument (ticker or company name), or matches a macro keyword list (central bank, rates, inflation, earnings season, sector names of held positions), or is in the top market movers for the day.
- **Caps:** at most 8 headlines per run, at most 160 characters each, title plus source plus timestamp. No article bodies, no links in the prompt.
- **Dedupe:** headlines seen in the last 24 hours are not sent again. Same story from several outlets is collapsed to one.
- **Token budget:** roughly 300 tokens for news per run, set by the caps. Enforced by code, not by the model.
- **Language:** English and French headlines are both allowed. Each item keeps its language tag.
- Every headline sent is logged with its source and timestamp.

### 5.6 Amounts (decided: option C)

Owner decision: exact per-position amounts are sent to the model.

| Option | What the model sees | Status |
|---|---|---|
| A. Percentages only | Weights and returns, 1 decimal | Not chosen |
| B. Bands | Amount bands per position | Not chosen |
| C. Exact EUR amounts | Each position's value rounded to the nearest 100 EUR | **Chosen** |

Limits that still apply under C:

- Amounts are per position only. Net worth, total investment value, cash balance, loans and account totals are never sent.
- Quantities are never sent. Average buy price is never sent; returns since purchase are sent as percentages.
- Amounts are rounded to 100 EUR, so the model gets scale without exact holdings sizes.
- Amounts are tied to the pseudonymous `P` references, not to instrument names alone, so a payload read on its own does not reveal the account structure.
- The privacy trade-off is accepted by the owner: holdings values leave the machine in each payload, to the chosen model provider.

## 6. Market data

### 6.1 What is needed

- Daily prices, at least 1 year, for every held instrument.
- Current or last-known price, with timestamp.
- Optional: headlines per instrument or per sector.

### 6.2 Provider options (search results, to verify on vendor sites)

Sources are third-party comparison pages from 2026. Prices and limits change often, so each figure must be checked on the vendor's own pricing page before use.

| Provider | Free tier (reported) | Paris / Euronext | US | Notes |
|---|---|---|---|---|
| **Twelve Data** | 800 requests/day, 8 credits/minute, no card (reported) | Not confirmed on free tier. Paid tiers reportedly add international exchanges. | Yes | Reported to require a Business plan for company use. Personal use looks compatible. Starts around $29/month (reported). |
| **EODHD** | 20 API calls/day, 1 year of EOD history (reported) | Listed as covered (PA suffix). Coverage of Paris listings not confirmed. | Yes, 30+ years | Free tier is too tight for twice-daily runs across 20 positions. Paid plans needed. Pricing reports disagree. |
| Marketstack | 100 requests/month, EOD, 1 year (reported) | Reported 70+ exchanges, Paris not confirmed | Yes | Non-commercial terms. Too small for the quota. |
| Massive (US) | 5 calls/minute, 2 years EOD (reported) | Not covered | Yes | US only. |
| Finnhub | 60 calls/minute, US real-time (reported) | Not confirmed | Yes | Europe coverage not confirmed. |
| Financial Modeling Prep | 250 calls/day, EOD only (reported) | Global on higher tiers (reported) | Yes | Positioned around fundamentals. |
| Alpha Vantage | 25 requests/day (reported) | Reported strong on non-US stocks | Yes | Quota too small for twice-daily runs. |
| Unofficial Yahoo Finance endpoints | Free | Good | Good | Unsupported. Can break or breach terms. Not for production. |
| Scraping public pages | Free | Good | Good | May breach terms. Not recommended. |

**Recommendation.** Use Twelve Data as the primary provider: its free quota is the only one large enough for twice-daily runs across all holdings, and it covers US markets. Before committing, check Paris coverage on the Twelve Data exchange list for each Paris-listed holding. If Paris is paid-only there, decide between a paid Twelve Data plan and EODHD. Keep EODHD as the fallback. The market data adapter must allow swapping providers, as the model adapter does.

Licence: check whether automated use and personal use are both allowed on the chosen plan before the first live run.

### 6.2a Markets and currencies

- Two venues: Euronext Paris (EUR) and US exchanges (NYSE and NASDAQ, USD). Holdings are a mix of stocks, ETFs and one warrant.
- **US-specific requirements (v1 scope):**
  - US exchange holiday calendar, separate from the French calendar.
  - US quotes are in USD, converted with the run's FX rate.
  - US-listed ADRs of non-US companies are classified by their listing venue, so their FX and trading hours are handled as US.
  - Earnings dates for held US stocks, from the market data provider where available, are a trigger: a run is flagged the day before an earnings release.
  - US news feeds are part of the default set (section 5.5).
  - Market sessions: US quotes are intraday during the 17:50 run, and close-based figures are used for the 09:05 run.
- Each instrument has one primary venue and currency. Mapping stores both.
- FX: one EUR/USD rate per run, recorded with the run. Weights and returns are computed in EUR, so the model sees one currency.
- Different closing times: when the US session is open, US quotes are intraday. Each quote carries its timestamp, and the payload marks intraday vs close.
- Exchange holidays differ between France and the US. The scheduler and the staleness check both use an exchange calendar, not a fixed weekday rule.

### 6.4 Special instruments

| Type | Risk | Handling |
|---|---|---|
| Leveraged ETF (daily reset) | Returns over more than a day do not track the index. Decay in volatile markets. | Flag `leveraged`. Analytics show its multi-day return next to the underlying's, so the model does not compare the wrong numbers. |
| Warrant | Expiry date, can go to zero. | Flag `warrant` with the expiry date. Include days to expiry in the payload. |
| Unlisted or no-quote holding | No price feed. Value is last known or from the bank. | Flag `no_quote`. Its value is marked stale. The model is told it cannot be evaluated on price and must say so. |
| Small-cap stock | Thin volume, large gaps. | Flag `low_liquidity` when average daily volume is below a set threshold. Volatility rules use a higher threshold for these. |

### 6.5 Mapping table

- Local file, one row per instrument: ISIN, market ticker, venue, currency, type, flags.
- Bank symbol is stored as a reference only, never used for lookup.
- New holdings not in the table are reported in the run log and excluded from the advisor payload until mapped. They are not guessed.

### 6.3 Rules for market data

- Cache by (ISIN, date). Fetch history once per day, quotes at each run.
- Compute indicators in code. The model receives numbers, not raw series.
- Record the source and timestamp of every value used in an advice, so a bad quote can be traced.
- If a quote is stale beyond a threshold, mark it stale in the payload instead of guessing.

## 7. Scheduling and triggers

- Two fixed runs per day, Europe/Paris time (default 09:05 and 17:50, configurable), plus an optional on-demand run via CLI.
- A run is skipped when neither exchange is open or the day is a holiday on both calendars. A run on a single-venue holiday goes ahead for the open venue.
- Rules engine decides whether the advisor is called:
  - a position moves more than a set threshold since the last run,
  - a weight crosses a concentration limit,
  - a drawdown or volatility threshold is hit,
  - cash ratio moves outside its band,
  - a new headline matches a held instrument.
- If no rule fires, the run ends with no LLM call and no message.
- A full review (all positions) runs once a day, regardless of triggers.
- Alert dedupe: the same advice for the same instrument is not sent again within a set window (default 12 hours) unless its verdict changes.

## 8. Signal notifications

- Sender: a dedicated bot number registered with `signal-cli`. Recipient: the owner's number, set in local config.
- Message: max 500 characters. Structure: overall verdict, up to 3 position lines, one line of risk flags, timestamp, disclaimer.
- Failures to send are logged and retried once on the next run. The advice log keeps every message, sent or not.
- Only the owner's number is accepted as a recipient. The bot does not reply to commands in the first version.

## 9. Configuration

One local config file (not committed), with:

- `advisor.adapter`: `claude_cli` | `anthropic_api` | `openai_compatible`
- `advisor.model`: model id for the chosen adapter
- `advisor.prompt_version`
- `market.provider`, `market.api_key_env`
- `schedule`: run times, timezone
- `thresholds`: per rule
- `signal.sender`, `signal.recipient`
- `profile`: section 5.4
- `bourso.source`: `http://127.0.0.1:8080` or a file path

Secrets (API keys, Signal registration) come from environment variables or a keyring, never from the config file.

## 10. Privacy and safety

- Holdings are sensitive. The pipeline runs locally. Only the section 5 payload leaves the machine.
- The advice log and snapshots stay local, are gitignored, and are never sent to any model.
- The bot states that it is not financial advice. It never claims certainty.
- A kill switch: a config flag disables all LLM calls and all messages.
- Logs contain no payloads and no amounts.

## 11. Testing

- Unit tests for analytics, the rules engine, dedupe and the validator. No LLM needed.
- A redaction test that fails if any forbidden field or pattern reaches the payload.
- Golden tests: fixed, synthetic portfolios (no real data) with expected rule outcomes.
- Advisor adapter tests against a fake model that returns canned output, to check schema handling.
- A dry-run mode that prints the payload and the message without calling the model or Signal.

## 12. Open questions

1. **Target allocation (profile):** still open. See the benefits note in the owner's review; the default is not to include it.
2. **Market data:** confirm Paris coverage on Twelve Data for each Paris-listed holding (section 6.2). Decide between a paid Twelve Data plan and EODHD if Paris is paid-only.
3. **French news:** no working feed found for Reuters, Les Echos or Euronext company news. Check the publishers' sites directly.
4. **Run times:** 09:05 and 17:50 Paris, still to confirm.
5. **Terms check:** `claude -p` for an unattended job is confirmed by the owner. Re-check the terms before going live.

Decided in this round: amounts (option C, 5.6), US markets in scope (6.2a), news injection with scripted selection (5.5).

## 13. Milestones

1. Snapshot store and analytics, with synthetic test data.
2. Rules engine and dedupe.
3. Redaction with tests.
4. Advisor interface with the `claude_cli` adapter and a fake adapter for tests.
5. Market data adapter (one provider).
6. Signal notifier and dry-run mode.
7. Scheduler and first live run, once login is in place.
8. `anthropic_api` and `openai_compatible` adapters.

## 14. Status against this spec (2026-12-15)

Built: ingest from the bank export, market analysis, news digest, redaction and privacy check, advisor adapters, validation, Signal notifier, and the single-run orchestrator. Milestones 1 to 6 are done; 7 (scheduler, live unattended run) and 8 (API adapters) are open.

Where the build differs from the spec above:

| Spec | What was built | Why |
|---|---|---|
| Twelve Data as primary provider (6.2) | Used, **free plan is US-only**. European names use US proxies; small Paris caps and the warrant are skipped. | Paris and Amsterdam symbols need the paid plan (verified by calls). |
| Sentiment-aware digest (5.5, early drafts) | Headlines pass **unscored** | Owner decision: the model reads them itself. |
| Signals in the rules engine (7) | `compute_signals` price-threshold labels feed the advisor; no separate rules-engine gate yet | The model is called every run for now. Trigger-based skipping is a later optimisation. |
| Pseudonymised refs (5.3) | P-refs for held positions, but tickers are also sent | Owner decision: the model sees the stocks. |
| Amounts: option C (5.6) | Per-position amounts rounded to 100 EUR | As decided. |
| Message max 500 characters (8) | Default 1600, sectioned, with links | Readability; links added. |
| Links (new) | `links.py` registry, links added by code after the model | Keeps URLs out of the model's control and out of the token budget. |
| Language | English default, French optional | Owner request. |
| Config as one file (9) | `pipeline.local.json` plus an instruments file, links registry and key file, all outside the repo | Separates secrets and holdings from code. |
| Dedupe of advice (7) | **Not built** | Open item 2 in `docs/HANDOFF.md`. |
| Scheduler (7) | **Not built**; `run.py keepalive` exists | Open item 3. |

Open decisions that remain: market-data upgrade or another provider, news sources for French small caps, signal thresholds, and the scheduler design.

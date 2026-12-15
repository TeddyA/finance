# Handoff: where the project stands and how to resume

Written 2026-12-15 at the end of the first build session. A fresh session should read this file first, then `CLAUDE.md`, then `docs/PIPELINE.md` (the spec) and `pipeline/README.md` (the tool contracts). No personal data is in this repo. Private paths are described generically here; the exact local paths are in a private `RESUME.md` kept next to the owner's data.

## What this is

An internal fork of `azerpas/bourso-api` plus a pipeline that reviews the owner's investment accounts twice a day and sends short, human-readable suggestions through a Signal bot. It suggests only: nothing places orders. The owner decides and does all pushes.

Flow: bank export (`bourso-api sync`) -> market analysis -> news digest -> privacy-checked payload -> advisor (an LLM) -> validation -> Signal message with links.

## State at handoff

| Part | Status | Tests |
|---|---|---|
| `bourso-api` binary (Rust): `sync` / `serve`, writes `portfolio.json` | Built, used live by the owner | Rust unit tests (see notes in repo history) |
| `pipeline/marketdata.py`: prices, correlation, beta, risk share, trend metrics | Working, free Twelve Data plan | `test_marketdata.py` |
| `pipeline/news.py`: RSS fetch, dedupe, matching, sanitised digest (no scoring) | Working, 14 feeds + per-holding queries | `test_news.py` |
| `pipeline/links.py`: ticker -> https URL registry | Working | `test_links.py` |
| `pipeline/payload.py`: signals, allowlist, privacy check, validation, rendering | Working | `test_pipeline.py` |
| `pipeline/advisors.py`: `fake` and `claude_cli` (`claude -p`, lean, usage recorded) | Both run; `claude_cli` used live | `test_pipeline.py` |
| `pipeline/notify.py`: `dryrun` and `signal` (signal-cli), keepalive receive | Signal appears registered by the owner; owner reported the pipeline works end to end | `test_pipeline.py` |
| `pipeline/run.py`: orchestrator, one run = one audit folder | Working | covered via the modules |
| Scheduling (twice daily) | **Not built** | n/a |
| Multi-agent version | **Next step**, see `docs/MULTI_AGENT.md` | n/a |

Run all tests (offline, no network, no credentials):

```sh
python3 -W error -m unittest -q pipeline/test_links.py pipeline/test_pipeline.py pipeline/test_news.py pipeline/test_marketdata.py
```

## Repo map

- `src/`, `Cargo.*`: upstream Rust code plus our `src/bin/bourso-api.rs` and small changes (rustls, account URL segment, tolerate unlisted positions).
- `pipeline/`: all pipeline code. Standard-library Python only, no install step. `toolkit.py` holds the shared tool contract.
- `pipeline/prompts/advisor_v2.md`: the advisor prompt (the language is injected by the adapter).
- `config/`: public feed list and synthetic examples. Real configs live outside the repo.
- `docs/`: `PIPELINE.md` (spec), `SIGNAL_SETUP.md`, `MULTI_AGENT.md` (next step), this file.
- `scripts/sync-upstream.sh`: fast-forwards `main` to upstream and merges into `internal`. Never pushes.

## Where private things live (not in the repo)

- Pipeline config: `~/.config/bourso-pipeline/pipeline.local.json` (mode 600). Template: `config/pipeline.example.json`.
- Market-data API key: `~/.config/bourso-pipeline/twelvedata.key` (mode 600), or env `TWELVEDATA_API_KEY`.
- A private working folder holds: the bank export (`data/portfolio.json`), `instruments.json` (maps bank symbols to tickers; lists holdings), `links.json`, the market and news cache, and `runs/` (one audit folder per run).
- signal-cli account keys: `~/.local/share/signal-cli`.

## Environment

- Rust toolchain via rustup in `~/.cargo` (`cargo build` produces `bourso-api` and `bourso-cli`).
- `signal-cli` 0.14.11 (native build) at `~/.local/bin/signal-cli`. That directory is **not** on PATH; the notifier finds it anyway.
- Python 3.11, standard library only. The `claude` CLI is used by the `claude_cli` advisor.
- Market data: Twelve Data **free plan**: 800 calls/day, 8/min, **US listings only**. The tool enforces 6/min and 600/day through a shared limiter file.

## Decisions and why

- **Advice only, no orders.** The owner decides. The pipeline never calls the trade code.
- **Privacy:** the model gets tickers, per-position amounts rounded to 100 EUR, percentages and the news digest. Never net worth, account totals, quantities, buy prices, bank symbols, names or ids. `check_payload` blocks a send on IBAN-like strings, 32-hex ids, forbidden field names or redact terms. The model call only ever sees `payload.json` of a run.
- **No sentiment scoring in code.** The owner asked for headlines to go to the model unscored. Signals are plain price-threshold labels (`compute_signals`), not sentiment.
- **Links come from code, never from the model.** `links.py` registry; URLs in model text are stripped. Links cost no tokens.
- **Model-agnostic:** adapters (`fake`, `claude_cli`); the first real adapter uses `claude -p` on the Pro plan. An API adapter is planned.
- **European names without data** are covered through US proxies (ASML, STM, TTE, ASM International via OTC ADR). Small Paris caps and the warrant are skipped and reported as `data_gaps`.
- **English by default** for the message and the model output; `message_language: fr` is supported.
- **Git:** `main` mirrors upstream (fast-forward only). All work is on `internal`. Commit in small logical commits; never push.

## Token and cost per run (measured 2026-12-15)

Only the advisor call uses model tokens. Market data, news, signals, validation, rendering and Signal are code and cost zero tokens. Market data uses Twelve Data calls (about 17 to 30 credits for a full refresh, 800/day allowed) and news is about 30 HTTP requests.

Measured with `claude -p --output-format json` on the same real payload (11.7 KB, 19 positions, 13 candidates, about 390 tokens of news):

| Advisor call | Input tokens | Output tokens | Time | CLI-reported cost |
|---|---|---|---|---|
| Original: run from the repo, default Claude Code prompt, tools on | about 30,100 (2 + 17,788 cache write + 12,327 cache read) | 3,818 | 16.5 s | $0.0056 |
| Lean, default effort | about 8,300 | 4,249 | 17 s | $0.0038 |
| Lean, `effort: low`, full payload (11.7 KB) | **about 8,300** | **800 to 3,200 (3 runs: 850, 789, 3,211)** | **4 to 15 s** | **$0.0019 to $0.0031** |

| **Slim payload and short prompt (current)** | **about 4,000** | **380 to 970 (2 runs)** | **2 to 5 s** | **$0.001 to $0.0013** |

Message format (latest): one header message (about 140 characters) plus one message per idea with its link (about 120 to 140 characters each), so Signal never folds a message behind "read more". Built by `render_messages`; `message_max_chars` is now per message (default 400). Order-like wording (buy, sell, trim, reduce, add) is rejected by `validate_advice` and banned in the prompt.

What the last step changed: positions without a signal are sent as `ref, ticker, weight` only; watchlist items without a signal and the benchmarks block are not sent; count-only news lines are dropped; `amount_eur`, account type, buy return, vol, beta and 1-month return are no longer sent (weights and percentages are enough); compact JSON; a prompt about a third the size; at most 4 ideas of at most 90 characters; confidence and risk flags are no longer requested. The message went from about 1,900 to about 700 characters (no confidence tags, no signals line, shorter footer). That is about 10,000 tokens a day at two runs.

- "Lean" runs from an empty temp folder (so no `CLAUDE.md` or project memory is loaded), replaces the default system prompt with ours, disables tools, slash commands and session files, and asks for JSON so usage is recorded. `--bare` would be leaner still but needs an API key and cannot use a Pro login.
- Most output is hidden reasoning, not the answer (the answer is about 600 tokens). `effort: low` usually removes most of it, but not always: one of three low-effort runs still used 3,211 output tokens. Plan on a range, not a fixed number.
- Twice a day at low effort is about 18,000 to 23,000 tokens a day (input about 8,300 per run plus 800 to 3,200 output), or roughly $0.004 to $0.006 a day at the CLI's notional rate (not a bill on a Pro login; it counts against plan usage).
- **Quality trade-off at low effort:** one numeric misreading was seen (it read `cash_pct: 0.9` as "90% invested"; the field is now `cash_pct_of_investments` plus an explicit `invested_pct`). Ideas were otherwise grounded. Numeric claims still need an independent check, which is the critic agent in `docs/MULTI_AGENT.md`.
- Real usage per run is stored in `runs/<id>/status.json` under `stages.advise.usage`.

## Decisions made after the first build (2026-12-15)

- **Stay on `claude -p` from Python.** No Rust SDK or crate for the model call. A wrapper starts the same CLI and costs the same tokens; the savings came from the call itself. The model call sits behind `advisors.py`, so it can be swapped later. A third-party crate would also sit in the path of holdings data, and SDKs often expect an API key where the CLI works on a Pro login (check Anthropic's terms before using a subscription through other tooling).
- **Revisit only for the multi-agent version,** and only if it needs real tool calls, parallel agents or exact token accounting. Then use the official Anthropic SDK in Python, or the API directly, with an API key and billing. Porting the whole pipeline to Rust for a single binary is a separate, bigger decision.
- **Plan usage estimate:** about 4,400 to 5,100 tokens per run, 9,000 to 10,000 a day, 45,000 to 50,000 a week at two runs per trading day. Anthropic does not publish the Pro weekly limit in tokens, so the real share is unknown. Measure it: compare `/usage` before and after a few days of runs, and read `stages.advise.usage` in each run's `status.json`.
- **Signal output is several short messages** (header plus one per idea), so nothing is folded behind "read more". The owner received and tested this format on 2026-12-15. Feedback on how it looks on the phone is still pending.
- **Order wording is rejected** by `validate_advice` (buy, sell, trim, reduce, add).
- **Known wording issue:** the model can name the top risk holdings in a loose order in the header; the numbers come from the payload, the ordering sentence is the model's own. The critic agent in `docs/MULTI_AGENT.md` should check it.

## Known gaps and open items

1. **Stale portfolio snapshot:** the bank export is a file. The pipeline does not warn when it is old. Refreshing needs the owner's login and MFA, so it cannot be automated yet.
2. **No repeat suppression:** two runs a day will repeat the same advice. Needs a memory of what was sent and only changes or new items should be sent.
3. **Scheduling** (twice daily, Europe/Paris, exchange calendars) is not built. `run.py keepalive` exists for Signal.
4. **Local config still uses the `fake` advisor and `dryrun` notifier** as defaults. Going live is `--advisor claude_cli --notify signal` or editing the config. Re-check the plan terms for an unattended `claude -p` job first.
5. **Signals are untuned and unvalidated:** thresholds are first guesses with no backtest.
6. **News matching is loose** for common names (very high headline counts for large caps), and quote pages can take headline slots.
7. **Seven holdings lack market data** on the free plan; an upgrade or another provider would close that.
8. **New holdings are not mapped** automatically: unmapped bank symbols are excluded until added to `instruments.json`.
9. **Target allocation** was deliberately left out. Risk tolerance and horizon are `unset` in the profile.
10. **Tests are offline only.** There is no recorded-fixture test for the HTTP fetchers.

## Resume checklist for a fresh session

1. Read this file, `CLAUDE.md`, `docs/PIPELINE.md`, `pipeline/README.md`.
2. `git status -sb` and `git log --oneline upstream/main..internal`. Expect a clean tree on `internal`.
3. Run the test command above. Expect all passing.
4. `python3 pipeline/run.py run --dry-run` (needs the private config and data). Check `payload.json` and `message.txt` in the newest run folder.
5. Never push, never commit personal data, never send holdings to a model other than through `payload.json`.
6. Next work: `docs/MULTI_AGENT.md`.

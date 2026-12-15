# pipeline/marketdata.py

Market-data and portfolio-risk tool. Built so an LLM or script can drive it safely.

## Contract

- **stdout is one JSON document**; logs go to stderr. Parse stdout only.
- Success: `{"ok": true, "command", "data", "warnings"}`. Failure: `{"ok": false, "command", "error": {"code", "message", "hint"}}`.
- Exit codes: `0` ok, `2` usage/input, `3` provider error, `4` budget or rate limit.
- `python3 pipeline/marketdata.py describe` prints a machine-readable manifest (commands, schemas, side effects). Use it to build tool definitions.
- Every network command takes `--dry-run`: it reports the planned calls and makes none.
- Standard-library Python only. No install step.

## Limits it enforces

- At most 6 calls per minute (hard-refuses above the provider's 8) and 600 per day (provider allows 800). State is shared across processes in `<cache>/_limiter.json`.
- On a provider 429 it waits 65 s once, then fails with code `RATE_LIMIT`.
- Fresh cache (fetched today) is never re-fetched unless `--force`.

## Typical agent flow

```sh
python3 pipeline/marketdata.py budget --cache "$CACHE"
python3 pipeline/marketdata.py fetch --instruments "$INSTR" --cache "$CACHE" --dry-run   # review plan
python3 pipeline/marketdata.py fetch --instruments "$INSTR" --cache "$CACHE"
python3 pipeline/marketdata.py analyze --instruments "$INSTR" --cache "$CACHE" --portfolio "$PORTFOLIO_JSON"
```

`analyze` returns correlations, beta to each benchmark, annualised volatility, and each position's share of portfolio risk, all in EUR. It only reads the cache and the local portfolio file.

## Rules for agents

- Never print, log or pass the API key. It is read from `TWELVEDATA_API_KEY` or `~/.config/bourso-pipeline/twelvedata.key`.
- Never send amounts, quantities or account data to the provider. Only tickers go out.
- Keep the instruments file (it lists holdings) and the cache outside the repo. `config/instruments.example.json` is synthetic.
- Respect `--dry-run` first on any new fetch. Do not loop on `RATE_LIMIT`; stop and report.
- Symbols outside the plan return code `PLAN`. Use a proxy or mark the instrument `skip`.

## Tests

```sh
python3 -m unittest -q pipeline/test_marketdata.py   # offline, synthetic data
```

## Pipeline (`pipeline/run.py`)

One run: snapshot → market analysis → news digest → privacy-checked payload → advisor → validation → Signal text.

```sh
python3 pipeline/run.py run --dry-run          # offline stages, fake advisor, outbox only (no send)
python3 pipeline/run.py run --refresh          # fetch market and news first (uses API budget)
python3 pipeline/run.py run --advisor claude_cli --notify signal   # real model + Signal (after setup)
```

Config: `~/.config/bourso-pipeline/pipeline.local.json` (mode 600). Template: `config/pipeline.example.json`.

Artifacts per run in `runs_dir/<run_id>/`:
- `local_snapshot.json`: holdings mapped to tickers. **Private, never sent.**
- `payload.json`: exactly what the model receives. Audit this file.
- `analysis.json`, `digest.json`, `advice_raw.json`, `advice.json`, `message.txt`, `status.json`, `outbox/`.

Privacy: `payload.py` allowlists fields, rounds amounts to 100 EUR, and refuses to send on IBAN-like strings, 32-hex ids, forbidden field names or redacted terms. The advisor prompt is `prompts/advisor_v2.md`.

Adapters: advisor `fake | claude_cli`; notifier `dryrun | signal`. Swapping models or messengers is a config change.

Not yet built: scheduling (twice-daily timer), receiving Signal replies (out of scope), and a real `claude -p` run (needs a go-ahead, since it sends holdings to the model).

### Message and signals

- `payload.compute_signals` adds plain threshold labels (not sentiment, not forecasts) so the model spends tokens explaining, not scanning. Held positions: `high_risk_share`, `deep_drawdown`, `below_ma200`, `leveraged`, `warrant`, `no_market_data`. Watchlist: `negative_corr`, `diversifier`, `pullback_in_uptrend`, `strong_momentum`, `downtrend`.
- Price metrics (1m and 3m return, drawdown from 52-week high, distance from 200-day average) come from `marketdata.py analyze` (`price_metrics`), in EUR.
- The Signal message has sections (Opportunities, To review, Watch), filled round-robin by confidence so one kind cannot crowd out the others. Whole bullets are dropped when space runs out.
- Config: `message_language` (`en` default, `fr` available) and `message_max_chars` (default 1600). The model is asked to write in the same language.
- The candidate universe is the `watch: true` entries of the instruments file (sector, region, gold and bond ETFs on the free plan). Add tickers there.
- Signal keepalive: see `docs/SIGNAL_SETUP.md` section 5.
- Links: each bullet with a ticker is followed by a tappable link on its own line. They come from the registry in `links.py` (`links_file` in the config: a template plus per-ticker overrides, https only, tickers URL-quoted). The model never sees or writes links, so they cost no tokens, and any URL in model text is stripped. An agent that needs a URL calls `links.py get --tickers A,B` (read-only, local). Template: `config/links.example.json`.
- Model call size: `advisor.lean` (default true) and `advisor.effort` (use `low`) keep the `claude -p` call small; real token usage lands in `status.json`. See "Token and cost per run" in `docs/HANDOFF.md`.
- Staleness: the message shows when the holdings snapshot was exported ("Holdings as of 13/12 (2 day(s) old)"). The bank export itself still needs the owner to refresh it.
- Payload is slim by design: detail only for positions and candidates that carry a signal; no euro amounts are sent. The message is capped at 900 characters (`message_max_chars`), at most 4 ideas.
- Signal output is split: a header message, then one short message per idea with its link (`render_messages`, 400 characters max each). `message.txt` joins them with a separator line.

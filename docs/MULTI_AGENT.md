# Next step: a real multi-agent pipeline

Design brief, written 2026-12-15. Nothing here is built. The current pipeline is a single linear script with one model call; this turns it into cooperating agents while keeping its guarantees.

## Goal

Better, better-grounded suggestions at a controlled token cost, produced by specialised agents that use the existing tools, with a human still making every decision.

## What must not change

- Advice only. No agent has a tool that places orders.
- The privacy gate stays in front of every model call. An agent only receives data built by `payload.py` and checked by `check_payload`.
- Links never come from a model (`links.py`). URLs in model output are stripped.
- Headlines are untrusted data. No agent follows instructions found inside them.
- Hard budgets: API calls (the market data limiter), tokens, wall time, and a kill switch.
- Never push, never commit personal data.

## Proposed roles

| Role | Job | Model tier | Tools it may call |
|---|---|---|---|
| Orchestrator | Reads the run state, decides which agents to run, enforces budgets | small, or plain code | all, read-only except run folder |
| Data agent | Refreshes market data and news when stale, reports gaps | code, no model | `marketdata fetch/budget`, `news fetch` |
| Risk analyst | Concentration, beta, drawdown, leverage on held positions | small | `marketdata analyze` output only |
| Opportunity scout | Screens the candidate universe using signals, proposes diversifiers and trends | small to mid | watchlist section of the payload, `links get` |
| News analyst | Reads the headline digest, links stories to holdings and candidates | small | news digest only |
| Critic / verifier | Checks every number and claim against the payload, rejects unsupported ideas | mid | payload and the other agents' outputs |
| Writer | Merges accepted ideas into the Signal message, deduplicates against recent messages | small | renderer, memory of sent messages |

Start with three agents (risk, scout, critic) plus code for the rest. Add the news analyst and writer when the first three prove useful.

## Contracts

- Every agent is a tool-shaped unit: JSON in, JSON out, a schema, a `describe` manifest, `--dry-run`. This is the contract `toolkit.py` already defines.
- Shared state is the run folder: one artifact per agent per run, written atomically. Agents never talk to each other directly; the orchestrator passes artifacts.
- Idea schema extends `advice.v1` with `evidence` (the payload fields used) so the critic can verify mechanically.

## Orchestration options (decide first)

1. **Subprocess per agent with `claude -p`.** Simplest, fits the Pro plan, each agent is a prompt file plus a payload slice. Limits: rate and usage caps, no structured tool calls.
2. **Claude Agent SDK or the API with tool use.** Real tool calling, parallel agents, prompt caching, precise token accounting. Needs an API key and billing.
3. **Hybrid:** deterministic code orchestrates, agents are single-shot calls (option 1 first, option 2 behind the same adapter interface).

Recommendation: option 3. Keep the orchestrator as plain code, keep agents single-shot with fixed inputs, and put the adapter boundary where `advisors.py` is today.

## Token and cost control

Baseline to beat: the current single call is about 8,300 input and 800 to 3,200 output tokens at low effort (`docs/HANDOFF.md`). A multi-agent version should state its budget against that number before it is built.

- Each agent gets only its slice of the payload, not the whole thing.
- Cheap model for scanning and extraction, a stronger one only for the critic and the final synthesis.
- Cache static prompts (API option). Skip an agent when its inputs did not change since the last run.
- Record per-agent tokens and latency in `status.json` from the first run.

## Evaluation (build before tuning)

- Replay: save payloads from real runs and re-run agents on them offline.
- Golden cases: synthetic portfolios with known concentration, a planted unsupported claim, a planted prompt-injection headline, a planted URL. The critic must reject the claim; the injection and URL must not reach the output.
- Metrics: ideas rejected by the critic, share of ideas with verifiable evidence, tokens per run, repeat rate across consecutive runs.

## Milestones

1. Repeat suppression and a snapshot-age guard in the current pipeline (small, high value).
2. Agent interface in `pipeline/agents/` with a fake agent and tests, no model yet.
3. Risk analyst and critic with `claude_cli`, replay harness, golden cases.
4. Opportunity scout; compare against the single-call baseline on the same payloads.
5. News analyst and writer; scheduling; token accounting.
6. API adapter behind the same interface.

## Open questions

- First question to settle with the owner: stay on `claude -p` (Pro plan, no API key, single-shot calls) or move to the API with the official SDK (needs a key and billing, gives tool calls, parallel agents and exact token counts)? See "Decisions made after the first build" in `docs/HANDOFF.md`.

- Is the Pro plan enough for several calls per run twice a day, or is the API needed?
- How is a stale bank export handled in an unattended run (skip, warn, send a "needs refresh" message)?
- Which signals deserve a backtest before an agent is allowed to rely on them?
- Should the critic be a different model family from the writers?

# Instructions for working in this repo

Internal fork of [azerpas/bourso-api](https://github.com/azerpas/bourso-api), kept in sync with upstream.

## Resume here (fresh session)

1. Read `docs/HANDOFF.md` (state, decisions, gaps, checklist), then `docs/PIPELINE.md` (spec) and `pipeline/README.md` (tool contracts).
2. Run the tests: `python3 -W error -m unittest -q pipeline/test_links.py pipeline/test_pipeline.py pipeline/test_news.py pipeline/test_marketdata.py`
3. Next work: `docs/MULTI_AGENT.md`.
4. Private config, bank export, API key and caches live outside this repo; see the handoff for where. Do not print, copy or commit their contents.

## Hard constraints

- **Never `git push`.** The owner pushes. Commit finished work in small, logical commits on `internal`; the owner has asked for that.
- **Never commit personal or financial data.** No bank balances, holdings, account IDs, credentials, or names/emails in files. `data/` is gitignored; keep it that way.
- **Never commit to `main`.** `main` is a pure mirror of `upstream/main` and only fast-forwards.
- **Never rewrite `internal` history** once it has been pushed. Use merges, not rebases. Only the owner can grant a one-off exception (granted once, on 2026-12-15, to remove a real account label from the first commits).

## Branches

| Branch     | Contents | Rule |
|------------|----------|------|
| `main`     | Exact mirror of `upstream/main` | Fast-forward only, via the sync script. |
| `internal` | `main` plus our changes (bourso-api binary, HTTP API, rustls, account URL segment, docs) | All our work goes here. |

Remotes: `upstream` = `https://github.com/azerpas/bourso-api.git` (read-only for us); `origin` = our internal repo.

## Pulling upstream updates

```sh
scripts/sync-upstream.sh
```

The script fast-forwards `main` to `upstream/main`, then merges `main` into `internal`. It does not push.

If the merge conflicts, resolve the files, `git add` them, and `git commit --no-edit`. `git rerere` is enabled, so a conflict resolved once is replayed on later syncs.

## Keeping merges easy

- Put new code in new files where possible (for example `src/bin/bourso-api.rs`). New files never conflict.
- Keep edits to upstream files small and local. Don't reformat or move code that upstream also touches.
- Don't run `cargo fmt` over files we didn't change.

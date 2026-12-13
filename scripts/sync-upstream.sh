#!/usr/bin/env bash
# Pull the latest upstream (azerpas/bourso-api) into this repo.
#   main     = exact mirror of upstream/main (fast-forward only)
#   internal = our work, merged on top of main
# Never pushes. See CLAUDE.md.

set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
  echo "error: uncommitted changes. Commit or stash first." >&2
  exit 1
fi

if ! git remote get-url upstream >/dev/null 2>&1; then
  echo "error: no 'upstream' remote. Add it with: git remote add upstream https://github.com/azerpas/bourso-api.git" >&2
  exit 1
fi

START_BRANCH="$(git rev-parse --abbrev-ref HEAD)"
OLD_MAIN="$(git rev-parse -q --verify main || echo none)"

echo "==> Fetching upstream"
git fetch --prune upstream

echo "==> Fast-forwarding main to upstream/main"
git checkout -q main
if ! git merge --ff-only -q upstream/main; then
  echo "error: main has diverged from upstream/main. It must stay a pure mirror; fix by hand." >&2
  git checkout -q "$START_BRANCH"
  exit 1
fi

if [[ "$OLD_MAIN" == "$(git rev-parse main)" ]]; then
  echo "==> No new upstream commits."
else
  echo "==> New upstream commits:"
  git log --oneline "$OLD_MAIN..main" | sed 's/^/    /'
fi

echo "==> Merging main into internal"
git checkout -q internal
if git merge --no-edit main; then
  echo "==> Merge clean. Not pushed; push when ready: git push origin main internal"
else
  echo "CONFLICT with upstream. Resolve the files listed by 'git status', then:" >&2
  echo "  git add <files> && git commit --no-edit" >&2
  exit 2
fi

#!/usr/bin/env bash
# Staging-first deploy for Railway.
#
#   scripts/deploy.sh             push main -> staging, verify, ask, push main -> production, verify
#   scripts/deploy.sh --staging   stop after verifying staging
#
# Needs: git, curl, python, and the Railway CLI logged in to this project.
# Checks per environment: deploy SUCCESS for the pushed commit, site returns 200,
# runtime log says "Private fixes installed", no GitHub token string in any log.
# Production deploys cause ~1 min downtime (scans volume => stop-before-start).
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

SERVICE=agent-a
STAGING_URL=https://agent-a-staging.up.railway.app
PROD_URL=https://agent-a.up.railway.app
ONLY_STAGING=0
[ "${1:-}" = "--staging" ] && ONLY_STAGING=1

die() { echo "FAIL: $*" >&2; exit 1; }

[ "$(git rev-parse --abbrev-ref HEAD)" = "main" ] || die "check out main first"
[ -z "$(git status --porcelain --untracked-files=no)" ] || die "uncommitted changes"
SHA=$(git rev-parse HEAD)
echo "Deploying $(git log --oneline -1)"

echo "== tests"
(cd readiness && TESTING=1 python -m pytest tests -q) || die "tests failed"

# Print the newest deployment id + status for our commit in an environment.
deployment_for_commit() {
  railway deployment list --service "$SERVICE" --environment "$1" --limit 10 --json 2>/dev/null |
    python -c "
import json, sys
sha = sys.argv[1]
for d in json.load(sys.stdin):
    if (d.get('meta') or {}).get('commitHash', '').startswith(sha):
        print(d['id'], d['status']); break
" "$SHA"
}

verify() {  # verify <environment> <url>
  local env=$1 url=$2 id="" status="" out="" i
  echo "== waiting for $env deploy of ${SHA:0:7}"
  for i in $(seq 1 90); do
    # Command substitution, not `read < <(...)`: process substitution is
    # unreliable with native Windows executables under Git Bash.
    out=$(deployment_for_commit "$env" < /dev/null || true)
    id=${out%% *}; status=${out##* }
    case "${status:-}" in
      SUCCESS) break ;;
      FAILED|CRASHED|REMOVED) die "$env deployment $id is $status" ;;
    esac
    sleep 10
  done
  [ "${status:-}" = "SUCCESS" ] || die "$env deploy did not finish in 15 min"
  for i in $(seq 1 30); do
    [ "$(curl -s -o /dev/null -w '%{http_code}' "$url/")" = "200" ] && break
    sleep 5
  done
  [ "$(curl -s -o /dev/null -w '%{http_code}' "$url/")" = "200" ] || die "$url/ is not returning 200"
  local runtime build
  runtime=$(railway logs --deployment "$id" --service "$SERVICE" --environment "$env" < /dev/null 2>&1 || true)
  build=$(railway logs --build "$id" --service "$SERVICE" --environment "$env" < /dev/null 2>&1 || true)
  if printf '%s\n%s' "$runtime" "$build" | grep -qE 'ghp_|github_pat_'; then
    die "a GitHub token string appears in the $env logs — rotate PRIVATE_REPO_PAT"
  fi
  printf '%s' "$runtime" | grep -q "Private fixes installed" ||
    echo "WARNING: $env did not log 'Private fixes installed' (paid reports use the stub)"
  echo "OK: $env ($url) deployment $id"
}

echo "== push main -> staging"
git push origin main:staging
verify staging "$STAGING_URL"

[ "$ONLY_STAGING" = 1 ] && { echo "Staging verified; production untouched."; exit 0; }

read -r -p "Staging looks good. Push to PRODUCTION now (~1 min downtime)? [y/N] " answer
[ "$answer" = "y" ] || [ "$answer" = "Y" ] || { echo "Stopped before production."; exit 0; }

echo "== push main -> production"
git push origin main
verify production "$PROD_URL"
echo "Done. If production misbehaves: git revert HEAD && scripts/deploy.sh"

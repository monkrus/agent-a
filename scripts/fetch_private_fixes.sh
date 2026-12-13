#!/bin/sh
# Download the private fix recipes at build time (see readiness/fixes.py).
# Lives in a script so the token never appears in the logged build command:
# Railway prints each RUN line with variables already expanded.
# Uses the GitHub contents API, which accepts fine-grained tokens
# (repository access: agent-a-private, permission Contents: read-only).
OUT=readiness/_fixes_private.py
URL=https://api.github.com/repos/monkrus/agent-a-private/contents/readiness/_fixes_private.py

if [ -z "${PRIVATE_REPO_PAT:-}" ]; then
  echo "PRIVATE_REPO_PAT not set; using fixes stub"
  exit 0
fi

code=$(curl -s -o "$OUT" -w '%{http_code}' \
  -H "Authorization: Bearer ${PRIVATE_REPO_PAT}" \
  -H "Accept: application/vnd.github.raw" \
  -H "X-GitHub-Api-Version: 2022-11-28" \
  "$URL") || code="curl-error"

if [ "$code" = "200" ]; then
  echo "Private fixes installed"
else
  rm -f "$OUT"
  echo "WARNING: private fixes download failed (HTTP $code); using fixes stub"
fi

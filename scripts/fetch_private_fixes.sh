#!/bin/sh
# Download the private fix recipes (see readiness/fixes.py). Called by
# scripts/start.sh at container start, so the token is only a runtime variable:
# it never appears in a build log (Railway prints build commands with variables
# expanded) or in an image layer.
# Uses the GitHub contents API, which accepts fine-grained tokens
# (repository access: agent-a-private, permission Contents: read-only).
OUT=readiness/_fixes_private.py
URL=https://api.github.com/repos/monkrus/agent-a-private/contents/readiness/_fixes_private.py

if [ -z "${PRIVATE_REPO_PAT:-}" ]; then
  echo "PRIVATE_REPO_PAT not set; using fixes stub"
  exit 0
fi

TMP="$OUT.download"
code=$(curl -s -o "$TMP" -w '%{http_code}' \
  -H "Authorization: Bearer ${PRIVATE_REPO_PAT}" \
  -H "Accept: application/vnd.github.raw" \
  -H "X-GitHub-Api-Version: 2022-11-28" \
  "$URL") || code="curl-error"

if [ "$code" = "200" ]; then
  mv "$TMP" "$OUT"
  echo "Private fixes installed"
else
  rm -f "$TMP"   # never touch an existing $OUT on failure
  echo "WARNING: private fixes download failed (HTTP $code); using fixes stub"
fi

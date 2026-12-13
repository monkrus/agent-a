#!/bin/sh
# Download the private fix recipes at build time (see readiness/fixes.py).
# Lives in a script so the token never appears in the logged build command:
# Railway prints each RUN line with variables already expanded.
if [ -n "${PRIVATE_REPO_PAT:-}" ]; then
  if curl -sf -H "Authorization: token ${PRIVATE_REPO_PAT}" -L \
      https://raw.githubusercontent.com/monkrus/agent-a-private/main/readiness/_fixes_private.py \
      -o readiness/_fixes_private.py; then
    echo "Private fixes installed"
  else
    echo "WARNING: private fixes download failed; using fixes stub"
  fi
else
  echo "PRIVATE_REPO_PAT not set; using fixes stub"
fi

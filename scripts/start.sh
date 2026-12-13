#!/bin/sh
# Container entry point (Railway). Builder-agnostic: used by Nixpacks and the Dockerfile.
# 1. Fetch private fix recipes at start-up, so the token is a runtime variable only
#    (never in a build log or image layer). Falls back to the public stub on failure.
# 2. Start gunicorn. No --bind: gunicorn binds 0.0.0.0:$PORT when PORT is set,
#    so the command needs no shell variable expansion.
cd "$(dirname "$0")/.." || exit 1
sh scripts/fetch_private_fixes.sh
exec gunicorn readiness.app:app --timeout 180 --workers 2 --threads 4 --worker-class gthread

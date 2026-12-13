# Production image for Railway. Replaces nixpacks.toml (Nixpacks is deprecated
# and Railway's Infrastructure-as-Code format only supports the DOCKERFILE builder).
# Keep the steps in sync with what nixpacks.toml did:
#   1. pip install -r requirements.txt
#   2. playwright install --with-deps chromium   (browser checks RDY-017..021)
#   3. fetch _fixes_private.py from agent-a-private when PRIVATE_REPO_PAT is set
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

# /app matches the Nixpacks layout; the scans volume is mounted at /app/readiness/.scans
WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl gcc \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install -r requirements.txt \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

COPY . .

# Railway passes a service variable to the build only when it is declared as ARG.
# Optional: without it the public fixes.py stub serves placeholder recipes.
ARG PRIVATE_REPO_PAT
RUN if [ -n "$PRIVATE_REPO_PAT" ]; then \
      curl -sf -H "Authorization: token $PRIVATE_REPO_PAT" -L \
        https://raw.githubusercontent.com/monkrus/agent-a-private/main/readiness/_fixes_private.py \
        -o readiness/_fixes_private.py \
      && echo "Private fixes installed" \
      || echo "WARNING: private fixes download failed; using stub"; \
    else echo "PRIVATE_REPO_PAT not set; using fixes stub"; fi

# Shell form so Railway's $PORT expands. Same command as railway.json / Procfile.
CMD gunicorn readiness.app:app --bind 0.0.0.0:$PORT --timeout 180 --workers 2 --threads 4 --worker-class gthread

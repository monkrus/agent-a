# Production image for Railway. Replaces nixpacks.toml (Nixpacks is deprecated
# and Railway's Infrastructure-as-Code format only supports the DOCKERFILE builder).
# Keep the steps in sync with what nixpacks.toml did:
#   1. pip install -r requirements.txt
#   2. playwright install --with-deps chromium   (browser checks RDY-017..021)
#   3. private fixes: fetched at container start by scripts/start.sh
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

# Private fix recipes are fetched at container start by scripts/start.sh, so the
# token is a runtime variable only (never a build arg, log line or image layer).
# No $PORT here: gunicorn binds 0.0.0.0:$PORT itself when PORT is set.
CMD ["sh", "scripts/start.sh"]

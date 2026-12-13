# Deploying Agent-A Readiness Scanner

## Platform recommendation: Railway

Railway is the best fit for this app:
- Builds from the repo-root `Dockerfile` automatically (no railway.json needed)
- Persistent disk available ($0.25/GB/mo) for `.scans/` JSON store
- Env var UI for secrets (ANTHROPIC_API_KEY, STRIPE keys, etc.)
- Free trial tier, then usage-based ($5/mo hobby plan covers this)
- Custom domains + automatic HTTPS
- One-click deploys from GitHub

Alternatives considered:
- **Render**: works, but free tier sleeps after 15 min (scan timeouts)
- **Fly.io**: requires Dockerfile + fly.toml, volume setup more manual
- **Vercel/Netlify**: not suited for long-running Python + Pillow

## Prerequisites

1. A Railway account (https://railway.com — sign in with GitHub)
2. The `monkrus/agent-a` repo connected to Railway
3. These env vars set in Railway dashboard:

| Variable | Required | Notes |
|----------|----------|-------|
| `ANTHROPIC_API_KEY` | Yes | For real Claude extraction |
| `SHOPPER` | Yes | Set to `anthropic` for production |
| `STRIPE_SECRET_KEY` | For paid reports | Stripe dashboard |
| `STRIPE_WEBHOOK_SECRET` | For agency credit packs (credits granted even if buyer closes tab) | Stripe → Developers → Webhooks → add endpoint `https://<host>/stripe/webhook` with events `checkout.session.completed` + `checkout.session.async_payment_succeeded` |
| `STRIPE_PRICE_ID` | For paid reports | Stripe dashboard |
| `FLASK_SECRET_KEY` | Yes | `python -c "import secrets; print(secrets.token_hex(32))"` |
| `DEV_MODE` | No | Set `true` only for demo/testing |
| `ADMIN_TOKEN` | For the stats page | `python -c "import secrets; print(secrets.token_urlsafe(24))"` — then open `/admin/stats?token=<value>` |
| `PRIVATE_REPO_PAT` | For real fix recipes | Fine-grained GitHub token: repository access `agent-a-private` only, Contents read-only. Read at container start, never at build time |
| `SITE_URL` | No | Public origin for canonical/sitemap/robots URLs, e.g. `https://agent-a.example`. Unset = request host. Set it after a domain move |
| `GOOGLE_SITE_VERIFICATION` | No | Search Console HTML-file name(s), comma-separated, e.g. `google0123abcd.html` |
| `NOINDEX_ALL` | No | `1` = noindex every page and `Disallow: /` in robots.txt. Automatic on any Railway environment not named `production` |
| `PORT` | Auto | Railway sets this automatically; gunicorn binds `0.0.0.0:$PORT` itself |

## Files already prepared

- `Dockerfile` — production image: Python 3.12, `pip install`, Playwright Chromium.
  Railway detects it at the repo root. CMD is `sh scripts/start.sh`
- `scripts/start.sh` — fetches the private fix recipes, then starts gunicorn
  (no `--bind`: gunicorn reads `PORT`, so no shell expansion is needed)
- `scripts/fetch_private_fixes.sh` — the fetch itself (GitHub contents API)
- `scripts/deploy.sh` — staging-first deploy helper (see below)
- `Procfile` — same start command, for platforms that read it
- `requirements.txt` — all Python dependencies

Railway's Config as Code (`railway.json`) and Nixpacks are deprecated and no
longer used (removed Dec 2026). Set the healthcheck path (`/`) and restart
policy in the dashboard: Service > Settings > Deploy.

Never pass secrets as Docker build args: Railway prints build commands with
variables expanded, so the value lands in the build log.

## Deployment steps (you run these)

### 1. Create the Railway project

```bash
# Install Railway CLI (if not already)
npm install -g @railway/cli

# Login
railway login

# Link to your repo
cd agent-a
railway init
# Or: create project in Railway dashboard, connect GitHub repo
```

### 2. Add persistent storage for scans

Scans are stored as JSON files in `readiness/.scans/`. By default this
is ephemeral (lost on redeploy). To persist:

**Option A — Railway Volume (recommended):**
```
# In Railway dashboard: Service > Settings > Volumes
# Mount path: /app/readiness/.scans
# Size: 1 GB is plenty
```

**Option B — No volume (acceptable for now):**
Scans regenerate on demand. Existing permalinks break on redeploy,
but new scans work immediately. Fine for launch; add volume later.

### 3. Set environment variables

```bash
# In Railway dashboard: Service > Variables
# Or via CLI:
railway variables set ANTHROPIC_API_KEY=sk-ant-...
railway variables set SHOPPER=anthropic
railway variables set FLASK_SECRET_KEY=$(python -c "import secrets; print(secrets.token_hex(32))")
# Add Stripe keys when ready
```

### 4. Deploy

```bash
# Push to main triggers auto-deploy if GitHub is connected
git push origin main

# Or manual deploy:
railway up
```

### 5. Custom domain (optional)

```
# Railway dashboard: Service > Settings > Domains
# Add your custom domain, point DNS CNAME to the provided target
```

### 6. Verify

```
# Railway gives you a URL like: agent-a-production.up.railway.app
curl https://YOUR-DOMAIN/
curl https://YOUR-DOMAIN/r/SOME_SCAN_ID
```

## Estimated setup effort

- Railway account + project creation: 5 minutes
- Env vars: 2 minutes
- First deploy (auto from GitHub push): 2-3 minutes build
- Volume for persistence: 2 minutes in dashboard
- Custom domain + DNS: 5 minutes + propagation

**Total: ~15 minutes hands-on.**

## Private fix recipes

Full fix recipes (`_fixes_private.py`) live in the `agent-a-private` repo,
not in the public scanner. To make them available at deploy time:

At container start, `scripts/start.sh` runs `scripts/fetch_private_fixes.sh`,
which downloads `readiness/_fixes_private.py` from `agent-a-private` through
the GitHub contents API using `PRIVATE_REPO_PAT`. `fixes.py` auto-discovers
the co-located file. If the token is unset or the download fails, the log says
so (with the HTTP status, never the token) and the public stub is used.

Check a deploy picked them up: the runtime log line `Private fixes installed`.

`FIXES_MODULE=<import path>` still works as an override if you package the
recipes as an installable module instead.

## Staging and the deploy routine

A `staging` Railway environment mirrors production at
`https://agent-a-staging.up.railway.app`. It deploys from the `staging` git
branch, has its own (empty) volume, and has Stripe, SMTP, `ADMIN_TOKEN` and
`GOOGLE_SITE_VERIFICATION` emptied, `UCP_COMPARE=0`, and is never indexed.

Every change goes to staging first:

```bash
scripts/deploy.sh            # push main -> staging, wait, check it,
                             # then ask before pushing main -> production
```

Production deploys cause ~1 minute of downtime: the scans volume can attach to
only one container, so Railway stops the old one before starting the new one.
A failed deploy therefore takes the site down until a revert is deployed —
which is why staging comes first.

## Production notes

- gunicorn runs with `--workers 2 --threads 4 --worker-class gthread`.
  This prevents a single slow scan from blocking all other requests.
  Railway hobby gives 1 vCPU — 2 workers × 4 threads handles concurrent
  scans comfortably. Each worker forks the app, so:
  - **Rate limits and scan counts** are sqlite-backed (cross-worker safe).
  - **Fetch cache** (`_fetch_cache`) is per-process — acceptable, each worker
    builds its own short-lived cache.
  - **`FLASK_SECRET_KEY`** must be set in production — without it, each
    worker generates its own random key and sessions break across workers.
  - Playwright browser instances are per-thread — budget ~150 MB per
    concurrent browser check. With 2 workers × 4 threads, worst case is
    8 concurrent browser instances (~1.2 GB). Tune `--threads` down if
    memory-constrained.
- Pillow wheels need no extra system libraries in the Docker image.
- No database migration needed — scan store is flat JSON files.
- gunicorn binds to `0.0.0.0:$PORT` on its own (Railway sets PORT automatically).

#!/usr/bin/env python3
"""
app.py — web frontend for the Agent Accessibility readiness scanner.

The ListingIQ-style funnel:
  1. Merchant enters a product page URL.
  2. Engine scans it (N runs, weighted score).
  3. Free tier: score + headline + check-level pass/fail (no details).
  4. Paid tier: full per-check breakdown, evidence, fixes — unlocked via Stripe.

Run:
  pip install -r requirements.txt
  FLASK_APP=app.py flask run          # dev
  SHOPPER=mock flask run              # offline / demo mode

Env vars:
  SHOPPER          mock | anthropic  (default: mock)
  ANTHROPIC_API_KEY  required if SHOPPER=anthropic
  STRIPE_SECRET_KEY  required for paid checkout
  FLASK_SECRET_KEY   session signing (defaults to random per-restart in dev)
  SCAN_N             shopper runs per check (default: 5 for web, 10 for CLI)
  SMTP_HOST          SMTP server (default: smtp.gmail.com)
  SMTP_PORT          SMTP port (default: 587)
  SMTP_USER          SMTP username / login email
  SMTP_PASS          SMTP password or app password
  FROM_EMAIL         sender address (defaults to SMTP_USER)
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import pathlib
import secrets
import sys

from dotenv import load_dotenv
load_dotenv(pathlib.Path(__file__).resolve().parent.parent / ".env")

import functools
from html import escape as _html_escape
from flask import (Flask, Response, abort, jsonify, redirect, render_template,
                   g, render_template_string, request, send_file, send_from_directory, session,
                   url_for)
from werkzeug.security import generate_password_hash, check_password_hash

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fetch as fetchmod   # noqa: E402
import fixes as fixesmod   # noqa: E402
import impact as impactmod # noqa: E402
import intel as intelmod   # noqa: E402
import scorers             # noqa: E402
import categories          # noqa: E402
import studies             # noqa: E402
import ucp_client          # noqa: E402
import yaml                # noqa: E402
import emailer             # noqa: E402
from shopper import ask_batch_detailed  # noqa: E402

app = Flask(__name__)
# Static files are cache-busted with ?v=<content hash> (see _static_version),
# so browsers may keep them for a year.
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 31536000

_static_hashes: dict = {}


@app.url_defaults
def _static_version(endpoint, values):
    """Append ?v=<hash of the file> to every url_for('static', ...)."""
    if endpoint != "static" or "filename" not in values or "v" in values:
        return
    fn = values["filename"]
    if fn not in _static_hashes:
        import hashlib
        path = pathlib.Path(app.static_folder) / fn
        try:
            _static_hashes[fn] = hashlib.sha256(path.read_bytes()).hexdigest()[:10]
        except OSError:
            _static_hashes[fn] = ""
    if _static_hashes[fn]:
        values["v"] = _static_hashes[fn]


@app.template_filter("timestamp_to_date")
def _timestamp_to_date_filter(ts):
    """Convert a Unix timestamp to a readable date string."""
    try:
        return datetime.datetime.fromtimestamp(int(ts)).strftime("%b %d, %Y")
    except Exception:
        return "—"


# ---- Reverse proxy (Railway, Render, etc.) -----------------------------------
# Tell Flask it's behind HTTPS so session cookies, redirects, and url_for work.
from werkzeug.middleware.proxy_fix import ProxyFix
# x_host=0: links in emails / Stripe redirects are built from the Host the
# platform routed on, never from a client-supplied X-Forwarded-Host.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=0)
# Largest legitimate body is /api/agent-traffic (10MB of logs).
app.config["MAX_CONTENT_LENGTH"] = 11 * 1024 * 1024

# ---- Secret key check -------------------------------------------------------
_flask_env = os.environ.get("FLASK_ENV", "production")
_flask_secret = os.environ.get("FLASK_SECRET_KEY", "")
_is_testing = "pytest" in sys.modules or os.environ.get("TESTING", "") == "1"
if not _flask_secret and _flask_env != "development" and not _is_testing:
    # Allow app to start in debug mode without FLASK_SECRET_KEY
    if not os.environ.get("FLASK_DEBUG", "0") == "1":
        raise RuntimeError(
            "FLASK_SECRET_KEY is not set. Set it in .env or environment, "
            "or set FLASK_ENV=development for local dev."
        )
# In multi-worker mode (gthread), each worker gets its own random key —
# sessions will break across workers if FLASK_SECRET_KEY is not set.
# This fallback is only for single-worker debug/dev mode.
app.secret_key = _flask_secret or secrets.token_hex(32)

# ---- Session cookie security ------------------------------------------------
_is_dev = _flask_env == "development" or os.environ.get("FLASK_DEBUG") == "1"
app.config["SESSION_COOKIE_SECURE"] = not _is_dev  # HTTPS only in production
app.config["SESSION_COOKIE_HTTPONLY"] = True        # no JS access
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"      # sent on top-level navigations (Stripe redirect)

CHECKS_PATH = pathlib.Path(__file__).resolve().parent / "checks" / "shopify-v1.yaml"
SCANS_DIR = pathlib.Path(__file__).resolve().parent / ".scans"
SCANS_DIR.mkdir(exist_ok=True)

# ---- Persistent mount detection --------------------------------------------
import logging as _logging
_logger = _logging.getLogger("agent-a")


def _detect_persistent_mount():
    """Check whether .scans/ is on a persistent volume mount."""
    # Railway volumes are mounted over the app directory — check if the
    # .scans dir is on a different device from the app root
    try:
        scans_stat = os.stat(str(SCANS_DIR))
        app_stat = os.stat(str(pathlib.Path(__file__).resolve().parent))
        # Different device ID → likely a mounted volume
        if scans_stat.st_dev != app_stat.st_dev:
            return True
        # Presence of a Railway volume marker file
        if (SCANS_DIR / ".railway-volume").exists():
            return True
        # Fallback: env var override
        if os.environ.get("SCANS_PERSISTENT", "").lower() in ("1", "true"):
            return True
    except Exception:
        pass
    return False


_persistent = _detect_persistent_mount()
_scan_count = len(list(SCANS_DIR.glob("*.json")))
_logger.warning(
    "Scans dir: %s | persistent mount: %s | existing scans: %d",
    SCANS_DIR, "YES" if _persistent else "NO (ephemeral — will be lost on redeploy)",
    _scan_count,
)

# ---- Shared sqlite store for rate limits + stats cache ----------------------
# Works across gunicorn workers (file-level locking via sqlite WAL mode)
import time as _time
import sqlite3 as _sqlite3

_STORE_PATH = SCANS_DIR / "_app_store.db"

def _init_store():
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=5)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""CREATE TABLE IF NOT EXISTS rate_limits (
        ip TEXT PRIMARY KEY, last_scan REAL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS stats_cache (
        key TEXT PRIMARY KEY, value TEXT, ts REAL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS counters (
        key TEXT PRIMARY KEY, value INTEGER DEFAULT 0)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS send_limits (
        scan_id TEXT, ts REAL)""")
    # First-party analytics: aggregate counts only — no IPs, no cookies.
    conn.execute("""CREATE TABLE IF NOT EXISTS page_views (
        day TEXT NOT NULL, path TEXT NOT NULL, referrer TEXT NOT NULL,
        views INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (day, path, referrer))""")
    # vid is a salted daily hash of IP+UA: counts unique visitors per day
    # without being linkable across days or back to an IP.
    conn.execute("""CREATE TABLE IF NOT EXISTS daily_visitors (
        day TEXT NOT NULL, vid TEXT NOT NULL, PRIMARY KEY (day, vid))""")
    # Cost-leak guards: atomic per-payment run counter and one-shot refunds.
    conn.execute("""CREATE TABLE IF NOT EXISTS paid_runs (
        scan_id TEXT PRIMARY KEY, runs INTEGER NOT NULL DEFAULT 0)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS refunds (
        scan_id TEXT PRIMARY KEY, agency_id INTEGER, ts REAL NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS login_failures (
        key TEXT NOT NULL, ts REAL NOT NULL)""")
    # Agency tables
    conn.execute("""CREATE TABLE IF NOT EXISTS agencies (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        email TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        api_key TEXT UNIQUE NOT NULL,
        credits INTEGER DEFAULT 0,
        created_at REAL NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS agency_scans (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        agency_id INTEGER NOT NULL,
        scan_id TEXT NOT NULL,
        domain TEXT NOT NULL,
        target_url TEXT NOT NULL,
        created_at REAL NOT NULL,
        FOREIGN KEY (agency_id) REFERENCES agencies(id))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS agency_purchases (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        agency_id INTEGER NOT NULL,
        pack TEXT NOT NULL,
        credits_added INTEGER NOT NULL,
        amount_cents INTEGER NOT NULL,
        stripe_session_id TEXT,
        created_at REAL NOT NULL,
        FOREIGN KEY (agency_id) REFERENCES agencies(id))""")
    # One Stripe session can be redeemed exactly once, even if the success
    # redirect and the webhook race. SQLite UNIQUE permits multiple NULLs
    # (DEV_MODE purchases have no session id).
    try:
        conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_purchases_stripe_session
                        ON agency_purchases(stripe_session_id)""")
    except _sqlite3.IntegrityError:
        _logger.error("agency_purchases has duplicate stripe_session_id rows; "
                      "unique index not created — dedupe relies on fulfill check")
    # Single $49 audits. One row per Stripe session (the success redirect and
    # the webhook may both record it). Recording never starts a run: the
    # buyer's cookie does, or the owner via /admin/orders.
    conn.execute("""CREATE TABLE IF NOT EXISTS single_purchases (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        scan_id TEXT NOT NULL,
        stripe_session_id TEXT UNIQUE NOT NULL,
        buyer_email TEXT,
        amount_cents INTEGER NOT NULL,
        paid_at REAL NOT NULL)""")
    seed = max(int(os.environ.get("SCAN_COUNT_SEED", "0")), _scan_count)
    conn.execute("""INSERT OR IGNORE INTO counters (key, value) VALUES ('total_scans', ?)""", (seed,))
    conn.commit()
    conn.close()


def _increment_scan_count():
    """Increment the total scan counter. Returns the new count."""
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=5)
    try:
        conn.execute("UPDATE counters SET value = value + 1 WHERE key = 'total_scans'")
        conn.commit()
        row = conn.execute("SELECT value FROM counters WHERE key = 'total_scans'").fetchone()
        return row[0] if row else 0
    finally:
        conn.close()


def _get_scan_count() -> int:
    try:
        conn = _sqlite3.connect(str(_STORE_PATH), timeout=5)
        try:
            row = conn.execute("SELECT value FROM counters WHERE key = 'total_scans'").fetchone()
            return row[0] if row else 0
        finally:
            conn.close()
    except _sqlite3.OperationalError as exc:
        _log_db_locked("scan counter read", exc)
        return 0

_init_store()

SCAN_RATE_LIMIT = int(os.environ.get("SCAN_RATE_LIMIT", "30"))  # seconds between scans per IP


def _check_rate_limit(client_ip: str) -> int | None:
    """Check rate limit. Returns seconds to wait, or None if OK."""
    now = _time.time()
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=5)
    try:
        row = conn.execute("SELECT last_scan FROM rate_limits WHERE ip = ?",
                           (client_ip,)).fetchone()
        if row and now - row[0] < SCAN_RATE_LIMIT:
            return int(SCAN_RATE_LIMIT - (now - row[0])) + 1
        conn.execute("""INSERT INTO rate_limits (ip, last_scan) VALUES (?, ?)
                        ON CONFLICT(ip) DO UPDATE SET last_scan = ?""",
                     (client_ip, now, now))
        # Prune old entries
        # Prune old entries (signup markers live 24h — see _signup_credit_allowed)
        conn.execute("DELETE FROM rate_limits WHERE (last_scan < ? AND ip NOT LIKE 'signup:%') "
                     "OR last_scan < ?", (now - 600, now - 86400))
        conn.commit()
        return None
    finally:
        conn.close()


def _normalize_and_validate_url(raw: str) -> tuple[str | None, str | None]:
    """Normalize and validate a user-supplied URL.

    Returns (url, None) on success or (None, error_message) on failure.
    Shared by /scan, /scan-stream, and /compare so validation cannot drift.
    """
    from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
    url = raw.strip().lstrip("-*•· \t")
    if not url:
        return None, "No URL provided."
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    # Strip tracking/marketing params — keep only variant
    p = urlparse(url)
    if p.query:
        keep = {k: v for k, v in parse_qs(p.query).items() if k == "variant"}
        url = urlunparse(p._replace(query=urlencode(keep, doseq=True)))
    if len(url) > 2000:
        return None, "That URL is too long (max 2,000 characters). Please paste just the product page URL."
    p = urlparse(url)
    if not p.hostname or "." not in p.hostname:
        return None, ("That doesn't look like a valid URL. Please paste a product page URL "
                      "like: your-store.com/products/product-name")
    path = p.path.rstrip("/")
    if not path or path.count("/") < 2:
        return None, ("That looks like a homepage or collection page. "
                      "Please paste a specific product page URL instead — "
                      "on your store, click on any product and copy the URL from your browser. "
                      "It usually looks like: your-store.com/products/product-name")
    return url, None


SEV_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3, None: 4}

# ---- Per-check impact descriptions (paid report) ----------------------------
IMPACT_TEXTS = {
    "RDY-001": "No structured product data. Agents that rely on product data can't read your price or availability from it.",
    "RDY-002": "Your price only appears after JavaScript runs. Agents and crawlers that don't run JavaScript see no price on this page.",
    "RDY-003": "Your robots.txt blocks AI crawlers. Assistants that respect robots.txt won't read this page.",
    "RDY-004": "We couldn't find your return policy. An agent asked \"what's the return policy?\" may answer \"unknown\".",
    "RDY-005": "No llms.txt file. Agents that look for one get no guidance on your store.",
    "RDY-006": "Our AI shopper read the wrong price, or no price, in some runs. Shoppers comparing prices through an AI assistant may get the same wrong answer.",
    "RDY-007": "Our AI shopper could not tell whether your product is in stock in some runs. An assistant may tell a customer \"unknown\".",
    "RDY-008": "Our AI shopper did not identify your product correctly in some runs. An assistant may name the wrong item or leave yours out.",
    "RDY-009": "Our AI shopper couldn't find a return window in some runs. An agent asked \"what's the return policy?\" may answer \"unknown\".",
    "RDY-010": "Our AI shopper gave different shipping answers across runs. A customer asking an assistant \"how much is shipping?\" may get different answers.",
    "RDY-011": "Your llms.txt is missing or incomplete. AI agents get little or no guidance on your store, reducing their ability to help customers buy.",
    "RDY-012": "Your structured data is missing key fields. Agents comparing products have less information about yours.",
    "RDY-013": "Most of your page content only loads after JavaScript runs. Agents that don't run JavaScript see little of this page.",
    "RDY-014": "We couldn't find a recognisable \"Add to Cart\" button in the page code. An agent trying to buy for a customer may get stuck here.",
    "RDY-015": "We couldn't find size or colour options that agents can select. An agent may not be able to choose a variant.",
    "RDY-016": "Hidden text on your page could hijack AI agent behavior — making it recommend a competitor, quote wrong prices, or refuse to purchase.",
    "RDY-017": "Our AI agent tried to add your product to cart and did not succeed. If shopping agents hit the same problem, they can't buy from this page. See the step trace for what happened.",
    "RDY-018": "Our AI agent could not find your product using your site's search. Shopping agents that search your store may miss it too. See the step trace.",
    "RDY-019": "Our AI agent did not reach the checkout page. If shopping agents get stuck at the same point, the sale stops before payment. See the step trace.",
    "RDY-020": "Our AI agent, starting from your homepage, did not reach this product. Agents browsing your store may have the same trouble. See the step trace.",
    "RDY-021": "Our AI agent did not reach a related product from this page. Agents asked for alternatives may not find them here. See the step trace.",
    "RDY-022": "Your checkout requires an account. An agent without login details can't complete the purchase.",
    "RDY-023": "No programmatic cart endpoint. Headless AI agents that skip the browser cannot add items to cart.",
    "RDY-029": "No sitemap.xml found. Agents that use sitemaps to discover pages won't find your full catalog that way.",
    "RDY-030": "Your page took a long time to load. Agents with short timeouts may stop before it finishes.",
    "RDY-031": "Your site blocked our agent-like requests. Assistants sending similar requests may be blocked too.",
    "RDY-032": "No x402 payment signal was found, so agents that pay on their own with the x402 protocol can't pay this way. Other agent checkout paths (for example UCP or Shop Pay) are covered by separate checks.",
    "RDY-033": "Your page says the product is in stock in one place and out of stock in another. An agent reading both may report the wrong stock status.",
    "RDY-034": "No MCP server card. Agents that look for one won't learn what your store can do for them.",
    "RDY-035": "No OAuth discovery. Agents that need authenticated access have no standard way to find how to connect.",
    "RDY-036": "No markdown version of this page. Agents that ask for markdown get HTML instead, which is harder to read.",
    "RDY-037": "No A2A agent card. Google's agent-to-agent protocol cannot discover your store's capabilities.",
    "RDY-038": "No authentication documentation. Agents have no published guide for authenticating with your store's APIs.",
    "RDY-039": "No Link headers. Agents can't discover your API, search, or product catalog from your headers.",
    "RDY-040": "AI agents can't discover your store's capabilities via DNS. This emerging standard lets agents find you before they even visit your site.",
    "RDY-041": "No structured commerce protocols detected. AI agents that want to interact with your store beyond HTML have no way in.",
    "RDY-048": "AI agents that shop through your store's UCP catalog see different product data than your page shows — they may quote the wrong price or stock status.",
    "RDY-049": "When a shopper's AI agent asks your store's own agent about returns or shipping, it gets an answer that leaves out or contradicts what your site says.",
    "RDY-042": "Your reviews or Q&A section contains text that could manipulate AI agents — potentially redirecting customers to competitors.",
    "RDY-043": "Your cart API has no rate limiting. Malicious bots could manipulate your inventory by adding thousands of items to carts.",
    "RDY-044": "Your checkout has no bot protection. Automated agents could complete fraudulent purchases without any challenge.",
    "RDY-045": "Admin or API paths are publicly accessible. AI agents or attackers could discover sensitive store management endpoints.",
    "RDY-046": "Your product description is short. Assistants have less to go on when describing or recommending this product.",
    "RDY-047": "Some product images lack descriptive alt text. AI agents can't see images — they rely on alt text to understand what your product looks like.",
}

# ---- Per-check inconclusive explanations ------------------------------------
INCONCLUSIVE_TEXTS = {
    "RDY-007": "Your page doesn't expose stock availability in a machine-readable way. AI agents can't tell customers if it's in stock.",
    "RDY-017": "The agent interacted with the page but couldn't confirm the product was added to cart. Cause not determined; see the step trace.",
    "RDY-022": "The checkout page didn't load for our scanner's direct request. Cause not determined (bot protection, a redirect or a rate limit are candidates); the browser checkout flow (RDY-019) is the stronger signal.",
    "RDY-033": "No machine-readable availability found to check for contradictions. AI agents have no reliable stock signal on this page.",
    "RDY-035": "Our scanner couldn't reach the OAuth endpoint. This doesn't necessarily mean it's missing — it may require specific conditions.",
    "RDY-043": "We couldn't test rate limiting because the cart API wasn't accessible or rejected test requests.",
    "RDY-044": "The checkout page didn't load for our scanner, so we couldn't check for bot protection.",
}


# ---- Tier resolution (free vs paid) -----------------------------------------

def _payment_completed(scan_id: str) -> bool:
    """Check if a scan_id has a completed Stripe payment recorded."""
    # Payment state is stored in Flask session by /payment-success
    # For server-side checks outside request context, check scan metadata
    scan_path = SCANS_DIR / f"{scan_id}.json"
    if scan_path.exists():
        try:
            data = json.loads(scan_path.read_text(encoding="utf-8"))
            return data.get("meta", {}).get("paid", False)
        except Exception:
            pass
    return False


def resolve_tier(scan_id: str | None) -> str:
    """'paid' iff scan_id maps to a completed Stripe payment; else 'free'.
    Never trust a client-supplied tier field — derive it server-side."""
    if scan_id and _payment_completed(scan_id):
        return "paid"
    return "free"


def _browser_available() -> bool:
    """Check whether the browser_agent module (Playwright) is importable."""
    try:
        import browser_agent  # noqa: F401
        return True
    except ImportError:
        return False


def checks_for_tier(tier: str, checks: list[dict]) -> list[dict]:
    """Free tier = static checks only. Paid = static + shopper (+ browser if available)."""
    if tier == "free":
        return [c for c in checks if c.get("type") == "static"]
    # Paid: include browser checks only if Playwright is installed
    if _browser_available():
        return checks
    _logger.warning("browser_agent not available — 5 browser checks will be skipped for paid scan")
    return [c for c in checks if c.get("type") != "browser"]


def _load_checks():
    data = yaml.safe_load(CHECKS_PATH.read_text(encoding="utf-8"))
    return data.get("pack", "pack"), data.get("version", ""), data.get("checks", [])


def _check_counts():
    """Derive check counts from YAML — single source of truth."""
    _, _, checks = _load_checks()
    free = len(checks_for_tier("free", checks))
    paid = len(checks_for_tier("paid", checks))
    return {"free": free, "paid": paid, "total": len(checks)}


# ---- Live stats from stored scans ------------------------------------------
STATS_CACHE_TTL = 300  # recompute every 5 minutes


_last_lock_log = [0.0]


def _log_db_locked(where: str, exc: Exception) -> None:
    """Log a sqlite lock with what every thread in this process was doing,
    so the next lock shows who held it (Dec 2026 outage left no trace).
    Stack dumps are rate-limited to one per minute."""
    import sys as _sys
    import threading as _th
    import traceback as _tb
    msg = f"sqlite {exc} in {where} (worker pid {os.getpid()})"
    if _time.time() - _last_lock_log[0] < 60:
        _logger.warning(msg)
        return
    _last_lock_log[0] = _time.time()
    names = {t.ident: t.name for t in _th.enumerate()}
    stacks = []
    for ident, frame in _sys._current_frames().items():
        stacks.append(f"--- thread {names.get(ident, ident)}\n"
                      + "".join(_tb.format_stack(frame, limit=12)))
    _logger.warning(msg + "\n" + "\n".join(stacks))


def _scan_stats() -> dict:
    """Compute live stats from all stored scans. Cached for 5 minutes in sqlite.
    The cache is best-effort: a locked store must never break the front page
    (it is the health-check path)."""
    now = _time.time()
    # Check sqlite cache first
    try:
        conn = _sqlite3.connect(str(_STORE_PATH), timeout=5)
        try:
            row = conn.execute("SELECT value, ts FROM stats_cache WHERE key = 'stats'").fetchone()
            if row and now - row[1] < STATS_CACHE_TTL:
                return json.loads(row[0])
        finally:
            conn.close()
    except _sqlite3.OperationalError as exc:
        _log_db_locked("stats_cache read", exc)

    # Same population as the leaderboard: latest listable (public, readable
    # product-page) scan per store, so the homepage and leaderboard agree.
    import leaderboard as lb
    domains_seen: dict[str, bool] = {}  # domain -> latest scan has critical/high FAIL
    for data in lb.load_all_scans(keep=_is_listable_scan):
        domain = lb._domain(data.get("meta", {}).get("target", ""))
        if domain:
            domains_seen[domain] = any(
                r.get("verdict") == "FAIL" and r.get("severity_if_fail") in ("critical", "high")
                for r in data.get("results", []))

    total = len(domains_seen)
    failing = sum(1 for v in domains_seen.values() if v)
    pct = round(100 * failing / total) if total else 0

    stats = {"total_brands": total, "failing_pct": pct}
    try:
        conn = _sqlite3.connect(str(_STORE_PATH), timeout=5)
        try:
            conn.execute("""INSERT INTO stats_cache (key, value, ts) VALUES ('stats', ?, ?)
                            ON CONFLICT(key) DO UPDATE SET value = ?, ts = ?""",
                         (json.dumps(stats), now, json.dumps(stats), now))
            conn.commit()
        finally:
            conn.close()
    except _sqlite3.OperationalError as exc:
        _log_db_locked("stats_cache write", exc)
    return stats


def _paid_scan_n() -> int:
    """Shopper runs per check for paid/agency scans. Marketing copy promises
    10 AI shopper runs, so this defaults to 10 independently of SCAN_N (free tier)."""
    return int(os.environ.get("PAID_SCAN_N", "10"))


def _run_scan(target_url, n=None, pre_fetched_page=None, tier="free"):
    from concurrent.futures import ThreadPoolExecutor
    import time as _time
    _t0 = _time.time()
    n = n or (_paid_scan_n() if tier == "paid" else int(os.environ.get("SCAN_N", "5")))
    pack, version, checks = _load_checks()
    checks = checks_for_tier(tier, checks)
    page = pre_fetched_page or fetchmod.fetch(target_url)
    page["_tier"] = tier  # paid-only AI features (RDY-046 vision) key off this

    def _base(c):
        return {k: c.get(k) for k in
                ("id", "type", "category", "title", "weight", "severity_if_fail", "fix")}

    ACCESS_GATE_IDS = {"RDY-031", "RDY-003"}

    static_checks = [c for c in checks if c.get("type") == "static"]
    browser_checks = [c for c in checks if c.get("type") == "browser"]
    shopper_checks = [c for c in checks if c.get("type") == "shopper"]
    assert tier != "free" or not shopper_checks, "free tier must never carry shopper checks"
    assert tier != "free" or not browser_checks, "free tier must never carry browser checks"

    results = []
    for c in static_checks:
        r = scorers.run_static(c, page)
        results.append({**_base(c), **r})

    # Layer 0: access gate — if blocked, skip expensive checks
    access_blocked = any(r.get("id") in ACCESS_GATE_IDS and r.get("verdict") == "FAIL"
                         for r in results)

    if access_blocked:
        gate_failures = [r.get("title", r.get("id")) for r in results
                         if r.get("id") in ACCESS_GATE_IDS and r.get("verdict") == "FAIL"]
        gate_reason = ("Skipped: site blocks agent access "
                       f"({'; '.join(gate_failures)}). "
                       "Fix access first — nothing else matters until agents can reach the page.")
        for c in browser_checks + shopper_checks:
            results.append({**_base(c), "verdict": "FAIL", "detail": gate_reason,
                            "pass_fraction": 0.0, "gated": True})
    else:
        for c in browser_checks:
            r = scorers.run_browser(c, page)
            results.append({**_base(c), **r})
        scorers.reconcile_browser_results(results)

        if shopper_checks:
            shopper_mode = "anthropic" if tier == "paid" else "mock"
            tasks = {c["id"]: c["task"] for c in shopper_checks}
            with ThreadPoolExecutor(max_workers=n) as pool:
                batch_results = list(pool.map(
                    lambda _: ask_batch_detailed(page, tasks, shopper=shopper_mode), range(n)))
            runs_by_check = {cid: [br[cid] for br in batch_results] for cid in tasks}
            answers_by_check = {cid: [r["answer"] for r in runs] for cid, runs in runs_by_check.items()}
            for c in shopper_checks:
                answers = answers_by_check[c["id"]]
                g = scorers.grade_shopper(c, page, answers)
                g["evidence"] = scorers.summarize_evidence(page, runs_by_check[c["id"]])
                results.append({**_base(c), **g, "sample_answers": answers[:3]})

    results.sort(key=lambda r: SEV_RANK.get(r.get("severity_if_fail"), 4))

    # Generate fix recipes for failing checks
    for r in results:
        recipe = fixesmod.generate_fix(r, page, all_results=results)
        if recipe:
            r["fix_recipe"] = recipe

    num = den = 0.0
    for r in results:
        pf = r.get("pass_fraction")
        if pf is None:
            continue
        w = r.get("weight", 0) or 0
        num += w * pf
        den += w
    readiness_score = round(100 * num / den, 1) if den else None

    now = datetime.datetime.now()
    scan_id = hashlib.sha256(
        f"{target_url}:{now.isoformat()}".encode()
    ).hexdigest()[:12]

    # Confidence band (same logic as scan.py CLI)
    from scan import confidence_band
    margin = confidence_band(results, n)

    impact_est = impactmod.estimate(results)

    _elapsed = round(_time.time() - _t0, 1)

    payload = {
        "scan_id": scan_id,
        "meta": {
            "target": target_url, "pack": pack, "version": version,
            "n": n, "shopper": "anthropic" if tier == "paid" else "mock",
            "tier": tier, "category": categories.detect_category(page),
            "timestamp": now.isoformat(timespec="seconds"),
            "page_status": page.get("status"),
            "duration_seconds": _elapsed,
            "shopper_model": os.environ.get("SHOPPER_MODEL", "claude-sonnet-4-6"),
            "browser_model": os.environ.get("BROWSER_AGENT_MODEL", "claude-haiku-4-5-20251001"),
            "check_version": version,
        },
        "readiness_score": readiness_score,
        "confidence_margin": margin,
        "headline": _headline(results),
        "results": results,
        "impact": impact_est,
        "intel": intelmod.analyze(page, page.get("llms_txt_content")),
        "meta_price": page.get("meta", {}).get("og:price:amount")
                      or page.get("meta", {}).get("product:price:amount"),
        "meta_currency": page.get("meta", {}).get("og:price:currency")
                         or page.get("meta", {}).get("product:price:currency", "USD"),
    }
    (SCANS_DIR / f"{scan_id}.json").write_text(json.dumps(payload, indent=2))
    return scan_id


def _headline(results):
    gated = [r for r in results if r.get("gated")]
    if gated:
        gate_sources = [r for r in results
                        if r.get("id") in ("RDY-031", "RDY-003") and r.get("verdict") == "FAIL"]
        reasons = []
        for r in gate_sources:
            if r.get("id") == "RDY-031":
                reasons.append("site blocks agent-like traffic")
            elif r.get("id") == "RDY-003":
                reasons.append("robots.txt blocks AI crawlers")
            else:
                reasons.append(r["title"])
        reason_str = "; ".join(reasons) if reasons else "access blocked"
        return (f"ACCESS BLOCKED — {reason_str}. "
                f"{len(gated)} checks skipped. Fix access first.")
    crits = [r for r in results
             if r.get("severity_if_fail") == "critical" and r.get("verdict") == "FAIL"]
    if crits:
        return f"{len(crits)} critical check(s) failed: " + \
               "; ".join(f"“{r['title']}”" for r in crits[:2])
    fails = [r for r in results if r.get("verdict") == "FAIL"]
    if fails:
        return f"{len(fails)} issue(s) affecting AI shopping on your store. Top failing check: “{fails[0]['title']}”."
    unknown = [r for r in results if r.get("verdict") == "UNKNOWN"]
    if unknown:
        return "No failures found, but some checks were inconclusive."
    return "AI shoppers can read, understand, and buy from this store."


def _load_scan(scan_id):
    import re as _re
    if not _re.fullmatch(r'[a-f0-9]{12}', scan_id):
        return None
    safe_name = os.path.basename(scan_id) + ".json"
    fpath = os.path.realpath(os.path.join(str(SCANS_DIR), safe_name))
    if not fpath.startswith(os.path.realpath(str(SCANS_DIR))):
        return None
    if not os.path.isfile(fpath):
        return None
    with open(fpath, 'r', encoding='utf-8') as f:
        return json.load(f)


def _find_previous_scan(target_url, current_scan_id):
    """Find the most recent previous scan of the same URL (for before/after)."""
    if not target_url:
        return None
    best = None
    best_ts = ""
    try:
        for f in SCANS_DIR.iterdir():
            if not f.suffix == ".json" or f.stem == current_scan_id:
                continue
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                meta = data.get("meta", {})
                if meta.get("target") == target_url:
                    ts = meta.get("timestamp", "")
                    if ts > best_ts:
                        best_ts = ts
                        best = data
            except (json.JSONDecodeError, PermissionError, OSError):
                continue
    except (PermissionError, OSError):
        pass
    if not best:
        return None
    # Build a summary: score delta + check flips
    prev_score = best.get("readiness_score")
    prev_results = best.get("results", [])
    prev_verdicts = {r["id"]: r.get("verdict") for r in prev_results}
    return {"score": prev_score, "scan_id": best.get("scan_id"),
            "timestamp": best.get("meta", {}).get("timestamp", "")[:10],
            "verdicts": prev_verdicts,
            "check_count": len(prev_results)}


# ---- Routes ----------------------------------------------------------------

def _pricing_context() -> dict:
    return {"packs": _visible_packs(), "single": SINGLE_AUDIT,
            "single_state": _single_unavailable_reason(),
            "shopper_runs": _paid_scan_n()}


@app.route("/")
def index():
    stats = _scan_stats()
    stats["total_scans"] = _get_scan_count()
    stats["check_counts"] = _check_counts()
    return render_template("index.html", stats=stats, **_pricing_context())


@app.route("/agency")
def agency_landing():
    """Old /agency links land on the front-page pricing."""
    return redirect(url_for("index") + "#pricing", 302)


@app.route("/agency/<path:rest>", methods=["GET", "POST"])
def agency_legacy(rest):
    """Account pages moved from /agency/... to /account/... (Dec 2026).
    308 keeps the method and body, so in-flight Stripe success redirects
    and old bookmarks still work."""
    qs = request.query_string.decode("utf-8", "replace")
    return redirect("/account/" + rest + (("?" + qs) if qs else ""), 308)


def _index_with_error(error, status=200):
    """Render index.html with an error message, including stats."""
    stats = _scan_stats()
    stats["total_scans"] = _get_scan_count()
    stats["check_counts"] = _check_counts()
    return render_template("index.html", error=error, stats=stats,
                           **_pricing_context()), status


import threading as _threading
# Free scans hold a worker thread while fetching an attacker-chosen site.
# Cap them per process so slow sites can't occupy every thread (2 workers x
# 4 threads in production) and starve page loads / paid scans.
_FREE_SCAN_SLOTS = _threading.BoundedSemaphore(int(os.environ.get("FREE_SCAN_CONCURRENCY", "2")))
_BUSY_MSG = "We're running a lot of scans right now. Please try again in a minute."


@app.route("/scan", methods=["POST"])
def scan():
    # Rate limit: one scan per IP per SCAN_RATE_LIMIT seconds
    client_ip = request.remote_addr or "unknown"
    wait = _check_rate_limit(client_ip)
    if wait is not None:
        return _index_with_error(
            f"Please wait {wait} seconds before scanning again.", 429)

    url, err = _normalize_and_validate_url(request.form.get("url", ""))
    if err:
        if not request.form.get("url", "").strip():
            return redirect(url_for("index"))
        return _index_with_error(err)

    if not _FREE_SCAN_SLOTS.acquire(blocking=False):
        return _index_with_error(_BUSY_MSG, 503)
    try:
        return _scan_locked(url)
    finally:
        _FREE_SCAN_SLOTS.release()


def _scan_locked(url):
    # Fetch page and check for 404 / soft-404 before running full scan
    try:
        pre_page = fetchmod.fetch(url)
    except fetchmod._UnsafeURLError:
        return _index_with_error("That URL points to a private or internal address and cannot be scanned.")
    except Exception as e:
        return _index_with_error(f"Could not fetch that URL: {e}")

    dead = fetchmod.is_dead_page(pre_page)
    if dead:
        return _index_with_error(dead)

    collection_warning = fetchmod.is_collection_page(pre_page)
    if collection_warning:
        return _index_with_error(collection_warning)

    try:
        scan_id = _run_scan(url, pre_fetched_page=pre_page)
        _increment_scan_count()
    except Exception as e:
        return _index_with_error(f"Could not scan that URL: {e}")
    return redirect(url_for("results", scan_id=scan_id))


# ---- Journey stages for results display ----
JOURNEY_STAGES = [
    ("discover", "Discover — can AI shoppers find your store?",
     {"RDY-003", "RDY-031", "RDY-005", "RDY-011", "RDY-029"}),
    ("understand", "Understand — can AI shoppers read your products correctly?",
     {"RDY-001", "RDY-002", "RDY-004", "RDY-012", "RDY-013", "RDY-030",
      "RDY-033", "RDY-046", "RDY-047",
      "RDY-006", "RDY-007", "RDY-008", "RDY-009", "RDY-010"}),
    ("buy", "Buy — can AI shoppers purchase from you?",
     {"RDY-014", "RDY-015", "RDY-017", "RDY-018", "RDY-019", "RDY-020",
      "RDY-021", "RDY-022", "RDY-023", "RDY-032"}),
    ("trust", "Trust & Safety — is your store protected?",
     {"RDY-016", "RDY-042", "RDY-043", "RDY-044", "RDY-045"}),
    ("future", "Future-proofing — AI commerce protocols",
     {"RDY-034", "RDY-035", "RDY-036", "RDY-037", "RDY-038",
      "RDY-039", "RDY-040", "RDY-041", "RDY-048", "RDY-049"}),
]

def _check_journey_stage(check_id):
    for key, _label, ids in JOURNEY_STAGES:
        if check_id in ids:
            return key
    return "other"

# ---- Layer-by-layer check ordering for streaming display ----
LAYER_CHECKS = {
    "access":      {"RDY-003", "RDY-031"},
    "data":        {"RDY-001", "RDY-002", "RDY-004", "RDY-005", "RDY-011",
                    "RDY-012", "RDY-013", "RDY-029", "RDY-030", "RDY-033",
                    "RDY-046", "RDY-047"},
    "extraction":  {"RDY-006", "RDY-007", "RDY-008", "RDY-009", "RDY-010"},
    "interaction": {"RDY-014", "RDY-015", "RDY-017", "RDY-018", "RDY-019",
                    "RDY-020", "RDY-021", "RDY-022", "RDY-023", "RDY-032"},
    "security":    {"RDY-016", "RDY-042", "RDY-043", "RDY-044", "RDY-045"},
    "protocols":   {"RDY-034", "RDY-035", "RDY-036", "RDY-037", "RDY-038",
                    "RDY-039", "RDY-040", "RDY-041", "RDY-048", "RDY-049"},
}

def _check_layer(check_id):
    for layer, ids in LAYER_CHECKS.items():
        if check_id in ids:
            return layer
    return "other"


@app.route("/scan-stream")
def scan_stream():
    """SSE endpoint: streams check results one at a time as they complete."""
    # Rate limit: same per-IP limit as /scan
    client_ip = request.remote_addr or "unknown"
    wait = _check_rate_limit(client_ip)
    if wait is not None:
        return Response(
            "data: " + json.dumps({"type": "error",
                                   "message": f"Please wait {wait} seconds before scanning again."}) + "\n\n",
            content_type="text/event-stream", status=429)

    url, err = _normalize_and_validate_url(request.args.get("url", ""))
    if err:
        return Response("data: " + json.dumps({"type": "error", "message": err}) + "\n\n",
                        content_type="text/event-stream")

    def generate():
        if not _FREE_SCAN_SLOTS.acquire(blocking=False):
            yield "data: " + json.dumps({"type": "error", "message": _BUSY_MSG}) + "\n\n"
            return
        try:
            yield from _generate_free()
        finally:
            _FREE_SCAN_SLOTS.release()

    def _generate_free():
        from concurrent.futures import ThreadPoolExecutor
        import time as t

        _t0 = t.time()
        n = int(os.environ.get("SCAN_N", "5"))
        ACCESS_GATE_IDS = {"RDY-031", "RDY-003"}

        yield "data: " + json.dumps({"type": "status", "message": "Fetching page..."}) + "\n\n"

        try:
            page = fetchmod.fetch(url)
            page["_tier"] = "free"
        except fetchmod._UnsafeURLError:
            yield "data: " + json.dumps({"type": "error", "message": "That URL points to a private or internal address and cannot be scanned."}) + "\n\n"
            return
        except Exception:
            yield "data: " + json.dumps({"type": "error", "message": "Fetch failed. Check the URL and try again."}) + "\n\n"
            return

        dead = fetchmod.is_dead_page(page)
        if dead:
            yield "data: " + json.dumps({"type": "error", "message": dead}) + "\n\n"
            return

        pack, version, checks = _load_checks()
        # Free tier: static checks only, no API spend
        tier = "free"  # scan-stream is always the free entry point
        checks = checks_for_tier(tier, checks)

        def _base(c):
            return {k: c.get(k) for k in
                    ("id", "type", "category", "title", "weight", "severity_if_fail", "fix")}

        static_checks = [c for c in checks if c.get("type") == "static"]
        browser_checks = [c for c in checks if c.get("type") == "browser"]
        shopper_checks = [c for c in checks if c.get("type") == "shopper"]
        assert not shopper_checks, "free tier must never carry shopper checks"
        assert not browser_checks, "free tier must never carry browser checks"
        total_checks = len(checks)

        results = []
        completed = 0

        # --- Layer 0: Access ---
        yield "data: " + json.dumps({"type": "layer", "layer": "access", "label": "Can AI shoppers reach your store?"}) + "\n\n"

        access_checks = [c for c in static_checks if c.get("id") in ACCESS_GATE_IDS]
        other_static = [c for c in static_checks if c.get("id") not in ACCESS_GATE_IDS]

        for c in access_checks:
            r = scorers.run_static(c, page)
            result = {**_base(c), **r}
            results.append(result)
            completed += 1
            yield "data: " + json.dumps({
                "type": "check", "id": c["id"], "title": c["title"],
                "verdict": r["verdict"], "detail": r.get("detail", "")[:120],
                "layer": "access", "progress": f"{completed}/{total_checks}",
            }) + "\n\n"

        # Check gate
        access_blocked = any(r.get("id") in ACCESS_GATE_IDS and r.get("verdict") == "FAIL"
                             for r in results)

        if access_blocked:
            gate_reasons = []
            for r in results:
                if r.get("id") in ACCESS_GATE_IDS and r.get("verdict") == "FAIL":
                    if r.get("id") == "RDY-031":
                        gate_reasons.append("site blocks agent-like traffic")
                    elif r.get("id") == "RDY-003":
                        gate_reasons.append("robots.txt blocks AI crawlers")
                    else:
                        gate_reasons.append(r.get("title"))
            gate_reason = ("Skipped: site blocks agent access "
                           f"({'; '.join(gate_reasons)}). "
                           "Fix access first.")
            # Gather per-crawler details for the blocked report
            probe_detail = page.get("agent_probe_detail", {})
            blocked_uas = probe_detail.get("blocked_uas", [])
            allowed_uas = probe_detail.get("allowed_uas", [])
            yield "data: " + json.dumps({
                "type": "gate_blocked",
                "message": f"ACCESS BLOCKED — {'; '.join(gate_reasons)}",
                "skipped": len(other_static) + len(browser_checks) + len(shopper_checks),
                "blocked_uas": blocked_uas,
                "allowed_uas": allowed_uas,
            }) + "\n\n"

            # Mark remaining checks as gated
            for c in other_static + browser_checks + shopper_checks:
                results.append({**_base(c), "verdict": "FAIL", "detail": gate_reason,
                                "pass_fraction": 0.0, "gated": True})
                completed += 1
        else:
            yield "data: " + json.dumps({
                "type": "gate_passed", "message": "Access OK — continuing scan..."
            }) + "\n\n"

            # --- Split static checks by layer ---
            LAYER_LABELS = {
                "data": "Can AI shoppers read your products?",
                "extraction": "Do AI shoppers understand your products?",
                "interaction": "Can AI shoppers buy from you?",
                "security": "Is your store safe from AI manipulation?",
                "protocols": "Future-proofing: AI commerce protocols",
            }
            data_static = [c for c in other_static if _check_layer(c.get("id", "")) == "data"]
            interaction_static = [c for c in other_static if _check_layer(c.get("id", "")) == "interaction"]
            security_static = [c for c in other_static if _check_layer(c.get("id", "")) == "security"]
            protocol_static = [c for c in other_static if _check_layer(c.get("id", "")) == "protocols"]

            def _run_static_batch(label_key, checks_list):
                nonlocal completed
                if not checks_list:
                    return
                yield "data: " + json.dumps({
                    "type": "layer", "layer": label_key,
                    "label": LAYER_LABELS[label_key],
                }) + "\n\n"
                for c in checks_list:
                    r = scorers.run_static(c, page)
                    result = {**_base(c), **r}
                    results.append(result)
                    completed += 1
                    yield "data: " + json.dumps({
                        "type": "check", "id": c["id"], "title": c["title"],
                        "verdict": r["verdict"], "detail": r.get("detail", "")[:120],
                        "layer": label_key, "progress": f"{completed}/{total_checks}",
                    }) + "\n\n"

            # Layer 1: Data (static)
            yield from _run_static_batch("data", data_static)

            # Layer 2: Extraction (shopper checks)
            if shopper_checks:
                yield "data: " + json.dumps({
                    "type": "layer", "layer": "extraction",
                    "label": "Do AI shoppers understand your products?",
                }) + "\n\n"

                tasks = {c["id"]: c["task"] for c in shopper_checks}
                with ThreadPoolExecutor(max_workers=n) as pool:
                    batch_results = list(pool.map(lambda _: ask_batch_detailed(page, tasks), range(n)))
                runs_by_check = {cid: [br[cid] for br in batch_results] for cid in tasks}
                answers_by_check = {cid: [r["answer"] for r in runs] for cid, runs in runs_by_check.items()}

                for c in shopper_checks:
                    answers = answers_by_check[c["id"]]
                    g = scorers.grade_shopper(c, page, answers)
                    g["evidence"] = scorers.summarize_evidence(page, runs_by_check[c["id"]])
                    result = {**_base(c), **g, "sample_answers": answers[:3]}
                    results.append(result)
                    completed += 1
                    yield "data: " + json.dumps({
                        "type": "check", "id": c["id"], "title": c["title"],
                        "verdict": g["verdict"], "detail": g.get("detail", "")[:120],
                        "layer": "extraction", "progress": f"{completed}/{total_checks}",
                    }) + "\n\n"

            # Layer 3: Interaction (static + browser in parallel)
            has_interaction = interaction_static or browser_checks
            if has_interaction:
                from concurrent.futures import as_completed as _as_completed

                yield "data: " + json.dumps({
                    "type": "layer", "layer": "interaction",
                    "label": "Can AI shoppers buy from you?",
                }) + "\n\n"

                # Static interaction checks first
                for c in interaction_static:
                    r = scorers.run_static(c, page)
                    result = {**_base(c), **r}
                    results.append(result)
                    completed += 1
                    yield "data: " + json.dumps({
                        "type": "check", "id": c["id"], "title": c["title"],
                        "verdict": r["verdict"], "detail": r.get("detail", "")[:120],
                        "layer": "interaction", "progress": f"{completed}/{total_checks}",
                    }) + "\n\n"

                # Browser interaction checks in parallel
                if browser_checks:
                    for c in browser_checks:
                        yield "data: " + json.dumps({
                            "type": "check_running", "id": c["id"], "title": c["title"],
                            "layer": "interaction",
                        }) + "\n\n"

                if browser_checks:
                    with ThreadPoolExecutor(max_workers=len(browser_checks)) as pool:
                        future_to_check = {
                            pool.submit(scorers.run_browser, c, page): c
                            for c in browser_checks
                        }
                        for future in _as_completed(future_to_check):
                            c = future_to_check[future]
                            try:
                                r = future.result()
                            except Exception as exc:
                                r = {"verdict": "UNKNOWN",
                                     "detail": f"Browser check error: {exc}",
                                     "pass_fraction": None}
                            result = {**_base(c), **r}
                            results.append(result)
                            completed += 1
                            yield "data: " + json.dumps({
                                "type": "check", "id": c["id"], "title": c["title"],
                                "verdict": r["verdict"], "detail": r.get("detail", "")[:120],
                                "layer": "interaction", "progress": f"{completed}/{total_checks}",
                            }) + "\n\n"

            # Layer 4: Security (static)
            yield from _run_static_batch("security", security_static)

            # Layer 5: Protocol Discovery (static)
            yield from _run_static_batch("protocols", protocol_static)

        # --- Final score ---
        results.sort(key=lambda r: SEV_RANK.get(r.get("severity_if_fail"), 4))

        for r in results:
            recipe = fixesmod.generate_fix(r, page, all_results=results)
            if recipe:
                r["fix_recipe"] = recipe

        num = den = 0.0
        for r in results:
            pf = r.get("pass_fraction")
            if pf is None:
                continue
            w = r.get("weight", 0) or 0
            num += w * pf
            den += w
        readiness_score = round(100 * num / den, 1) if den else None

        now = datetime.datetime.now()
        scan_id = hashlib.sha256(
            f"{url}:{now.isoformat()}".encode()
        ).hexdigest()[:12]

        from scan import confidence_band
        margin = confidence_band(results, n)
        impact_est = impactmod.estimate(results)
        _elapsed = round(t.time() - _t0, 1)

        payload = {
            "scan_id": scan_id,
            "meta": {
                "target": url, "pack": pack, "version": version,
                "n": n, "shopper": "mock", "tier": tier,
                "category": categories.detect_category(page),
                "timestamp": now.isoformat(timespec="seconds"),
                "page_status": page.get("status"),
                "duration_seconds": _elapsed,
            },
            "readiness_score": readiness_score,
            "confidence_margin": margin,
            "headline": _headline(results),
            "results": results,
            "impact": impact_est,
            "intel": intelmod.analyze(page, page.get("llms_txt_content")),
            "meta_price": page.get("meta", {}).get("og:price:amount")
                          or page.get("meta", {}).get("product:price:amount"),
            "meta_currency": page.get("meta", {}).get("og:price:currency")
                             or page.get("meta", {}).get("product:price:currency", "USD"),
        }
        (SCANS_DIR / f"{scan_id}.json").write_text(json.dumps(payload, indent=2))
        _increment_scan_count()

        yield "data: " + json.dumps({
            "type": "done",
            "score": readiness_score,
            "headline": payload["headline"],
            "scan_id": scan_id,
            "duration": _elapsed,
            "impact": impact_est.get("estimated_monthly_loss", {}),
        }) + "\n\n"

    def safe_generate():
        try:
            yield from generate()
        except Exception:
            yield "data: " + json.dumps({"type": "error", "message": "Scan failed unexpectedly. Please try again."}) + "\n\n"

    return Response(safe_generate(), content_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _generate_jsonld_snippet(data: dict) -> str | None:
    """Generate a ready-to-paste JSON-LD snippet when RDY-001 fails."""
    results = data.get("results", [])
    rdy001 = next((r for r in results if r.get("id") == "RDY-001"), None)
    if not rdy001 or rdy001.get("verdict") != "FAIL":
        return None

    import re as _re
    target = data.get("meta", {}).get("target", "")

    # Extract product name from scan data
    name = "Your Product Name"
    for r in results:
        if r.get("id") == "RDY-008" and r.get("ground_truth"):
            name = r["ground_truth"]
            break
    if name == "Your Product Name":
        # Try to extract from URL slug — strip leading numeric IDs
        slug = target.rstrip("/").split("/")[-1].split("?")[0]
        if slug:
            clean = _re.sub(r'^\d+[-_]', '', slug)  # strip "3350692-" prefix
            name = clean.replace("-", " ").replace("_", " ").title()

    # Extract price from scan results
    price = "0.00"
    currency = "USD"
    # Check shopper ground truth first (paid tier)
    for r in results:
        if r.get("id") == "RDY-006" and r.get("ground_truth"):
            price = f"{r['ground_truth']:.2f}"
            break
    # Fall back to price found in HTML detail (free tier)
    if price == "0.00":
        for r in results:
            if r.get("id") == "RDY-002" and r.get("verdict") == "PASS":
                detail = r.get("detail", "")
                m = _re.search(r'\$(\d[\d,]*\.?\d*)', detail)
                if m:
                    price = m.group(1)
                    break
    # Fall back to og:price:amount from scan metadata
    if price == "0.00":
        meta_price = data.get("meta_price")
        if meta_price:
            price = f"{float(meta_price):.2f}"
            currency = data.get("meta_currency", currency)

    snippet = json.dumps({
        "@context": "https://schema.org",
        "@type": "Product",
        "name": name,
        "url": target,
        "image": "https://your-store.com/path-to-product-image.jpg",
        "description": "Add your product description here.",
        "brand": {"@type": "Brand", "name": "Your Brand"},
        "offers": {
            "@type": "Offer",
            "price": price,
            "priceCurrency": currency,
            "availability": "https://schema.org/InStock",
            "url": target,
        }
    }, indent=2)
    return snippet


@app.route("/results/<scan_id>")
def results(scan_id):
    data = _load_scan(scan_id)
    if not data:
        abort(404)
    is_agency = bool(data.get("meta", {}).get("agency_id"))
    paid = (session.get(f"paid_{scan_id}", False)
            or data.get("meta", {}).get("paid", False)
            or is_agency)
    stripe_key = os.environ.get("STRIPE_SECRET_KEY", "")
    has_stripe = bool(stripe_key)
    dev_mode = os.environ.get("DEV_MODE", "").lower() == "true"
    email_sent_to = session.get(f"email_{scan_id}")
    team_sent = session.pop(f"sent_{scan_id}", False)
    send_msg = session.pop(f"send_msg_{scan_id}", None)
    payment_error = session.pop(f"payment_error_{scan_id}", None)
    access_blocked = any(r.get("gated") for r in data.get("results", []))
    # Generate JSON-LD snippet if RDY-001 failed
    jsonld_snippet = _generate_jsonld_snippet(data) if not paid else None
    # Free-tier fix teaser: one real recipe for the highest-weighted failing check
    teaser_fix = None
    teaser_check_id = None
    if not paid:
        SEV_WEIGHT = {"critical": 100, "high": 10, "medium": 5, "low": 1}
        failing = [r for r in data.get("results", []) if r.get("verdict") == "FAIL"]
        failing.sort(key=lambda r: -(r.get("weight", 0) or 0) * SEV_WEIGHT.get(r.get("severity_if_fail"), 1))
        if failing:
            top = failing[0]
            teaser_check_id = top.get("id")
            teaser_fix = fixesmod.generate_fix(top, {}, all_results=data.get("results", []))
    # Top 3 "Fix These First" — highest impact failing checks (both tiers)
    SEV_RANK = {"critical": 100, "high": 10, "medium": 5, "low": 1}
    all_failing = [r for r in data.get("results", [])
                   if r.get("verdict") == "FAIL" and r.get("severity_if_fail") != "low"]
    all_failing.sort(key=lambda r: -(r.get("weight", 0) or 0) * SEV_RANK.get(r.get("severity_if_fail"), 1))
    fix_first = all_failing[:3]

    # Journey-stage grouping for paid tier
    journey_groups = []
    for key, label, ids in JOURNEY_STAGES:
        stage_results = [r for r in data.get("results", []) if r.get("id") in ids]
        if stage_results:
            journey_groups.append({"key": key, "label": label, "results": stage_results})

    # Before/after: find previous scan of same URL
    prev_scan = _find_previous_scan(data.get("meta", {}).get("target", ""),
                                    data.get("scan_id", ""))

    # Load comparison if one exists
    comparison = session.get(f"compare_{scan_id}")
    compare_error = session.pop(f"compare_error_{scan_id}", None)
    rescan_promo = data.get("meta", {}).get("rescan_promo_code")
    scan_count = _get_scan_count()
    check_counts = _check_counts()
    return render_template("results.html", **_study_context(data), data=data, paid=paid,
                           has_stripe=has_stripe, dev_mode=dev_mode,
                           payment_error=payment_error,
                           email_sent_to=email_sent_to, team_sent=team_sent, send_msg=send_msg,
                           access_blocked=access_blocked,
                           jsonld_snippet=jsonld_snippet, comparison=comparison,
                           compare_error=compare_error, rescan_promo=rescan_promo,
                           scan_count=scan_count, stats={"check_counts": check_counts},
                           teaser_fix=teaser_fix, teaser_check_id=teaser_check_id,
                           browser_available=_browser_available(),
                           impact_texts=IMPACT_TEXTS,
                           inconclusive_texts=INCONCLUSIVE_TEXTS,
                           fix_first=fix_first,
                           journey_groups=journey_groups,
                           prev_scan=prev_scan,
                           single_state=("bought" if data.get("meta", {}).get("final_scan_id")
                                         or _single_purchase_for(scan_id)
                                         else _single_unavailable_reason()),
                           single_price=SINGLE_AUDIT["price_display"],
                           paid_here=bool(session.get(f"paid_verified_{scan_id}")),
                           packs=_visible_packs())


@app.route("/compare/<scan_id>", methods=["POST"])
def compare(scan_id):
    """Run a free scan on a competitor URL and show side-by-side."""
    data = _load_scan(scan_id)
    if not data:
        abort(404)

    # Validate URL first (cheap), then rate limit (consumes quota)
    comp_url, err = _normalize_and_validate_url(
        request.form.get("competitor_url", ""))
    if err:
        session[f"compare_error_{scan_id}"] = err
        return redirect(url_for("results", scan_id=scan_id) + "#compare")

    # Rate limit: same per-IP limit as /scan
    client_ip = request.remote_addr or "unknown"
    wait = _check_rate_limit(client_ip)
    if wait is not None:
        session[f"compare_error_{scan_id}"] = f"Please wait {wait} seconds before comparing again."
        return redirect(url_for("results", scan_id=scan_id) + "#compare")

    try:
        comp_page = fetchmod.fetch(comp_url)
        dead = fetchmod.is_dead_page(comp_page)
        if dead:
            session[f"compare_{scan_id}"] = None
            session[f"compare_error_{scan_id}"] = f"Could not scan that URL: {dead}"
            return redirect(url_for("results", scan_id=scan_id) + "#compare")
        collection_warning = fetchmod.is_collection_page(comp_page)
        if collection_warning:
            session[f"compare_{scan_id}"] = None
            session[f"compare_error_{scan_id}"] = collection_warning
            return redirect(url_for("results", scan_id=scan_id) + "#compare")
        comp_scan_id = _run_scan(comp_url, pre_fetched_page=comp_page)
        _increment_scan_count()
        comp_data = _load_scan(comp_scan_id)
        comp_results = comp_data.get("results", [])
        your_results = data.get("results", [])
        # Build check-level comparison
        your_fails = {r["id"] for r in your_results if r.get("verdict") == "FAIL"}
        comp_fails = {r["id"] for r in comp_results if r.get("verdict") == "FAIL"}
        your_passes = {r["id"] for r in your_results if r.get("verdict") == "PASS"}
        comp_passes = {r["id"] for r in comp_results if r.get("verdict") == "PASS"}
        # Checks competitor fails that you pass
        comp_missing = [r["title"] for r in comp_results
                        if r["id"] in (comp_fails - your_fails) and r["id"] in your_passes]
        # Checks you both fail
        both_fail = [r["title"] for r in your_results
                     if r["id"] in (your_fails & comp_fails)]
        # Checks you fail that competitor passes
        you_behind = [r["title"] for r in your_results
                      if r["id"] in (your_fails - comp_fails) and r["id"] in comp_passes]
        # Checks you both pass
        both_pass = [r["title"] for r in your_results
                     if r["id"] in (your_passes & comp_passes)]
        session[f"compare_{scan_id}"] = {
            "score": comp_data.get("readiness_score"),
            "target": comp_url,
            "scan_id": comp_scan_id,
            "comp_missing": comp_missing,
            "comp_missing_total": len(comp_missing),
            "both_fail": both_fail,
            "both_fail_total": len(both_fail),
            "you_behind": you_behind,
            "you_behind_total": len(you_behind),
            "both_pass": both_pass,
            "both_pass_total": len(both_pass),
        }
        session.pop(f"compare_error_{scan_id}", None)
    except fetchmod._UnsafeURLError:
        session[f"compare_{scan_id}"] = None
        session[f"compare_error_{scan_id}"] = "That URL points to a private or internal address and cannot be scanned."
    except Exception:
        _logger.exception("Compare scan failed for %s", comp_url)
        session[f"compare_{scan_id}"] = None
        session[f"compare_error_{scan_id}"] = "Could not scan that URL. Check that it's a valid product page and try again."
    return redirect(url_for("results", scan_id=scan_id) + "#compare")


def _single_unavailable_reason() -> str | None:
    """Why the $49 single audit can't be bought right now, or None.
    'coming_soon' = payments not configured; 'unavailable' = browser checks
    are down (the full audit needs them)."""
    dev = os.environ.get("DEV_MODE", "").lower() == "true"
    if not os.environ.get("STRIPE_SECRET_KEY") and not dev:
        return "coming_soon"
    if not _browser_available():
        return "unavailable"
    return None


def _record_single_purchase(scan_id: str, stripe_session_id: str,
                            buyer_email: str | None, amount_cents: int) -> bool:
    """Record a paid single audit. True if this call added the row; False if
    this Stripe session was already recorded."""
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=10)
    try:
        cur = conn.execute(
            "INSERT OR IGNORE INTO single_purchases "
            "(scan_id, stripe_session_id, buyer_email, amount_cents, paid_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (scan_id, stripe_session_id, buyer_email, int(amount_cents), _time.time()))
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


def _single_purchase_for(scan_id: str) -> dict | None:
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=5)
    try:
        row = conn.execute(
            "SELECT id, scan_id, stripe_session_id, buyer_email, amount_cents, paid_at "
            "FROM single_purchases WHERE scan_id = ? ORDER BY paid_at DESC LIMIT 1",
            (scan_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    keys = ("id", "scan_id", "stripe_session_id", "buyer_email", "amount_cents", "paid_at")
    return dict(zip(keys, row))


_ALREADY_BOUGHT = ("A full audit was already bought for this scan. Run a new free "
                   "scan, or email sergeigodev@gmail.com.")


@app.route("/checkout/<scan_id>", methods=["POST"])
def checkout(scan_id):
    data = _load_scan(scan_id)
    if not data:
        abort(404)
    # Free-scan links are public: never charge twice, and never reveal (or
    # redirect to) an existing paid report from here.
    if data.get("meta", {}).get("final_scan_id") or _single_purchase_for(scan_id):
        abort(409, description=_ALREADY_BOUGHT)

    reason = _single_unavailable_reason()
    if reason == "unavailable":
        abort(503, description="Browser checks are temporarily unavailable. "
              "The full audit requires browser interaction checks. "
              "Please try again later or contact sergeigodev@gmail.com.")
    stripe_key = os.environ.get("STRIPE_SECRET_KEY")
    if not stripe_key:
        # Only allow demo unlock if DEV_MODE is explicitly enabled
        if os.environ.get("DEV_MODE", "").lower() == "true":
            session[f"paid_verified_{scan_id}"] = True
            return redirect(url_for("processing", scan_id=scan_id))
        abort(503, description="Payment system is not configured.")

    import stripe
    stripe.api_key = stripe_key
    checkout_session = stripe.checkout.Session.create(
        line_items=[{
            "price_data": {
                "currency": "usd",
                "unit_amount": SINGLE_AUDIT["price_cents"],
                "product_data": {"name": "Agent-A full audit (1 page)"},
            },
            "quantity": 1,
        }],
        mode="payment",
        allow_promotion_codes=True,
        success_url=request.host_url.rstrip("/") +
                     url_for("payment_success", scan_id=scan_id) +
                     "?session_id={CHECKOUT_SESSION_ID}",
        cancel_url=request.host_url.rstrip("/") +
                    url_for("results", scan_id=scan_id),
        metadata={"scan_id": scan_id, "kind": "single"},
    )
    return redirect(checkout_session.url, code=303)


@app.route("/payment-success/<scan_id>")
def payment_success(scan_id):
    data = _load_scan(scan_id)
    if not data:
        abort(404)
    # Verify payment via Stripe checkout session before unlocking
    stripe_session_id = request.args.get("session_id", "")
    stripe_key = os.environ.get("STRIPE_SECRET_KEY")
    buyer_email = None
    payment_error = None
    payment_verified = False
    if stripe_key and stripe_session_id:
        try:
            import stripe
            stripe.api_key = stripe_key
            cs = stripe.checkout.Session.retrieve(stripe_session_id)
            meta = cs.metadata.to_dict() if hasattr(cs.metadata, "to_dict") else dict(cs.metadata or {})
            _logger.info("Stripe session %s: payment_status=%s, metadata=%s",
                         stripe_session_id, cs.payment_status, meta)
            if cs.payment_status in ("paid", "no_payment_required") and meta.get("scan_id") == scan_id:
                payment_verified = True
                buyer_email = cs.customer_details.email if cs.customer_details else None
                _record_single_purchase(scan_id, stripe_session_id, buyer_email,
                                        getattr(cs, "amount_total", None)
                                        or SINGLE_AUDIT["price_cents"])
                _logger.info("Payment verified for scan %s — unlocked", scan_id)
            else:
                _logger.warning("Payment NOT verified for scan %s: status=%s, meta_scan_id=%s",
                                scan_id, cs.payment_status, meta.get("scan_id"))
                payment_error = "payment_not_verified"
        except Exception:
            _logger.exception("Stripe verification failed for scan %s", scan_id)
            payment_error = "verification_error"
    elif stripe_key and not stripe_session_id:
        payment_error = "missing_session"
    elif os.environ.get("DEV_MODE", "").lower() == "true":
        payment_verified = True

    # Payment verified — redirect to processing page (scan runs async via SSE)
    if payment_verified:
        session[f"paid_verified_{scan_id}"] = True
        if buyer_email:
            session[f"buyer_email_{scan_id}"] = buyer_email
        return redirect(url_for("processing", scan_id=scan_id))

    if payment_error:
        session[f"payment_error_{scan_id}"] = payment_error
    return redirect(url_for("results", scan_id=scan_id))


@app.route("/processing/<scan_id>")
def processing(scan_id):
    """Show a streaming progress page while the paid scan runs."""
    if not session.get(f"paid_verified_{scan_id}"):
        abort(403)
    data = _load_scan(scan_id)
    if not data:
        abort(404)
    target = data.get("meta", {}).get("target", "")
    return render_template("processing.html", scan_id=scan_id, target=target)


# One payment (Stripe or agency credit) buys one paid scan. Reconnects and
# reloads may retry a run that did not finish, up to this many attempts;
# once a run completes, further connections replay its result for free.
MAX_PAID_RUNS = 3


def _update_scan_meta(scan_id: str, **fields) -> None:
    """Merge fields into a stored scan's meta (scan_id must be validated)."""
    from werkzeug.utils import safe_join as _safe_join
    cur = _load_scan(scan_id)
    if not cur:
        return
    cur.setdefault("meta", {}).update(fields)
    safe_path = _safe_join(str(SCANS_DIR), f"{scan_id}.json")
    if safe_path is None:
        raise ValueError("path traversal blocked")
    pathlib.Path(safe_path).write_text(json.dumps(cur, indent=2))


def _claim_paid_run(scan_id: str, legacy_runs: int = 0) -> tuple[bool, int]:
    """Atomically take one run slot for a paid scan. Safe across threads and
    gunicorn workers: a single conditional UPDATE decides. Returns
    (claimed, runs_after)."""
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=10)
    try:
        conn.execute("INSERT OR IGNORE INTO paid_runs (scan_id, runs) VALUES (?, ?)",
                     (scan_id, max(0, legacy_runs)))
        cur = conn.execute("UPDATE paid_runs SET runs = runs + 1 "
                           "WHERE scan_id = ? AND runs < ?", (scan_id, MAX_PAID_RUNS))
        conn.commit()
        runs = conn.execute("SELECT runs FROM paid_runs WHERE scan_id = ?",
                            (scan_id,)).fetchone()[0]
        return cur.rowcount == 1, runs
    finally:
        conn.close()


def _is_refunded(scan_id: str) -> bool:
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=10)
    try:
        return conn.execute("SELECT 1 FROM refunds WHERE scan_id = ?",
                            (scan_id,)).fetchone() is not None
    finally:
        conn.close()


def _refund_once(scan_id: str, agency_id: int) -> bool:
    """Credit one refund per scan, atomically (INSERT OR IGNORE decides who
    wins a race; credit and marker commit together). Returns True if this
    call granted the refund."""
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=10)
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute("INSERT OR IGNORE INTO refunds (scan_id, agency_id, ts) "
                           "VALUES (?, ?, ?)", (scan_id, agency_id, _time.time()))
        if cur.rowcount == 1:
            conn.execute("UPDATE agencies SET credits = credits + 1 WHERE id = ?",
                         (agency_id,))
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


@app.route("/paid-scan-stream/<scan_id>")
def paid_scan_stream(scan_id):
    """SSE endpoint: streams paid-tier check results as they complete."""
    if not session.get(f"paid_verified_{scan_id}"):
        return Response(
            "data: " + json.dumps({"type": "error",
                                   "message": "Payment not verified."}) + "\n\n",
            content_type="text/event-stream", status=403)
    data = _load_scan(scan_id)
    if not data:
        return Response(
            "data: " + json.dumps({"type": "error",
                                   "message": "Scan not found."}) + "\n\n",
            content_type="text/event-stream", status=404)

    target_url = data.get("meta", {}).get("target", "")
    buyer_email = session.get(f"buyer_email_{scan_id}")
    # Capture base URL before entering generator (request context unavailable inside)
    _base_url = request.host_url.rstrip("/")

    def generate():
        from concurrent.futures import ThreadPoolExecutor, as_completed as _as_completed
        import time as t

        _t0 = t.time()
        n = _paid_scan_n()
        ACCESS_GATE_IDS = {"RDY-031", "RDY-003"}

        # Refund agency credit if scan aborts before producing results.
        # Guard against double-refund from SSE reconnects: mark the scan JSON
        # so subsequent connections to the same scan_id skip the refund.
        _agency_id = data.get("meta", {}).get("agency_id")
        _refunded = False

        def _refund_credit():
            nonlocal _refunded
            if _refunded or not _agency_id:
                return
            # Atomic one-shot refund: concurrent streams can't each refund.
            _refunded = True
            if not _refund_once(scan_id, _agency_id):
                return
            _cur = _load_scan(scan_id) or {}
            # Persist refund flag so reconnects don't refund again
            try:
                _cur_meta = _cur.get("meta", {})
                _cur_meta["refunded"] = True
                _cur["meta"] = _cur_meta
                # scan_id already validated by _load_scan (regex [a-f0-9]{12})
                # Use safe_join to satisfy CodeQL path-traversal checks
                from werkzeug.utils import safe_join as _safe_join
                _safe_path = _safe_join(str(SCANS_DIR), f"{scan_id}.json")
                if _safe_path is None:
                    raise ValueError("path traversal blocked")
                pathlib.Path(_safe_path).write_text(
                    json.dumps(_cur, indent=2))
            except Exception:
                pass

        def _failed_suffix() -> str:
            # Accounts get their credit back; single buyers paid by card, so
            # there is no credit to refund: point them at a re-run instead.
            if _agency_id:
                return " Credit refunded."
            return " Email sergeigodev@gmail.com and we'll run it again."

        # ---- one paid scan per payment (cost-leak guard) ----
        _stub_meta = (_load_scan(scan_id) or {}).get("meta", {})
        _final_id = _stub_meta.get("final_scan_id")
        _final = _load_scan(_final_id) if _final_id else None
        if _final:
            yield "data: " + json.dumps({
                "type": "done", "score": _final.get("readiness_score"),
                "headline": _final.get("headline", ""), "scan_id": _final_id,
                "duration": _final.get("meta", {}).get("duration_seconds"),
            }) + "\n\n"
            return
        if _stub_meta.get("refunded"):
            yield "data: " + json.dumps({"type": "error",
                "message": "This scan's credit was refunded. Please start a new scan."}) + "\n\n"
            return
        if _is_refunded(scan_id):
            yield "data: " + json.dumps({"type": "error",
                "message": "This scan's credit was refunded. Please start a new scan."}) + "\n\n"
            return
        _claimed, _runs = _claim_paid_run(scan_id, int(_stub_meta.get("paid_runs", 0) or 0))
        if not _claimed:
            yield "data: " + json.dumps({"type": "error",
                "message": (f"This paid scan was already attempted {MAX_PAID_RUNS} times "
                            "without finishing. Please contact support.")}) + "\n\n"
            return
        _update_scan_meta(scan_id, paid_runs=_runs)

        yield "data: " + json.dumps({"type": "status",
                                     "message": "Fetching page..."}) + "\n\n"

        try:
            page = fetchmod.fetch(target_url)
            page["_tier"] = "paid"
        except Exception:
            _refund_credit()
            yield "data: " + json.dumps({"type": "error",
                                         "message": "Could not fetch the page." + _failed_suffix()}) + "\n\n"
            return

        dead = fetchmod.is_dead_page(page)
        if dead:
            _refund_credit()
            yield "data: " + json.dumps({"type": "error", "message": dead + _failed_suffix()}) + "\n\n"
            return

        pack, version, checks = _load_checks()
        tier = "paid"
        browser_ok = _browser_available()
        checks = checks_for_tier(tier, checks)

        if not browser_ok:
            yield "data: " + json.dumps({
                "type": "browser_unavailable",
                "message": ("Browser interaction checks (add-to-cart, search, "
                            "checkout, navigation, product comparison) are "
                            "temporarily unavailable. Your scan includes all "
                            "static and AI extraction checks."),
            }) + "\n\n"

        def _base(c):
            return {k: c.get(k) for k in
                    ("id", "type", "category", "title", "weight",
                     "severity_if_fail", "fix")}

        static_checks = [c for c in checks if c.get("type") == "static"]
        browser_checks = [c for c in checks if c.get("type") == "browser"]
        shopper_checks = [c for c in checks if c.get("type") == "shopper"]
        total_checks = len(checks)

        results = []
        completed = 0

        # --- Layer 0: Access ---
        yield "data: " + json.dumps({"type": "layer", "layer": "access",
                                     "label": "Can AI shoppers reach your store?"}) + "\n\n"

        access_checks = [c for c in static_checks if c.get("id") in ACCESS_GATE_IDS]
        other_static = [c for c in static_checks if c.get("id") not in ACCESS_GATE_IDS]

        for c in access_checks:
            r = scorers.run_static(c, page)
            result = {**_base(c), **r}
            results.append(result)
            completed += 1
            yield "data: " + json.dumps({
                "type": "check", "id": c["id"], "title": c["title"],
                "verdict": r["verdict"], "detail": r.get("detail", "")[:120],
                "layer": "access", "progress": f"{completed}/{total_checks}",
            }) + "\n\n"

        access_blocked = any(r.get("id") in ACCESS_GATE_IDS and r.get("verdict") == "FAIL"
                             for r in results)

        if access_blocked:
            gate_reasons = []
            for r in results:
                if r.get("id") in ACCESS_GATE_IDS and r.get("verdict") == "FAIL":
                    if r.get("id") == "RDY-031":
                        gate_reasons.append("site blocks agent-like traffic")
                    elif r.get("id") == "RDY-003":
                        gate_reasons.append("robots.txt blocks AI crawlers")
                    else:
                        gate_reasons.append(r.get("title"))
            gate_reason = ("Skipped: site blocks agent access "
                           f"({'; '.join(gate_reasons)}). Fix access first.")
            yield "data: " + json.dumps({
                "type": "gate_blocked",
                "message": f"ACCESS BLOCKED — {'; '.join(gate_reasons)}",
                "skipped": len(other_static) + len(browser_checks) + len(shopper_checks),
            }) + "\n\n"
            for c in other_static + browser_checks + shopper_checks:
                results.append({**_base(c), "verdict": "FAIL", "detail": gate_reason,
                                "pass_fraction": 0.0, "gated": True})
                completed += 1
        else:
            yield "data: " + json.dumps({
                "type": "gate_passed", "message": "Access OK — continuing scan..."
            }) + "\n\n"

            LAYER_LABELS = {
                "data": "Can AI shoppers read your products?",
                "extraction": "Do AI shoppers understand your products?",
                "interaction": "Can AI shoppers buy from you?",
                "security": "Is your store safe from AI manipulation?",
                "protocols": "Future-proofing: AI commerce protocols",
            }
            data_static = [c for c in other_static if _check_layer(c.get("id", "")) == "data"]
            interaction_static = [c for c in other_static if _check_layer(c.get("id", "")) == "interaction"]
            security_static = [c for c in other_static if _check_layer(c.get("id", "")) == "security"]
            protocol_static = [c for c in other_static if _check_layer(c.get("id", "")) == "protocols"]

            def _run_static_batch(label_key, checks_list):
                nonlocal completed
                if not checks_list:
                    return
                yield "data: " + json.dumps({
                    "type": "layer", "layer": label_key,
                    "label": LAYER_LABELS[label_key],
                }) + "\n\n"
                for c in checks_list:
                    r = scorers.run_static(c, page)
                    result = {**_base(c), **r}
                    results.append(result)
                    completed += 1
                    yield "data: " + json.dumps({
                        "type": "check", "id": c["id"], "title": c["title"],
                        "verdict": r["verdict"], "detail": r.get("detail", "")[:120],
                        "layer": label_key, "progress": f"{completed}/{total_checks}",
                    }) + "\n\n"

            # Layer 1: Data
            yield from _run_static_batch("data", data_static)

            # Layer 2: Extraction (shopper checks)
            if shopper_checks:
                yield "data: " + json.dumps({
                    "type": "layer", "layer": "extraction",
                    "label": "Do AI shoppers understand your products?",
                }) + "\n\n"

                shopper_mode = "anthropic"
                tasks = {c["id"]: c["task"] for c in shopper_checks}
                with ThreadPoolExecutor(max_workers=n) as pool:
                    batch_results = list(pool.map(
                        lambda _: ask_batch_detailed(page, tasks, shopper=shopper_mode),
                        range(n)))
                runs_by_check = {cid: [br[cid] for br in batch_results] for cid in tasks}
                answers_by_check = {cid: [r["answer"] for r in runs] for cid, runs in runs_by_check.items()}
                for c in shopper_checks:
                    answers = answers_by_check[c["id"]]
                    g = scorers.grade_shopper(c, page, answers)
                    g["evidence"] = scorers.summarize_evidence(page, runs_by_check[c["id"]])
                    result = {**_base(c), **g, "sample_answers": answers[:3]}
                    results.append(result)
                    completed += 1
                    yield "data: " + json.dumps({
                        "type": "check", "id": c["id"], "title": c["title"],
                        "verdict": g["verdict"], "detail": g.get("detail", "")[:120],
                        "layer": "extraction",
                        "progress": f"{completed}/{total_checks}",
                    }) + "\n\n"

            # Layer 3: Interaction (static + browser)
            has_interaction = interaction_static or browser_checks
            if has_interaction:
                yield "data: " + json.dumps({
                    "type": "layer", "layer": "interaction",
                    "label": "Can AI shoppers buy from you?",
                }) + "\n\n"
                for c in interaction_static:
                    r = scorers.run_static(c, page)
                    result = {**_base(c), **r}
                    results.append(result)
                    completed += 1
                    yield "data: " + json.dumps({
                        "type": "check", "id": c["id"], "title": c["title"],
                        "verdict": r["verdict"], "detail": r.get("detail", "")[:120],
                        "layer": "interaction",
                        "progress": f"{completed}/{total_checks}",
                    }) + "\n\n"
                if browser_checks:
                    for c in browser_checks:
                        yield "data: " + json.dumps({
                            "type": "check_running", "id": c["id"],
                            "title": c["title"], "layer": "interaction",
                        }) + "\n\n"
                    with ThreadPoolExecutor(max_workers=len(browser_checks)) as pool:
                        future_to_check = {
                            pool.submit(scorers.run_browser, c, page): c
                            for c in browser_checks
                        }
                        for future in _as_completed(future_to_check):
                            c = future_to_check[future]
                            try:
                                r = future.result()
                            except Exception as exc:
                                r = {"verdict": "UNKNOWN",
                                     "detail": f"Browser check error: {exc}",
                                     "pass_fraction": None}
                            result = {**_base(c), **r}
                            results.append(result)
                            completed += 1
                            yield "data: " + json.dumps({
                                "type": "check", "id": c["id"],
                                "title": c["title"],
                                "verdict": r["verdict"],
                                "detail": r.get("detail", "")[:120],
                                "layer": "interaction",
                                "progress": f"{completed}/{total_checks}",
                            }) + "\n\n"

            # Layer 4: Security
            yield from _run_static_batch("security", security_static)

            # Layer 5: Protocol Discovery
            yield from _run_static_batch("protocols", protocol_static)

        scorers.reconcile_browser_results(results)
        # --- Detect browser geo-block ---
        browser_results = [r for r in results if r.get("type") == "browser"]
        if browser_results:
            blocked_details = [r.get("detail", "") for r in browser_results
                               if r.get("verdict") == "FAIL"]
            access_phrases = ("restricted access", "cannot visit", "geo-restrict",
                              "current location", "access denied")
            all_geo_blocked = (len(blocked_details) == len(browser_results) and
                               all(any(p in d.lower() for p in access_phrases)
                                   for d in blocked_details))
        else:
            all_geo_blocked = False

        # --- Final score ---
        results.sort(key=lambda r: SEV_RANK.get(r.get("severity_if_fail"), 4))

        for r in results:
            recipe = fixesmod.generate_fix(r, page, all_results=results)
            if recipe:
                r["fix_recipe"] = recipe

        num = den = 0.0
        for r in results:
            pf = r.get("pass_fraction")
            if pf is None:
                continue
            w = r.get("weight", 0) or 0
            num += w * pf
            den += w
        readiness_score = round(100 * num / den, 1) if den else None

        now = datetime.datetime.now()
        # Random, not derived from URL+time: paid reports are private except
        # by link, so the link id must be unguessable (48 random bits).
        new_scan_id = secrets.token_hex(6)

        from scan import confidence_band
        margin = confidence_band(results, n)
        impact_est = impactmod.estimate(results)
        _elapsed = round(t.time() - _t0, 1)

        # Preserve agency metadata from stub (if agency-initiated scan)
        _orig_meta = data.get("meta", {})
        _paid_meta = {
                "target": target_url, "pack": pack, "version": version,
                "n": n, "shopper": "anthropic", "tier": "paid",
                "category": categories.detect_category(page),
                "timestamp": now.isoformat(timespec="seconds"),
                "page_status": page.get("status"),
                "duration_seconds": _elapsed,
                "paid": True,
                "free_scan_id": scan_id,
                "browser_unavailable": not browser_ok,
                "browser_geo_blocked": all_geo_blocked,
                "shopper_model": os.environ.get("SHOPPER_MODEL", "claude-sonnet-4-6"),
                "browser_model": os.environ.get("BROWSER_AGENT_MODEL", "claude-haiku-4-5-20251001"),
                "check_version": version,
        }
        if _orig_meta.get("paid"):
            # This run re-scanned an already-paid result: record it so the
            # result can't itself be rescanned (prevents endless chains).
            _paid_meta["rescan_of"] = scan_id
        if _orig_meta.get("agency_id"):
            _paid_meta["agency_id"] = _orig_meta["agency_id"]
            _paid_meta["agency_name"] = _orig_meta.get("agency_name", "")
        payload = {
            "scan_id": new_scan_id,
            "meta": _paid_meta,
            "readiness_score": readiness_score,
            "confidence_margin": margin,
            "headline": _headline(results),
            "results": results,
            "impact": impact_est,
            "intel": intelmod.analyze(page, page.get("llms_txt_content")),
            "meta_price": page.get("meta", {}).get("og:price:amount")
                          or page.get("meta", {}).get("product:price:amount"),
            "meta_currency": page.get("meta", {}).get("og:price:currency")
                             or page.get("meta", {}).get("product:price:currency", "USD"),
        }
        (SCANS_DIR / f"{new_scan_id}.json").write_text(
            json.dumps(payload, indent=2))
        _increment_scan_count()
        # Mark the paid stub as fulfilled: reconnects/reloads now replay this
        # result instead of running (and paying for) another full scan.
        try:
            _update_scan_meta(scan_id, final_scan_id=new_scan_id)
        except Exception:
            _logger.exception("Failed to mark %s fulfilled", scan_id)

        # NOTE: cannot write to Flask session inside an SSE generator — the
        # response headers (including the session cookie) are already sent.
        # The paid flag is stored in the scan JSON at meta.paid=True instead.
        # The results() route checks this as a fallback.

        # Update agency_scans to point to the final scan_id
        if _paid_meta.get("agency_id"):
            try:
                _conn = _sqlite3.connect(str(_STORE_PATH), timeout=5)
                _conn.execute("UPDATE agency_scans SET scan_id = ? WHERE scan_id = ?",
                              (new_scan_id, scan_id))
                _conn.commit()
                _conn.close()
            except Exception:
                _logger.exception("Failed to update agency_scans for %s -> %s",
                                  scan_id, new_scan_id)

        # Generate a unique single-use promo code for a free re-scan
        # (only for Stripe customers, not agency scans — agencies use credits)
        rescan_coupon_id = os.environ.get("STRIPE_RESCAN_COUPON_ID")
        _stripe_key = os.environ.get("STRIPE_SECRET_KEY", "")
        if _stripe_key and rescan_coupon_id and not _orig_meta.get("agency_id"):
            try:
                import stripe as _stripe
                _stripe.api_key = _stripe_key
                promo = _stripe.PromotionCode.create(
                    promotion={"type": "coupon", "coupon": rescan_coupon_id},
                    max_redemptions=1,
                )
                payload["meta"]["rescan_promo_code"] = promo.code
                (SCANS_DIR / f"{new_scan_id}.json").write_text(
                    json.dumps(payload, indent=2))
                _logger.info("Created rescan promo code %s for scan %s",
                             promo.code, new_scan_id)
            except Exception:
                _logger.exception("Failed to create rescan promo code for %s",
                                  new_scan_id)

        # Send report email
        if buyer_email:
            try:
                emailer.send_report(buyer_email, payload, base_url=_base_url)
            except Exception:
                _logger.exception("Failed to email report for %s", new_scan_id)

        yield "data: " + json.dumps({
            "type": "done",
            "score": readiness_score,
            "headline": payload["headline"],
            "scan_id": new_scan_id,
            "duration": _elapsed,
        }) + "\n\n"

    def safe_generate():
        try:
            yield from generate()
        except Exception:
            _logger.exception("Paid scan stream failed for %s", scan_id)
            yield "data: " + json.dumps({
                "type": "error",
                "message": "Scan failed unexpectedly. Your payment has been received — please contact support."
            }) + "\n\n"

    return Response(safe_generate(), content_type="text/event-stream",
                    headers={"Cache-Control": "no-cache",
                             "X-Accel-Buffering": "no"})


def _check_send_limit(scan_id: str, max_sends: int = 3, window: int = 3600) -> bool:
    """Return True if scan_id has exceeded max_sends in the past window seconds."""
    now = _time.time()
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=5)
    try:
        # Prune old entries
        conn.execute("DELETE FROM send_limits WHERE ts < ?", (now - window,))
        row = conn.execute(
            "SELECT COUNT(*) FROM send_limits WHERE scan_id = ? AND ts > ?",
            (scan_id, now - window)).fetchone()
        if row and row[0] >= max_sends:
            return True
        conn.execute("INSERT INTO send_limits (scan_id, ts) VALUES (?, ?)",
                     (scan_id, now))
        conn.commit()
        return False
    finally:
        conn.close()


def _validate_email(addr: str) -> str | None:
    """Basic email validation. Returns cleaned address or None."""
    from email.utils import parseaddr
    _, email = parseaddr(addr.strip())
    if not email or "@" not in email:
        return None
    local, domain = email.rsplit("@", 1)
    if not local or "." not in domain:
        return None
    return email


@app.route("/send-report/<scan_id>", methods=["POST"])
def send_report(scan_id):
    """Send the full report to an additional email (e.g. developer)."""
    data = _load_scan(scan_id)
    if not data:
        abort(404)
    # Reports are viewable by link, so "paid" alone doesn't identify the
    # requester. Only the payer's browser or the owning agency may email it.
    meta = data.get("meta", {})
    origin = meta.get("free_scan_id")
    is_owner = ((bool(origin) and session.get(f"paid_verified_{origin}", False))
                or (bool(meta.get("agency_id"))
                    and session.get("agency_id") == meta.get("agency_id")))
    if not meta.get("paid") or not is_owner:
        abort(403)
    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"
    to_email = _validate_email(request.form.get("email", ""))
    if not to_email:
        if is_ajax:
            return jsonify(ok=False, error="Invalid email address."), 400
        return redirect(url_for("results", scan_id=scan_id))
    if _check_send_limit(scan_id):
        if is_ajax:
            return jsonify(ok=False, error="Too many sends. Please try again later."), 429
        return redirect(url_for("results", scan_id=scan_id))
    if not emailer._is_configured():
        if is_ajax:
            return jsonify(ok=False, error="Email delivery is not configured on this server. Use 'Save as PDF' instead."), 503
        session[f"send_msg_{scan_id}"] = "Email delivery is not configured. Use 'Save as PDF' instead."
        return redirect(url_for("results", scan_id=scan_id))
    target = data.get("meta", {}).get("target", "")
    result = emailer.send_report(to_email, data,
                                 subject=f"AI Shopping Report for {target} (shared with you)",
                                 base_url=request.host_url.rstrip("/"))
    if result is True:
        session[f"sent_{scan_id}"] = True
        if is_ajax:
            return jsonify(ok=True, message=f"Report sent to {to_email}")
        session[f"send_msg_{scan_id}"] = f"Report sent to {to_email}"
    else:
        err_msg = result if isinstance(result, str) else "Unknown error"
        _logger.warning("send_report failed for %s: %s", scan_id, err_msg)
        if is_ajax:
            return jsonify(ok=False, error="Failed to send email. Please try again or use 'Save as PDF' instead.")
        session[f"send_msg_{scan_id}"] = "Failed to send email. Please try again or use 'Save as PDF' instead."
    return redirect(url_for("results", scan_id=scan_id))


# ---------------------------------------------------------------------------
# First-party analytics (aggregate page views, no cookies, no stored IPs)
# ---------------------------------------------------------------------------

import re as _re

_TRACKED_ENDPOINTS = {
    "index", "agency_landing", "results", "share", "share_trace",
    "leaderboard_page", "sample_report", "agent_traffic_page", "vision_report",
    "agency_register", "agency_login", "agency_dashboard", "presentation",
    "presentation_alias",
}
_BOT_UA = _re.compile(
    r"bot|crawl|spider|slurp|curl|wget|python|monitor|uptime|headless|werkzeug"
    r"|preview|facebookexternalhit|lighthouse|scrapy|httpclient|go-http", _re.I)


def _referrer_host() -> str:
    """External referrer hostname, or '' for direct / same-site navigation."""
    from urllib.parse import urlparse
    try:
        host = (urlparse(request.referrer or "").hostname or "").lower()
    except ValueError:
        return ""
    if not host or host == (request.host or "").split(":")[0].lower():
        return ""
    return host[:100]


@app.after_request
def _security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if request.is_secure:
        response.headers.setdefault("Strict-Transport-Security",
                                    "max-age=31536000; includeSubDomains")
    return response


# ---- Crawler directives: canonical URLs, noindex, robots/sitemap/llms.txt ----
# Every URL is built from _site_url(), so a domain move is one env var
# (SITE_URL) plus a 301 from the old host — nothing hard-codes the host.

# Marketing pages search engines may index. Everything else is noindex by
# default (allowlist), so new routes start private.
INDEXABLE_ENDPOINTS = ("index", "sample_report",
                       "leaderboard_page", "agent_traffic_page",
                       "checks_index", "check_page", "how_it_compares",
                       "blog_index", "blog_store_agent")
SITEMAP_ENDPOINTS = ("index", "sample_report",
                     "leaderboard_page", "agent_traffic_page", "checks_index",
                     "how_it_compares", "blog_index", "blog_store_agent",
                     "blog_lingerie_study", "example_competitor_check")


def _is_non_production() -> bool:
    """Staging/preview copies must never be indexed (duplicate content).
    Railway sets RAILWAY_ENVIRONMENT_NAME; NOINDEX_ALL=1 forces it anywhere."""
    if os.environ.get("NOINDEX_ALL", "").strip().lower() in ("1", "true", "yes"):
        return True
    env_name = os.environ.get("RAILWAY_ENVIRONMENT_NAME", "").strip().lower()
    return bool(env_name) and env_name != "production"


def _site_url() -> str:
    """Public origin, no trailing slash. SITE_URL pins it; else the request host."""
    return (os.environ.get("SITE_URL") or request.host_url).rstrip("/")


@app.context_processor
def _inject_canonical_url():
    # Views that pass canonical_url explicitly (share, trace) take precedence.
    return {"canonical_url": _site_url() + request.path, "site_url": _site_url()}


@app.after_request
def _robots_header(response):
    """noindex everything except marketing pages and public free-scan reports.
    Paid/agency reports are reachable by link only and must never be indexed."""
    if _is_non_production():
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
    elif not (request.endpoint in INDEXABLE_ENDPOINTS or g.get("indexable_scan")):
        response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
    return response


@app.route("/favicon.ico")
def favicon_ico():
    return redirect(url_for("static", filename="favicon.svg"), code=301)


@app.errorhandler(404)
def page_not_found(e):
    """Branded 404 with navigation; API paths keep a JSON body."""
    from werkzeug.exceptions import NotFound
    if request.path.startswith("/api/"):
        return jsonify({"error": "not found"}), 404
    custom = e.description if e.description != NotFound.description else None
    return render_template("404.html", message=custom), 404


@app.route("/robots.txt")
def robots_txt():
    if _is_non_production():
        return Response("User-agent: *\nDisallow: /\n", mimetype="text/plain")
    # Private pages are NOT disallowed here on purpose: a crawler must be able
    # to fetch them to see their noindex header. Only crawl-waste is blocked.
    body = "\n".join([
        "User-agent: *",
        "Disallow: /api/",
        "Disallow: /scan",
        "Disallow: /paid-scan-stream/",
        "",
        f"Sitemap: {_site_url()}/sitemap.xml",
        "",
    ])
    return Response(body, mimetype="text/plain")


@app.route("/sitemap.xml")
def sitemap_xml():
    from xml.sax.saxutils import escape
    base = _site_url()
    paths = [url_for(ep) for ep in SITEMAP_ENDPOINTS]
    paths += [url_for("check_page", check_slug=c["slug"]) for c in _public_checks()]
    urls = "".join(f"  <url><loc>{escape(base + path)}</loc></url>\n" for path in paths)
    body = ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            f"{urls}</urlset>\n")
    return Response(body, mimetype="application/xml")


@app.route("/google<token>.html")
def google_site_verification(token):
    """Search Console HTML-file verification. GOOGLE_SITE_VERIFICATION holds the
    file name(s) Google issues, comma-separated (e.g. google0123abcd.html)."""
    allowed = {n.strip() for n in os.environ.get("GOOGLE_SITE_VERIFICATION", "").split(",")
               if n.strip()}
    name = f"google{token}.html"
    if name not in allowed:
        abort(404)
    return Response(f"google-site-verification: {name}", mimetype="text/html")


@app.route("/llms.txt")
def llms_txt():
    base = _site_url()
    counts = _check_counts()
    body = f"""# Agent-A

> Tests how well AI shopping agents can read, extract from, interact with, and stay safe on a product page. Paste a product URL; get a readiness score with evidence for each check.

The check pack has {counts['total']} checks. The free scan runs {counts['free']} of them; paid scans add an AI shopper that extracts price, availability and policies over repeated runs, and browser-agent flows that try to add to cart and reach checkout.

## Pages

- [Scanner]({base}{url_for('index')}): run a free scan on any product page
- [Pricing]({base}/#pricing): free scan, $49 single audit, 5 and 10 page packs
- [Sample report]({base}{url_for('sample_report')}): what a full report contains
- [Leaderboard]({base}{url_for('leaderboard_page')}): scores of scanned stores
- [AI agent traffic]({base}{url_for('agent_traffic_page')}): which AI agents visit online stores
- [All checks]({base}{url_for('checks_index')}): every check, what passes, what fails, how to fix it
- [How it compares]({base}{url_for('how_it_compares')}): static checks vs agent runs vs repeated extraction vs store-agent answers
- [Blog]({base}{url_for('blog_index')}): tests of how AI shopping agents read and talk to stores
"""
    return Response(body, mimetype="text/plain")


@app.after_request
def _record_page_view(response):
    try:
        ua = request.headers.get("User-Agent", "")
        if (request.method != "GET" or response.status_code != 200
                or request.endpoint not in _TRACKED_ENDPOINTS
                or not ua or _BOT_UA.search(ua)):
            return response
        day = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        # Presentations are counted per link, so you can see when a client opens theirs.
        path = request.path if request.endpoint in ("presentation", "presentation_alias") else (
            request.url_rule.rule if request.url_rule else request.path)
        vid = hashlib.sha256(
            f"{day}|{app.secret_key}|{request.remote_addr}|{ua}".encode()
        ).hexdigest()[:16]
        conn = _sqlite3.connect(str(_STORE_PATH), timeout=2)
        try:
            ref = _referrer_host()
            # Bound table growth from junk Referer/User-Agent values.
            if ref and conn.execute("SELECT COUNT(*) FROM page_views WHERE day = ?",
                                    (day,)).fetchone()[0] >= 2000:
                ref = "(other)"
            if conn.execute("SELECT COUNT(*) FROM daily_visitors WHERE day = ?",
                            (day,)).fetchone()[0] >= 20000:
                vid = "(overflow)"
            conn.execute(
                "INSERT INTO page_views (day, path, referrer, views) VALUES (?, ?, ?, 1) "
                "ON CONFLICT(day, path, referrer) DO UPDATE SET views = views + 1",
                (day, path, ref))
            conn.execute("INSERT OR IGNORE INTO daily_visitors (day, vid) VALUES (?, ?)",
                         (day, vid))
            conn.commit()
        finally:
            conn.close()
    except Exception:  # analytics must never break a page
        _logger.debug("page view not recorded", exc_info=True)
    return response


def _analytics_summary(days: int = 30) -> dict:
    since = (datetime.datetime.now(datetime.timezone.utc)
             - datetime.timedelta(days=days - 1)).strftime("%Y-%m-%d")
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=5)
    try:
        q = lambda sql, *a: conn.execute(sql, a).fetchall()  # noqa: E731
        views_by_day = dict(q("SELECT day, SUM(views) FROM page_views WHERE day >= ? "
                              "GROUP BY day", since))
        visitors_by_day = dict(q("SELECT day, COUNT(*) FROM daily_visitors WHERE day >= ? "
                                 "GROUP BY day", since))
        return {
            "days": days,
            "since": since,
            "daily": [(d, visitors_by_day.get(d, 0), views_by_day.get(d, 0))
                      for d in sorted(set(views_by_day) | set(visitors_by_day), reverse=True)],
            "visitor_days": sum(visitors_by_day.values()),
            "views": sum(views_by_day.values()),
            "pages": q("SELECT path, SUM(views) v FROM page_views WHERE day >= ? "
                       "GROUP BY path ORDER BY v DESC LIMIT 20", since),
            "referrers": q("SELECT referrer, SUM(views) v FROM page_views "
                           "WHERE day >= ? AND referrer != '' "
                           "GROUP BY referrer ORDER BY v DESC LIMIT 20", since),
            "total_scans": (q("SELECT value FROM counters WHERE key = 'total_scans'")
                            or [(0,)])[0][0],
            "agency_count": q("SELECT COUNT(*) FROM agencies")[0][0],
            "purchase_count": q("SELECT COUNT(*) FROM agency_purchases")[0][0],
        }
    finally:
        conn.close()


_ADMIN_STATS_TEMPLATE = """<!doctype html><meta charset="utf-8">
<meta name="robots" content="noindex"><title>Agent-A stats</title>
<style>body{font:14px system-ui;margin:2rem;max-width:900px;color:#111}
table{border-collapse:collapse;margin:.5rem 0 1.5rem}td,th{border:1px solid #ddd;padding:4px 10px;text-align:left}
th{background:#f5f5f5}.n{text-align:right}</style>
<h1>Agent-A stats</h1>
<p><a href="/admin/orders">Orders</a></p>
<p>Last {{ s.days }} days (since {{ s.since }}, UTC). Bots excluded. A visitor is counted once per day.</p>
<h2>Funnel</h2>
<table>
<tr><th>Step</th><th>Count</th><th>Period</th></tr>
<tr><td>Visitors (daily uniques, summed)</td><td class="n">{{ s.visitor_days }}</td><td>last {{ s.days }} days</td></tr>
<tr><td>Page views</td><td class="n">{{ s.views }}</td><td>last {{ s.days }} days</td></tr>
<tr><td>Scans run (includes any counter seed)</td><td class="n">{{ s.total_scans }}</td><td>all time</td></tr>
<tr><td>Accounts</td><td class="n">{{ s.agency_count }}</td><td>all time</td></tr>
<tr><td>Credit purchases</td><td class="n">{{ s.purchase_count }}</td><td>all time</td></tr>
</table>
<h2>By day</h2>
<table><tr><th>Day</th><th>Visitors</th><th>Views</th></tr>
{% for d, vis, v in s.daily %}<tr><td>{{ d }}</td><td class="n">{{ vis }}</td><td class="n">{{ v }}</td></tr>
{% else %}<tr><td colspan="3">No visits recorded yet.</td></tr>{% endfor %}</table>
<h2>Top pages</h2>
<table><tr><th>Page</th><th>Views</th></tr>
{% for p, v in s.pages %}<tr><td>{{ p }}</td><td class="n">{{ v }}</td></tr>{% endfor %}</table>
<h2>Where visitors come from</h2>
<table><tr><th>Referrer</th><th>Views</th></tr>
{% for r, v in s.referrers %}<tr><td>{{ r }}</td><td class="n">{{ v }}</td></tr>
{% else %}<tr><td colspan="2">No external referrers yet.</td></tr>{% endfor %}</table>
"""


# ---------------------------------------------------------------------------
# Private presentations: unlisted pages served from persistent storage.
# Client decks are uploaded here at runtime (admin token), never committed,
# so client data stays out of the public repo.
# ---------------------------------------------------------------------------
PRESENTATIONS_DIR = SCANS_DIR / "presentations"
_PRES_ID = __import__("re").compile(r"[A-Za-z0-9_-]{16,64}")


def _admin_bearer_ok() -> bool:
    import hmac
    expected = os.environ.get("ADMIN_TOKEN", "").strip()
    sent = request.headers.get("Authorization", "").replace("Bearer ", "").strip()
    return bool(expected) and bool(sent) and hmac.compare_digest(sent.encode(), expected.encode())


def _presentation_path(pid: str):
    from werkzeug.utils import safe_join
    if not _PRES_ID.fullmatch(pid or ""):
        return None
    p = safe_join(str(PRESENTATIONS_DIR), f"{pid}.html")
    return pathlib.Path(p) if p else None


_PRES_ALIAS = __import__("re").compile(r"[a-z0-9][a-z0-9-]{1,39}")


def _aliases_file():
    return PRESENTATIONS_DIR / "aliases.json"


def _load_aliases() -> dict:
    try:
        data = json.loads(_aliases_file().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _serve_presentation(pid):
    path = _presentation_path(pid)
    if not path or not path.is_file():
        abort(404)
    resp = app.make_response(path.read_bytes())
    resp.headers["Content-Type"] = "text/html; charset=utf-8"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = "private, max-age=300"
    return resp


@app.route("/p/<pid>")
def presentation(pid):
    return _serve_presentation(pid)


@app.route("/presentation/<alias>")
def presentation_alias(alias):
    """Readable name for a deck (e.g. /presentation/acme). Aliases live in
    persistent storage, set via the admin API, so client names never enter the repo."""
    if not _PRES_ALIAS.fullmatch(alias):
        abort(404)
    pid = _load_aliases().get(alias)
    if not isinstance(pid, str):
        abort(404)
    return _serve_presentation(pid)


@app.route("/admin/presentations/<pid>/alias", methods=["PUT", "DELETE"])
def set_presentation_alias(pid):
    """PUT {"alias": "name"} to point /presentation/name at this deck; DELETE removes it."""
    if not _admin_bearer_ok():
        abort(404)
    path = _presentation_path(pid)
    if not path or not path.is_file():
        abort(404)
    aliases = _load_aliases()
    if request.method == "DELETE":
        aliases = {a: p for a, p in aliases.items() if p != pid}
        alias = None
    else:
        alias = ((request.get_json(silent=True) or {}).get("alias") or "").strip().lower()
        if not _PRES_ALIAS.fullmatch(alias):
            return jsonify(error="alias must be 2-40 chars: a-z, 0-9, hyphen"), 400
        aliases[alias] = pid
    PRESENTATIONS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = _aliases_file().with_suffix(".tmp")
    tmp.write_text(json.dumps(aliases, indent=1), encoding="utf-8")
    tmp.replace(_aliases_file())
    url = request.host_url.rstrip("/") + url_for("presentation_alias", alias=alias) if alias else None
    return jsonify(id=pid, alias=alias, url=url)


@app.route("/admin/presentations", methods=["POST"])
def upload_presentation():
    """Upload an HTML deck. Bearer ADMIN_TOKEN. Returns its unlisted URL."""
    if not _admin_bearer_ok():
        abort(404)
    body = request.get_data()
    if not body or b"<html" not in body[:2000].lower():
        return jsonify(error="expected an HTML document in the request body"), 400
    PRESENTATIONS_DIR.mkdir(parents=True, exist_ok=True)
    pid = secrets.token_urlsafe(16)
    _presentation_path(pid).write_bytes(body)
    return jsonify(id=pid, url=request.host_url.rstrip("/") + url_for("presentation", pid=pid)), 201


@app.route("/admin/presentations/<pid>", methods=["DELETE"])
def delete_presentation(pid):
    if not _admin_bearer_ok():
        abort(404)
    path = _presentation_path(pid)
    if not path or not path.is_file():
        abort(404)
    path.unlink()
    return jsonify(deleted=pid)


def _admin_ok() -> bool:
    """True if this browser holds the admin session (set by /admin/stats?token=)."""
    import hmac
    expected = os.environ.get("ADMIN_TOKEN", "")
    if not expected:
        return False
    have = session.get("admin_token_hash", "")
    return hmac.compare_digest(have.encode(),
                               hashlib.sha256(expected.encode()).hexdigest().encode())


_ADMIN_ORDERS_TEMPLATE = """<!doctype html><meta charset="utf-8">
<meta name="robots" content="noindex"><title>Agent-A orders</title>
<style>body{font:14px system-ui;margin:2rem;max-width:1000px;color:#111}
table{border-collapse:collapse;margin:.5rem 0 1.5rem}td,th{border:1px solid #ddd;padding:4px 10px;text-align:left}
th{background:#f5f5f5}.n{text-align:right}</style>
<h1>Agent-A orders</h1>
<p><a href="/admin/stats">Stats</a>. Each paid order also gets one "were you named?" check, emailed by hand within 3 business days.</p>
<h2>Single audits ($49)</h2>
<table><tr><th>Paid (UTC)</th><th>Buyer</th><th>Page</th><th>Amount</th><th>Status</th></tr>
{% for o in singles %}<tr><td>{{ o.paid }}</td><td>{{ o.buyer_email or "?" }}</td><td>{{ o.target }}</td>
<td class="n">${{ "%.2f"|format(o.amount_cents / 100) }}</td><td>
{% if o.final_scan_id %}done: <a href="/results/{{ o.final_scan_id }}">/results/{{ o.final_scan_id }}</a>
{% else %}{% if o.runs %}attempted {{ o.runs }}x, not finished (may still be running). {% else %}not started. {% endif %}
<form method="post" action="/admin/orders/{{ o.scan_id }}/start" style="display:inline"{% if o.runs %} onsubmit="return confirm('An attempt was made. If it is still running, starting again pays for a second run. Start anyway?')"{% endif %}>
<input type="hidden" name="csrf_token" value="{{ csrf_token() }}"><button>Start audit</button></form>{% endif %}
</td></tr>{% else %}<tr><td colspan="5">No single orders yet.</td></tr>{% endfor %}</table>
<h2>Page packs</h2>
<table><tr><th>Paid (UTC)</th><th>Account</th><th>Pack</th><th>Amount</th></tr>
{% for p in packs %}<tr><td>{{ p.paid }}</td><td>{{ p.email or "(deleted account)" }}</td><td>{{ p.label }}</td>
<td class="n">${{ "%.2f"|format(p.amount_cents / 100) }}</td></tr>
{% else %}<tr><td colspan="4">No pack purchases yet.</td></tr>{% endfor %}</table>
"""


def _admin_orders() -> tuple[list[dict], list[dict]]:
    def ts(t):
        return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M")
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=5)
    try:
        srows = conn.execute(
            "SELECT s.scan_id, s.buyer_email, s.amount_cents, s.paid_at, r.runs "
            "FROM single_purchases s LEFT JOIN paid_runs r ON r.scan_id = s.scan_id "
            "ORDER BY s.paid_at DESC LIMIT 50").fetchall()
        prows = conn.execute(
            "SELECT a.email, p.pack, p.amount_cents, p.created_at "
            "FROM agency_purchases p LEFT JOIN agencies a ON a.id = p.agency_id "
            "ORDER BY p.created_at DESC LIMIT 50").fetchall()
    finally:
        conn.close()
    singles = []
    for scan_id, email, cents, paid_at, runs in srows:
        meta = (_load_scan(scan_id) or {}).get("meta", {})
        final = meta.get("final_scan_id")
        singles.append({"scan_id": scan_id, "buyer_email": email, "amount_cents": cents,
                        "paid": ts(paid_at), "runs": runs or 0,
                        "target": meta.get("target", "(scan file missing)"),
                        "final_scan_id": final if final and _load_scan(final) else None})
    packs = [{"email": email, "label": _CREDIT_PACKS.get(pack, {}).get("label", pack),
              "amount_cents": cents, "paid": ts(created)}
             for email, pack, cents, created in prows]
    return singles, packs


@app.route("/admin/orders")
def admin_orders():
    """Paid orders. Lets the owner start a single audit whose buyer closed
    the tab after paying, then send them the result link."""
    if not _admin_ok():
        abort(404)
    singles, packs = _admin_orders()
    resp = app.make_response(render_template_string(_ADMIN_ORDERS_TEMPLATE,
                                                    singles=singles, packs=packs))
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@app.route("/admin/orders/<scan_id>/start", methods=["POST"])
def admin_start_order(scan_id):
    if not _admin_ok() or not _single_purchase_for(scan_id) or not _load_scan(scan_id):
        abort(404)
    if not _csrf_ok():
        abort(400)
    # An owner start is a deliberate re-run: reset the retry cap so a buyer
    # whose earlier attempts failed can still get their audit.
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=10)
    try:
        conn.execute("UPDATE paid_runs SET runs = 0 WHERE scan_id = ?", (scan_id,))
        conn.commit()
    finally:
        conn.close()
    session[f"paid_verified_{scan_id}"] = True
    return redirect(url_for("processing", scan_id=scan_id))


@app.route("/admin/stats")
def admin_stats():
    """Private stats page. Requires ADMIN_TOKEN; 404s when unset or wrong so
    the route's existence is not revealed."""
    import hmac
    expected = os.environ.get("ADMIN_TOKEN", "")
    if not expected:
        abort(404)
    supplied = request.args.get("token")
    if supplied is not None:
        if not hmac.compare_digest(supplied.encode(), expected.encode()):
            abort(404)
        # Remember for this browser and drop the token from the URL, so it
        # stops appearing in history and access logs after the first hit.
        session["admin_token_hash"] = hashlib.sha256(expected.encode()).hexdigest()
        return redirect(url_for("admin_stats"))
    if not _admin_ok():
        abort(404)
    resp = app.make_response(render_template_string(_ADMIN_STATS_TEMPLATE,
                                                    s=_analytics_summary()))
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@app.route("/rescan/<scan_id>", methods=["POST"])
def rescan(scan_id):
    """Re-scan for paid customers. Agency scans route through agency rescan (credit-based)."""
    data = _load_scan(scan_id)
    if not data:
        abort(404)
    meta = data.get("meta", {})
    # Paid scans are publicly viewable by link, so meta.paid alone proves
    # nothing about who is asking. Require this browser to be the one that
    # paid for the scan's origin (its session holds paid_verified_<origin>).
    # Agency scans rescan through credits, never here.
    origin = meta.get("free_scan_id")
    is_owner = bool(origin) and session.get(f"paid_verified_{origin}", False)
    if not meta.get("paid") or meta.get("agency_id") or not is_owner:
        abort(403)
    # A rescan's result can't be rescanned again (one payment, one rescan).
    if meta.get("rescan_of"):
        abort(403)
    # One rescan per scan: a second request shows the existing rescan.
    if meta.get("final_scan_id") and _load_scan(meta["final_scan_id"]):
        return redirect(url_for("results", scan_id=meta["final_scan_id"]))
    # Rate limit re-scans same as regular scans
    client_ip = request.remote_addr or "unknown"
    wait = _check_rate_limit(client_ip)
    if wait is not None:
        return redirect(url_for("results", scan_id=scan_id))
    # Re-use the paid scan streaming flow
    session[f"paid_verified_{scan_id}"] = True
    return redirect(url_for("processing", scan_id=scan_id))


# ---- Shareable public results (/r/<scan_id>) --------------------------------

SEV_RANK_SHARE = {"critical": 0, "high": 1, "medium": 2, "low": 3, None: 4}
_SEV_IMPACT = {"critical": 100, "high": 10, "medium": 5, "low": 1}
LAYER_ORDER = ["data", "extraction", "interaction", "security"]
LAYER_LABELS = {"data": "Product Data", "extraction": "AI Understanding",
                "interaction": "Purchase Flow", "security": "Security"}


def _layer_scores(results):
    """Compute per-layer scores from results."""
    CAT_TO_LAYER = {}
    for r in results:
        cat = r.get("category", "")
        ctype = r.get("type", "")
        if ctype == "shopper":
            CAT_TO_LAYER[cat] = "extraction"
        elif ctype == "browser":
            CAT_TO_LAYER[cat] = "interaction"
        elif cat in ("security",):
            CAT_TO_LAYER[cat] = "security"
        elif cat in ("agent-interaction", "variant-interaction"):
            CAT_TO_LAYER[cat] = "interaction"
        else:
            CAT_TO_LAYER[cat] = "data"
    layers = {}
    for r in results:
        cat = r.get("category", "")
        layer = CAT_TO_LAYER.get(cat, "data")
        pf = r.get("pass_fraction")
        if pf is None:
            continue
        w = r.get("weight", 0) or 0
        if layer not in layers:
            layers[layer] = {"num": 0.0, "den": 0.0}
        layers[layer]["num"] += w * pf
        layers[layer]["den"] += w
    return {lay: round(v["num"] / v["den"] * 100, 1) if v["den"] else 0
            for lay, v in layers.items()}


def _study_context(data: dict) -> dict:
    """Category study (if any) for a scan, plus its domain for "(this store)"."""
    from urllib.parse import urlparse
    host = (urlparse(data.get("meta", {}).get("target", "")).hostname or "").lower()
    return {"study": studies.load_study(categories.category_for_scan(data) or ""),
            "store_domain": host.removeprefix("www.") or None}


def _is_full_audit(data: dict) -> bool:
    """True when the AI shopper actually ran (paid/agency audit), so pages
    may talk about shopper runs and purchase attempts."""
    meta = data.get("meta", {})
    return bool(meta.get("paid") or meta.get("agency_id")) and meta.get("shopper") == "anthropic"


def _plain_finding(r):
    """Convert a check result into a plain-English one-liner for merchants."""
    v = r.get("verdict", "")
    title = r.get("title", "")
    detail = r.get("detail", "")
    pr = r.get("pass_rate", "")
    if v == "FAIL" and pr:
        return f"{title} — agents got this right only {pr} times."
    if v == "UNKNOWN":
        return f"{title}: not tested in this scan."
    if detail and len(detail) < 120:
        return detail
    # Titles are phrased as the passing state ("AI shopper can add ...");
    # say explicitly that it failed so the line can't read as a success.
    return f"Failed: {title}." if v == "FAIL" else title


def _domain_from_url(url):
    from urllib.parse import urlparse
    h = urlparse(url).hostname or url
    return h[4:] if h.startswith("www.") else h


@app.route("/r/<scan_id>")
def share(scan_id):
    data = _load_scan(scan_id)
    if not data:
        abort(404)
    g.indexable_scan = _is_public_scan(data)

    score = data.get("readiness_score")
    domain = _domain_from_url(data.get("meta", {}).get("target", ""))
    results = data.get("results", [])

    # Layer scores for bars
    ls = _layer_scores(results)
    layers = []
    for lay in LAYER_ORDER:
        if lay in ls:
            pct = ls[lay]
            grade = "good" if pct >= 80 else "ok" if pct >= 50 else "bad"
            layers.append({"label": LAYER_LABELS[lay], "pct": int(pct), "grade": grade})

    # Top 3 findings: failing checks only (UNKNOWN = not tested, not a failure),
    # ranked like "Fix these first" on the results page so both pages agree.
    findings_raw = [r for r in results if r.get("verdict") == "FAIL"]
    findings_raw.sort(key=lambda r: -(r.get("weight", 0) or 0)
                      * _SEV_IMPACT.get(r.get("severity_if_fail"), 1))
    findings = []
    for f in findings_raw[:3]:
        findings.append({**f, "plain_finding": _plain_finding(f)})

    # OG description: worst finding one-liner
    og_desc = findings[0]["plain_finding"] if findings else "All checks passed."

    # OG image URL
    og_image_url = request.host_url.rstrip("/") + url_for("share_og_image", scan_id=scan_id)
    canonical_url = _site_url() + url_for("share", scan_id=scan_id)

    # Readable vs Shoppable
    rs_scores = _readable_shoppable_scores(results)

    # Check if browser traces exist
    has_traces = any(r.get("type") == "browser" and r.get("browser_result", {}).get("steps")
                     for r in results)

    # Before/after: find previous scan of same URL
    prev_scan = _find_previous_scan(data.get("meta", {}).get("target", ""),
                                    data.get("scan_id", ""))

    return render_template("share.html", **_study_context(data),
                           data=data, score=score, domain=domain,
                           layers=layers, findings=findings,
                           readable_score=rs_scores["readable"],
                           shoppable_score=rs_scores["shoppable"],
                           has_traces=has_traces, scan_id=scan_id,
                           is_full=_is_full_audit(data),
                           og_description=og_desc, og_image_url=og_image_url,
                           canonical_url=canonical_url,
                           prev_scan=prev_scan)


# -- Readable vs Shoppable score split ----------------------------------------

# "Readable" = checks about data legibility (static data, structured data, etc.)
# "Shoppable" = checks about interaction (browser flows, ATC, variants, checkout)
_SHOPPABLE_TYPES = {"browser"}
_SHOPPABLE_CATEGORIES = {"agent-interaction", "variant-interaction", "interaction"}

def _readable_shoppable_scores(results):
    """Split results into Readable and Shoppable sub-scores (weighted %)."""
    buckets = {"readable": {"num": 0.0, "den": 0.0},
               "shoppable": {"num": 0.0, "den": 0.0}}
    for r in results:
        pf = r.get("pass_fraction")
        if pf is None:
            continue
        w = r.get("weight", 0) or 0
        rtype = r.get("type", "")
        cat = r.get("category", "")
        if rtype in _SHOPPABLE_TYPES or cat in _SHOPPABLE_CATEGORIES:
            bucket = "shoppable"
        else:
            bucket = "readable"
        buckets[bucket]["num"] += w * pf
        buckets[bucket]["den"] += w
    out = {}
    for k, v in buckets.items():
        out[k] = round(v["num"] / v["den"] * 100) if v["den"] else 0
    return out


# -- Browser flow names -------------------------------------------------------

# Map browser check categories (from YAML) to display names
_BROWSER_FLOW_NAMES = {
    "agent-interaction": "Add to Cart",
    "agent-search": "Search & Find Product",
    "agent-checkout": "Reach Checkout",
    "agent-navigation": "Homepage to Product",
    "agent-comparison": "Find Related Products",
}


@app.route("/r/<scan_id>/trace")
def share_trace(scan_id):
    data = _load_scan(scan_id)
    if not data:
        abort(404)
    g.indexable_scan = _is_public_scan(data)

    results = data.get("results", [])
    domain = _domain_from_url(data.get("meta", {}).get("target", ""))

    # Extract browser flow traces
    flows = []
    for r in results:
        if r.get("type") != "browser":
            continue
        br = r.get("browser_result", {})
        cat = r.get("category", "")
        flow = {
            "check_id": r.get("id", ""),
            "title": _BROWSER_FLOW_NAMES.get(cat, r.get("title", cat)),
            "verdict": r.get("verdict", "UNKNOWN"),
            "steps": br.get("steps", []),
            "total_steps": br.get("total_steps", len(br.get("steps", []))),
            "success": br.get("success", False),
            "attempts": r.get("browser_attempts", 1),
            "successes": r.get("browser_successes", 0),
            "diagnostics": br.get("diagnostics"),
            "final_reason": br.get("final_reason", ""),
        }
        flows.append(flow)

    # Readable vs Shoppable
    scores = _readable_shoppable_scores(results)

    # OG description
    failed_flows = [f for f in flows if f["verdict"] == "FAIL"]
    if failed_flows:
        og_desc = f"AI agent failed at: {failed_flows[0]['title']} — step {failed_flows[0]['total_steps']}"
    else:
        og_desc = f"{domain} — AI shopping agent trace"

    canonical_url = _site_url() + url_for("share_trace", scan_id=scan_id)

    return render_template("trace.html",
                           scan_id=scan_id, data=data, domain=domain,
                           flows=flows,
                           readable_score=scores["readable"],
                           shoppable_score=scores["shoppable"],
                           og_description=og_desc,
                           canonical_url=canonical_url)


@app.route("/r/<scan_id>/shot/<check_id>/<int:idx>.jpg")
def share_trace_shot(scan_id, check_id, idx):
    """One browser-flow step screenshot as its own image, so the trace page
    doesn't inline every screenshot as base64. Same link-only access as the
    trace page itself."""
    import base64
    import binascii
    data = _load_scan(scan_id)
    if not data:
        abort(404)
    for r in data.get("results", []):
        if r.get("type") == "browser" and r.get("id") == check_id:
            steps = (r.get("browser_result") or {}).get("steps", [])
            if 0 <= idx < len(steps) and steps[idx].get("screenshot"):
                try:
                    img = base64.b64decode(steps[idx]["screenshot"], validate=True)
                except (binascii.Error, ValueError):
                    abort(404)
                return Response(img, mimetype="image/jpeg",
                                headers={"Cache-Control": "public, max-age=86400"})
            break
    abort(404)


@app.route("/r/<scan_id>/og.png")
def share_og_image(scan_id):
    from flask import Response
    data = _load_scan(scan_id)
    if not data:
        abort(404)

    # Check cached OG image — scan_id already validated by _load_scan above
    import re as _re
    if not _re.fullmatch(r'[a-f0-9]{12}', scan_id):
        abort(400)
    safe_name = os.path.basename(scan_id) + "_og.png"
    scans_real = os.path.realpath(str(SCANS_DIR))
    og_fpath = os.path.realpath(os.path.join(scans_real, safe_name))
    if og_fpath.startswith(scans_real) and os.path.isfile(og_fpath):
        with open(og_fpath, 'rb') as f:
            return Response(f.read(), mimetype="image/png",
                            headers={"Cache-Control": "public, max-age=86400"})

    try:
        import og_image
        png_bytes = og_image.generate(data, og_fpath)
        return Response(png_bytes, mimetype="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})
    except ImportError:
        abort(404, description="Pillow not installed for OG image generation.")


# Exact metadata keys of scans written by the leaderboard seed worker before
# it tagged them with source="seed". No customer scan path produces this set.
_LEGACY_SEED_KEYS = frozenset({"target", "pack", "n", "shopper", "tier", "timestamp", "vertical"})


def _is_seed_scan(meta: dict) -> bool:
    """Scans we ran ourselves to populate the leaderboard (not customer reports)."""
    if meta.get("source") == "seed":
        return True
    return set(meta) == _LEGACY_SEED_KEYS and meta.get("shopper") == "mock" and meta.get("n") == 1


def _is_public_scan(data: dict) -> bool:
    """Free scans and our own seed scans may be discovered by domain or listed
    publicly. Paid and agency reports stay reachable solely via the link their
    owner shares."""
    meta = data.get("meta", {})
    if meta.get("paid") or meta.get("agency_id"):
        return False
    return meta.get("tier") != "paid" or _is_seed_scan(meta)


# Checks whose PASS shows the scan actually read a product: Product JSON-LD
# (RDY-001, RDY-012) or an Add to Cart action (RDY-014). A price string alone
# (RDY-002) is not enough: blogs and collection pages have prices too.
_PRODUCT_SIGNAL_IDS = ("RDY-001", "RDY-012", "RDY-014")


def _is_listable_scan(data: dict) -> bool:
    """Public AND a scan of a product page we could read. Collection pages,
    non-store pages and scans where the store blocked us stay off the
    leaderboard (they remain viewable by link)."""
    if not _is_public_scan(data):
        return False
    from urllib.parse import urlparse
    path = urlparse(data.get("meta", {}).get("target", "")).path
    if "/collections/" in path and "/products/" not in path:
        return False
    return any(r.get("id") in _PRODUCT_SIGNAL_IDS and r.get("verdict") == "PASS"
               for r in data.get("results", []))


def _sitemap_get(url: str):
    import requests
    return requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0 (compatible; Agent-A leaderboard)"})


def _is_product_path(path: str) -> bool:
    return (("/products/" in path or "/product/" in path) and not path.endswith(".xml")
            and "gift-card" not in path and "giftcard" not in path)


def _product_url_from_sitemap(url: str) -> str | None:
    """First product URL from the site's sitemap (index -> product sitemaps).
    Fallback for stores whose collection page builds product links with JS.
    Only used for our fixed seed list, never for user-supplied URLs."""
    from urllib.parse import urlparse
    o = urlparse(url)
    try:
        r = _sitemap_get(f"{o.scheme}://{o.hostname}/sitemap.xml")
        if r.status_code != 200:
            return None
        locs = _re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", r.text)
        for u in locs:
            if _is_product_path(urlparse(u).path):
                return u.replace("&amp;", "&")
        for sub in [u for u in locs if "product" in u.lower() and u.lower().split("?")[0].endswith(".xml")][:2]:
            r2 = _sitemap_get(sub.replace("&amp;", "&"))
            if r2.status_code != 200:
                continue
            for u in _re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", r2.text):
                if _is_product_path(urlparse(u).path):
                    return u.replace("&amp;", "&")
    except Exception:
        return None
    return None


def _first_product_url(page: dict) -> str | None:
    """First same-site /products/<handle> link on a fetched (collection) page."""
    from urllib.parse import urljoin, urlparse
    base = page.get("final_url") or page.get("url") or ""
    host = urlparse(base).hostname
    for href in _re.findall(r'href=["\']([^"\'#]+)["\']', page.get("html") or ""):
        u = urlparse(urljoin(base, href))
        m = _re.search(r"/products/([A-Za-z0-9][\w.-]*)", u.path)
        if m and u.hostname == host:
            return f"{u.scheme}://{u.hostname}/products/{m.group(1)}"
    return None


_domain_index_cache = {"ts": 0.0, "index": {}}
_DOMAIN_INDEX_TTL = 60


def _domain_index() -> dict:
    """domain -> [(timestamp, scan_id)] for public scans, rebuilt at most
    once a minute instead of reading every scan file on each request."""
    now = _time.time()
    if now - _domain_index_cache["ts"] < _DOMAIN_INDEX_TTL:
        return _domain_index_cache["index"]
    index: dict = {}
    try:
        for f in SCANS_DIR.iterdir():
            if f.suffix != ".json":
                continue
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, PermissionError, OSError, UnicodeDecodeError):
                continue
            if not isinstance(data, dict) or not _is_public_scan(data):
                continue
            d = _domain_from_url(data.get("meta", {}).get("target", "")).lower()
            if d:
                index.setdefault(d, []).append(
                    (data.get("meta", {}).get("timestamp", ""), f.stem))
    except (PermissionError, OSError):
        pass
    _domain_index_cache.update(ts=now, index=index)
    return index


def _find_scan_by_domain(domain, exclude_scan_id=None):
    """Find the most recent PUBLIC (free) scan for a domain."""
    if not domain:
        return None
    domain = domain.lower().strip()
    if domain.startswith("www."):
        domain = domain[4:]
    for _ts, sid in sorted(_domain_index().get(domain, []), reverse=True):
        if exclude_scan_id and sid == exclude_scan_id:
            continue
        data = _load_scan(sid)
        if data and _is_public_scan(data):
            return data
    return None


@app.route("/report/<domain>")
def report_by_domain(domain):
    """SEO-friendly permalink: redirect to latest scan for a domain."""
    data = _find_scan_by_domain(domain)
    if not data:
        abort(404)
    return redirect(url_for("share", scan_id=data.get("scan_id")))


@app.route("/api/compare")
def api_compare():
    """Return comparison data for a domain. ?domain=example.com&exclude=<scan_id>"""
    domain = request.args.get("domain", "").strip()
    exclude = request.args.get("exclude", "")
    if not domain:
        return jsonify({"error": "domain required"}), 400
    data = _find_scan_by_domain(domain, exclude_scan_id=exclude)
    if not data:
        return jsonify({"found": False, "domain": domain})
    results = data.get("results", [])
    scores = _readable_shoppable_scores(results)
    return jsonify({
        "found": True,
        "domain": _domain_from_url(data.get("meta", {}).get("target", "")),
        "scan_id": data.get("scan_id"),
        "overall": data.get("readiness_score"),
        "readable": scores["readable"],
        "shoppable": scores["shoppable"],
        "timestamp": data.get("meta", {}).get("timestamp", "")[:10],
    })


_leaderboard_cache = {"ts": 0.0, "scans": []}


@app.route("/leaderboard")
@app.route("/leaderboard/<vertical>")
def leaderboard_page(vertical=None):
    import leaderboard as lb

    now = _time.time()
    if now - _leaderboard_cache["ts"] > 120:
        _leaderboard_cache.update(ts=now, scans=lb.load_all_scans(keep=_is_listable_scan))
    scans = _leaderboard_cache["scans"]
    if not scans:
        if vertical:
            abort(404)
        return render_template("leaderboard.html", entries=[], verticals=[],
                               vertical=None, avg_score=0, avg_readable=0,
                               avg_shoppable=0)

    # Build entries with readable/shoppable scores
    entries = []
    verticals_set = set()
    for s in scans:
        domain = lb._domain(s.get("meta", {}).get("target", ""))
        score = s.get("readiness_score", 0) or 0
        results = s.get("results", [])
        rs = _readable_shoppable_scores(results)
        weakness = lb._top_weakness_category(results)

        # Detect vertical from scan metadata or tracker
        scan_vertical = s.get("meta", {}).get("vertical", "")
        if not scan_vertical:
            # Infer from domain presence in known verticals
            scan_vertical = _infer_vertical(domain)
        if scan_vertical:
            verticals_set.add(scan_vertical)

        entries.append({
            "domain": domain,
            "score": round(score),
            "readable": rs["readable"],
            "shoppable": rs["shoppable"],
            "weakness": weakness,
            "scan_id": s.get("scan_id"),
            "vertical": scan_vertical,
        })

    # Filter by vertical if specified; unknown verticals are 404, not empty pages
    if vertical:
        if vertical not in verticals_set:
            abort(404)
        entries = [e for e in entries if e["vertical"] == vertical]

    # Sort by score descending
    entries.sort(key=lambda e: e["score"], reverse=True)
    for i, e in enumerate(entries, 1):
        e["rank"] = i

    # Compute averages
    if entries:
        avg_score = round(sum(e["score"] for e in entries) / len(entries))
        avg_readable = round(sum(e["readable"] for e in entries) / len(entries))
        avg_shoppable = round(sum(e["shoppable"] for e in entries) / len(entries))
    else:
        avg_score = avg_readable = avg_shoppable = 0

    return render_template("leaderboard.html",
                           entries=entries, verticals=sorted(verticals_set),
                           vertical=vertical,
                           avg_score=avg_score, avg_readable=avg_readable,
                           avg_shoppable=avg_shoppable)


# Vertical inference from domain — maps known outreach domains to verticals
_VERTICAL_DOMAINS = {}  # populated lazily from tracker if available

def _infer_vertical(domain):
    """Try to infer vertical from the outreach tracker CSV."""
    global _VERTICAL_DOMAINS
    if not _VERTICAL_DOMAINS:
        tracker_path = pathlib.Path(__file__).resolve().parent.parent / "outreach" / "lingerie-campaign" / "tracker.csv"
        if tracker_path.exists():
            try:
                import csv
                with open(tracker_path, newline='', encoding='utf-8') as f:
                    reader = csv.DictReader(f)
                    for row in reader:
                        site = (row.get("website") or "").strip().lower()
                        vert = (row.get("vertical") or "").strip().lower()
                        if site and vert:
                            _VERTICAL_DOMAINS[site] = vert
            except Exception:
                pass
        if not _VERTICAL_DOMAINS:
            _VERTICAL_DOMAINS["_loaded"] = ""  # sentinel to avoid re-reading
    return _VERTICAL_DOMAINS.get(domain.lower(), "")


# ---- Public check reference pages (/checks, /checks/rdy-0NN) ----------------
# Everything shown comes from the public check YAML (title, expect, fail_if,
# severity, weight, fix one-liner). Full fix recipes stay in agent-a-private.
CHECK_GROUPS = [("access", "Agent access"), ("data", "Product data"),
                ("extraction", "AI understanding"), ("interaction", "Interaction"),
                ("security", "Security & trust"), ("protocols", "Protocol discovery")]
CHECK_KIND_LABELS = {"static": "Free scan", "shopper": "Full scan (AI shopper)",
                     "browser": "Full scan (browser agent)"}


def _public_checks() -> list[dict]:
    _, _, checks = _load_checks()
    group_names = dict(CHECK_GROUPS)
    out = []
    for c in checks:
        layer = _check_layer(c["id"])
        out.append({
            "id": c["id"], "slug": c["id"].lower(), "title": c["title"],
            "expect": c.get("expect", ""), "fail_if": c.get("fail_if", ""),
            "fix": c.get("fix", ""), "severity": c.get("severity_if_fail", ""),
            "weight": c.get("weight", 0), "kind": CHECK_KIND_LABELS.get(c.get("type"), ""),
            "free": c.get("type") == "static", "layer": layer,
            "group": group_names.get(layer, "Other"),
        })
    return out


@app.route("/checks")
def checks_index():
    checks = _public_checks()
    groups = [(name, [c for c in checks if c["layer"] == key]) for key, name in CHECK_GROUPS]
    other = [c for c in checks if c["layer"] not in dict(CHECK_GROUPS)]
    if other:
        groups.append(("Other", other))
    return render_template("checks.html", groups=groups, total=len(checks),
                           free=sum(c["free"] for c in checks))


@app.route("/checks/<check_slug>")
def check_page(check_slug):
    if check_slug != check_slug.lower():
        return redirect(url_for("check_page", check_slug=check_slug.lower()), code=301)
    checks = _public_checks()
    idx = next((i for i, c in enumerate(checks) if c["slug"] == check_slug), None)
    if idx is None:
        abort(404)
    return render_template("check.html", check=checks[idx],
                           prev_check=checks[idx - 1] if idx > 0 else None,
                           next_check=checks[idx + 1] if idx + 1 < len(checks) else None,
                           total=len(checks))


@app.route("/how-it-compares")
def how_it_compares():
    _, _, checks = _load_checks()
    return render_template("how_it_compares.html", counts=_check_counts(),
                           browser_checks=sum(c.get("type") == "browser" for c in checks),
                           shopper_runs=_paid_scan_n())


BLOG_POSTS = [
    {"endpoint": "blog_lingerie_study", "date": "December 15, 2026",
     "title": "We asked Claude which lingerie brands to buy. Here's who it named.",
     "summary": "Which lingerie brands an AI assistant names for shopper questions, counted from saved answers."},
    {"endpoint": "blog_store_agent", "date": "December 13, 2026",
     "title": "I asked two Shopify stores' own AI agents what shipping costs. Neither could answer.",
     "summary": "Both stores' AI agents, asked over UCP, missed shipping details their websites showed."},
]


@app.route("/blog")
def blog_index():
    return render_template("blog_index.html", posts=BLOG_POSTS)


@app.route("/blog/ask-the-store-agent")
def blog_store_agent():
    return render_template("blog_store_agent.html")


@app.template_filter("md_plain")
def md_plain(text: str) -> str:
    """Display-only: drop markdown marks (bold, heading hashes, list dashes)
    from a quoted AI answer. The words stay exactly as answered."""
    lines = []
    for ln in (text or "").splitlines():
        ln = _re.sub(r"^\s*#{1,6}\s+", "", ln)     # "## Heading" -> "Heading"
        ln = _re.sub(r"^\s*[-*]\s+", "• ", ln)     # "- item" -> "• item"
        lines.append(ln.replace("**", ""))
    return "\n".join(lines)


@app.route("/blog/ai-lingerie-recommendations")
def blog_lingerie_study():
    study = studies.load_study("lingerie")
    if not study:
        abort(404)
    return render_template("blog_lingerie_study.html", study=study)


@app.route("/example/competitor-check")
def example_competitor_check():
    study = studies.load_study("lingerie")
    if not study or not study.get("example"):
        abort(404)
    return render_template("example_competitor_check.html", study=study)


@app.route("/sample-report")
def sample_report():
    return render_template("sample_report.html", check_counts=_check_counts())


@app.route("/vision/<name>")
def vision_report(name):
    """Serve static AI-vision reports (e.g. /vision/ninagashi)."""
    import re as _re
    safe = "".join(c for c in name if c.isalnum() or c in "-_").lower()
    if not safe or len(safe) > 64 or not _re.fullmatch(r'[a-z0-9][a-z0-9_-]*', safe):
        abort(404)
    filename = f"ai-vision-{safe}.html"
    directory = str(pathlib.Path(__file__).resolve().parent)
    return send_from_directory(directory, filename, mimetype="text/html")


@app.route("/agent-traffic")
def agent_traffic_page():
    return render_template("agent_traffic.html", check_counts=_check_counts())


@app.route("/api/agent-traffic", methods=["POST"])
def api_agent_traffic():
    data = request.get_json(silent=True)
    if not data or not data.get("logs"):
        return jsonify({"error": "logs field required"}), 400
    log_text = data["logs"]
    # Cap at 10MB to prevent abuse
    if len(log_text) > 10 * 1024 * 1024:
        return jsonify({"error": "logs too large (max 10MB)"}), 400
    import agent_traffic
    result = agent_traffic.analyze(log_text)
    return jsonify(result)


@app.route("/r/<scan_id>/badge.svg")
def share_badge(scan_id):
    from flask import Response
    data = _load_scan(scan_id)
    if not data:
        abort(404)

    results = data.get("results", [])
    scores = _readable_shoppable_scores(results)
    overall = data.get("readiness_score", 0) or 0
    domain = _domain_from_url(data.get("meta", {}).get("target", ""))
    shoppable = scores["shoppable"]

    # Colors
    def _color(v):
        if v >= 80:
            return "#22c55e"
        if v >= 50:
            return "#eab308"
        return "#ef4444"

    if shoppable >= 80:
        label = "Verified Shoppable"
        label_bg = "#166534"
    else:
        label = "AI Shopping Test"
        label_bg = "#3730a3"

    score_color = _color(overall)
    score_text = f"{int(overall)}/100"

    # Shield-style SVG badge
    label_w = max(len(label) * 6.5 + 12, 100)
    score_w = 55
    total_w = label_w + score_w

    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" width="{total_w}" height="20" role="img"
  aria-label="{label}: {score_text}">
  <title>{label}: {score_text} — {_html_escape(domain)}</title>
  <linearGradient id="s" x2="0" y2="100%">
    <stop offset="0" stop-color="#bbb" stop-opacity=".1"/>
    <stop offset="1" stop-opacity=".1"/>
  </linearGradient>
  <clipPath id="r"><rect width="{total_w}" height="20" rx="3" fill="#fff"/></clipPath>
  <g clip-path="url(#r)">
    <rect width="{label_w}" height="20" fill="{label_bg}"/>
    <rect x="{label_w}" width="{score_w}" height="20" fill="{score_color}"/>
    <rect width="{total_w}" height="20" fill="url(#s)"/>
  </g>
  <g fill="#fff" text-anchor="middle" font-family="Verdana,Geneva,DejaVu Sans,sans-serif" font-size="11">
    <text x="{label_w / 2}" y="14" fill="#010101" fill-opacity=".3">{label}</text>
    <text x="{label_w / 2}" y="13">{label}</text>
    <text x="{label_w + score_w / 2}" y="14" fill="#010101" fill-opacity=".3">{score_text}</text>
    <text x="{label_w + score_w / 2}" y="13">{score_text}</text>
  </g>
</svg>'''

    return Response(svg, mimetype="image/svg+xml",
                    headers={"Cache-Control": "public, max-age=3600"})


# ---- Leaderboard seed (one-off batch scan) ----------------------------------
_SEED_TARGETS = [
    ("https://www.fleurdumal.com/collections/all", "lingerie"),
    ("https://www.cosabella.com/collections/all", "lingerie"),
    ("https://www.bluebella.com/collections/all", "lingerie"),
    ("https://www.journelle.com/collections/all", "lingerie"),
    ("https://www.wearpepper.com/collections/all", "lingerie"),
    ("https://www.bordelle.co.uk/collections/all", "lingerie"),
    ("https://www.maisonclose.com/collections/all", "lingerie"),
    ("https://www.loungeunderwear.com/collections/all", "lingerie"),
    ("https://www.curvykate.com/collections/all", "lingerie"),
    ("https://www.syrn.com/collections/all", "lingerie"),
    ("https://www.pourmoi.co.uk/collections/all", "lingerie"),
    ("https://www.natori.com/collections/all", "lingerie"),
    ("https://www.wearcommando.com/collections/all", "lingerie"),
    ("https://www.nubianskin.com/collections/all", "lingerie"),
    ("https://www.trueandco.com/collections/all", "lingerie"),
    ("https://www.harperwilde.com/collections/all", "lingerie"),
    ("https://www.joineby.com/collections/all", "lingerie"),
    ("https://www.stripeandstare.com/collections/all", "lingerie"),
    ("https://www.thistleandspire.com/collections/all", "lingerie"),
    ("https://www.onlyhearts.com/collections/all", "lingerie"),
    ("https://www.lonelylabel.com/collections/all", "lingerie"),
    ("https://www.elselingerie.com/collections/all", "lingerie"),
    ("https://www.araks.com/collections/all", "lingerie"),
    ("https://www.shopbts.com/collections/all", "lingerie"),
    ("https://www.coco-de-mer.com/collections/all", "lingerie"),
    ("https://www.sarrieri.com/collections/all", "lingerie"),
    ("https://www.fleurofengland.com/collections/all", "lingerie"),
    ("https://www.montelle.com/collections/all", "lingerie"),
    ("https://www.parfaitlingerie.com/collections/all", "lingerie"),
    ("https://www.trashy.com/collections/all", "lingerie"),
    ("https://www.saiehello.com/collections/all", "beauty"),
    ("https://www.meritbeauty.com/collections/all", "beauty"),
    ("https://www.iliabeauty.com/collections/all", "beauty"),
    ("https://www.westman-atelier.com/collections/all", "beauty"),
    ("https://www.jonesroadbeauty.com/collections/all", "beauty"),
    # Beauty
    ("https://kyliecosmetics.com/collections/all", "beauty"),
    ("https://fentybeauty.com/collections/all", "beauty"),
    ("https://sundayriley.com/collections/all", "beauty"),
    ("https://olaplex.com/collections/all", "beauty"),
    # Fashion & apparel
    ("https://skims.com/collections/all", "fashion"),
    ("https://www.everlane.com/collections/all", "fashion"),
    ("https://untuckit.com/collections/all", "fashion"),
    ("https://lunya.co/collections/all", "fashion"),
    ("https://aloyoga.com/collections/all", "fashion"),
    ("https://www.adoreme.com/collections/all", "fashion"),
    # Home & lifestyle
    ("https://casper.com/collections/all", "home"),
    ("https://purple.com/collections/all", "home"),
    ("https://tuftandneedle.com/collections/all", "home"),
    ("https://framebridge.com/collections/all", "home"),
    # Accessories & grooming
    ("https://ridge.com/collections/all", "accessories"),
    ("https://www.warbyparker.com/collections/all", "accessories"),
    ("https://harrys.com/collections/all", "grooming"),
    ("https://us.dollarshaveclub.com/collections/all", "grooming"),
    # Food & bev
    ("https://liquid-iv.com/collections/all", "food-bev"),
    ("https://awaytravel.com/collections/all", "travel"),
]


def _seed_worker():
    """Background worker that scans seed targets and saves results."""
    import time
    checks_path = pathlib.Path(__file__).resolve().parent / "checks" / "shopify-v1.yaml"
    with open(checks_path, encoding="utf-8") as f:
        pack = yaml.safe_load(f)
    checks = pack.get("checks", [])

    for url, vertical in _SEED_TARGETS:
        time.sleep(1)  # be gentle with stores; also applies when a target is skipped
        scan_id = hashlib.md5(f"{url}:{time.time()}".encode()).hexdigest()[:12]
        try:
            # bulk seed scans never call stores' UCP catalogs (Shopify API terms)
            listing = fetchmod.fetch(url, timeout=20, ucp_lookup=False)
            # Seed targets are collection pages; score one product page from
            # each so seed scores are comparable with users' product scans.
            product_url = _first_product_url(listing) or _product_url_from_sitemap(url)
            if not product_url:
                _logger.warning("seed: no product URL for %s (listing status %s)", url, listing.get("status"))
                continue
            url = product_url
            page = fetchmod.fetch(url, timeout=20, ucp_lookup=False)
            dead = fetchmod.is_dead_page(page)
            if dead:
                _logger.warning("seed: skipped %s: %s", url, dead[:80])
                continue
            page["_tier"] = "free"
            results = []
            for c in checks_for_tier("free", checks):
                base = {k: c.get(k) for k in ("id", "type", "category", "title", "weight", "severity_if_fail", "fix")}
                if c.get("type") == "static":
                    r = scorers.run_static(c, page)
                    results.append({**base, **r})
                else:
                    results.append({**base, "verdict": "UNKNOWN", "detail": "Skipped (seed mode).", "pass_fraction": None})

            num = sum(r["weight"] * r["pass_fraction"] for r in results if r.get("pass_fraction") is not None and r.get("weight"))
            den = sum(r["weight"] for r in results if r.get("pass_fraction") is not None and r.get("weight"))
            score = round(100 * num / den, 1) if den else None

            fails = [r for r in results if r.get("verdict") == "FAIL"]
            critical = [r for r in fails if r.get("severity_if_fail") == "critical"]
            if critical:
                headline = f"{len(critical)} critical check(s) failed: “{critical[0]['title']}”"
            elif fails:
                headline = f"{len(fails)} issue(s). Top failing check: “{fails[0]['title']}”"
            else:
                headline = "All checks passed."

            payload = {
                "scan_id": scan_id,
                "meta": {
                    "target": url, "pack": "shopify-v1", "n": 1,
                    "shopper": "mock", "tier": "paid",
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "vertical": vertical, "source": "seed",
                },
                "readiness_score": score, "confidence_margin": 0,
                "headline": headline, "results": results,
            }
            out_path = SCANS_DIR / f"{scan_id}.json"
            out_path.write_text(json.dumps(payload, indent=2))
        except Exception as exc:
            _logger.warning("seed: %s failed: %s: %s", url, type(exc).__name__, str(exc)[:120])


@app.route("/api/seed-leaderboard", methods=["POST"])
def api_seed_leaderboard():
    """Kick off background batch scan to populate leaderboard. Requires ADMIN_TOKEN as Bearer auth
    (never the session signing key: leaking that would allow forging agency sessions)."""
    import hmac
    auth = request.headers.get("Authorization", "").replace("Bearer ", "").strip()
    expected = os.environ.get("ADMIN_TOKEN", "").strip()
    if not expected or not auth or not hmac.compare_digest(auth.encode(), expected.encode()):
        abort(403)

    import threading
    t = threading.Thread(target=_seed_worker, daemon=True)
    t.start()
    return jsonify({"status": "started", "targets": len(_SEED_TARGETS)})


# ===========================================================================
# AGENCY SYSTEM — auth, credits, dashboard, scanning
# ===========================================================================

# Visible packs are what the site sells (Dec 2026 pricing). Hidden packs are
# the old agency prices: not buyable any more, but kept so Stripe sessions
# created before the change still fulfil via the webhook.
_CREDIT_PACKS = {
    "pages_5":  {"credits": 5,   "price_cents": 14900,  "label": "5 pages",   "price_display": "$149", "visible": True},
    "pages_10": {"credits": 10,  "price_cents": 24900,  "label": "10 pages",  "price_display": "$249", "visible": True},
    "pack_10":  {"credits": 10,  "price_cents": 19900,  "label": "10 scans",  "price_display": "$199", "visible": False},
    "pack_25":  {"credits": 25,  "price_cents": 39900,  "label": "25 scans",  "price_display": "$399", "visible": False},
    "pack_100": {"credits": 100, "price_cents": 99900,  "label": "100 scans", "price_display": "$999", "visible": False},
}

# One-time full audit of a single product page (no account needed).
SINGLE_AUDIT = {"price_cents": 4900, "price_display": "$49"}


def _visible_packs() -> dict:
    return {k: p for k, p in _CREDIT_PACKS.items() if p.get("visible")}


def _get_agency(agency_id: int) -> dict | None:
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=5)
    try:
        row = conn.execute("SELECT id, name, email, api_key, credits, created_at "
                           "FROM agencies WHERE id = ?", (agency_id,)).fetchone()
        if not row:
            return None
        return {"id": row[0], "name": row[1], "email": row[2],
                "api_key": row[3], "credits": row[4], "created_at": row[5]}
    finally:
        conn.close()


def _get_agency_by_email(email: str) -> dict | None:
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=5)
    try:
        row = conn.execute("SELECT id, name, email, password_hash, api_key, credits, created_at "
                           "FROM agencies WHERE email = ?", (email.lower().strip(),)).fetchone()
        if not row:
            return None
        return {"id": row[0], "name": row[1], "email": row[2], "password_hash": row[3],
                "api_key": row[4], "credits": row[5], "created_at": row[6]}
    finally:
        conn.close()


def _get_agency_scans(agency_id: int, limit: int = 50) -> list[dict]:
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=5)
    try:
        rows = conn.execute(
            "SELECT scan_id, domain, target_url, created_at FROM agency_scans "
            "WHERE agency_id = ? ORDER BY created_at DESC LIMIT ?",
            (agency_id, limit)).fetchall()
        return [{"scan_id": r[0], "domain": r[1], "target_url": r[2], "created_at": r[3]}
                for r in rows]
    finally:
        conn.close()


def _deduct_credit(agency_id: int) -> bool:
    """Deduct 1 credit. Returns True if successful, False if insufficient."""
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=5)
    try:
        cur = conn.execute("UPDATE agencies SET credits = credits - 1 "
                           "WHERE id = ? AND credits > 0", (agency_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def _add_credits(agency_id: int, amount: int):
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=5)
    try:
        conn.execute("UPDATE agencies SET credits = credits + ? WHERE id = ?",
                     (amount, agency_id))
        conn.commit()
    finally:
        conn.close()


def _record_agency_scan(agency_id: int, scan_id: str, domain: str, target_url: str):
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=5)
    try:
        conn.execute("INSERT INTO agency_scans (agency_id, scan_id, domain, target_url, created_at) "
                     "VALUES (?, ?, ?, ?, ?)",
                     (agency_id, scan_id, domain, target_url, _time.time()))
        conn.commit()
    finally:
        conn.close()


def _fulfill_credit_purchase(agency_id: int, pack_key: str,
                             stripe_session_id: str) -> bool:
    """Atomically record a paid credit pack and add its credits.

    Called from both the success redirect and the Stripe webhook; whichever
    arrives first wins. Returns True if credits were added, False if this
    session was already redeemed or the pack/agency is unknown.
    """
    pack = _CREDIT_PACKS.get(pack_key)
    if not pack or not stripe_session_id:
        return False
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=10, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        dup = conn.execute("SELECT 1 FROM agency_purchases WHERE stripe_session_id = ?",
                           (stripe_session_id,)).fetchone()
        if dup:
            conn.execute("ROLLBACK")
            return False
        cur = conn.execute("UPDATE agencies SET credits = credits + ? WHERE id = ?",
                           (pack["credits"], agency_id))
        if cur.rowcount == 0:
            conn.execute("ROLLBACK")
            _logger.error("Paid credit pack for missing agency %s (session %s) — "
                          "refund or restore manually", agency_id, stripe_session_id)
            return False
        conn.execute("INSERT INTO agency_purchases (agency_id, pack, credits_added, "
                     "amount_cents, stripe_session_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                     (agency_id, pack_key, pack["credits"], pack["price_cents"],
                      stripe_session_id, _time.time()))
        conn.execute("COMMIT")
        return True
    except _sqlite3.IntegrityError:
        # Unique index caught a concurrent redemption of the same session
        conn.execute("ROLLBACK")
        return False
    finally:
        conn.close()


SIGNUP_CREDITS = int(os.environ.get("SIGNUP_CREDITS", "1"))


@app.context_processor
def _inject_signup_credits():
    return {"signup_credits": SIGNUP_CREDITS}


def _signup_credit_allowed(client_ip: str) -> bool:
    """One free signup credit per IP per 24h — limits farming via throwaway emails."""
    now = _time.time()
    key = f"signup:{client_ip}"
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=5)
    try:
        row = conn.execute("SELECT last_scan FROM rate_limits WHERE ip = ?", (key,)).fetchone()
        if row and now - row[0] < 86400:
            return False
        conn.execute("""INSERT INTO rate_limits (ip, last_scan) VALUES (?, ?)
                        ON CONFLICT(ip) DO UPDATE SET last_scan = ?""", (key, now, now))
        conn.commit()
        return True
    finally:
        conn.close()


def _csrf_token() -> str:
    tok = session.get("csrf_token")
    if not tok:
        tok = session["csrf_token"] = secrets.token_urlsafe(32)
    return tok


@app.context_processor
def _inject_csrf():
    return {"csrf_token": _csrf_token}


def _csrf_ok() -> bool:
    import hmac
    sent = request.form.get("csrf_token", "")
    have = session.get("csrf_token", "")
    return bool(have) and hmac.compare_digest(sent.encode(), have.encode())


LOGIN_WINDOW = 15 * 60
LOGIN_MAX_PER_IP = 20
LOGIN_MAX_PER_EMAIL = 8


def _login_blocked(ip: str, email: str) -> bool:
    since = _time.time() - LOGIN_WINDOW
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=5)
    try:
        conn.execute("DELETE FROM login_failures WHERE ts < ?", (since,))
        conn.commit()
        n_ip = conn.execute("SELECT COUNT(*) FROM login_failures WHERE key = ?",
                            (f"ip:{ip}",)).fetchone()[0]
        n_em = conn.execute("SELECT COUNT(*) FROM login_failures WHERE key = ?",
                            (f"email:{email}",)).fetchone()[0]
        return n_ip >= LOGIN_MAX_PER_IP or n_em >= LOGIN_MAX_PER_EMAIL
    finally:
        conn.close()


def _record_login_failure(ip: str, email: str) -> None:
    now = _time.time()
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=5)
    try:
        conn.executemany("INSERT INTO login_failures (key, ts) VALUES (?, ?)",
                         [(f"ip:{ip}", now), (f"email:{email}", now)])
        conn.commit()
    finally:
        conn.close()


def agency_required(f):
    """Decorator: redirect to login if no agency session."""
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        agency_id = session.get("agency_id")
        if not agency_id:
            return redirect(url_for("agency_login"))
        agency = _get_agency(agency_id)
        if not agency:
            session.pop("agency_id", None)
            return redirect(url_for("agency_login"))
        return f(agency, *args, **kwargs)
    return decorated


@app.route("/account/register", methods=["GET", "POST"])
def agency_register():
    if session.get("agency_id"):
        return redirect(url_for("agency_dashboard"))
    if request.method == "GET":
        return render_template("account_register.html")
    if not _csrf_ok():
        return render_template("account_register.html",
                               error="Your session expired. Please try again."), 400
    if _check_send_limit(f"register:{request.remote_addr or 'unknown'}", max_sends=5):
        return render_template("account_register.html",
                               error="Too many sign-up attempts. Please try again later."), 429
    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    if not name or not email or not password:
        return render_template("account_register.html", error="All fields are required.")
    if len(password) < 8:
        return render_template("account_register.html", error="Password must be at least 8 characters.")
    if _get_agency_by_email(email):
        return render_template("account_register.html", error="An account with that email already exists.")
    api_key = f"aa_{secrets.token_hex(24)}"
    starting_credits = (SIGNUP_CREDITS if SIGNUP_CREDITS > 0
                        and _signup_credit_allowed(request.remote_addr or "unknown") else 0)
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=5)
    try:
        conn.execute("INSERT INTO agencies (name, email, password_hash, api_key, credits, created_at) "
                     "VALUES (?, ?, ?, ?, ?, ?)",
                     (name, email, generate_password_hash(password), api_key,
                      starting_credits, _time.time()))
        conn.commit()
        row = conn.execute("SELECT id FROM agencies WHERE email = ?", (email,)).fetchone()
        session["agency_id"] = row[0]
    finally:
        conn.close()
    return redirect(url_for("agency_dashboard"))


@app.route("/account/login", methods=["GET", "POST"])
def agency_login():
    if session.get("agency_id"):
        return redirect(url_for("agency_dashboard"))
    if request.method == "GET":
        return render_template("account_login.html")
    if not _csrf_ok():
        return render_template("account_login.html",
                               error="Your session expired. Please try again."), 400
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    ip = request.remote_addr or "unknown"
    if _login_blocked(ip, email):
        return render_template("account_login.html",
                               error="Too many failed attempts. Please wait 15 minutes."), 429
    agency = _get_agency_by_email(email)
    if not agency or not check_password_hash(agency["password_hash"], password):
        _record_login_failure(ip, email)
        return render_template("account_login.html", error="Invalid email or password.")
    session["agency_id"] = agency["id"]
    session["csrf_token"] = secrets.token_urlsafe(32)  # rotate on login
    return redirect(url_for("agency_dashboard"))


@app.route("/account/logout", methods=["POST"])
def agency_logout():
    session.pop("agency_id", None)
    return redirect(url_for("agency_login"))


@app.route("/account/delete", methods=["POST"])
@agency_required
def agency_delete(agency):
    """Permanently delete an agency account and all its scan history."""
    conn = _sqlite3.connect(str(_STORE_PATH), timeout=5)
    try:
        conn.execute("DELETE FROM agency_scans WHERE agency_id = ?", (agency["id"],))
        conn.execute("DELETE FROM agency_purchases WHERE agency_id = ?", (agency["id"],))
        conn.execute("DELETE FROM agencies WHERE id = ?", (agency["id"],))
        conn.commit()
    finally:
        conn.close()
    session.pop("agency_id", None)
    return redirect(url_for("agency_login"))


@app.route("/account/dashboard")
@agency_required
def agency_dashboard(agency):
    scans = _get_agency_scans(agency["id"])
    for s in scans:
        data = _load_scan(s["scan_id"])
        s["score"] = data.get("readiness_score") if data else None
    error = request.args.get("error")
    return render_template("account_dashboard.html", agency=agency, scans=scans,
                           credit_packs=_visible_packs(), error=error)


@app.route("/account/scan", methods=["POST"])
@agency_required
def agency_scan(agency):
    """Start a full (paid-tier) scan using 1 agency credit."""
    raw_url = request.form.get("url", "")
    url, err = _normalize_and_validate_url(raw_url)
    if err:
        return redirect(url_for("agency_dashboard", error=err))
    if not _deduct_credit(agency["id"]):
        return redirect(url_for("agency_dashboard", error="No credits remaining. Purchase a credit pack to continue."))
    # Generate scan_id
    now = datetime.datetime.now()
    scan_id = secrets.token_hex(6)  # unguessable: agency reports are private except by link
    from urllib.parse import urlparse
    domain = urlparse(url).hostname or url
    # Save minimal scan stub so processing page can show the target
    stub = {"scan_id": scan_id, "meta": {"target": url, "timestamp": now.isoformat(),
            "domain": domain, "agency_id": agency["id"]}}
    # No agency_name: white-label is off while accounts are for store owners
    # (a store owner's report must not read "Report by <their name>").
    (SCANS_DIR / f"{scan_id}.json").write_text(json.dumps(stub, indent=2))
    # Record in agency_scans
    _record_agency_scan(agency["id"], scan_id, domain, url)
    # Mark as paid so the existing paid_scan_stream works
    session[f"paid_verified_{scan_id}"] = True
    return redirect(url_for("agency_processing", scan_id=scan_id))


@app.route("/account/processing/<scan_id>")
@agency_required
def agency_processing(agency, scan_id):
    data = _load_scan(scan_id)
    if not data:
        abort(404)
    # Verify this scan belongs to this agency
    meta = data.get("meta", {})
    if meta.get("agency_id") != agency["id"]:
        # Also check agency_scans table
        conn = _sqlite3.connect(str(_STORE_PATH), timeout=5)
        try:
            row = conn.execute("SELECT 1 FROM agency_scans WHERE agency_id = ? AND scan_id = ?",
                               (agency["id"], scan_id)).fetchone()
        finally:
            conn.close()
        if not row:
            abort(403)
    target = meta.get("target", "")
    # Ensure paid_verified is set so SSE stream works
    session[f"paid_verified_{scan_id}"] = True
    return render_template("processing.html", scan_id=scan_id, target=target, is_agency=True)


@app.route("/account/buy", methods=["POST"])
@agency_required
def agency_buy_credits(agency):
    """Create a Stripe checkout session for a credit pack."""
    pack_key = request.form.get("pack", "")
    pack = _CREDIT_PACKS.get(pack_key)
    if not pack or not pack.get("visible"):
        abort(400, description="Invalid credit pack.")
    stripe_key = os.environ.get("STRIPE_SECRET_KEY")
    if not stripe_key:
        if os.environ.get("DEV_MODE", "").lower() == "true":
            # Dev mode: add credits directly
            _fulfill_credit_purchase(agency["id"], pack_key, f"dev_{secrets.token_hex(8)}")
            return redirect(url_for("agency_dashboard"))
        abort(503, description="Payment system is not configured.")
    import stripe
    stripe.api_key = stripe_key
    checkout_session = stripe.checkout.Session.create(
        line_items=[{
            "price_data": {
                "currency": "usd",
                "unit_amount": pack["price_cents"],
                "product_data": {"name": f"Agent-A {pack['label']} (full audits)"},
            },
            "quantity": 1,
        }],
        mode="payment",
        allow_promotion_codes=True,
        success_url=request.host_url.rstrip("/") +
                     url_for("agency_payment_success") +
                     "?session_id={CHECKOUT_SESSION_ID}",
        cancel_url=request.host_url.rstrip("/") + url_for("agency_dashboard"),
        metadata={"agency_id": str(agency["id"]), "pack": pack_key},
    )
    return redirect(checkout_session.url, code=303)


@app.route("/account/payment-success")
@agency_required
def agency_payment_success(agency):
    """Verify Stripe payment and add credits."""
    stripe_session_id = request.args.get("session_id", "")
    stripe_key = os.environ.get("STRIPE_SECRET_KEY")
    if not stripe_key or not stripe_session_id:
        return redirect(url_for("agency_dashboard"))
    try:
        import stripe
        stripe.api_key = stripe_key
        cs = stripe.checkout.Session.retrieve(stripe_session_id)
        meta = cs.metadata.to_dict() if hasattr(cs.metadata, "to_dict") else dict(cs.metadata or {})
        if cs.payment_status not in ("paid", "no_payment_required"):
            _logger.warning("Agency credit purchase not paid: %s", cs.payment_status)
            return redirect(url_for("agency_dashboard"))
        if str(meta.get("agency_id")) != str(agency["id"]):
            _logger.warning("Agency ID mismatch in credit purchase: %s vs %s",
                            meta.get("agency_id"), agency["id"])
            return redirect(url_for("agency_dashboard"))
        pack_key = meta.get("pack", "")
        if pack_key not in _CREDIT_PACKS:
            _logger.warning("Unknown pack in credit purchase: %s", pack_key)
            return redirect(url_for("agency_dashboard"))
        if _fulfill_credit_purchase(agency["id"], pack_key, stripe_session_id):
            _logger.info("Agency %s purchased %s via redirect", agency["id"], pack_key)
        else:
            _logger.info("Credit purchase already redeemed: %s", stripe_session_id)
    except Exception:
        _logger.exception("Agency credit purchase verification failed")
    return redirect(url_for("agency_dashboard"))


@app.route("/stripe/webhook", methods=["POST"])
def stripe_webhook():
    """Stripe webhook — grants agency credits even if the buyer never
    returns to /agency/payment-success (closed tab, network drop).

    Configure in Stripe: endpoint https://<host>/stripe/webhook, events
    checkout.session.completed + checkout.session.async_payment_succeeded,
    and set STRIPE_WEBHOOK_SECRET to the endpoint's signing secret.
    """
    secret = os.environ.get("STRIPE_WEBHOOK_SECRET")
    stripe_key = os.environ.get("STRIPE_SECRET_KEY")
    if not secret or not stripe_key:
        abort(503, description="Webhook not configured.")
    import stripe
    stripe.api_key = stripe_key
    try:
        event = stripe.Webhook.construct_event(
            request.get_data(), request.headers.get("Stripe-Signature", ""), secret)
    except (ValueError, stripe.SignatureVerificationError):
        _logger.warning("Rejected Stripe webhook with invalid payload/signature")
        abort(400)
    if event["type"] in ("checkout.session.completed",
                         "checkout.session.async_payment_succeeded"):
        cs = event["data"]["object"]
        # stripe>=13 objects are not dicts; normalise before using .get()
        cs = cs.to_dict() if hasattr(cs, "to_dict") else dict(cs)
        meta = cs.get("metadata") or {}
        if (meta.get("agency_id") and meta.get("pack") in _CREDIT_PACKS
                and cs.get("payment_status") in ("paid", "no_payment_required")):
            try:
                agency_id = int(meta["agency_id"])
            except (TypeError, ValueError):
                _logger.error("Webhook: bad agency_id %r in session %s",
                              meta.get("agency_id"), cs.get("id"))
                return jsonify({"received": True})
            if _fulfill_credit_purchase(agency_id, meta["pack"], cs["id"]):
                _logger.info("Agency %s purchased %s via webhook", agency_id, meta["pack"])
        elif (meta.get("kind") == "single" and meta.get("scan_id")
                and cs.get("payment_status") in ("paid", "no_payment_required")):
            # Record only. The run starts from the buyer's success redirect
            # (cookie) or from /admin/orders — never from here.
            if _load_scan(meta["scan_id"]):
                details = cs.get("customer_details") or {}
                if _record_single_purchase(meta["scan_id"], cs["id"], details.get("email"),
                                           cs.get("amount_total") or SINGLE_AUDIT["price_cents"]):
                    _logger.info("Single audit for scan %s recorded via webhook", meta["scan_id"])
            else:
                _logger.error("Webhook: paid single audit for unknown scan %r (session %s)",
                              meta.get("scan_id"), cs.get("id"))
    return jsonify({"received": True})


@app.route("/account/api-key")
@agency_required
def agency_api_key(agency):
    """Return the agency's API key (for copy/paste in dashboard)."""
    return jsonify({"api_key": agency["api_key"]})


# UCP platform profile (agent identity). Shopify's UCP endpoints fetch it
# (meta.ucp-agent.profile / UCP-Agent header) before answering catalog calls,
# and verify request signatures against its keys[]. Read-only: only catalog
# search/lookup are advertised. Not at /.well-known/ucp, which is where
# *stores* publish theirs (spec: platform profile URLs aren't path-constrained).
@app.route(ucp_client.PROFILE_PATH)
def ucp_platform_profile():
    resp = jsonify(ucp_client.platform_profile())
    resp.headers["Cache-Control"] = "public, max-age=300"
    return resp


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG", "0") == "1", port=5000)
else:
    # Production guard: DEV_MODE must not be enabled outside debug mode
    _dev_mode = os.environ.get("DEV_MODE", "").lower() == "true"
    _is_debug = (os.environ.get("FLASK_ENV", "") == "development"
                 or os.environ.get("FLASK_DEBUG", "") == "1")
    if _dev_mode and not _is_debug and not _is_testing:
        raise RuntimeError(
            "DEV_MODE=true is set but FLASK_ENV is not 'development' and "
            "FLASK_DEBUG is not '1'. DEV_MODE allows unauthenticated paid "
            "report access — it must never be enabled in production. "
            "Either unset DEV_MODE or set FLASK_ENV=development."
        )

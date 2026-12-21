# Front Page + Pricing Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Store owners land on "Do they choose you — or your competitor?", pick Free / $49 single audit / $149 for 5 pages / $249 for 10 pages, and can pay without ever seeing the word "agency".

**Architecture:** All server code stays in `readiness/app.py` (the codebase's pattern). Single purchases get a new sqlite table `single_purchases` keyed by Stripe session id, filled by both the success redirect and the webhook. The paid stream gate stays cookie-only (`session[paid_verified_<scan_id>]`). If the buyer closed the tab, the owner starts the run from a new admin orders page. Bulk = the existing agency account system with new packs and store-owner wording.

**Tech Stack:** Flask, Jinja2, sqlite3, Stripe Checkout (inline `price_data`), pytest.

**Spec:** `docs/superpowers/specs/2026-12-15-front-page-pricing-design.md` (pricing decided 2026-12-20, design approved 2026-12-20).

## Global Constraints

- Prices: Free $0; single audit $49 (`4900` cents); 5 pages $149 (`14900`); 10 pages $249 (`24900`). Old packs `pack_10`/`pack_25`/`pack_100` stay in `_CREDIT_PACKS` but are hidden and not buyable.
- Each paid option includes one "were you named?" check, delivered by the owner by email **within 3 business days**. The app never sends email (Railway blocks SMTP).
- No Stripe Price objects: every checkout uses inline `price_data`. `STRIPE_PRICE_ID` becomes unused (remove from code and docs).
- No visible "agency"/"agencies" wording on pages a store owner sees (`/`, results, share, sample report, check pages, register/login/dashboard, nav, footer, llms.txt). `/agency/...` URLs, tables, `agency_*` names in code and white-label code paths stay.
- Check counts are never typed into templates: always `stats.check_counts.free` / `.paid` (CLAUDE.md rule 6).
- Retired claims stay out (`test_public_copy_has_no_retired_claims`); add `"For agencies"`, `"agency account"`, `"Agency login"` to that list.
- One payment → at most one full audit: reuse `_claim_paid_run` / `MAX_PAID_RUNS` / `final_scan_id`; add no second run guard.
- When `STRIPE_SECRET_KEY` is unset, paid buttons show "Coming soon" and are disabled. For the single audit, when `_browser_available()` is False, it shows "Temporarily unavailable". Never a link that leads to a 503.
- Test command: `cd readiness && TESTING=1 python -m pytest tests -q`.

## Review Focus

1. **Stranger with a public free-scan link** (`/r/<id>` is shareable) POSTs `/checkout/<id>` after someone already bought it → refused with a plain message. Never redirected to the paid report (that would leak it). Tested in Task 2.
2. **Buyer closes the tab after paying** → the webhook records the order, `/processing/<id>` and `/paid-scan-stream/<id>` still return 403 for anyone without the cookie, and the order appears on `/admin/orders` with a Start button. Tested in Tasks 2 and 3.
3. **Success redirect and webhook both arrive** (either order) → exactly one `single_purchases` row. Tested in Task 2.
4. **Single-buyer run fails** (fetch error / dead page) → the message must not say "Credit refunded" (there is no credit). It says to contact support. Tested in Task 4.
5. **Stripe unset or browser checks down** → front page and paywall show disabled "Coming soon" / "Temporarily unavailable". POST `/checkout/<id>` returns a 503 page, never a 500. A POST to `/agency/buy` with a hidden pack → 400. Tested in Tasks 1, 2 and 6.

---

### Task 1: New packs, hidden old packs

**Files:**
- Modify: `readiness/app.py` (`_CREDIT_PACKS` ~3396, `agency_buy_credits` ~3752, `agency_dashboard` ~3689)
- Modify: `readiness/templates/agency_dashboard.html` (iterate visible packs only)
- Test: `readiness/tests/test_agency_billing.py`

**Interfaces:**
- Produces: `_CREDIT_PACKS` entries `"pages_5": {"credits": 5, "price_cents": 14900, "label": "5 pages", "price_display": "$149", "visible": True}` and `"pages_10": {"credits": 10, "price_cents": 24900, "label": "10 pages", "price_display": "$249", "visible": True}`. Old entries get `"visible": False`. `_visible_packs() -> dict[str, dict]` (insertion order: pages_5, pages_10). `SINGLE_AUDIT = {"price_cents": 4900, "price_display": "$49"}`.

- [ ] **Step 1: Write failing tests**

```python
def test_visible_packs_are_the_new_prices():
    vp = appmod._visible_packs()
    assert list(vp) == ["pages_5", "pages_10"]
    assert (vp["pages_5"]["credits"], vp["pages_5"]["price_cents"]) == (5, 14900)
    assert (vp["pages_10"]["credits"], vp["pages_10"]["price_cents"]) == (10, 24900)
    assert appmod.SINGLE_AUDIT["price_cents"] == 4900

def test_hidden_pack_cannot_be_bought(store):  # logged-in client, DEV_MODE=true
    r = client.post("/agency/buy", data={"pack": "pack_25", "csrf_token": ...})
    assert r.status_code == 400

def test_old_pack_webhook_still_fulfils(store):  # existing _event(pack="pack_10") still adds 10 credits
```

- [ ] **Step 2:** Run `TESTING=1 python -m pytest tests/test_agency_billing.py -q` → the new tests fail.
- [ ] **Step 3:** Implement. `agency_buy_credits` rejects `not pack.get("visible")` with 400. The Stripe product name is `f"Agent-A {pack['label']} (full audits)"`. Pass `credit_packs=_visible_packs()` to the dashboard. The webhook and `_fulfill_credit_purchase` keep accepting every key in `_CREDIT_PACKS`.
- [ ] **Step 4:** Run the full test suite → PASS.
- [ ] **Step 5:** Commit `Pricing: 5 pages $149 and 10 pages $249; old packs hidden`.

### Task 2: Single $49 purchase, recorded server-side

**Files:**
- Modify: `readiness/app.py` (`_init_store`, `checkout` ~1344, `payment_success` ~1380, `stripe_webhook` ~3822, module docstring line ~20)
- Modify: `CLAUDE.md` (env var `STRIPE_PRICE_ID` → "unused since Dec 2026"; gotcha 3 → single purchases are recorded server-side and the owner can start them from `/admin/orders`)
- Create: `readiness/tests/test_single_purchase.py`

**Interfaces:**
- Consumes: `SINGLE_AUDIT` (Task 1).
- Produces: table `single_purchases (id INTEGER PK, scan_id TEXT NOT NULL, stripe_session_id TEXT UNIQUE NOT NULL, buyer_email TEXT, amount_cents INTEGER NOT NULL, paid_at REAL NOT NULL)`. `_record_single_purchase(scan_id: str, stripe_session_id: str, buyer_email: str | None, amount_cents: int) -> bool` (True = new row; `INSERT OR IGNORE`). `_single_purchase_for(scan_id: str) -> dict | None` (latest row as dict with the column names). `_single_unavailable_reason() -> str | None` returns `"coming_soon"` (no `STRIPE_SECRET_KEY` and not DEV_MODE), `"unavailable"` (browser down), or `None`.

- [ ] **Step 1: Write failing tests** (patch `stripe.checkout.Session.create` / `.retrieve` as `test_agency_billing.py` does; webhook events signed with the same helper)

```python
def test_checkout_uses_inline_price(...):      # Session.create called with line_items[0]["price_data"]["unit_amount"] == 4900,
                                               # metadata == {"scan_id": sid, "kind": "single"}; no "price" key
def test_checkout_refused_when_already_fulfilled(...):  # stub meta final_scan_id=F (F exists) -> 409, body contains no F
def test_checkout_refused_when_order_exists(...):       # a single_purchases row for sid -> 409, Session.create not called
def test_checkout_503_when_stripe_unset(...):           # no STRIPE_SECRET_KEY, DEV_MODE unset -> 503
def test_redirect_then_webhook_one_row(...):            # /payment-success then webhook, same cs id -> 1 row
def test_webhook_then_redirect_one_row(...):            # reverse order -> 1 row, redirect still sets paid_verified cookie
def test_webhook_alone_records_but_does_not_unlock(...): # row exists; /processing/sid and /paid-scan-stream/sid -> 403 for a fresh client
def test_webhook_ignores_unpaid_single(...):            # payment_status "unpaid" -> 0 rows
```

- [ ] **Step 2:** Run `tests/test_single_purchase.py` → FAIL.
- [ ] **Step 3:** Implement.
  - `checkout`: `_load_scan` 404 → refuse 409 if `meta.final_scan_id` or `_single_purchase_for(scan_id)` exists. The refusal is an `abort(409, description="A full audit was already bought for this scan. Run a new free scan, or email sergeigodev@gmail.com.")`. → 503 per `_single_unavailable_reason()` (DEV_MODE keeps its existing demo unlock) → `Session.create` with `price_data` (`currency "usd"`, `unit_amount SINGLE_AUDIT["price_cents"]`, `product_data.name "Agent-A full audit (1 page)"`), metadata `{"scan_id", "kind": "single"}`.
  - `payment_success`: after verification, call `_record_single_purchase(..., cs.amount_total or 4900)`.
  - `stripe_webhook`: new branch when `meta.get("kind") == "single" and meta.get("scan_id")` and paid → record. It must never touch cookies or start a run.
  - Remove `STRIPE_PRICE_ID` from the code.
- [ ] **Step 4:** Run the full test suite → PASS.
- [ ] **Step 5:** Commit `Single $49 audit: inline price, server-side order record, webhook`.

### Task 3: Admin orders page

**Files:**
- Modify: `readiness/app.py` (extract the admin auth from `admin_stats` ~2424 into a helper; add routes next to it)
- Test: `readiness/tests/test_single_purchase.py`

**Interfaces:**
- Consumes: `single_purchases`, `agency_purchases`, `agencies` tables; `_load_scan`.
- Produces: `_admin_ok() -> bool` (same token/session-hash logic; `admin_stats` uses it). `GET /admin/orders` (404 unless `_admin_ok()`; `Cache-Control: no-store`). It lists the 50 newest single orders: date, buyer email, target URL, status = "done" with a link to `/results/<final_scan_id>` / "not started" with a Start button / "attempted N" from `paid_runs`. It also lists the 50 newest pack purchases: date, account email, pack label, amount. `POST /admin/orders/<scan_id>/start` (CSRF-checked via `_csrf_ok()`, 404 unless `_admin_ok()` and an order exists) sets `session[f"paid_verified_{scan_id}"] = True` and redirects to `/processing/<scan_id>`.

- [ ] **Step 1: Write failing tests**: without admin → 404 for both routes. With admin: order email and target appear; a fulfilled order shows the `/results/<final>` link. Start on an unknown scan_id → 404. Start on an order → 302 to `/processing/<sid>`, and that client can then open `/processing/<sid>` (200).
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement with `render_template_string` like `_ADMIN_STATS_TEMPLATE`. Add a link to it from the stats page.
- [ ] **Step 4:** Run the full test suite → PASS.
- [ ] **Step 5:** Commit `Admin orders page: list paid orders, start a closed-tab audit`.

### Task 4: Paid-run messages and the "were you named?" note

**Files:**
- Modify: `readiness/app.py` (`paid_scan_stream` messages ~1575–1604)
- Modify: `readiness/templates/results.html` (paid branch), `readiness/templates/agency_dashboard.html`
- Test: `readiness/tests/test_paid_leaks.py`

**Interfaces:**
- Produces: in `paid_scan_stream`, error messages end with `" Credit refunded."` only when the stub has `agency_id`. Otherwise they end with `" Email sergeigodev@gmail.com and we'll run it again."`. The results paid branch shows, when `paid and not data.meta.agency_id and not agency_name`, exactly: `Your "were you named?" check — whether AI assistants name your store when shoppers ask — arrives by email within 3 business days.` The dashboard shows the same sentence under the packs.

- [ ] **Step 1: Write failing tests**: single-buyer stub + `fetchmod.fetch` raising → the stream text has no "refunded" but has "sergeigodev@gmail.com". An agency stub with the same error still has "Credit refunded." The paid single result page contains `within 3 business days`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement (one helper `_run_failed_suffix(stub_meta) -> str`).
- [ ] **Step 4:** Run the full test suite → PASS.
- [ ] **Step 5:** Commit `Paid runs: no refund wording for single buyers; were-you-named note`.

### Task 5: Accounts instead of agencies (wording + routing)

**Files:**
- Modify: `readiness/templates/_nav.html`, `_footer.html`, `agency_register.html`, `agency_login.html`, `agency_dashboard.html`, `check.html:59`, `sample_report.html:90,316`, `results.html:789` (share text)
- Modify: `readiness/app.py`: `/agency` → `redirect(url_for("index") + "#pricing", 302)`; drop `agency_landing` from `INDEXABLE_ENDPOINTS` and `SITEMAP_ENDPOINTS`; llms.txt line ~2195 → `- [Pricing]({base}/#pricing): free scan, $49 single audit, 5 and 10 page packs`
- Modify tests that treat `/agency` as a 200 page: `test_analytics.py`, `test_crawler_directives.py`, `test_security_hardening.py:246`, `test_seo_pages.py` (switch them to `/` or `/sample-report`; delete the `/agency`-only assertions at 33, 38, 64, 309), `test_category_card.py:105` (anchor on the new paywall text from Task 6)
- Test: `readiness/tests/test_seo_pages.py`

**Interfaces:**
- Produces: nav = "Log in" → `/agency/login` (as `class="nav-cta"`) and no "For agencies". Register field label "Your name or store name". Page titles "Create an account" / "Log in" / "Your account". The dashboard drops white-label marketing copy.

- [ ] **Step 1: Write failing tests**: extend the retired list with `"For agencies"`, `"agency account"`, `"Agency login"`, `"Built for agencies"`. Check paths `/`, `/sample-report`, `/checks`, `/agency/login`, `/agency/register`, `/llms.txt`, a free `/results/<id>`, `/r/<id>`. Assert `GET /agency` → 302 to `/#pricing`. Assert `/agency` is not in `/sitemap.xml`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement the wording and routing changes and fix the listed tests.
- [ ] **Step 4:** Run the full test suite → PASS. Also run `grep -rni "agenc" readiness/templates` and confirm every remaining hit is a code path (`agency_name`, `agency_id`, `url_for('agency_…')`, `/agency/…`), not visible text.
- [ ] **Step 5:** Commit `Store-owner accounts: hide agency wording, /agency redirects to pricing`.

### Task 6: Results paywall with the $49 button

**Files:**
- Modify: `readiness/templates/results.html` (~663–681), `readiness/app.py` `results()` (pass `single_state=_single_unavailable_reason()`, `single_price=SINGLE_AUDIT["price_display"]`)
- Test: `readiness/tests/test_single_purchase.py`

**Interfaces:**
- Consumes: `_single_unavailable_reason()` (Task 2), `_visible_packs()` (Task 1).
- Produces: paywall shows a POST form to `/checkout/<scan_id>` with button text `Full audit of this page — $49` (with `csrf_token` if `checkout` checks it; match the existing form pattern) when `single_state is None`. Otherwise a disabled button "Coming soon" / "Temporarily unavailable". Below it: `Need more pages? 5 pages $149 · 10 pages $249` linking `/#pricing`. Drop the "White-label reports" bullet.

- [ ] **Step 1: Write failing tests**: all three states render the right text. In the `None` state, the form's action is `/checkout/<sid>`. The disabled states contain no `/checkout/` form.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the full test suite → PASS.
- [ ] **Step 5:** Commit `Results paywall: $49 single audit button with coming-soon states`.

### Task 7: Front page redesign

**REQUIRED SUB-SKILL:** frontend-design:frontend-design (within the existing dark theme).

**Files:**
- Modify: `readiness/templates/index.html`, `readiness/app.py` `index()` and `_index_with_error()` (pass `packs=_visible_packs()`, `single=SINGLE_AUDIT`, `single_state=_single_unavailable_reason()`)
- Test: `readiness/tests/test_seo_pages.py`

**Interfaces:**
- Consumes: Tasks 1, 2, 6 names.
- Produces:
  - Hero `<h1>`: `Do they choose you — or your competitor?`. The supporting line is the builder's choice, within the copy rules. The URL form posts to `/scan` with the button "Free scan".
  - `<section id="pricing">` with four cards: Free ($0, `{{ stats.check_counts.free }}` structural checks), Single audit $49 (full audit of 1 product page + one "were you named?" check). There is no scan yet on the front page, so this card has no checkout form. It says "Run a free scan first, then upgrade from your results" and links to the hero form. 5 pages $149 and 10 pages $249 link to `/agency/register` (button "Create an account"). Paid cards say "were you named?" arrives "within 3 business days".
  - JSON-LD offers: `Free scan 0`, `Single audit 49`, `5 pages 149`, `10 pages 249`, with prices taken from the template variables.
  - Then the trimmed sections in this order: what the scan checks, lingerie study link, leaderboard, FAQ rewritten for store owners (remove the agency answers). Delete "Built for agencies" and the "Create an agency account" step.
- When `STRIPE_SECRET_KEY` is unset, the paid cards show "Coming soon" with no link.

- [ ] **Step 1: Write failing tests**: the `<h1>` text; `id="pricing"`; the JSON-LD offer prices parse to `{"0", "49", "149", "249"}`; with Stripe unset, the page contains "Coming soon" and no `/agency/register` link inside `#pricing`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement with the frontend-design skill.
- [ ] **Step 4:** Run the full test suite → PASS. Then run the app (`cd readiness && FLASK_ENV=development python app.py`) and screenshot `/` at 1280px and 390px wide with Playwright. Check that the hero and the four cards are readable and nothing overflows.
- [ ] **Step 5:** Commit `Front page: "Do they choose you?" hero and four pricing options`.

### Task 8: Ship gate

- [ ] Run the full test suite → PASS. Paste the summary line.
- [ ] Do a whole-branch review with a fresh reviewer (Review Focus items 1–5 explicitly).
- [ ] Ask the owner before deploying. Then run `scripts/deploy.sh` (staging first). On staging, check that `/` renders, `/agency` redirects, and `/admin/orders` 404s without a token. Do **not** make a live $49 payment without the owner's go-ahead.
- [ ] Ask the owner to check that the Stripe webhook endpoint already sends `checkout.session.completed` (it does for packs; single orders reuse it).

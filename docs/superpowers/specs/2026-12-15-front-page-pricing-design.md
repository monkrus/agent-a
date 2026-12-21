# Front page "you or your competitor?", three ways to buy, agencies off — design

Date: 2026-12-15 · Status: PAUSED by owner. Resume at "Open decision"
below, then get approval, then plan.

## Resume here (2026-12-15)

**Settled since the first draft** (owner-approved or builder calls stated
to the owner):

- **"Were you named?" for single and bulk orders.** It's manual:
  - Claude drafts 10 shopper questions per order and the owner approves them.
  - Lingerie stores reuse the study questions.
  - Promise: delivery by email "within 3 business days".
- **Stripe.** Single purchases use inline `price_data` (as the credit packs
  already do), so no Stripe Price is needed.
  - The `STRIPE_PRICE_ID` on Railway points to a price that doesn't exist
    in the live account ("No such price", checked 2026-12-15). It becomes
    unused.
- **A closed tab after payment** must never let a public scan link start a
  paid run.
  - A private admin list shows paid single orders. The owner can start the
    audit there and send the buyer the link. Stripe's payment email tells
    the owner an order came in.
- **One payment, one audit.** Reuse the existing `paid_runs` guard
  (`MAX_PAID_RUNS` = 3 retries on crash) and the `final_scan_id` replay.
  Don't add a second guard.
- **When the $49 option is off.** It shows "coming soon" when Stripe isn't
  configured, and "temporarily unavailable" when browser checks are down.
  Never a broken checkout.
- **Duplicate orders.** The Stripe checkout session id is the unique key, so
  the success page and the webhook can't create two orders.
- **"No agency wording"** covers visible text on store-owner pages only.
  `/agency/...` URLs and the white-label code paths stay.

**Pricing: DECIDED 2026-12-20 by the owner — Free + $49 + packs** (the table
below). The 25- and 100-scan packs are hidden but kept in code.

Proposal shown to the owner (accepted as-is):

| Option | Price | Includes |
|---|---|---|
| Free scan | $0 | 34 structural checks |
| Single audit | $49 | Full audit of 1 product page + one "were you named?" check |
| 5 pages | $149 ($29.80/page) | 5 full audits + one "were you named?" check |
| 10 pages | $249 ($24.90/page) | 10 full audits + one "were you named?" check |

- The alternative for the test is Free + $49 only, adding packs when someone
  asks.
- The 25- and 100-scan packs would be hidden while agencies are off, but kept
  in code.
- The inputs behind the proposal are estimates:
  - full audit ~$0.50–1.00 AI cost per page;
  - "named" check ~$5–9 per store, plus ~15–30 min of owner time while
    manual;
  - Agent Checker sells a single audit "from £19".
- A "page" is one product page URL. Store-level items (robots.txt,
  llms.txt, protocols, policies, "were you named") are the same across
  pages; price labels, variants, stock and Add to Cart differ per product.

## Intent

A store owner landing on Agent-A should feel the question at once: when an
AI assistant recommends a store to a shopper, **does it choose you or your
competitor?** Then they should see three clear ways to find out: free,
one paid scan, or many. Agencies are not the audience right now. Every word
is about the store owner.

This is the storefront for the demand test agreed on 2026-12-15: warm
lingerie follow-ups, the study post, and paid checks measured over 4 weeks.

## Decisions made with the owner

- Hero headline: **"Do they choose you — or your competitor?"** It should be
  flashy and catchy (large, high-contrast, the visual centre of the page).
- Three purchase options on the front page:
  - **Free scan:** today's 34 structural checks.
  - **Single paid scan, $49:** the full audit of one product page, plus the
    "were you named by AI?" result. That result is produced by hand for now
    with the study script and sent by email (not automated yet).
  - **Bulk:** 5 pages $149, 10 pages $249 (decided 2026-12-20; replaces
    the old $199/10, $399/25, $999/100 packs on the page).
- Agencies are disabled for now. The existing account system becomes plain
  **accounts** for bulk buyers (option 1). Agency marketing and wording are
  hidden. Code paths are kept so agencies can be switched back on later.

## Goals / non-goals / anti-goals

- **Goals:**
  - The front page answers "what is this, why should I care, what does it
    cost" in one screen.
  - A store owner can buy a single $49 audit without an account.
  - A bulk buyer can sign up, buy credits and scan, with no "agency" wording
    anywhere they see.
- **Non-goals:**
  - Automating the "were you named?" check.
  - ChatGPT or other assistants.
  - Shopify app.
  - Removing the agency code.
- **Anti-goals:**
  - Promising anything the product doesn't do. "Were you named" is
    described as delivered by email within a stated time, not as instant.
  - Charging someone without the audit running, or running it more than once
    per payment.
  - Claims without evidence: no "most stores fail", no ROI multiples (the
    retired-phrase test stays).

## Constraints

- Payments go through Stripe with inline `price_data` (no Stripe Price
  needed; `STRIPE_PRICE_ID` becomes unused). Without `STRIPE_SECRET_KEY`,
  the paid options say "coming soon" and are not clickable, never a broken
  checkout.
- Railway blocks outbound SMTP, so the app can't send email. Stripe receipts
  and Stripe's payment notifications to the owner are the only automatic
  emails. The "were you named" result is emailed by the owner by hand.
- The paid audit costs real API money. One payment must produce at most one
  full audit.
- Existing URLs under `/agency/...` keep working, because accounts and
  sessions already exist.

## Approaches considered

1. **Plain "accounts" reusing the agency system (chosen).** Labels and copy
   change; routes and tables stay. Smallest change, and reversible.
2. Bulk by request only ("contact us"). Rejected: slow for buyers, and
   demand can't be measured.
3. Keep "agency" accounts but don't advertise them. Rejected: store owners
   would be asked to register as an agency.

## Design

1. **Front page (`index.html`).**
   - Hero: the headline, one supporting line, and the URL box with
     **Free scan**.
   - Directly below: option cards (Free / Single $49 / 5 pages $149 /
     10 pages $249).
   - Then the existing proof sections, trimmed and reordered:
     - what the scan checks;
     - who AI recommends (the lingerie study, linked);
     - leaderboard;
     - FAQ, rewritten for store owners.
   - The "Built for agencies" section and agency FAQ answers are removed.
   - Design is done with the frontend-design skill and checked on desktop
     and mobile.
2. **Single $49 purchase.**
   - The free result paywall shows "Full audit of this page — $49" (button
     posts to the existing `/checkout/<scan_id>`) next to "Buy 10+ scans".
   - Payment is recorded **server-side**: a new `single_purchases` table
     (scan_id, stripe session id, buyer email, paid_at, full_scan_id).
   - It is filled by both `/payment-success` (after Stripe verification) and
     `/stripe/webhook` (`metadata.scan_id`).
   - The paid stream starts if the session cookie OR a recorded,
     not-yet-used purchase exists. It records `full_scan_id` when done, so a
     second run for the same payment is refused.
   - The result page tells the buyer that "were you named?" arrives by email
     within 3 business days (exact copy to be confirmed by the owner).
3. **Accounts instead of agencies.**
   - Nav: "For agencies" is removed and "Agency login" becomes "Log in".
   - `/agency` redirects to the front page's pricing section.
   - Register, login and dashboard text says "account"; the company/name
     field reads "Your name or store name".
   - White-label behaviour stays in code. The dashboard no longer advertises
     it.
   - The agency-campaign pages, sitemap entry and JSON-LD offers are updated
     to "Single audit $49", 5 pages $149 and 10 pages $249.
4. **Copy rules.** No agency wording on any page a store owner sees. The
   retired-claims test is extended with "For agencies" and "agency account".

## Left to the builder

- Exact visual style of the hero and cards, within the existing dark theme.
- Wording of the supporting line, the card details and the FAQ, within the
  copy rules.
- Whether `/account/...` aliases are added (nice to have; not required).

## Success test

The 4-week demand test: replies to the lingerie follow-ups, and paid
purchases (single or bulk).

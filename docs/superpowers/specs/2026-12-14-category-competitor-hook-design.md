# Category competitor hook (lingerie first): design

Date: 2026-12-14 · Status: approved by owner 2026-12-15

## Intent

A store owner's question is "Am I shoppable? If an AI agent can't use my
store, it sends the sale to a competitor. Show me concrete proof of where I
lose." The strongest proof is *AI recommending a competitor instead of you*,
backed by *our agent's evidence on your own page*.

The free scan stays structure-only (no AI cost per visitor). The "AI picked
your competitor" feeling comes from **category studies we run ourselves and
publish**. The free result shows the study for the store's category, and the
paid audit answers "was *I* named?" for the specific store.

## Decisions made with the owner

- Free tier: unchanged structural checks (option B). No per-visitor AI calls,
  so it can't be abused.
- Category studies are run by us and published as posts (blog, then LinkedIn
  and Medium).
- First category: **lingerie**. Its reader is lingerie store owners. Agencies
  come later, with 2–3 categories.
- Assistant: Claude only for now; ChatGPT and others later.
- Evidence rules (CLAUDE.md rules 5 and 6): answers are quoted word for word.
  Counts are computed from saved answers. No claim about *why* a brand wasn't
  named unless observed. No confidential prospect names.

## Goals / non-goals / anti-goals

- Goals: free result pages for lingerie stores show who AI recommends in
  lingerie; the paywall shows a real example of the paid check; each study is
  reproducible from saved raw answers.
- Non-goals (this round): self-serve per-store competitor check on the free
  tier; ChatGPT/Perplexity; Shopify app; automatic category studies for
  every vertical.
- Anti-goals: showing a dollar "loss" figure as if measured; implying a
  brand's page caused its absence when the page passed our checks; any
  per-visitor AI spend without a cap.

## Approaches considered

1. **Free per-store teaser after email + daily cap** (option C). It is the
   strongest first minute, but it costs real money per visitor and can be
   abused. The owner preferred not to.
2. **Free per-store teaser, no signup** (option A). Rejected for abuse risk.
3. **Chosen: category studies shown on free results, plus a paid per-store
   check** (option B + content). Zero cost per visitor, the content
   doubles as marketing, and the hook only works in categories we've studied.

## Design

1. **Study runner (internal, not part of the web app).** It runs N shopper
   questions × R runs per category with Claude + web search and saves every
   answer with its raw blocks and source URLs. It outputs a summary JSON:
   - for each question: answers, brands named, and how often;
   - which source domains were cited.

   Brand detection is a known-brand list plus manual review before
   publishing. Raw data stays in gitignored `clients/<category>-study/`.
2. **Published study data**, `readiness/studies/<category>.json`. This is
   public, summary-level data only:
   - questions;
   - per-brand mention counts (with the run count);
   - 2–3 quoted answer excerpts;
   - the date and the model;
   - a link to the blog post.
3. **Category detection for a scan.** Keyword match on the product page
   (title, JSON-LD category or breadcrumb: bra, bralette, lingerie, panty,
   brief, bodysuit, chemise, …), with the seed scan's `vertical` field used
   when present. The outreach tracker is gitignored and not available in
   production, so it can't be used.
4. **Free result page (`results.html`, and `share.html` for non-agency
   reports).** When a study matches, a card reads: "Who AI recommends for
   lingerie shoppers". It shows the top named brands with counts, then "Were
   you named? The full audit checks your store", plus a link to the post.
   Nothing changes when no study matches.
5. **Paywall example.** A real paid check, rendered as a static example page
   and linked from the paywall and the agency page. Which brand it shows is
   decided after the study.
6. **Blog post** from the lingerie study, in the format of the store-agent
   post.
7. **Paid audit addition (follow-up, separate design).** A per-store
   competitor check inside the full audit: the store's category questions
   answered, and whether the store was named. Not part of this round.

## Left to the builder

- The exact keyword list and matching threshold for lingerie detection.
- Card layout, matching the existing intel cards.
- How many brands to show (suggested: top 5 plus "and N more").

## Success test (owner's)

Within 4 weeks of publishing: replies from lingerie follow-ups clearly above
the original campaign's under-3%, and at least one paid check.

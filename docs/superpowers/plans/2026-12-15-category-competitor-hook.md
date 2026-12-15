# Category Competitor Hook (lingerie) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Free scan results for lingerie stores show who Claude recommends to
lingerie shoppers, based on our published study. A public example page and
a blog post present the same study.

**Architecture:**
- The raw study answers stay in gitignored `clients/lingerie-study/answers/`.
- A summary builder turns them into a public summary file,
  `readiness/studies/lingerie.json`, using a hand-reviewed brand list.
- At scan time, `categories.detect_category(page)` stores `meta.category`.
- At render time, results and share pages load the study for that category
  and include one card partial.

**Tech Stack:** Python 3.11+, Flask/Jinja, pytest (`cd readiness && TESTING=1 python -m pytest tests -q`).

**Spec:** `docs/superpowers/specs/2026-12-14-category-competitor-hook-design.md`

## Global Constraints

- **Counts.** Every number shown comes from `readiness/studies/lingerie.json`,
  which is built by code from saved answers (CLAUDE.md rule 6). The "out of"
  figure is always shown next to a count (e.g. "18 of 40 answers").
- **Quotes are verbatim** substrings of a saved answer. No claim about *why*
  a brand was or wasn't named (CLAUDE.md rule 5).
- **No confidential prospect names.** In the public repo and on the site,
  the example brand is anonymised.
- **Promise only what exists.** The paid audit does not check "was I named"
  yet (spec item 7 is a later design). So the card's CTA must not say it
  does. CTA copy: "Want to know if AI names your store? Get in touch", as
  a mailto link to the address already used in `results.html`, plus a link
  to the post. *This deviates from the spec's wording on purpose.*
- **White-label share pages** (`agency_name` set) never show the card.
- **Study metadata** shown with the card: model `claude-sonnet-5-5`, US
  location, run date, 10 questions × 4 runs = 40 answers, and that some
  answers used no web search.

## Review Focus

1. **Agency share pages.** The card must not appear (tested in Task 3).
2. **False category matches.** "Briefcase", "sports bra" on a sporting-goods
   page, and "brief" in prose must not tag a store as lingerie. Detection
   uses whole-word, product-field keywords (tested in Task 1).
3. **Missing or broken study file.** The page renders without the card and
   never errors (tested in Task 2).
4. **Old scans without `meta.category`.** Fall back to `meta.vertical`, then
   to URL keywords (tested in Task 1).
5. **The scanned store is itself a listed brand.** Its row is marked
   "(this store)", not presented as a competitor (tested in Task 3).

---

### Task 1: Category detection stored on scans

**Files:**
- Create: `readiness/categories.py`
- Modify: `readiness/app.py`. Add `"category"` to the payload `meta` in
  `run_scan` (~613), the free stream payload (~1117) and the paid stream
  `_paid_meta` (~1873).
- Test: `readiness/tests/test_categories.py`

**Interfaces:**
- Produces:
  - `detect_category(page: dict) -> str | None`. It looks at `page["title"]`,
    the product JSON-LD fields `name`/`category` (including arrays and
    `@graph`), and the breadcrumb names. Today it returns `"lingerie"` or
    `None`.
  - `category_for_scan(data: dict) -> str | None`. Order:
    1. `meta.category`;
    2. `meta.vertical` (when it is "lingerie");
    3. whole-word keywords in the `meta.target` URL path;
    4. otherwise `None`.

- [ ] **Step 1: Write failing tests** `test_detects_lingerie_from_title_and_jsonld`, `test_no_false_positives`, `test_category_for_old_scans`:
```python
assert detect_category({"title": "Lace Balconette Bra | Brand"}) == "lingerie"
assert detect_category({"title": "x", "jsonld": [{"@graph": [{"@type": "Product", "name": "Silk Bralette"}]}]}) == "lingerie"
assert detect_category({"title": "Leather Briefcase"}) is None
assert detect_category({"title": "Trail Running Sports Bra | OutdoorCo"}) is None   # sports bra excluded
assert category_for_scan({"meta": {"category": "lingerie"}}) == "lingerie"
assert category_for_scan({"meta": {"vertical": "lingerie", "target": "https://x.com/products/a"}}) == "lingerie"
assert category_for_scan({"meta": {"target": "https://x.com/products/lace-thong-black"}}) == "lingerie"
assert category_for_scan({"meta": {"target": "https://x.com/products/desk"}}) is None
```
- [ ] **Step 2:** Run `cd readiness && TESTING=1 python -m pytest tests/test_categories.py -q`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement `readiness/categories.py`.**
  - Keyword set: `bra, bras, bralette, lingerie, panty, panties, thong, bodysuit, chemise, babydoll, corset, garter, negligee, knickers, balconette, plunge bra`.
  - Matching is whole-word and case-insensitive. Reject when "sports bra" is the only hit.
  - Then add `"category": categories.detect_category(page)` to the three payload metas.
- [ ] **Step 4:** Run the new tests plus the full suite. Expected: all pass.
- [ ] **Step 5: Commit:** `git commit -m "Detect product category (lingerie) and store it on scans"`

### Task 2: Study summary builder + published lingerie summary

**Files:**
- Create: `readiness/studies.py` (loading and building)
- Create: `readiness/studies/lingerie.json` (generated, committed)
- Create, gitignored (not committed): `clients/lingerie-study/brands.json`,
  the reviewed brand list `[{"name": ..., "aliases": [...], "domain": ...|null}]`
- Test: `readiness/tests/test_studies.py`

**Interfaces:**
- Produces:
  - `build_summary(answers_dir: Path, brands: list[dict], category: str, post_url: str) -> dict`
  - `load_study(category: str) -> dict | None`. Reads
    `readiness/studies/<category>.json`. Returns None if the file is
    missing, has invalid JSON, or lacks `brands`.
  - Summary schema:
    `{"category", "model", "location", "run_date", "questions": [str], "answers_total": int, "answers_without_search": int, "brands": [{"name", "domain", "mentions": int}], "quotes": [{"brand", "question", "text"}], "post_url"}`
    - `brands` is sorted by mentions, descending.
    - A brand counts once per answer, matched by whole word on `name` or
      `aliases`.
    - `quotes` is filled by hand after the build: 2–3 verbatim excerpts.

- [ ] **Step 1: Write failing tests:**
  - `test_counts_once_per_answer_whole_word`. Two fake answers where answer
    one mentions "Natori" twice. Assert `mentions == 1` per answer, and that
    "Skin" does not match "sensitive skin" when the alias list is just
    `["Skin"]`. This is why ambiguous brands need distinct aliases; the
    builder must use case-sensitive matching for single-word aliases.
  - `test_counts_answers_without_search`. Uses `usage_total.web_search_requests == 0`.
  - `test_load_study_missing_or_corrupt_returns_none`. Uses a tmp path and
    monkeypatch of `studies.STUDIES_DIR`.
  - `test_quotes_are_verbatim`. Loads the committed `lingerie.json` and the
    answers dir if present (skip when the answers dir is absent, as in CI),
    and asserts every quote text is a substring of some answer.
- [ ] **Step 2:** Run `TESTING=1 python -m pytest tests/test_studies.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement `readiness/studies.py`** (`STUDIES_DIR = Path(__file__).parent / "studies"`).
- [ ] **Step 4: Write `clients/lingerie-study/brands.json`** by reading the
  answers.
  - Include every lingerie brand named at least once: the campaign brands
    plus others such as La Perla, Agent Provocateur and Wacoal.
  - Exclude "Skin" unless an unambiguous alias exists. Generate the summary
    with `post_url="/blog/ai-lingerie-recommendations"`.
  - Add 2–3 verbatim quotes, then review the top 15 counts by reading the
    answers. Record the review in the commit message.
- [ ] **Step 5:** Run the full suite. Expected: PASS.
- [ ] **Step 6: Commit:** `git commit -m "Lingerie study summary (10 questions x 4 runs, reviewed brand counts)"`

### Task 3: Category card on free results and share pages

**Files:**
- Create: `readiness/templates/partials/category_card.html`
- Modify:
  - `readiness/app.py`, in `results()` and `share()`: pass
    `study=studies.load_study(categories.category_for_scan(data) or "")`
    and `store_domain`.
  - `readiness/templates/results.html`: include the card after the
    Agent-Intelligence block (~line 176), only when `study` is set.
  - `readiness/templates/share.html`: include it after the scores card,
    only when `study` is set and `agency_name` is not.
- Test: `readiness/tests/test_category_card.py`

**Interfaces:**
- Consumes: `category_for_scan` (Task 1), `load_study` (Task 2).
- Produces: the partial expects `study` and `store_domain` in its context.

- [ ] **Step 1: Write failing tests.** Each uses the `client` fixture pattern from `tests/test_seo_pages.py` with a scan JSON in tmp:
  - `test_card_shows_for_lingerie_free_scan`. Asserts "Who AI recommends for lingerie shoppers" and "of 40 answers" are present, plus the post link `/blog/ai-lingerie-recommendations`.
  - `test_no_card_for_other_category`. A desk product page; the heading must be absent.
  - `test_no_card_on_white_label_share`. `meta.agency_name` set; the heading must be absent.
  - `test_store_marked_when_listed`. The scanned domain equals a study brand's domain, so "(this store)" appears in that row.
  - `test_cta_makes_no_false_promise`. Assert "The full audit checks" is absent and "Get in touch" is present.
- [ ] **Step 2:** Run `TESTING=1 python -m pytest tests/test_category_card.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement the partial.**
  - It matches the existing `intel-section` style.
  - It shows the top 5 brands as "Name: N of M answers", then "and K more brands named".
  - Footer line: "Claude (`model`), US, `run_date`. Some answers used no web search." The model and date come from the JSON.
  - CTA as given in Global Constraints.
- [ ] **Step 4:** Run the full suite, then render one lingerie free scan locally and look at it on desktop and at mobile width (390px). Expected: tests pass, and the card wraps without overflow.
- [ ] **Step 5: Commit:** `git commit -m "Show lingerie study card on free results and share pages"`

### Task 4: Public example page + blog post

**Files:**
- Create:
  - `readiness/templates/example_competitor_check.html`, route `/example/competitor-check`;
  - `readiness/templates/blog_lingerie_study.html`, route `/blog/ai-lingerie-recommendations`.
- Modify:
  - `readiness/app.py`: add both routes, a `BLOG_POSTS` entry, and both
    URLs in the sitemap list.
  - `readiness/templates/results.html`: the paywall gets a link to the
    example page.
  - `readiness/templates/agency_landing.html`: add the same link.
- Test: `readiness/tests/test_seo_pages.py` (extend)

**Interfaces:**
- Consumes: `load_study("lingerie")` (Task 2). Both pages render their
  numbers from it. No hard-coded counts.

- [ ] **Step 1: Write failing tests:**
  - `test_example_and_post_render_counts_from_study`. Monkeypatch
    `studies.load_study` to a fake study with a distinctive count (e.g. 37).
    Assert both pages contain "37 of" and return 200.
  - `test_post_listed_and_in_sitemap`.
  - `test_example_is_anonymised`. The page source must contain no brand name
    from the gitignored campaign tracker list used for the example. Pick a
    never-named campaign brand and render it as "a US lingerie label".
- [ ] **Step 2:** Run the tests. Expected: FAIL.
- [ ] **Step 3: Implement both pages.**
  - **The post** covers:
    - the method: 10 questions, 4 runs, the model, location and date;
    - the top named brands table;
    - 2–3 verbatim quotes;
    - "answers used no web search" stated with its count;
    - a "What we can't tell you" section on why brands were or weren't
      named;
    - a CTA to the free preview.
  - **The example page** shows one anonymised never-named brand:
    - the questions, and "named in 0 of 40";
    - who was named instead (from the study);
    - one verbatim answer.
- [ ] **Step 4:** Run the full suite. Then run `python validate_report.py`
  if it applies to HTML posts; if it doesn't, run a script that asserts
  every number in the post appears in `lingerie.json`. Expected: pass.
- [ ] **Step 5: Owner review gate.** Show the rendered post and example to
  the owner before deploy. Publishing waits for their OK.
- [ ] **Step 6: Commit:** `git commit -m "Lingerie study post and example competitor check page"`

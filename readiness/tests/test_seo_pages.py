"""Marketing pages: check counts come from the YAML, structured data is valid,
social tags present, homepage links to /agency."""
import json
import pathlib
import re
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import app as appmod  # noqa: E402


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(appmod, "SCANS_DIR", tmp_path)
    monkeypatch.setattr(appmod, "_STORE_PATH", tmp_path / "store.db")
    appmod._init_store()
    appmod.app.config["TESTING"] = True
    return appmod.app.test_client()


def _html(client, path):
    resp = client.get(path)
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


def test_check_counts_follow_yaml(client, monkeypatch):
    monkeypatch.setattr(appmod, "_check_counts", lambda: {"free": 7, "paid": 9, "total": 9})
    home = _html(client, "/")
    assert "9-check audit" in home and "Structural analysis (7 checks)" in home
    sample = _html(client, "/sample-report")
    assert "7 structural checks also included" in sample and "+ 4 more structural checks" in sample


@pytest.mark.parametrize("path,ld_type", [("/", "SoftwareApplication")])
def test_json_ld_valid(client, path, ld_type):
    blocks = re.findall(r'<script type="application/ld\+json">(.*?)</script>', _html(client, path), re.S)
    assert len(blocks) == 1
    data = json.loads(blocks[0])
    assert data["@type"] == ld_type
    assert data["url"] == f"http://localhost{path}"
    assert {o["price"] for o in data["offers"]} == {"0", "49", "149", "249"}


@pytest.mark.parametrize("path", ["/", "/agent-traffic"])
def test_social_tags(client, path):
    html = _html(client, path)
    assert f'<meta property="og:url" content="http://localhost{path}">' in html
    assert '<meta name="twitter:card" content="summary_large_image">' in html
    assert re.search(r'<meta property="og:image" content="http://localhost/static/og-default\.png\?v=[0-9a-f]{10}">', html)


@pytest.mark.parametrize("path", ["/leaderboard", "/agent-traffic"])
def test_meta_description_and_brand(client, path):
    html = _html(client, path)
    assert re.search(r'<meta name="description" content="[^"]{40,}">', html)
    assert re.search(r"<title>[^<]*Agent-A</title>", html)


def test_og_image_and_favicon_served(client):
    png = client.get("/static/og-default.png")
    assert png.status_code == 200 and png.mimetype == "image/png"
    from PIL import Image
    import io
    assert Image.open(io.BytesIO(png.data)).size == (1200, 630)
    ico = client.get("/favicon.ico")
    assert ico.status_code == 301 and "/static/favicon.svg" in ico.headers["Location"]
    assert 'rel="icon"' in _html(client, "/")


def test_static_urls_versioned_and_cached(client):
    html = _html(client, "/")
    assert re.search(r'/static/style\.css\?v=[0-9a-f]{10}"', html)
    resp = client.get("/static/style.css")
    assert "max-age=31536000" in resp.headers.get("Cache-Control", "")


def test_unknown_leaderboard_vertical_404(client):
    assert client.get("/leaderboard/zzz-not-a-vertical").status_code == 404
    assert client.get("/leaderboard").status_code == 200


@pytest.mark.parametrize("path", ["/", "/sample-report", "/leaderboard", "/agent-traffic"])
def test_shared_footer_links(client, path):
    html = _html(client, path)
    footer = html[html.rindex("<footer>"):]
    for href in ('href="/"', 'href="/#pricing"', 'href="/sample-report"', 'href="/leaderboard"', 'href="/agent-traffic"'):
        assert href in footer, (path, href)


def test_login_and_register_have_h1(client):
    assert "<h1" in _html(client, "/account/login")
    assert "<h1" in _html(client, "/account/register")


def test_leaderboard_rows_server_rendered(client, monkeypatch):
    scan = {"scan_id": "abcdefabcdef", "readiness_score": 72, "results": [],
            "meta": {"target": "https://shop.example/products/x", "vertical": "apparel"}}
    import leaderboard as lb
    monkeypatch.setattr(lb, "load_all_scans", lambda keep=None: [scan])
    monkeypatch.setitem(appmod._leaderboard_cache, "ts", 0)
    html = _html(client, "/leaderboard")
    body = html[html.index('<tbody id="lb-body">'):html.index("</tbody>")]
    assert '<a href="/r/abcdefabcdef">shop.example</a>' in body
    assert client.get("/leaderboard/apparel").status_code == 200


def test_trace_screenshots_served_as_files(client, tmp_path):
    import base64
    jpeg = b"\xff\xd8\xff\xe0fake-jpeg-bytes"
    scan = {"scan_id": "fedcbafedcba", "readiness_score": 50,
            "meta": {"target": "https://shop.example/p", "n": 1, "timestamp": "2026-12-12T00:00:00Z"},
            "results": [{"id": "RDY-017", "type": "browser", "category": "agent-cart", "verdict": "FAIL",
                         "browser_result": {"steps": [
                             {"step": 1, "action": "click", "reason": "open cart",
                              "screenshot": base64.b64encode(jpeg).decode()},
                             {"step": 2, "action": "fail"}]}}]}
    (tmp_path / "fedcbafedcba.json").write_text(json.dumps(scan))
    html = _html(client, "/r/fedcbafedcba/trace")
    assert "data:image/jpeg;base64" not in html
    assert 'src="/r/fedcbafedcba/shot/RDY-017/0.jpg"' in html
    assert 'alt="Step 1: click, open cart"' in html
    resp = client.get("/r/fedcbafedcba/shot/RDY-017/0.jpg")
    assert resp.status_code == 200 and resp.mimetype == "image/jpeg" and resp.data == jpeg
    for bad in ("/r/fedcbafedcba/shot/RDY-017/1.jpg", "/r/fedcbafedcba/shot/RDY-017/5.jpg",
                "/r/fedcbafedcba/shot/RDY-999/0.jpg", "/r/000000000000/shot/RDY-017/0.jpg"):
        assert client.get(bad).status_code == 404, bad


def test_checks_index_lists_every_check(client):
    import yaml
    checks = yaml.safe_load(appmod.CHECKS_PATH.read_text(encoding="utf-8"))["checks"]
    html = _html(client, "/checks")
    for c in checks:
        assert f'href="/checks/{c["id"].lower()}"' in html, c["id"]
    assert f"All {len(checks)} AI shopping agent readiness checks" in html
    assert "noindex" not in client.get("/checks").headers.get("X-Robots-Tag", "")


def test_check_page_content_comes_from_yaml(client):
    import yaml
    checks = {c["id"]: c for c in yaml.safe_load(appmod.CHECKS_PATH.read_text(encoding="utf-8"))["checks"]}
    c = checks["RDY-049"]
    resp = client.get("/checks/rdy-049")
    assert resp.status_code == 200 and "noindex" not in resp.headers.get("X-Robots-Tag", "")
    html = resp.get_data(as_text=True)
    from markupsafe import escape
    for field in ("title", "expect", "fail_if", "fix"):
        assert str(escape(c[field])) in html, field
    assert '<link rel="canonical" href="http://localhost/checks/rdy-049">' in html


def test_check_page_redirects_and_404s(client):
    resp = client.get("/checks/RDY-049")
    assert resp.status_code == 301 and resp.headers["Location"].endswith("/checks/rdy-049")
    assert client.get("/checks/rdy-999").status_code == 404
    assert client.get("/checks/not-a-check").status_code == 404


@pytest.mark.parametrize("path", ["/how-it-compares", "/blog", "/blog/ask-the-store-agent"])
def test_content_pages_indexable(client, path):
    resp = client.get(path)
    assert resp.status_code == 200
    assert "noindex" not in resp.headers.get("X-Robots-Tag", "")
    assert f'<link rel="canonical" href="http://localhost{path}">' in resp.get_data(as_text=True)


def test_how_it_compares_numbers_from_code_and_no_competitor_names(client, monkeypatch):
    monkeypatch.setenv("PAID_SCAN_N", "7")
    html = _html(client, "/how-it-compares")
    counts = appmod._check_counts()
    assert f"the free scan runs up to {counts['free']} checks" in html
    assert "reads the page 7 times per check" in html
    for name in ("Shopify's scanner", "Ottom", "ARC", "Paz", "Webscale", "AgentStoreScore",
                 "AI Commerce Audit", "Findwise", "Craftshift"):
        assert name not in html, name


def test_blog_post_structured_data_and_links(client):
    html = _html(client, "/blog/ask-the-store-agent")
    data = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', html, re.S).group(1))
    assert data["@type"] == "BlogPosting" and data["url"] == "http://localhost/blog/ask-the-store-agent"
    assert 'href="/checks/rdy-049"' in html
    # anonymized: no store names
    for name in ("Rothy", "SKIMS", "Cozey"):
        assert name not in html, name
    assert 'href="/blog/ask-the-store-agent"' in _html(client, "/blog")


def test_public_copy_has_no_retired_claims(client):
    """Claims removed in the Dec 2026 copy audit must not come back."""
    retired = ["Most stores fail", "60x", "60&ndash;150x", "393%", "Most popular",
               "It tries to buy", "for every failure", "32 agent-readiness",
               "other 38 checks", "57 out of 100", "Typical engagement"]
    for path in ("/", "/agent-traffic", "/leaderboard", "/sample-report", "/how-it-compares"):
        html = _html(client, path)
        for phrase in retired:
            assert phrase not in html, (path, phrase)


def test_homepage_stats_match_leaderboard_population(client, tmp_path, monkeypatch):
    import leaderboard as lb
    monkeypatch.setattr(lb, "SCANS_DIR", tmp_path)
    def w(name, target, passes, fail_sev=None, **meta):
        res = [{"id": "RDY-001", "verdict": "PASS" if passes else "FAIL", "severity_if_fail": "critical"}]
        if fail_sev:
            res.append({"id": "RDY-099", "verdict": "FAIL", "severity_if_fail": fail_sev})
        (tmp_path / f"{name}.json").write_text(json.dumps({"scan_id": name, "readiness_score": 50,
            "results": res, "meta": {"target": target, "timestamp": "2026-12-01", **meta}}))
    w("a", "https://a.example/products/x", True)                      # listed, passing
    w("b", "https://b.example/products/x", True, fail_sev="high")     # listed, failing
    w("c", "https://c.example/collections/all", True)                 # collection: not counted
    w("d", "https://d.example/products/x", False)                     # blocked/unreadable: not counted
    w("e", "https://e.example/products/x", True, paid=True)           # private: not counted
    stats = appmod._scan_stats()
    assert stats["total_brands"] == 2 and stats["failing_pct"] == 50


def _free_scan(tmp_path, scan_id="aaaabbbbcccc"):
    scan = {"scan_id": scan_id, "readiness_score": 70,
            "meta": {"target": "https://shop.example/products/x", "n": 5, "tier": "free",
                     "shopper": "mock", "timestamp": "2026-12-13T00:00:00"},
            "results": [
                {"id": "RDY-005", "type": "static", "title": "Your store has instructions for AI agents",
                 "verdict": "UNKNOWN", "severity_if_fail": "critical", "weight": 5, "category": "agent-access"},
                {"id": "RDY-047", "type": "static", "title": "Product images have text descriptions AI can read",
                 "verdict": "FAIL", "severity_if_fail": "medium", "weight": 1, "category": "structured-data"}]}
    (tmp_path / f"{scan_id}.json").write_text(json.dumps(scan))
    return scan_id


def test_free_share_page_does_not_claim_ai_ran(client, tmp_path):
    html = _html(client, f"/r/{_free_scan(tmp_path)}")
    assert "AI shopper runs" not in html and "AI shopper visits" not in html
    assert "No AI shopper or browser agent ran" in html
    assert "Free preview: shop.example" in html
    # UNKNOWN is "not tested", never presented as a failure
    body = html[html.index("What Went Wrong"):]
    assert "Your store has instructions for AI agents" not in body
    assert "Product images have text descriptions" in body
    assert "agents can't find this data either" not in html


def test_branded_404_with_nav(client):
    resp = client.get("/no-such-page")
    assert resp.status_code == 404
    html = resp.get_data(as_text=True)
    assert "Page not found" in html and 'class="top-nav"' in html
    assert client.get("/api/no-such").get_json() == {"error": "not found"}


def test_public_pages_share_one_nav(client):
    for path in ("/", "/leaderboard", "/agent-traffic", "/sample-report",
                 "/checks", "/how-it-compares", "/blog"):
        html = _html(client, path)
        assert html.count('class="top-nav"') == 1, path
        assert 'href="/checks"' in html and 'href="/blog"' in html, path


_FAKE_STUDY = {
    "category": "lingerie", "model": "claude-sonnet-5-5", "location": "US", "run_date": "2026-12-15",
    "questions": ["Q one?", "Q two?"], "answers_total": 40, "answers_without_search": 11,
    "brands": [{"name": "Brand Alpha", "domain": None, "mentions": 37},
               {"name": "Brand Beta", "domain": None, "mentions": 12}],
    "quotes": [{"brand": "Brand Alpha", "question": "Q one?", "text": "Brand Alpha is lovely."}],
    "example": {"label": "a US lingerie label", "mentions": 0, "question": "Q one?",
                "answer_excerpt": "Top picks: Brand Alpha and Brand Beta."},
    "post_url": "/blog/ai-lingerie-recommendations"}


def test_example_and_post_render_counts_from_study(client, monkeypatch):
    import studies
    monkeypatch.setattr(studies, "load_study", lambda c: _FAKE_STUDY if c == "lingerie" else None)
    for path in ("/blog/ai-lingerie-recommendations", "/example/competitor-check"):
        html = _html(client, path)
        assert "37 of 40" in html, path
        assert "Brand Alpha" in html, path
    ex = _html(client, "/example/competitor-check")
    assert "0 of 40" in ex and "a US lingerie label" in ex
    post = _html(client, "/blog/ai-lingerie-recommendations")
    assert "11 of 40" in post and "Brand Alpha is lovely." in post
    assert "What we can't tell you" in post


def test_post_listed_and_in_sitemap(client):
    assert "/blog/ai-lingerie-recommendations" in _html(client, "/blog")
    sm = client.get("/sitemap.xml").get_data(as_text=True)
    assert "/blog/ai-lingerie-recommendations" in sm and "/example/competitor-check" in sm


def test_example_is_anonymised(client):
    """No never-named campaign brand may appear on the public example page."""
    import csv
    tracker = pathlib.Path(__file__).resolve().parents[2] / "outreach" / "lingerie-campaign" / "tracker.csv"
    if not tracker.exists():
        pytest.skip("campaign tracker is local-only")
    import studies
    named = {b["name"] for b in (studies.load_study("lingerie") or {}).get("brands", [])}
    html = _html(client, "/example/competitor-check")
    study_dir = tracker.parents[2] / "clients" / "lingerie-study"
    counted = {x["name"] for x in json.loads((study_dir / "brands.json").read_text(encoding="utf-8"))}
    example_brand = json.loads((study_dir / "example.json").read_text(encoding="utf-8"))["brand"]
    assert example_brand not in html
    for row in csv.DictReader(open(tracker, encoding="utf-8")):
        b = row["brand"]
        # Never-named campaign brands that the study counts must not appear.
        if (row.get("vertical") or "").lower().startswith("linger") and b in counted and b not in named:
            assert b not in html, b


def test_study_quotes_render_without_markdown_marks(client, monkeypatch):
    import studies
    fake = dict(_FAKE_STUDY, quotes=[{"brand": "Brand Alpha", "question": "Q one?",
                                      "text": "- **Brand Alpha** (Italy) is great."}],
                example=dict(_FAKE_STUDY["example"], answer_excerpt="## Picks\n- **Brand Alpha**: nice."))
    monkeypatch.setattr(studies, "load_study", lambda c: fake)
    post = _html(client, "/blog/ai-lingerie-recommendations")
    assert "Brand Alpha (Italy) is great." in post and "**" not in post
    ex = _html(client, "/example/competitor-check")
    assert "Picks" in ex and "Brand Alpha: nice." in ex and "**" not in ex and "## " not in ex


def test_post_wording_and_listing_are_data_driven(client):
    post = _html(client, "/blog/ai-lingerie-recommendations")
    assert "drew on pages found by search" not in post
    assert "brands we tracked" in post
    import app as _a
    assert not any(ch.isdigit() for ch in [p for p in _a.BLOG_POSTS if p["endpoint"] == "blog_lingerie_study"][0]["title"])


# ---- store-owner accounts: no agency wording (Dec 2026) ----------------------

AGENCY_PHRASES = ("For agencies", "agency account", "Agency account", "Agency login",
                  "Agency Login", "Built for agencies", "Agency name")


def _owner_free_scan(tmp_path, scan_id="cdcdcdcdcdcd"):
    scan = {"scan_id": scan_id, "readiness_score": 60, "headline": "h",
            "meta": {"target": "https://shop.example/products/x", "n": 0, "tier": "free",
                     "timestamp": "2026-12-20T00:00:00"},
            "results": []}
    (tmp_path / f"{scan_id}.json").write_text(json.dumps(scan))
    return scan_id


def test_store_owner_pages_have_no_agency_wording(client, tmp_path):
    sid = _owner_free_scan(tmp_path)
    paths = ["/", "/sample-report", "/checks", "/leaderboard", "/how-it-compares", "/blog",
             "/agent-traffic", "/account/login", "/account/register", "/llms.txt",
             f"/results/{sid}", f"/r/{sid}"]
    paths.append("/checks/" + appmod._public_checks()[-1]["slug"])
    for path in paths:
        html = _html(client, path)
        for phrase in AGENCY_PHRASES:
            assert phrase not in html, (path, phrase)


def test_agency_page_redirects_to_pricing(client):
    r = client.get("/agency")
    assert r.status_code == 302
    assert r.headers["Location"].endswith("/#pricing")


def test_sitemap_has_no_agency_page(client):
    sm = client.get("/sitemap.xml").get_data(as_text=True)
    assert "/agency<" not in sm and "/account/" not in sm


def test_nav_has_log_in(client):
    html = _html(client, "/leaderboard")
    assert '<a href="/account/login" class="nav-cta">Log in</a>' in html
    assert 'href="/#pricing"' in html


def test_register_asks_for_name_or_store(client):
    html = _html(client, "/account/register")
    assert "Your name or store name" in html and "Create an account" in html


# ---- front page (Dec 2026) ----------------------------------------------------

def _pricing(html):
    i = html.index('id="pricing"')
    return html[i:html.index("</section>", i)]


def test_front_page_hero(client):
    html = _html(client, "/")
    h1 = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.S).group(1)
    assert " ".join(re.sub(r"<[^>]+>", "", h1).split()) == "Do they choose you &mdash; or your competitor?"
    assert '<button type="submit" id="scan-btn">Free scan</button>' in html


def test_front_page_pricing_cards(client, monkeypatch):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_x")
    monkeypatch.setattr(appmod, "_browser_available", lambda: True)
    pricing = _pricing(_html(client, "/"))
    for text in ("$0", "$49", "$149", "$249", "within 3 business days"):
        assert text in pricing, text
    assert 'href="/account/register"' in pricing
    assert "Coming soon" not in pricing


def test_front_page_pricing_coming_soon_without_stripe(client, monkeypatch):
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    monkeypatch.delenv("DEV_MODE", raising=False)
    pricing = _pricing(_html(client, "/"))
    assert "Coming soon" in pricing
    assert "/account/register" not in pricing


def test_front_page_links_study(client):
    assert 'href="/blog/ai-lingerie-recommendations"' in _html(client, "/")


def test_hero_makes_no_all_assistants_claim(client):
    html = _html(client, "/")
    assert "AI assistants answer" not in html


def test_reports_always_show_agent_a_branding(client, tmp_path):
    """White-label is gone: even scans made under an agency name show Agent-A."""
    scan = {"scan_id": "abababababab", "readiness_score": 70, "headline": "h",
            "meta": {"target": "https://shop.example/products/x", "n": 10, "tier": "paid",
                     "paid": True, "agency_id": 7, "agency_name": "Acme Digital",
                     "shopper": "anthropic", "timestamp": "2026-12-13T00:00:00"},
            "results": []}
    (tmp_path / "abababababab.json").write_text(json.dumps(scan))
    for path in ("/r/abababababab", "/r/abababababab/trace", "/results/abababababab"):
        html = _html(client, path)
        assert "Acme Digital" not in html and "Report by" not in html, path
    share = _html(client, "/r/abababababab")
    assert 'class="footer-links"' in share
    assert "Run a free scan" in share


def test_no_agency_anywhere_on_public_pages(client, tmp_path):
    sid = _owner_free_scan(tmp_path)
    for path in ("/", "/sample-report", "/checks", "/leaderboard", "/how-it-compares",
                 "/blog", "/agent-traffic", "/account/login", "/account/register",
                 "/llms.txt", f"/results/{sid}", f"/r/{sid}"):
        assert "agenc" not in _html(client, path).lower(), path


def test_account_urls(client):
    assert client.get("/account/login").status_code == 200
    assert client.get("/account/register").status_code == 200
    r = client.get("/agency/login")
    assert r.status_code == 308 and r.headers["Location"].endswith("/account/login")
    r = client.get("/agency/payment-success?session_id=cs_1")
    assert r.status_code == 308 and r.headers["Location"].endswith("/account/payment-success?session_id=cs_1")
    r = client.post("/agency/buy", data={"pack": "pages_5"})
    assert r.status_code == 308 and r.headers["Location"].endswith("/account/buy")


def test_agency_landing_template_removed():
    assert not (pathlib.Path(appmod.__file__).parent / "templates" / "agency_landing.html").exists()

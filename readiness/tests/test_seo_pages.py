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
    assert "9 checks, 6 categories" in _html(client, "/agency")
    sample = _html(client, "/sample-report")
    assert "7 structural checks also included" in sample and "+ 4 more structural checks" in sample


@pytest.mark.parametrize("path,ld_type", [("/", "SoftwareApplication"), ("/agency", "Service")])
def test_json_ld_valid(client, path, ld_type):
    blocks = re.findall(r'<script type="application/ld\+json">(.*?)</script>', _html(client, path), re.S)
    assert len(blocks) == 1
    data = json.loads(blocks[0])
    assert data["@type"] == ld_type
    assert data["url"] == f"http://localhost{path}"
    assert {o["price"] for o in data["offers"]} >= {"199", "399", "999"}


@pytest.mark.parametrize("path", ["/", "/agency", "/agent-traffic"])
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


def test_homepage_links_agency_page(client):
    assert 'href="/agency"' in _html(client, "/")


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


@pytest.mark.parametrize("path", ["/", "/agency", "/sample-report", "/leaderboard", "/agent-traffic"])
def test_shared_footer_links(client, path):
    html = _html(client, path)
    footer = html[html.rindex("<footer>"):]
    for href in ('href="/"', 'href="/agency"', 'href="/sample-report"', 'href="/leaderboard"', 'href="/agent-traffic"'):
        assert href in footer, (path, href)


def test_login_and_register_have_h1(client):
    assert "<h1" in _html(client, "/agency/login")
    assert "<h1" in _html(client, "/agency/register")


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
    for path in ("/", "/agency", "/agent-traffic", "/leaderboard", "/sample-report", "/how-it-compares"):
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
    for path in ("/", "/agency", "/leaderboard", "/agent-traffic", "/sample-report",
                 "/checks", "/how-it-compares", "/blog"):
        html = _html(client, path)
        assert html.count('class="top-nav"') == 1, path
        assert 'href="/checks"' in html and 'href="/blog"' in html, path


def test_white_label_share_has_no_agent_a_tools(client, tmp_path):
    scan = {"scan_id": "abababababab", "readiness_score": 70,
            "meta": {"target": "https://shop.example/products/x", "n": 10, "tier": "paid",
                     "paid": True, "agency_id": 7, "agency_name": "Acme Digital",
                     "shopper": "anthropic", "timestamp": "2026-12-13T00:00:00"},
            "results": []}
    (tmp_path / "abababababab.json").write_text(json.dumps(scan))
    html = _html(client, "/r/abababababab")
    assert "Report by Acme Digital" in html
    for leak in ("Compare Against a Competitor", "Embed Badge", "built by", "Run the free preview"):
        assert leak not in html, leak

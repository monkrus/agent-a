"""robots.txt / sitemap.xml / llms.txt, noindex on private pages, canonical URLs."""
import json
import pathlib
import re
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import app as appmod  # noqa: E402

FREE = "aaaaaaaaaaaa"
PAID = "bbbbbbbbbbbb"
AGENCY = "cccccccccccc"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(appmod, "SCANS_DIR", tmp_path)
    monkeypatch.setattr(appmod, "_STORE_PATH", tmp_path / "store.db")
    monkeypatch.delenv("SITE_URL", raising=False)
    appmod._init_store()
    appmod.app.config["TESTING"] = True
    for sid, meta in ((FREE, {}), (PAID, {"paid": True}), (AGENCY, {"agency_id": 7})):
        (tmp_path / f"{sid}.json").write_text(json.dumps({
            "scan_id": sid, "readiness_score": 70.0, "results": [], "headline": "H",
            "meta": {"target": "https://shop.example/products/x", "n": 10,
                     "timestamp": "2026-12-12T00:00:00Z", **meta}}))
    return appmod.app.test_client()


def _robots(resp):
    return resp.headers.get("X-Robots-Tag", "")


@pytest.mark.parametrize("path", ["/", "/agency", "/sample-report", "/leaderboard",
                                  "/agent-traffic"])
def test_marketing_pages_indexable_with_canonical(client, path):
    resp = client.get(path + "?utm_source=x")
    assert resp.status_code == 200
    assert "noindex" not in _robots(resp)
    html = resp.get_data(as_text=True)
    # canonical drops the query string
    assert f'<link rel="canonical" href="http://localhost{path}">' in html


def test_public_free_report_indexable(client):
    for path in (f"/r/{FREE}", f"/r/{FREE}/trace"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert "noindex" not in _robots(resp)
        assert f'<link rel="canonical" href="http://localhost{path}">' in resp.get_data(as_text=True)


@pytest.mark.parametrize("sid", [PAID, AGENCY])
def test_paid_and_agency_reports_noindex(client, sid):
    for path in (f"/r/{sid}", f"/r/{sid}/trace"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert _robots(resp) == "noindex, nofollow"


@pytest.mark.parametrize("path", [f"/results/{FREE}", "/agency/login", "/agency/register",
                                  "/robots.txt", "/sitemap.xml", "/llms.txt"])
def test_private_and_utility_pages_noindex(client, path):
    resp = client.get(path)
    assert resp.status_code == 200
    assert "noindex" in _robots(resp)


def test_presentation_header_not_overridden(client):
    # The presentation route sets its own stricter header; the hook must keep it.
    with appmod.app.test_request_context("/"):
        resp = appmod.app.make_response("x")
        resp.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
        resp = appmod._robots_header(resp)
    assert resp.headers["X-Robots-Tag"] == "noindex, nofollow, noarchive"


def test_robots_txt_keeps_private_pages_crawlable(client):
    body = client.get("/robots.txt").get_data(as_text=True)
    assert "Sitemap: http://localhost/sitemap.xml" in body
    # noindex only works if crawlers can fetch the page, so these must not be disallowed
    for path in ("/results/", "/r/", "/agency"):
        assert f"Disallow: {path}" not in body


def test_sitemap_lists_only_marketing_pages(client):
    resp = client.get("/sitemap.xml")
    assert resp.mimetype == "application/xml"
    locs = re.findall(r"<loc>(.*?)</loc>", resp.get_data(as_text=True))
    assert locs[:11] == ["http://localhost/", "http://localhost/agency",
                         "http://localhost/sample-report", "http://localhost/leaderboard",
                         "http://localhost/agent-traffic", "http://localhost/checks",
                         "http://localhost/how-it-compares", "http://localhost/blog",
                         "http://localhost/blog/ask-the-store-agent",
                         "http://localhost/blog/ai-lingerie-recommendations",
                         "http://localhost/example/competitor-check"]
    check_locs = locs[11:]
    assert len(check_locs) == appmod._check_counts()["total"]
    assert all(re.fullmatch(r"http://localhost/checks/rdy-\d{3}", u) for u in check_locs)
    # no report pages in the sitemap
    assert not any("/r/" in u or "/results/" in u for u in locs)


def test_llms_txt_uses_live_check_counts(client):
    body = client.get("/llms.txt").get_data(as_text=True)
    counts = appmod._check_counts()
    assert f"has {counts['total']} checks" in body
    assert f"runs {counts['free']} of them" in body


def test_site_url_env_overrides_host(client, monkeypatch):
    monkeypatch.setenv("SITE_URL", "https://new.example/")
    assert "Sitemap: https://new.example/sitemap.xml" in client.get("/robots.txt").get_data(as_text=True)
    assert '<link rel="canonical" href="https://new.example/agency">' in \
        client.get("/agency").get_data(as_text=True)
    assert f'href="https://new.example/r/{FREE}"' in client.get(f"/r/{FREE}").get_data(as_text=True)


def test_google_verification_file(client, monkeypatch):
    assert client.get("/google0df5d3fdcd93d5c7.html").status_code == 404  # unset
    monkeypatch.setenv("GOOGLE_SITE_VERIFICATION", "googleaaaa.html, google0df5d3fdcd93d5c7.html")
    resp = client.get("/google0df5d3fdcd93d5c7.html")
    assert resp.status_code == 200
    assert resp.get_data(as_text=True) == "google-site-verification: google0df5d3fdcd93d5c7.html"
    assert client.get("/google1234.html").status_code == 404


@pytest.mark.parametrize("env", [{"RAILWAY_ENVIRONMENT_NAME": "staging"}, {"NOINDEX_ALL": "1"}])
def test_non_production_blocks_everything(client, monkeypatch, env):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert client.get("/robots.txt").get_data(as_text=True) == "User-agent: *\nDisallow: /\n"
    for path in ("/", "/agency", f"/r/{FREE}"):
        assert _robots(client.get(path)) == "noindex, nofollow"


def test_production_env_name_stays_indexable(client, monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", "production")
    assert "noindex" not in _robots(client.get("/"))
    assert "Disallow: /\n" not in client.get("/robots.txt").get_data(as_text=True)

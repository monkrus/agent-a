"""Leaderboard visibility: our own seed scans are public, customer reports are
not, and a private scan never hides an older public scan of the same store."""
import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import app as appmod  # noqa: E402
import leaderboard as lb  # noqa: E402

# Exact metadata the seed worker wrote before it tagged scans with "source".
LEGACY_SEED_META = {"target": "https://seed.example/products/x", "pack": "shopify-v1",
                    "n": 1, "shopper": "mock", "tier": "paid",
                    "timestamp": "2026-11-01T00:00:00Z", "vertical": "lingerie"}


def test_seed_scans_are_public():
    assert appmod._is_public_scan({"meta": LEGACY_SEED_META})
    assert appmod._is_public_scan({"meta": {**LEGACY_SEED_META, "source": "seed"}})


@pytest.mark.parametrize("extra", [
    {"paid": True},
    {"agency_id": 3},
    {"free_scan_id": "abc"},
    {"version": "2026Q4"},
    {"shopper": "anthropic"},
])
def test_customer_scans_stay_private(extra):
    meta = {**LEGACY_SEED_META, **extra}
    assert not appmod._is_public_scan({"meta": meta})


def test_seed_tag_never_overrides_purchase_or_agency():
    for extra in ({"paid": True}, {"agency_id": 3}):
        assert not appmod._is_public_scan({"meta": {**LEGACY_SEED_META, "source": "seed", **extra}})


def _write(d, name, target, ts, **meta):
    (d / f"{name}.json").write_text(json.dumps({
        "scan_id": name, "readiness_score": 50, "results": [],
        "meta": {"target": target, "timestamp": ts, **meta}}))


def test_newer_private_scan_does_not_hide_public_scan(tmp_path, monkeypatch):
    monkeypatch.setattr(lb, "SCANS_DIR", tmp_path)
    _write(tmp_path, "free1", "https://www.store.example/p", "2026-11-01T00:00:00")
    _write(tmp_path, "paid1", "https://store.example/p", "2026-12-01T00:00:00",
           tier="paid", paid=True)
    _write(tmp_path, "free2", "https://other.example/p", "2026-11-01T00:00:00")
    _write(tmp_path, "free3", "https://other.example/p", "2026-11-02T00:00:00")

    shown = {s["scan_id"] for s in lb.load_all_scans(keep=appmod._is_public_scan)}
    assert shown == {"free1", "free3"}
    # Without a filter: newest per domain, as before.
    assert {s["scan_id"] for s in lb.load_all_scans()} == {"paid1", "free3"}


def _scan(target, passes=(), **meta):
    return {"readiness_score": 60, "meta": {"target": target, **meta},
            "results": [{"id": i, "verdict": "PASS" if i in passes else "FAIL"}
                        for i in ("RDY-001", "RDY-002", "RDY-012", "RDY-014")]}


@pytest.mark.parametrize("target,passes,listed", [
    ("https://s.example/products/tee", ("RDY-001",), True),
    ("https://s.example/products/tee", ("RDY-014",), True),
    ("https://s.example/p/tee-123.html", ("RDY-012",), True),
    # A price string alone is not evidence of a product page (blogs have prices)
    ("https://blog.example/posts/best-tees", ("RDY-002",), False),
    # Store blocked us: nothing about the product was read
    ("https://s.example/products/tee", (), False),
    # Collection pages are not comparable with product pages
    ("https://s.example/collections/all", ("RDY-001", "RDY-014"), False),
    ("https://s.example/collections/tees", ("RDY-014",), False),
    ("https://s.example/collections/tees/products/tee", ("RDY-001",), True),
])
def test_listable_requires_product_page(target, passes, listed):
    assert appmod._is_listable_scan(_scan(target, passes)) is listed


def test_listable_never_lists_private_reports():
    assert not appmod._is_listable_scan(_scan("https://s.example/products/t", ("RDY-001",), paid=True))


def test_first_product_url_from_collection_html():
    html = ('<a href="/collections/all?page=2">next</a>'
            '<a href="/collections/all/products/silk-robe?variant=1">Robe</a>'
            '<a href="https://other.example/products/x">x</a>')
    page = {"url": "https://www.s.example/collections/all", "html": html}
    assert appmod._first_product_url(page) == "https://www.s.example/products/silk-robe"
    assert appmod._first_product_url({"url": "https://s.example/collections/all", "html": "<p>none</p>"}) is None


def test_seed_worker_scans_a_product_page_not_the_collection(tmp_path, monkeypatch):
    import time
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(appmod, "SCANS_DIR", tmp_path)
    monkeypatch.setattr(appmod, "_SEED_TARGETS", [
        ("https://www.s.example/collections/all", "lingerie"),
        ("https://empty.example/collections/all", "lingerie")])
    fetched = []

    def fake_fetch(url, **kw):
        fetched.append((url, kw.get("ucp_lookup")))
        if "collections" in url:
            html = '<a href="/products/silk-robe">Robe</a>' if "s.example" in url else ""
            return {"url": url, "html": html, "text": "x" * 100, "status": 200, "title": "All"}
        return {"url": url, "html": "<p>$10</p>", "text": "Silk robe $10 " * 10,
                "status": 200, "title": "Silk robe"}

    monkeypatch.setattr(appmod.fetchmod, "fetch", fake_fetch)
    monkeypatch.setattr(appmod.scorers, "run_static",
                        lambda c, page: {"verdict": "PASS", "pass_fraction": 1.0, "detail": ""})
    appmod._seed_worker()

    assert all(u is False for _, u in fetched)  # never calls stores' UCP catalogs
    saved = [json.loads(f.read_text()) for f in tmp_path.glob("*.json")]
    assert [s["meta"]["target"] for s in saved] == ["https://www.s.example/products/silk-robe"]
    assert saved[0]["meta"]["source"] == "seed"
    assert appmod._is_listable_scan(saved[0])


def test_product_url_from_sitemap(monkeypatch):
    pages = {
        "https://www.s.example/sitemap.xml":
            "<sitemapindex><sitemap><loc>https://www.s.example/sitemap_pages_1.xml</loc></sitemap>"
            "<sitemap><loc>https://www.s.example/sitemap_products_1.xml?from=1</loc></sitemap></sitemapindex>",
        "https://www.s.example/sitemap_products_1.xml?from=1":
            "<urlset><url><loc>https://www.s.example/</loc></url>"
            "<url><loc>https://www.s.example/sitemap/products/2.xml</loc></url>"
            "<url><loc>https://www.s.example/products/gift-card</loc></url>"
            "<url><loc>https://www.s.example/products/silk-robe</loc></url></urlset>",
    }

    class R:
        def __init__(self, url):
            self.status_code = 200 if url in pages else 404
            self.text = pages.get(url, "")

    monkeypatch.setattr(appmod, "_sitemap_get", lambda url: R(url))
    assert appmod._product_url_from_sitemap("https://www.s.example/collections/all") == \
        "https://www.s.example/products/silk-robe"
    assert appmod._product_url_from_sitemap("https://none.example/collections/all") is None

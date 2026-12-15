"""Lingerie study card on free results and share pages."""
import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import app as appmod  # noqa: E402

HEADING = "Who AI recommends for lingerie shoppers"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(appmod, "SCANS_DIR", tmp_path)
    monkeypatch.setattr(appmod, "_STORE_PATH", tmp_path / "store.db")
    appmod._init_store()
    appmod.app.config["TESTING"] = True
    return appmod.app.test_client()


def _scan(tmp_path, scan_id, target, **meta):
    (tmp_path / f"{scan_id}.json").write_text(json.dumps({
        "scan_id": scan_id, "readiness_score": 80, "headline": "1 issue.",
        "meta": {"target": target, "tier": "free", "n": 5, "shopper": "mock",
                 "timestamp": "2026-12-15T00:00:00", **meta},
        "results": [{"id": "RDY-001", "type": "static", "verdict": "PASS", "title": "t",
                     "severity_if_fail": "critical", "weight": 5, "category": "structured-data"}]}),
        encoding="utf-8")
    return scan_id


def _page(client, path):
    r = client.get(path)
    assert r.status_code == 200
    return r.get_data(as_text=True)


def test_card_shows_for_lingerie_free_scan(client, tmp_path):
    sid = _scan(tmp_path, "aaaa00000001", "https://shop.example/products/lace-bra", category="lingerie")
    for path in (f"/results/{sid}", f"/r/{sid}"):
        html = _page(client, path)
        assert HEADING in html, path
        assert "of 40 answers" in html
        assert "/blog/ai-lingerie-recommendations" in html


def test_no_card_for_other_category(client, tmp_path):
    sid = _scan(tmp_path, "aaaa00000002", "https://shop.example/products/walnut-desk")
    assert HEADING not in _page(client, f"/results/{sid}")
    assert HEADING not in _page(client, f"/r/{sid}")


def test_no_card_on_white_label_share(client, tmp_path):
    sid = _scan(tmp_path, "aaaa00000003", "https://shop.example/products/lace-bra", category="lingerie",
                agency_id=7, agency_name="Acme Digital", paid=True, tier="paid")
    assert HEADING not in _page(client, f"/r/{sid}")


def test_store_marked_when_listed(client, tmp_path):
    sid = _scan(tmp_path, "aaaa00000004", "https://www.natori.com/products/some-bra", category="lingerie")
    html = _page(client, f"/results/{sid}")
    card = html[html.index(HEADING):]
    assert "(this store)" in card[:3000]


def test_cta_makes_no_false_promise(client, tmp_path):
    sid = _scan(tmp_path, "aaaa00000005", "https://shop.example/products/lace-bra", category="lingerie")
    html = _page(client, f"/results/{sid}")
    card = html[html.index(HEADING):]
    assert "The full audit checks" not in card[:3000]
    assert "Get in touch" in card[:3000]

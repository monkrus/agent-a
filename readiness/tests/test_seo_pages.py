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
    assert '<meta name="twitter:card" content="summary">' in html


@pytest.mark.parametrize("path", ["/leaderboard", "/agent-traffic"])
def test_meta_description_and_brand(client, path):
    html = _html(client, path)
    assert re.search(r'<meta name="description" content="[^"]{40,}">', html)
    assert re.search(r"<title>[^<]*Agent-A</title>", html)


def test_homepage_links_agency_page(client):
    assert 'href="/agency"' in _html(client, "/")

"""Private presentation hosting: unlisted, admin-only upload/delete, noindex."""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import app as appmod  # noqa: E402

DECK = b"<!DOCTYPE html><html><body><h1>Deck</h1></body></html>"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(appmod, "PRESENTATIONS_DIR", tmp_path / "presentations")
    monkeypatch.setattr(appmod, "_STORE_PATH", tmp_path / "store.db")
    appmod._init_store()
    monkeypatch.setenv("ADMIN_TOKEN", "admin-tok")
    appmod.app.config["TESTING"] = True
    return appmod.app.test_client()


AUTH = {"Authorization": "Bearer admin-tok"}


def test_upload_requires_admin_token(client):
    assert client.post("/admin/presentations", data=DECK).status_code == 404
    assert client.post("/admin/presentations", data=DECK, headers={"Authorization": "Bearer nope"}).status_code == 404


def test_upload_then_view_unlisted(client):
    r = client.post("/admin/presentations", data=DECK, headers=AUTH)
    assert r.status_code == 201
    pid = r.get_json()["id"]
    assert len(pid) >= 16 and r.get_json()["url"].endswith(f"/p/{pid}")
    v = client.get(f"/p/{pid}")
    assert v.status_code == 200 and b"<h1>Deck</h1>" in v.data
    assert "noindex" in v.headers["X-Robots-Tag"]


def test_rejects_non_html(client):
    assert client.post("/admin/presentations", data=b"hello", headers=AUTH).status_code == 400


@pytest.mark.parametrize("bad", ["short", "../../etc/passwd", "a" * 70, "abc.def.ghijklmnopq"])
def test_bad_ids_404(client, bad):
    assert client.get(f"/p/{bad}").status_code == 404


def test_unknown_id_404(client):
    assert client.get("/p/" + "x" * 22).status_code == 404


def test_delete(client):
    pid = client.post("/admin/presentations", data=DECK, headers=AUTH).get_json()["id"]
    assert client.delete(f"/admin/presentations/{pid}").status_code == 404  # no token
    assert client.delete(f"/admin/presentations/{pid}", headers=AUTH).status_code == 200
    assert client.get(f"/p/{pid}").status_code == 404


def test_views_counted_per_link(client):
    import sqlite3
    pid = client.post("/admin/presentations", data=DECK, headers=AUTH).get_json()["id"]
    client.get(f"/p/{pid}", headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0) Chrome/130"})
    conn = sqlite3.connect(str(appmod._STORE_PATH))
    paths = [r[0] for r in conn.execute("SELECT path FROM page_views")]
    conn.close()
    assert f"/p/{pid}" in paths


def _upload(client):
    return client.post("/admin/presentations", data=DECK, headers=AUTH).get_json()["id"]


def test_alias_serves_deck(client):
    pid = _upload(client)
    r = client.put(f"/admin/presentations/{pid}/alias", json={"alias": "Acme"}, headers=AUTH)
    assert r.status_code == 200 and r.get_json()["url"].endswith("/presentation/acme")
    v = client.get("/presentation/acme")
    assert v.status_code == 200 and b"<h1>Deck</h1>" in v.data
    assert "noindex" in v.headers["X-Robots-Tag"]
    assert client.get(f"/p/{pid}").status_code == 200  # long link still works


def test_alias_requires_admin(client):
    pid = _upload(client)
    assert client.put(f"/admin/presentations/{pid}/alias", json={"alias": "acme"}).status_code == 404
    assert client.get("/presentation/acme").status_code == 404


@pytest.mark.parametrize("bad", ["a", "has space", "../x", "a" * 41, "dot.name"])
def test_alias_bad_names(client, bad):
    pid = _upload(client)
    assert client.put(f"/admin/presentations/{pid}/alias", json={"alias": bad},
                      headers=AUTH).status_code == 400


def test_unknown_alias_404(client):
    assert client.get("/presentation/nothing-here").status_code == 404


def test_alias_delete(client):
    pid = _upload(client)
    client.put(f"/admin/presentations/{pid}/alias", json={"alias": "acme"}, headers=AUTH)
    assert client.delete(f"/admin/presentations/{pid}/alias", headers=AUTH).status_code == 200
    assert client.get("/presentation/acme").status_code == 404

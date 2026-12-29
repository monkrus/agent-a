"""Production outage Dec 22 2026: GET / raised `database is locked` while writing the
stats cache, failed the health check, and the container was stopped. The front page must
render even while another connection holds the store's write lock."""
import pathlib
import sqlite3
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import app as appmod  # noqa: E402


@pytest.fixture
def locked_store(tmp_path, monkeypatch):
    monkeypatch.setattr(appmod, "SCANS_DIR", tmp_path)
    monkeypatch.setattr(appmod, "_STORE_PATH", tmp_path / "store.db")
    appmod._init_store()
    appmod.app.config["TESTING"] = True
    real_connect = sqlite3.connect

    def fast_connect(*a, **k):          # keep the test quick: don't wait 5 s per lock
        k["timeout"] = 0.05
        return real_connect(*a, **k)
    monkeypatch.setattr(appmod._sqlite3, "connect", fast_connect)
    holder = real_connect(str(tmp_path / "store.db"), isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")   # another writer holds the lock
    yield
    holder.execute("ROLLBACK")
    holder.close()


def test_front_page_renders_while_store_is_write_locked(locked_store):
    r = appmod.app.test_client().get("/")
    assert r.status_code == 200
    assert "Do they choose" in r.get_data(as_text=True)


def test_scan_stats_returns_numbers_while_locked(locked_store):
    stats = appmod._scan_stats()
    assert set(stats) == {"total_brands", "failing_pct"}


def test_lock_is_logged_with_context(locked_store, caplog):
    with caplog.at_level("WARNING"):
        appmod._scan_stats()
    msgs = " ".join(r.getMessage() for r in caplog.records)
    assert "database is locked" in msgs and "stats_cache" in msgs

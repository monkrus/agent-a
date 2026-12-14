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

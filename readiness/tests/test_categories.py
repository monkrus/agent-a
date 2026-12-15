"""Category detection (lingerie first) and its storage on scans."""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from categories import category_for_scan, detect_category  # noqa: E402


def test_detects_lingerie_from_title_and_jsonld():
    assert detect_category({"title": "Lace Balconette Bra | Brand"}) == "lingerie"
    assert detect_category({"title": "x", "jsonld": [{"@graph": [
        {"@type": "Product", "name": "Silk Bralette"}]}]}) == "lingerie"
    assert detect_category({"title": "x", "jsonld": [[{"@type": "BreadcrumbList", "itemListElement": [
        {"name": "Home"}, {"name": "Lingerie"}]}]]}) == "lingerie"


def test_no_false_positives():
    assert detect_category({"title": "Leather Briefcase"}) is None
    assert detect_category({"title": "Trail Running Sports Bra | OutdoorCo"}) is None
    assert detect_category({"title": "Walnut Desk", "jsonld": [{"@type": "Product", "name": "Desk",
                                                                "description": "a thong of a desk"}]}) is None
    assert detect_category({}) is None


def test_category_for_old_scans():
    assert category_for_scan({"meta": {"category": "lingerie"}}) == "lingerie"
    assert category_for_scan({"meta": {"vertical": "lingerie", "target": "https://x.com/products/a"}}) == "lingerie"
    assert category_for_scan({"meta": {"target": "https://x.com/products/lace-thong-black"}}) == "lingerie"
    assert category_for_scan({"meta": {"target": "https://x.com/products/desk"}}) is None
    assert category_for_scan({}) is None


def test_free_scan_stores_category(tmp_path, monkeypatch):
    import app as appmod
    monkeypatch.setattr(appmod, "SCANS_DIR", tmp_path)
    monkeypatch.setattr(appmod, "_STORE_PATH", tmp_path / "store.db")
    appmod._init_store()
    monkeypatch.setattr(appmod, "_check_rate_limit", lambda ip: None)
    page = {"url": "https://shop.example/products/lace-bra", "final_url": "https://shop.example/products/lace-bra",
            "status": 200, "title": "Lace Balconette Bra | Shop", "html": "<html><body>Lace bra $40</body></html>",
            "text": "Lace Balconette Bra. A pretty lace bra for every day. $40. Add to cart. " * 3,
            "jsonld": [], "_platform_name": None, "llms_txt": False, "robots": None}
    monkeypatch.setattr(appmod.fetchmod, "fetch", lambda url, **kw: dict(page))
    monkeypatch.setattr(appmod.scorers, "run_static", lambda c, p: {"verdict": "PASS", "detail": "", "pass_fraction": 1.0})
    appmod.app.config["TESTING"] = True
    body = appmod.app.test_client().get("/scan-stream?url=https://shop.example/products/lace-bra").get_data(as_text=True)
    done = [json.loads(l[6:]) for l in body.splitlines() if l.startswith("data: ") and '"done"' in l]
    assert done, body[-500:]
    saved = json.loads((tmp_path / f"{done[0]['scan_id']}.json").read_text(encoding="utf-8"))
    assert saved["meta"]["category"] == "lingerie"


def test_ambiguous_words_need_lingerie_context():
    for title in ("Havaianas Slim Thongs - Black", "Organic Cotton Baby Bodysuit 3-Pack",
                  "Silk Chemise Dress", "Bra-Friendly Maxi Dress", "Garter Snake Plush"):
        assert detect_category({"title": title}) is None, title
    assert detect_category({"title": "Lace Thong in Black"}) == "lingerie"
    assert detect_category({"title": "Silk Chemise", "jsonld": [{"@type": "Product", "name": "Silk Chemise",
                                                                  "category": "Lingerie"}]}) == "lingerie"

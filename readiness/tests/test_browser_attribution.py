"""Our own agent/tooling errors must never be reported as store failures."""
import pathlib
import sys
import types

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import scorers  # noqa: E402

CRASH = {"success": False, "steps": [{"step": 1, "action": "click"}], "total_steps": 5,
         "final_reason": "Browser error: Page.evaluate: TypeError: Cannot read properties of null (reading 'style')"}
STORE_FAIL = {"success": False, "steps": [{"step": 1, "action": "fail"}], "total_steps": 3,
              "final_reason": "No Add to Cart button found"}
OK = {"success": True, "steps": [{"step": 1, "action": "done"}], "total_steps": 2,
      "final_reason": "done", "cart_verified": True}


def _run(monkeypatch, outcomes, detect="search_discovery", attempts="3"):
    seq = iter(outcomes)
    fake = types.SimpleNamespace(run_search_discovery=lambda url: next(seq),
                                 run_add_to_cart=lambda url: next(seq))
    monkeypatch.setitem(sys.modules, "browser_agent", fake)
    monkeypatch.setenv("BROWSER_ATTEMPTS", attempts)
    check = {"id": "RDY-018", "detect": detect}
    page = {"url": "https://shop.example/products/x", "final_url": "https://shop.example/products/x"}
    return scorers.run_browser(check, page)


def test_internal_error_detection():
    assert scorers._is_internal_browser_error(CRASH)
    assert not scorers._is_internal_browser_error(STORE_FAIL)
    assert "not a problem with your page" in scorers._humanize_browser_error(CRASH["final_reason"])


def test_all_attempts_crashing_is_unknown_not_fail(monkeypatch):
    r = _run(monkeypatch, [CRASH, CRASH, CRASH])
    assert r["verdict"] == "UNKNOWN", r
    assert "not a finding about your page" in r["detail"]
    assert r["pass_fraction"] is None


def test_real_store_failure_still_fails(monkeypatch):
    r = _run(monkeypatch, [CRASH, STORE_FAIL, STORE_FAIL])
    assert r["verdict"] == "FAIL", r
    assert "No Add to Cart" in r["detail"] or "failed" in r["detail"].lower()


def test_reconcile_atc_with_checkout():
    results = [{"id": "RDY-017", "verdict": "FAIL", "pass_fraction": 0.0, "detail": "x"},
               {"id": "RDY-019", "verdict": "PASS", "browser_result": {"cart_verified": True}}]
    scorers.reconcile_browser_results(results)
    assert results[0]["verdict"] == "UNKNOWN" and results[0]["pass_fraction"] is None
    assert "RDY-019" in results[0]["detail"]
    # No contradiction -> untouched
    results = [{"id": "RDY-017", "verdict": "FAIL", "pass_fraction": 0.0, "detail": "x"},
               {"id": "RDY-019", "verdict": "FAIL", "browser_result": {"cart_verified": False}}]
    scorers.reconcile_browser_results(results)
    assert results[0]["verdict"] == "FAIL"


def test_llms_probe_only_absent_on_404(monkeypatch):
    import fetch
    class R:
        def __init__(self, code): self.status_code, self.text = code, "# llms"
    for code, present in ((200, True), (404, False), (410, False), (429, None), (503, None)):
        monkeypatch.setattr(fetch, "_safe_get", lambda url, timeout, c=code: R(c))
        assert fetch._probe_text("https://s.example/llms.txt", 5)[1] is present, code


def test_live_unprobed_detail_is_honest():
    check = {"id": "RDY-005", "detect": "llms_txt_present"}
    r = scorers.run_static(check, {"llms_txt": None})
    assert r["verdict"] == "UNKNOWN" and "local file mode" not in r["detail"]
    r = scorers.run_static(check, {"llms_txt": None, "_local_file": True})
    assert "local file mode" in r["detail"]


def test_partial_success_is_inconsistent_not_fail(monkeypatch):
    r = _run(monkeypatch, [STORE_FAIL, OK, STORE_FAIL])
    assert r["verdict"] == "UNKNOWN" and r.get("browser_inconsistent"), r
    assert "1/3" in r["detail"]

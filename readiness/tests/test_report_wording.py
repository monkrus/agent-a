"""Report wording fixes (Dec 2026): headlines name failed checks as checks,
consistency grading treats equivalent answers as the same, impact texts state
only what the scan can observe, and scan files load as UTF-8."""
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
os.environ.setdefault("TESTING", "1")
import scorers  # noqa: E402
import scan  # noqa: E402

TITLE = "Your price is visible without JavaScript"
CRIT_FAIL = {"id": "RDY-002", "title": TITLE, "verdict": "FAIL", "severity_if_fail": "critical"}
HIGH_FAIL = {"id": "RDY-013", "title": "Product info loads without JavaScript", "verdict": "FAIL",
             "severity_if_fail": "high"}


def _app():
    import app  # noqa: E402
    return app


# ---- headline: a failing check's title is quoted and marked as failed ---------

def test_scan_headline_marks_critical_title_as_failed_check():
    h = scan.headline([CRIT_FAIL])
    assert f"“{TITLE}”" in h
    assert "failed" in h
    assert "preventing AI shoppers from buying: Your price" not in h


def test_app_headline_marks_critical_title_as_failed_check():
    h = _app()._headline([CRIT_FAIL])
    assert f"“{TITLE}”" in h and "failed" in h


def test_headline_noncritical_failure_quotes_title():
    h = scan.headline([HIGH_FAIL])
    assert "“Product info loads without JavaScript”" in h


# ---- consistency: equivalent answers count as the same answer -----------------

def _consistency(answers, sev="high"):
    return scorers.grade_shopper({"grade": "consistency", "severity_if_fail": sev}, {}, answers)


def test_free_and_free_shipping_agree():
    r = _consistency(["Free shipping"] * 8 + ["Free"] * 2)
    assert r["verdict"] == "PASS"
    assert r["pass_fraction"] == 1.0


def test_number_and_number_days_agree():
    r = _consistency(["30"] * 6 + ["30 days"] * 4)
    assert r["pass_fraction"] == 1.0


def test_zero_price_shipping_counts_as_free():
    r = _consistency(["Free shipping"] * 5 + ["$0.00"] * 5)
    assert r["pass_fraction"] == 1.0


def test_real_disagreement_still_fails():
    r = _consistency(["Free shipping"] * 5 + ["$9.99"] * 5)
    assert r["verdict"] == "FAIL"


def test_unknown_still_not_consistent():
    r = _consistency(["unknown"] * 10)
    assert r["verdict"] != "PASS"


# ---- impact texts: no outcomes the scan never observed ----------------------

UNOBSERVED = ("move on to", "lost sale", "never see", "kills", "you lose", "abandon",
              "turned away", "skip the product", "skip your product", "give up", "cost you")


def test_impact_texts_make_no_unobserved_outcome_claims():
    texts = _app().IMPACT_TEXTS
    bad = {k: v for k, v in texts.items() if any(p in v.lower() for p in UNOBSERVED)}
    assert not bad, bad


# ---- scan files are read as UTF-8 ------------------------------------------

def test_load_scan_reads_utf8(tmp_path, monkeypatch):
    app = _app()
    monkeypatch.setattr(app, "SCANS_DIR", tmp_path)
    sid = "abcdef123456"
    (tmp_path / f"{sid}.json").write_text('{"fix": "AI agents cannot see images — alt text"}',
                                          encoding="utf-8")
    assert app._load_scan(sid)["fix"] == "AI agents cannot see images — alt text"


def test_modal_answer_shows_a_real_answer_not_the_canonical_key():
    r = _consistency(["$5.99"] * 10)
    assert r["modal_answer"] == "$5.99"
    r = _consistency(["Free shipping"] * 8 + ["Free"] * 2)
    assert r["modal_answer"] == "Free shipping"


MORE_UNOBSERVED = ("fails because", "can't recommend", "extract less", "they only find",
                   "can't identify your product correctly")


def test_impact_texts_hedge_effects_the_scan_did_not_observe():
    texts = _app().IMPACT_TEXTS
    bad = {k: v for k, v in texts.items() if any(p in v.lower() for p in MORE_UNOBSERVED)}
    assert not bad, bad


def test_fail_row_is_not_labelled_as_a_loss():
    tpl = (pathlib.Path(__file__).resolve().parent.parent / "templates/partials/check_fail.html").read_text(encoding="utf-8")
    assert "What you're losing" not in tpl

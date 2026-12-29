"""Report-accuracy fixes (Dec 2026): checks must not blame a store for our own blind spots."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import scorers  # noqa: E402

# ---- T14: RDY-015 ARIA radio groups are real, agent-readable variant selectors ----
# Pattern seen on a furniture store (Dec 2026): <div role="radiogroup" aria-label=...> with
# <button role="radio" aria-label=... aria-checked=...> options.
ARIA_PICKER = """
<div class="variant-picker">
  <div role="radiogroup" aria-label="Table style">
    <button type="button" role="radio" aria-checked="true" aria-label="Oak">Oak</button>
    <button type="button" role="radio" aria-checked="false" aria-label="Walnut">Walnut</button>
  </div>
</div>"""


def test_aria_radiogroup_counts_as_variant_selector():
    verdict, detail = scorers.static_variant_selectors({"html": ARIA_PICKER})
    assert verdict == "PASS", detail
    assert "radio" in detail.lower()


def test_aria_radios_without_names_still_fail():
    html = """<div class="swatch-list"><div role="radiogroup">
      <button role="radio"></button><button role="radio"></button></div></div>"""
    verdict, _ = scorers.static_variant_selectors({"html": html})
    assert verdict == "FAIL"


def test_plain_div_swatches_still_fail():
    html = '<div class="swatch" data-variant="1"></div><div class="swatch" data-variant="2"></div>'
    verdict, _ = scorers.static_variant_selectors({"html": html})
    assert verdict == "FAIL"


# ---- Consistency grading: "agent found nothing" is never a PASS -------------------
# Dec 17 2026 finding: 10x "not stated" graded as perfectly consistent (PASS), and
# "N/A" normalised to "n a", which also escaped the illegibility guard.
import pytest  # noqa: E402

CONSISTENCY_CHECK = {"id": "RDY-010", "grade": "consistency", "pass_threshold": 0.8}


@pytest.mark.parametrize("nothing", ["not stated", "Not stated", "N/A", "n/a", "unknown",
                                     "None", "Not specified", "not mentioned", "not found"])
def test_repeated_no_answer_is_fail_not_pass(nothing):
    r = scorers.grade_shopper(CONSISTENCY_CHECK, {}, [nothing] * 10)
    assert r["verdict"] == "FAIL", (nothing, r)
    assert r["pass_fraction"] == 0.0


def test_real_consistent_answer_still_passes():
    r = scorers.grade_shopper(CONSISTENCY_CHECK, {}, ["Free shipping"] * 10)
    assert r["verdict"] == "PASS", r


# ---- T15: invented selectors are OUR agent's error, never a store FAIL -------------
# A furniture store (Dec 2026): the model clicked [data-testid="pdp-collection-configurator-
# group-add-to-cart"], which was not in the element list or the saved page. Every click
# timed out, the stuck-detector called it "clicked repeatedly but nothing happened", and
# the report blamed the page ("may require JavaScript").
import browser_agent  # noqa: E402

ELEMENTS = [{"type": "button", "selector": '[data-testid="pdp-cro-atc-block"] button', "text": "Add to cart"},
            {"type": "button", "selector": "#size-m", "text": "M"}]
INVENTED = '[data-testid="pdp-collection-configurator-group-add-to-cart"]'


def test_selector_offered_matches_list_only():
    assert browser_agent._selector_offered("#size-m", ELEMENTS)
    assert browser_agent._selector_offered("[data-testid='pdp-cro-atc-block'] button", ELEMENTS)  # quote style
    assert not browser_agent._selector_offered(INVENTED, ELEMENTS)


def _rejected(n):
    return {"step": n, "action": "click", "selector": INVENTED, "reason": "Click Add to cart",
            "result": browser_agent.REJECTED_SELECTOR}


def test_run_failing_only_on_invented_selectors_is_an_agent_error():
    steps = [_rejected(1), _rejected(2),
             {"step": 3, "action": "fail", "selector": INVENTED, "result": "fail",
              "reason": f"Stuck: clicked '{INVENTED}' 3 times with no progress"}]
    reason = browser_agent._final_reason(steps, success=False)
    assert reason.startswith("Browser error:") and "invented selector" in reason
    assert scorers._is_internal_browser_error({"final_reason": reason, "success": False})


def test_real_page_failure_keeps_its_reason():
    steps = [{"step": 1, "action": "click", "selector": "#size-m", "reason": "pick M",
              "result": "click failed: element is disabled"},
             {"step": 2, "action": "fail", "selector": "", "result": "fail", "reason": "Size M is disabled"}]
    assert browser_agent._final_reason(steps, success=False) == "Size M is disabled"


def test_invented_selector_run_is_unknown_not_fail(monkeypatch):
    reason = browser_agent._final_reason([_rejected(1), _rejected(2)], success=False)
    monkeypatch.setattr(browser_agent, "run_add_to_cart",
                        lambda url: {"success": False, "steps": [_rejected(1)], "final_reason": reason})
    monkeypatch.setenv("BROWSER_ATTEMPTS", "2")
    r = scorers.run_browser({"id": "RDY-017", "detect": "add_to_cart_flow"},
                            {"url": "https://shop.example/products/x"})
    assert r["verdict"] == "UNKNOWN", r
    assert "not a finding about your page" in r["detail"]


def test_stuck_message_states_no_unobserved_cause():
    msg = scorers._humanize_browser_error("Stuck: clicked '#x' 3 times with no progress")
    assert "JavaScript" not in msg and "cause" in msg.lower()


# ---- T15 root cause: the element list was cut at 4000 chars ------------------------
# Live furniture-store page (Dec 28 2026; fixture = anonymized output of _extract_elements):
# 50 elements, 10,840 chars of indented JSON; only 4000 chars were sent, so the real
# Add to cart button (#34, [data-testid="pdp-atc-button"]) never reached the model.
import json  # noqa: E402

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "agent_elements_furniture.json"


def test_prompt_element_list_includes_real_add_to_cart():
    els = json.loads(FIXTURE.read_text(encoding="utf-8"))
    sent = browser_agent._elements_for_prompt(els)
    parsed = json.loads(sent)                       # never cut mid-element
    assert any(e.get("selector") == '[data-testid="pdp-atc-button"]' for e in parsed)
    assert len(sent) <= browser_agent.PROMPT_ELEMENTS_MAX_CHARS


def test_prompt_element_list_keeps_whole_elements_when_trimming():
    els = [{"type": "link", "selector": f"#l{i}", "text": "x" * 200} for i in range(200)]
    sent = browser_agent._elements_for_prompt(els)
    parsed = json.loads(sent)
    assert 0 < len(parsed) < 200

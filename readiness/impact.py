#!/usr/bin/env python3
"""
impact.py — Revenue impact estimator.

Takes scan results and estimates how much revenue a merchant may be losing
because AI agents can't read, extract from, or interact with their product pages.

The model uses conservative, citeable assumptions. We output a range (low–high)
and show our math so the merchant can plug in their own traffic numbers.

Key assumptions (2026):
  - AI-referred product page visits: 5–15% of total traffic (assumed planning range, no cited source)
  - Agent-assisted conversion rate: 2–4% (assumed, by analogy with organic search)
  - Each failing check category reduces agent effectiveness differently
"""
from __future__ import annotations


def estimate(results: list[dict], product_price: float | None = None,
             monthly_visits: int | None = None) -> dict:
    """
    Estimate monthly revenue impact from agent readiness failures.

    Args:
        results: scan results list from scan.py
        product_price: product price (from JSON-LD or agent extraction)
        monthly_visits: monthly product page visits (if known)

    Returns dict with low/high estimates and breakdown.
    """
    # -- Extract product price from results if not provided --
    if product_price is None:
        product_price = _extract_price(results)
    if product_price is None or product_price <= 0:
        product_price = 50.0  # conservative fallback

    # -- Estimate monthly visits if not provided --
    # Smooth linear estimate: higher AOV correlates with fewer but higher-value visits.
    # Range: 300k visits at $10 AOV down to 80k at $300+, clamped.
    visits_provided = monthly_visits is not None
    if monthly_visits is None:
        monthly_visits = max(80_000, min(300_000, 320_000 - int(product_price * 800)))

    # -- AI traffic share (conservative range) --
    ai_share_low = 0.05   # 5%
    ai_share_high = 0.15  # 15%

    # -- Agent conversion rate (when agent works correctly) --
    conv_rate_low = 0.02   # 2%
    conv_rate_high = 0.04  # 4%

    # -- Calculate failure impact by category --
    failure_impact = _categorize_failures(results)

    # -- Overall agent failure rate --
    # Each category contributes to the probability an agent-assisted
    # session fails to convert
    agent_fail_rate = _compound_failure_rate(failure_impact)

    # -- Revenue calculation --
    ai_visits_low = monthly_visits * ai_share_low
    ai_visits_high = monthly_visits * ai_share_high

    # Revenue lost = visits × fail_rate × conversion_rate × AOV
    lost_low = ai_visits_low * agent_fail_rate * conv_rate_low * product_price
    lost_high = ai_visits_high * agent_fail_rate * conv_rate_high * product_price

    return {
        "product_price": product_price,
        "monthly_visits_assumed": monthly_visits,
        "ai_traffic_share": f"{ai_share_low:.0%}–{ai_share_high:.0%}",
        "agent_failure_rate": round(agent_fail_rate, 2),
        "failure_breakdown": failure_impact,
        "estimated_monthly_loss": {
            "low": int(round(lost_low, -2)),     # round to nearest $100
            "high": int(round(lost_high, -2)),
        },
        "estimated_annual_loss": {
            "low": int(round(lost_low * 12, -3)),   # round to nearest $1000
            "high": int(round(lost_high * 12, -3)),
        },
        "assumptions": [
            f"Product price: ${product_price:.2f}",
            f"Monthly product page visits: {monthly_visits:,} (assumed)",
            f"AI-referred traffic: {ai_share_low:.0%}–{ai_share_high:.0%} of visits (assumed)",
            f"Agent conversion rate: {conv_rate_low:.0%}–{conv_rate_high:.0%} when working (assumed)",
            "AI-traffic share and conversion rate are planning assumptions, not measured or sourced figures",
        ],
        "derivation": {
            "price_source": ("provided" if product_price != 50.0
                             else "fallback ($50 default — plug in real AOV for accuracy)"),
            "visits_source": ("provided" if visits_provided
                              else "estimated from AOV (formula: 320k - AOV×800, clamped 80k–300k)"),
            "ai_share_source": "assumed planning range (5–15%); replace with the store's analytics",
            "conv_rate_source": "assumed, by analogy with organic search (2–4%)",
            "formula": ("monthly_loss = monthly_visits × ai_share × agent_fail_rate "
                        "× conv_rate × product_price"),
        },
    }


def _extract_price(results: list[dict]) -> float | None:
    """Pull product price from scan results.

    Cross-references JSON-LD ground truth with agent-extracted prices to
    detect cents-vs-dollars bugs (e.g. JSON-LD says 9900.00 when the real
    price is $99.00).
    """
    gt_price = None
    agent_prices = []

    for r in results:
        if r.get("category") != "price-extraction":
            continue
        gt = r.get("ground_truth")
        if isinstance(gt, (int, float)):
            gt_price = float(gt)
        for ans in r.get("sample_answers", []):
            try:
                v = float(str(ans).replace(",", "").replace("$", ""))
                if 0 < v < 100_000:
                    agent_prices.append(v)
            except (ValueError, TypeError):
                continue

    if gt_price is not None and agent_prices:
        # Check for cents-vs-dollars: if majority of agent answers are
        # ~100x smaller than GT, the JSON-LD is likely in cents.
        median_agent = sorted(agent_prices)[len(agent_prices) // 2]
        if gt_price > 0 and median_agent > 0:
            ratio = gt_price / median_agent
            if 90 <= ratio <= 110:
                # JSON-LD is ~100x the agent price → cents bug
                return median_agent

    if gt_price is not None:
        return gt_price
    if agent_prices:
        return sorted(agent_prices)[len(agent_prices) // 2]
    return None


def _categorize_failures(results: list[dict]) -> dict:
    """Map failures to business impact categories."""
    impacts = {}

    for r in results:
        if r.get("verdict") != "FAIL":
            continue

        cat = r.get("category", "")
        title = r.get("title", "")
        sev = r.get("severity_if_fail") or "medium"
        frac = r.get("pass_fraction")

        # Discovery: can agents find and identify the product?
        if cat in ("structured-data", "agent-access", "rendering",
                    "agent-search", "agent-navigation"):
            key = "discovery"
            label = "Agent can't find or identify the product"
        # Accuracy: does the agent get the facts right?
        elif cat in ("price-extraction", "price-legibility", "availability-extraction",
                      "identity-extraction", "agent-comparison"):
            key = "accuracy"
            label = "Agent gives wrong or missing information"
        # Interaction: can the agent help complete a purchase?
        elif cat in ("agent-interaction", "agent-checkout"):
            key = "interaction"
            label = "Agent can't help complete the purchase"
        # Policy: can the agent answer pre-purchase questions?
        elif cat in ("policy-extraction", "policy-legibility"):
            key = "confidence"
            label = "Agent can't answer pre-purchase questions"
        # Security
        elif cat == "security":
            key = "security"
            label = "Page vulnerable to agent manipulation"
        else:
            key = "other"
            label = "Other readiness issue"

        if key not in impacts:
            impacts[key] = {"label": label, "issues": [], "severity": sev}

        severity_weight = {"critical": 1.0, "high": 0.7, "medium": 0.4, "low": 0.2}[sev]
        failure_depth = 1.0 - (frac if frac is not None else 0.0)

        impacts[key]["issues"].append({
            "title": title,
            "severity": sev,
            "impact_weight": round(severity_weight * failure_depth, 2),
        })
        # Upgrade category severity to worst issue
        if severity_weight > {"critical": 1.0, "high": 0.7, "medium": 0.4, "low": 0.2}[
                impacts[key]["severity"]]:
            impacts[key]["severity"] = sev

    return impacts


def _compound_failure_rate(failure_impact: dict) -> float:
    """
    Estimate the probability an agent-assisted session fails.

    Each impact category contributes independently — if discovery fails,
    accuracy doesn't matter. We model this as:
      P(fail) = 1 - product(1 - p_i) for each category

    Category weights reflect how much each impacts conversion:
      discovery: 0.40 (can't find product = total loss)
      accuracy:  0.30 (wrong info = failed checkout or lost trust)
      interaction: 0.15 (can't add to cart = no purchase)
      confidence: 0.10 (can't answer questions = abandoned)
      security: 0.05 (manipulation risk)
    """
    category_weights = {
        "discovery": 0.40,
        "accuracy": 0.30,
        "interaction": 0.15,
        "confidence": 0.10,
        "security": 0.05,
    }

    survival = 1.0
    for key, data in failure_impact.items():
        cw = category_weights.get(key, 0.05)
        # Max impact weight from issues in this category
        max_issue_weight = max(i["impact_weight"] for i in data["issues"]) if data["issues"] else 0
        # P(this category causes failure)
        p_fail = cw * max_issue_weight
        survival *= (1 - p_fail)

    return round(1 - survival, 3)


def format_impact(impact: dict) -> str:
    """Human-readable impact summary for reports."""
    lines = []
    low = impact["estimated_monthly_loss"]["low"]
    high = impact["estimated_monthly_loss"]["high"]
    annual_low = impact["estimated_annual_loss"]["low"]
    annual_high = impact["estimated_annual_loss"]["high"]

    lines.append("ESTIMATED REVENUE IMPACT")
    lines.append(f"{'=' * 50}")
    lines.append("")
    lines.append(f"Monthly:  ${low:,} – ${high:,}")
    lines.append(f"Annual:   ${annual_low:,} – ${annual_high:,}")
    lines.append("")
    lines.append(f"Agent failure rate: {impact['agent_failure_rate']:.0%}")
    lines.append("")

    lines.append("Failure breakdown:")
    for key, data in impact["failure_breakdown"].items():
        lines.append(f"  {data['label']} ({data['severity']})")
        for issue in data["issues"]:
            lines.append(f"    - {issue['title']}")

    lines.append("")
    lines.append("⚠ CAVEAT: Traffic volume is estimated from product price, not measured.")
    lines.append("  Plug in your real monthly visits for an accurate figure.")
    lines.append("")
    lines.append("Assumptions:")
    for a in impact["assumptions"]:
        lines.append(f"  - {a}")

    return "\n".join(lines)

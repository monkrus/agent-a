#!/usr/bin/env python3
"""
intel.py — Agent Intelligence module.

Detects what AI agents interact with a store and how, giving the merchant
proof that we understand their agent ecosystem. This is the credibility
section of the report: "here's who's already hitting your store."

Detects:
  - Shopping/AI agent access rules (robots.txt per-agent analysis)
  - llms.txt / agent guidance content and protocols (UCP, Shop skill, MCP)
  - Support/chat agents running on the page (Gorgias, Zendesk, Intercom, etc.)
  - Agent commerce protocols (UCP endpoint, Shop Pay agent checkout)
  - Platform detection (Shopify, WooCommerce, etc.)
  - Structured data exposed to agents
"""
from __future__ import annotations

import re

from scorers import is_acp_discovery, is_ucp_profile, mentions_acp, mentions_ucp


# ---- Agent user-agents we look for in robots.txt --------------------------
KNOWN_AGENTS = {
    "gptbot": {"name": "GPTBot (OpenAI)", "type": "shopping/search", "org": "OpenAI"},
    "oai-searchbot": {"name": "OAI-SearchBot", "type": "search", "org": "OpenAI"},
    "chatgpt-user": {"name": "ChatGPT-User", "type": "shopping", "org": "OpenAI"},
    "google-extended": {"name": "Google-Extended", "type": "AI training", "org": "Google"},
    "googleother": {"name": "GoogleOther", "type": "AI/search", "org": "Google"},
    "perplexitybot": {"name": "PerplexityBot", "type": "search", "org": "Perplexity"},
    "claudebot": {"name": "ClaudeBot", "type": "AI training", "org": "Anthropic"},
    "anthropic-ai": {"name": "Anthropic-AI", "type": "AI training", "org": "Anthropic"},
    "ccbot": {"name": "CCBot", "type": "AI training", "org": "Common Crawl"},
    "bytespider": {"name": "Bytespider", "type": "AI training", "org": "ByteDance"},
    "cohere-ai": {"name": "Cohere-AI", "type": "AI training", "org": "Cohere"},
    "meta-externalagent": {"name": "Meta-ExternalAgent", "type": "AI", "org": "Meta"},
    "facebookbot": {"name": "FacebookBot", "type": "social/AI", "org": "Meta"},
    "amazonbot": {"name": "Amazonbot", "type": "shopping/search", "org": "Amazon"},
    "applebot-extended": {"name": "Applebot-Extended", "type": "AI", "org": "Apple"},
}

# ---- Chat / support agent widgets detectable from script URLs ---------------
# Each entry has a "src" pattern (matched against <script src="..."> URLs)
# and/or an "html" pattern (matched against the full page HTML with word
# boundaries). Agents with short generic names (ada, crisp, drift) use
# script-src-only detection to avoid false positives from UUIDs and other
# products' namespaces.
CHAT_AGENTS = {
    "gorgias":       {"name": "Gorgias",       "type": "support agent", "desc": "AI-powered e-commerce support",
                      "src": r"gorgias"},
    "zendesk":       {"name": "Zendesk",       "type": "support agent", "desc": "Customer service platform",
                      "src": r"zendesk|zopim"},
    "intercom":      {"name": "Intercom",      "type": "support agent", "desc": "AI customer messaging",
                      "src": r"intercom"},
    "drift":         {"name": "Drift",         "type": "sales agent",   "desc": "Conversational AI for sales",
                      "src": r"drift\.com|driftt\.com"},
    "tidio":         {"name": "Tidio",         "type": "chatbot",       "desc": "AI chatbot for e-commerce",
                      "src": r"tidio"},
    "crisp":         {"name": "Crisp",         "type": "chatbot",       "desc": "Customer messaging platform",
                      "src": r"crisp\.chat"},
    "livechat":      {"name": "LiveChat",      "type": "support agent", "desc": "Live chat + AI",
                      "src": r"livechatinc\.com"},
    "freshchat":     {"name": "Freshchat",     "type": "support agent", "desc": "Freshworks messaging",
                      "src": r"freshchat|freshworks"},
    "gladly":        {"name": "Gladly",        "type": "support agent", "desc": "People-centered customer service",
                      "src": r"gladly"},
    "kustomer":      {"name": "Kustomer",      "type": "support agent", "desc": "AI customer service CRM",
                      "src": r"kustomer"},
    "ada":           {"name": "Ada",           "type": "AI agent",      "desc": "AI-first customer service automation",
                      "src": r"ada\.cx|ada\.support"},
    "forethought":   {"name": "Forethought",   "type": "AI agent",      "desc": "Generative AI for support",
                      "src": r"forethought"},
    "dixa":          {"name": "Dixa",          "type": "support agent", "desc": "Conversational customer service",
                      "src": r"dixa"},
    "reamaze":       {"name": "Re:amaze",      "type": "support agent", "desc": "Helpdesk for e-commerce",
                      "src": r"reamaze"},
    "shopify-inbox": {"name": "Shopify Inbox", "type": "support agent", "desc": "Shopify native chat",
                      "src": r"shopify.*inbox"},
}


def analyze(page: dict, llms_txt_content: str | None = None) -> dict:
    """Run all detections on a fetched page. Returns intel dict."""
    intel = {
        "platform": _detect_platform(page),
        "agent_access": _analyze_robots(page),
        "llms_txt": _analyze_llms_txt(page, llms_txt_content),
        "chat_agents": _detect_chat_agents(page),
        "structured_data": _analyze_structured_data(page),
        "agent_commerce": _detect_agent_commerce(page, llms_txt_content),
        "agent_protocols": _detect_agent_protocols(page),
        "meta_directives": _analyze_meta_robots(page),
    }
    intel["summary"] = _build_summary(intel)
    return intel


def _detect_platform(page: dict) -> dict | None:
    html = (page.get("html", "") or "").lower()
    if re.search(r'\bshopify\b', html) or re.search(r'\bcdn\.shopify\.com\b', html) or re.search(r'\bmyshopify\.com\b', html):
        return {"name": "Shopify", "detail": "Shopify-powered storefront"}
    if "woocommerce" in html or "wp-content" in html:
        return {"name": "WooCommerce", "detail": "WordPress + WooCommerce"}
    if "bigcommerce" in html:
        return {"name": "BigCommerce", "detail": "BigCommerce storefront"}
    if "squarespace" in html:
        return {"name": "Squarespace", "detail": "Squarespace commerce"}
    if "magento" in html or "x-magento" in html:
        return {"name": "Magento", "detail": "Magento / Adobe Commerce"}
    return None


def _analyze_robots(page: dict) -> list[dict]:
    robots = page.get("robots") or ""
    if not robots:
        return []

    results = []
    # Split by User-agent blocks
    blocks = re.split(r"(?im)^user-agent:\s*", robots)
    for blk in blocks:
        if not blk.strip():
            continue
        lines = blk.strip().split("\n")
        ua_line = lines[0].strip().lower()

        for key, info in KNOWN_AGENTS.items():
            if key in ua_line or ua_line == key:
                rules = [l.strip() for l in lines[1:] if l.strip() and not l.strip().startswith("#")]
                blocked = any(re.match(r"(?i)disallow:\s*/\s*$", r) for r in rules)
                allowed_all = any(re.match(r"(?i)allow:\s*/\s*$", r) for r in rules)
                status = "blocked" if blocked else ("allowed" if allowed_all else "partial")
                results.append({
                    **info,
                    "ua": ua_line,
                    "status": status,
                    "rules": rules[:5],
                })
                break

    # Check wildcard rules for context
    for blk in blocks:
        if blk.strip().split("\n")[0].strip() == "*":
            rules = [l.strip() for l in blk.strip().split("\n")[1:] if l.strip() and not l.strip().startswith("#")]
            wildcard_blocked = any(re.match(r"(?i)disallow:\s*/\s*$", r) for r in rules)
            if wildcard_blocked:
                results.append({
                    "name": "All bots (wildcard)", "type": "all", "org": "—",
                    "ua": "*", "status": "blocked", "rules": rules[:5],
                })
            break

    return results


def _analyze_llms_txt(page: dict, content: str | None) -> dict:
    present = page.get("llms_txt", False)
    result = {"present": present, "protocols": [], "features": []}
    if not content:
        return result

    cl = content.lower()
    if mentions_ucp(cl):
        result["protocols"].append("UCP (Universal Commerce Protocol)")
    if "shop.app/skill" in cl or "shop skill" in cl:
        result["protocols"].append("Shop Skill (Shopify agent checkout)")
    if re.search(r"\bmcp\b", cl) or "model context protocol" in cl:
        result["protocols"].append("MCP (Model Context Protocol)")
    if mentions_acp(cl):
        result["protocols"].append("ACP (Agentic Commerce Protocol)")

    if "search_catalog" in cl or "product search" in cl:
        result["features"].append("Catalog search for agents")
    if "create_cart" in cl or "add to cart" in cl:
        result["features"].append("Agent cart creation")
    if "create_checkout" in cl or "checkout" in cl:
        result["features"].append("Agent checkout flow")
    if "/products/" in cl and ".json" in cl:
        result["features"].append("JSON product API")
    if "sitemap" in cl:
        result["features"].append("Sitemap exposed")
    if "refund" in cl or "return" in cl:
        result["features"].append("Policy links for agents")

    return result


def _detect_chat_agents(page: dict) -> list[dict]:
    html = (page.get("html", "") or "").lower()
    scripts = re.findall(r'<script[^>]{0,500}src=["\']([^"\']{1,500})["\']', html, re.I)
    script_urls = " ".join(scripts).lower()
    found = []

    for key, info in CHAT_AGENTS.items():
        src_pat = info.get("src")
        if src_pat and re.search(src_pat, script_urls):
            found.append({"name": info["name"], "type": info["type"],
                          "desc": info["desc"]})
            continue
        # Fallback: check HTML for function loaders like loadZendesk()
        # but only with a script-context pattern (function name or config key)
        loader_pat = re.compile(
            r'(?:load|init|setup|config)' + re.escape(key.replace("-", "")),
            re.I)
        if loader_pat.search(html):
            found.append({"name": info["name"], "type": info["type"],
                          "desc": info["desc"]})

    return found


def _analyze_structured_data(page: dict) -> dict:
    jsonld = page.get("jsonld", [])
    if not jsonld:
        return {"present": False, "types": []}

    types = []
    stack = list(jsonld)
    while stack:  # blocks may be arrays or wrap nodes in "@graph"
        obj = stack.pop()
        if isinstance(obj, list):
            stack.extend(obj)
            continue
        if not isinstance(obj, dict):
            continue
        if isinstance(obj.get("@graph"), list):
            stack.extend(obj["@graph"])
        t = obj.get("@type")
        if not t:
            continue
        if isinstance(t, list):
            types.extend(t)
        else:
            types.append(t)

    return {"present": True, "types": sorted(set(map(str, types))) or ["Untyped"], "count": len(jsonld)}


def _detect_agent_commerce(page: dict, llms_txt_content: str | None) -> list[dict]:
    protocols = []
    html = (page.get("html", "") or "").lower()

    # UCP: only call it active if /.well-known/ucp actually served a profile.
    if is_ucp_profile(page.get("ucp_profile")):
        protocols.append({
            "protocol": "UCP",
            "name": "Universal Commerce Protocol",
            "status": "active",
            "detail": "UCP discovery profile served at /.well-known/ucp",
        })
    elif "/.well-known/ucp" in html or (llms_txt_content and "/.well-known/ucp" in llms_txt_content.lower()):
        protocols.append({
            "protocol": "UCP",
            "name": "Universal Commerce Protocol",
            "status": "referenced",
            "detail": "/.well-known/ucp is referenced but did not serve a UCP profile",
        })

    # ACP: only active if /.well-known/acp.json served a discovery document.
    if is_acp_discovery(page.get("acp_discovery")):
        protocols.append({
            "protocol": "ACP",
            "name": "Agentic Commerce Protocol",
            "status": "active",
            "detail": "ACP discovery document served at /.well-known/acp.json",
        })

    # Check for Shop Pay / Shop Skill
    if "shop-js" in html or "shop.app" in html or "shopify-pay" in html:
        protocols.append({
            "protocol": "Shop Pay",
            "name": "Shopify Shop Pay",
            "status": "active",
            "detail": "Shop Pay agent checkout available",
        })

    if llms_txt_content and "shop.app/skill" in llms_txt_content.lower():
        protocols.append({
            "protocol": "Shop Skill",
            "name": "Shop Skill for Agents",
            "status": "recommended",
            "detail": "Store recommends agents install Shop Skill for purchasing",
        })

    return protocols


def _detect_agent_protocols(page: dict) -> list[dict]:
    """Detect emerging agent infrastructure protocols (MCP, OAuth, x402, markdown negotiation)."""
    protocols = []

    # MCP Server Card — /.well-known/mcp.json
    mcp = page.get("mcp_json")
    if mcp is None:
        pass  # not probed (local file mode)
    elif mcp:
        protocols.append({
            "protocol": "MCP",
            "name": "Model Context Protocol Server Card",
            "status": "active",
            "detail": "MCP server card found at /.well-known/mcp.json — agents can discover available tools.",
        })

    # OAuth discovery — /.well-known/oauth-authorization-server
    oauth = page.get("oauth_discovery")
    if oauth is None:
        pass
    elif oauth:
        issuer = oauth.get("issuer", "")
        protocols.append({
            "protocol": "OAuth",
            "name": "OAuth Authorization Server Discovery",
            "status": "active",
            "detail": f"OAuth discovery endpoint found — agents can authenticate via standard OAuth flow{' (issuer: ' + issuer + ')' if issuer else ''}.",
        })

    # Markdown content negotiation — Accept: text/markdown
    md = page.get("markdown_negotiation")
    if md is None:
        pass
    elif md and md.get("supports_markdown"):
        protocols.append({
            "protocol": "Markdown",
            "name": "Markdown Content Negotiation",
            "status": "active",
            "detail": "Site serves markdown when requested (Accept: text/markdown) — agents get clean, parseable content.",
        })

    # x402 / payment protocol signals — check HTML and llms.txt for references
    html = (page.get("html", "") or "").lower()
    llms = (page.get("llms_txt_content") or "").lower()
    has_x402 = "x402" in html or "x402" in llms or "402-receipt" in html
    if has_x402:
        protocols.append({
            "protocol": "x402",
            "name": "x402 Payment Protocol",
            "status": "referenced",
            "detail": "x402 payment protocol references found — site may support agent micropayments.",
        })

    return protocols


def _analyze_meta_robots(page: dict) -> dict:
    meta = page.get("meta", {})
    robots_meta = meta.get("robots", "")
    result = {"tag": robots_meta or None}
    if robots_meta:
        rl = robots_meta.lower()
        result["noindex"] = "noindex" in rl
        result["nofollow"] = "nofollow" in rl
    else:
        result["noindex"] = False
        result["nofollow"] = False
    return result


def _build_summary(intel: dict) -> list[str]:
    points = []

    p = intel.get("platform")
    if p:
        points.append(f"Platform: {p['name']}")

    access = intel.get("agent_access", [])
    blocked = [a for a in access if a["status"] == "blocked"]
    allowed = [a for a in access if a["status"] == "allowed"]
    if blocked:
        names = ", ".join(a["name"] for a in blocked[:3])
        points.append(f"Blocks {len(blocked)} AI agent(s) in robots.txt: {names}")
    if allowed:
        names = ", ".join(a["name"] for a in allowed[:3])
        points.append(f"Explicitly allows {len(allowed)} AI agent(s): {names}")
    if not blocked and not allowed and access:
        points.append("No AI agents specifically blocked or allowed in robots.txt")

    llms = intel.get("llms_txt", {})
    if llms.get("present"):
        protos = llms.get("protocols", [])
        if protos:
            points.append(f"llms.txt present with agent protocols: {', '.join(protos)}")
        else:
            points.append("llms.txt present (basic agent guidance)")

    commerce = intel.get("agent_commerce", [])
    active = [c for c in commerce if c.get("status") == "active"]
    if active:
        names = ", ".join(c["protocol"] for c in active)
        points.append(f"Agent commerce enabled: {names}")
    referenced = [c for c in commerce if c.get("status") == "referenced"]
    if referenced:
        names = ", ".join(c["protocol"] for c in referenced)
        points.append(f"Agent commerce referenced but not verified: {names}")

    ap = intel.get("agent_protocols", [])
    if ap:
        names = ", ".join(p["protocol"] for p in ap)
        points.append(f"Agent infrastructure protocols: {names}")

    chat = intel.get("chat_agents", [])
    if chat:
        names = ", ".join(c["name"] for c in chat)
        points.append(f"Support/chat agent(s) detected: {names}")

    sd = intel.get("structured_data", {})
    if sd.get("present"):
        points.append(f"Structured data: {', '.join(sd['types'])}")
    else:
        points.append("No structured data (JSON-LD) found — agents have no machine-readable product info")

    meta = intel.get("meta_directives", {})
    if meta.get("noindex"):
        points.append("Page has noindex directive — search agents will skip this page")

    return points

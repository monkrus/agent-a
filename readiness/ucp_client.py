"""UCP (Universal Commerce Protocol) client used by RDY-048.

Three jobs:
  1. Build agent-a's UCP *platform profile* (served by app.py). Shopify's
     UCP endpoints fetch it (meta.ucp-agent.profile) before answering
     catalog calls. Only read-only catalog capabilities are advertised.
  2. Sign requests with RFC 9421 HTTP Message Signatures (ECDSA P-256),
     per the UCP signatures spec (ucp.dev 2026-08-25): components
     @method @authority @path content-digest content-type ucp-agent,
     raw r||s signature encoding, public key published in the profile's
     top-level keys[] array.
  3. Look up the scanned product through the store's UCP MCP endpoint so the
     scorer can compare UCP's name/price/stock with the page.

Env:
  UCP_SIGNING_KEY        PEM EC P-256 private key (literal "\\n" allowed).
                         Unset -> requests go unsigned (Shopify "Anonymous").
  UCP_AGENT_PROFILE_URL  Public URL of the profile (default: Railway app).
  UCP_COMPARE            "1" enables the live catalog lookup during scans
                         (default off - see Shopify API terms before enabling
                         for batch use).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import time
from functools import lru_cache
from urllib.parse import urlparse

UCP_VERSION = "2026-08-25"
_SPEC = f"https://ucp.dev/{UCP_VERSION}/specification"
DEFAULT_PROFILE_URL = "https://agent-a.up.railway.app/ucp/agent-profile.json"
PROFILE_PATH = "/ucp/agent-profile.json"


def profile_url() -> str:
    return os.environ.get("UCP_AGENT_PROFILE_URL", DEFAULT_PROFILE_URL)


def compare_enabled() -> bool:
    return os.environ.get("UCP_COMPARE", "").strip().lower() in ("1", "true", "yes")


# ---- keys -------------------------------------------------------------------

def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


@lru_cache(maxsize=1)
def _private_key():
    pem = os.environ.get("UCP_SIGNING_KEY", "").strip()
    if not pem:
        return None
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key = serialization.load_pem_private_key(pem.replace("\\n", "\n").encode(),
                                             password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
        raise ValueError("UCP_SIGNING_KEY must be an EC P-256 private key")
    return key


def public_jwk() -> dict | None:
    """Public JWK for the signing key; kid = RFC 7638 thumbprint."""
    key = _private_key()
    if key is None:
        return None
    nums = key.public_key().public_numbers()
    x = _b64url(nums.x.to_bytes(32, "big"))
    y = _b64url(nums.y.to_bytes(32, "big"))
    # RFC 7638: required members, lexicographic order, no whitespace
    canon = json.dumps({"crv": "P-256", "kty": "EC", "x": x, "y": y},
                       separators=(",", ":"), sort_keys=True)
    kid = _b64url(hashlib.sha256(canon.encode()).digest())
    return {"kid": kid, "kty": "EC", "crv": "P-256", "x": x, "y": y,
            "use": "sig", "alg": "ES256"}


def platform_profile() -> dict:
    cap = [{"version": UCP_VERSION, "spec": f"{_SPEC}/shopping/catalog/"}]
    doc = {
        "ucp": {
            "version": UCP_VERSION,
            "services": {
                "dev.ucp.shopping": [{
                    "version": UCP_VERSION,
                    "spec": f"{_SPEC}/overview/",
                    "transport": "mcp",
                    "schema": f"https://ucp.dev/{UCP_VERSION}/services/shopping/mcp.openrpc.json",
                }],
            },
            "capabilities": {
                "dev.ucp.shopping.catalog.search": cap,
                "dev.ucp.shopping.catalog.lookup": cap,
                # ask_business ("Ask a question about this store") is only
                # exposed when both sides declare dev.ucp.common.ask
                # (observed: "Tool not found: ask_business" without it).
                "dev.ucp.common.ask": [{"version": UCP_VERSION,
                                        "spec": f"{_SPEC}/common/ask/"}],
            },
            "payment_handlers": {},
        }
    }
    jwk = public_jwk()
    if jwk:
        doc["keys"] = [jwk]
    return doc


# ---- RFC 9421 signing -------------------------------------------------------

_COMPONENTS = ("@method", "@authority", "@path", "content-digest",
               "content-type", "ucp-agent")


def _authority(url: str) -> str:
    p = urlparse(url)
    host = (p.hostname or "").lower()
    default = {"https": 443, "http": 80}.get(p.scheme)
    return host if p.port in (None, default) else f"{host}:{p.port}"


def signature_base(method: str, url: str, headers: dict, params: str) -> str:
    p = urlparse(url)
    values = {
        "@method": method.upper(),
        "@authority": _authority(url),
        "@path": p.path or "/",
        "content-digest": headers["Content-Digest"],
        "content-type": headers["Content-Type"],
        "ucp-agent": headers["UCP-Agent"],
    }
    lines = [f'"{c}": {values[c]}' for c in _COMPONENTS]
    lines.append(f'"@signature-params": {params}')
    return "\n".join(lines)


def build_headers(url: str, body: bytes, now: int | None = None) -> dict:
    """Request headers; adds Signature-Input/Signature when a key is set."""
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "UCP-Agent": f'profile="{profile_url()}"',
        "Content-Digest": "sha-256=:" + base64.b64encode(hashlib.sha256(body).digest()).decode() + ":",
    }
    key, jwk = _private_key(), public_jwk()
    if key is None:
        return headers
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    created = int(now if now is not None else time.time())
    params = ("(" + " ".join(f'"{c}"' for c in _COMPONENTS) + ")"
              + f';created={created};keyid="{jwk["kid"]}"')
    base = signature_base("POST", url, headers, params)
    r, s = decode_dss_signature(key.sign(base.encode(), ec.ECDSA(hashes.SHA256())))
    raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")   # RFC 9421 §3.3.1
    headers["Signature-Input"] = f"sig1={params}"
    headers["Signature"] = "sig1=:" + base64.b64encode(raw).decode() + ":"
    return headers


# ---- MCP calls --------------------------------------------------------------

def call_tool(endpoint: str, name: str, arguments: dict, timeout: int = 20) -> dict:
    """Call a UCP MCP tool. Returns {"http": int, "result": dict|None,
    "error": dict|None}. Never raises on network errors."""
    from fetch import _safe_request, _UnsafeURLError
    import requests
    args = {"meta": {"ucp-agent": {"profile": profile_url()}}, **arguments}
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": name, "arguments": args}},
                      separators=(",", ":")).encode()
    try:
        r = _safe_request("POST", endpoint, headers=build_headers(endpoint, body),
                          timeout=timeout, data=body)
    except (requests.exceptions.RequestException, _UnsafeURLError) as e:
        return {"http": 0, "result": None, "error": {"message": str(e)[:200]}}
    out = {"http": r.status_code, "result": None, "error": None}
    try:
        d = r.json()
    except ValueError:
        out["error"] = {"message": f"non-JSON response (HTTP {r.status_code})"}
        return out
    if "error" in d:
        out["error"] = d["error"]
        return out
    res = d.get("result") or {}
    # Store endpoints return JSON text in content[0].text; Shopify's Global
    # Catalog returns it as MCP structuredContent (both observed live).
    if isinstance(res.get("structuredContent"), dict):
        out["result"] = res["structuredContent"]
        return out
    try:
        out["result"] = json.loads(res["content"][0]["text"])
    except (KeyError, IndexError, TypeError, ValueError):
        out["error"] = {"message": "unexpected MCP result shape"}
    return out


ASK_QUESTIONS = {
    "returns": "What is your return policy? How many days do I have to return an item?",
    "shipping": "How much does standard shipping cost{where} and how long does delivery take?",
}
# Ask about the store's own market (from the page's priceCurrency), not
# always the US: Cozey (CAD) was asked about US shipping in an early test.
_COUNTRY_BY_CURRENCY = {"USD": "the US", "CAD": "Canada", "GBP": "the UK",
                        "AUD": "Australia", "NZD": "New Zealand"}


def _questions_for(page: dict) -> dict:
    cur = ""
    try:
        from shopper import _jsonld_offers
        _, off = _jsonld_offers(page)
        cur = str((off or {}).get("priceCurrency") or "").upper()
    except Exception:
        pass
    country = _COUNTRY_BY_CURRENCY.get(cur)
    where = f" in {country}" if country else ""
    return {k: q.format(where=where) for k, q in ASK_QUESTIONS.items()}


def ask_for_page(page: dict, timeout: int = 60) -> dict:
    """RDY-049: ask the store's own agent (UCP ask_business) the policy
    questions a shopper's agent would ask. Returns {"status": ...}; status is
    one of disabled, no_ucp, rate_limited, error, ok."""
    if not compare_enabled():
        return {"status": "disabled"}
    endpoint = mcp_endpoint(page.get("ucp_profile"))
    if not endpoint:
        return {"status": "no_ucp"}
    signed = _private_key() is not None
    answers = {}
    questions = _questions_for(page)
    for key, question in questions.items():
        res = call_tool(endpoint, "ask_business", {"ask": {"query": question}}, timeout)
        if res["http"] == 429:
            return {"status": "rate_limited", "endpoint": endpoint, "signed": signed}
        if res["error"] or not res["result"]:
            return {"status": "error", "endpoint": endpoint, "signed": signed,
                    "http": res["http"], "error": res["error"]}
        answers[key] = ((res["result"].get("answer") or {}).get("plain") or "").strip()
    return {"status": "ok", "endpoint": endpoint, "signed": signed,
            "questions": questions, "answers": answers}


def mcp_endpoint(ucp_profile) -> str | None:
    try:
        for svc in ucp_profile["ucp"]["services"]["dev.ucp.shopping"]:
            if svc.get("transport") == "mcp" and svc.get("endpoint"):
                return svc["endpoint"]
    except (KeyError, TypeError):
        pass
    return None


def _handle(url: str) -> str | None:
    m = re.search(r"/products/([^/?#]+)", url or "")
    return m.group(1).lower() if m else None


def _trim(p: dict) -> dict:
    return {
        "id": p.get("id"), "title": p.get("title"), "handle": p.get("handle"),
        "url": p.get("url"), "price_range": p.get("price_range"),
        "variants": [{"title": v.get("title"), "price": v.get("price"),
                      "available": (v.get("availability") or {}).get("available")}
                     for v in (p.get("variants") or [])],
    }


def lookup_for_page(page: dict, target_url: str, timeout: int = 20) -> dict:
    """Find the scanned product via the store's UCP catalog.

    Returns {"status": ..., ...}. status is one of: disabled, no_ucp,
    not_product_page, found, not_found, rate_limited, error.
    """
    if not compare_enabled():
        return {"status": "disabled"}
    endpoint = mcp_endpoint(page.get("ucp_profile"))
    if not endpoint:
        return {"status": "no_ucp"}
    handle = _handle(target_url)
    if not handle:
        return {"status": "not_product_page"}
    from shopper import _jsonld_offers
    prod, _ = _jsonld_offers(page)
    queries = []
    if prod and prod.get("name"):
        queries.append(str(prod["name"]))
    queries.append(handle.replace("-", " "))
    signed = _private_key() is not None
    last = None
    for q in queries:
        res = call_tool(endpoint, "search_catalog", {"catalog": {"query": q}}, timeout)
        last = res
        if res["http"] == 429:
            return {"status": "rate_limited", "endpoint": endpoint, "signed": signed}
        if res["error"] or not res["result"]:
            continue
        for p in res["result"].get("products") or []:
            if (p.get("handle") or "").lower() == handle or _handle(p.get("url")) == handle:
                return {"status": "found", "endpoint": endpoint, "signed": signed,
                        "query": q, "product": _trim(p)}
    if last and last["error"]:
        return {"status": "error", "endpoint": endpoint, "signed": signed,
                "http": last["http"], "error": last["error"]}
    return {"status": "not_found", "endpoint": endpoint, "signed": signed,
            "queries": queries}

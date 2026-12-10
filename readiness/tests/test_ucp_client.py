"""agent-a's UCP platform profile, RFC 9421 request signing, and RDY-048."""
import base64
import hashlib
import json
import pathlib
import sys

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import scorers  # noqa: E402
import ucp_client  # noqa: E402


def _pem():
    k = ec.generate_private_key(ec.SECP256R1())
    return k.private_bytes(serialization.Encoding.PEM,
                           serialization.PrivateFormat.PKCS8,
                           serialization.NoEncryption()).decode()


@pytest.fixture
def signing_key(monkeypatch):
    monkeypatch.setenv("UCP_SIGNING_KEY", _pem().replace("\n", "\\n"))
    monkeypatch.setenv("UCP_AGENT_PROFILE_URL", "https://agent.example/ucp/agent-profile.json")
    ucp_client._private_key.cache_clear()
    yield
    ucp_client._private_key.cache_clear()


@pytest.fixture
def no_key(monkeypatch):
    monkeypatch.delenv("UCP_SIGNING_KEY", raising=False)
    ucp_client._private_key.cache_clear()
    yield
    ucp_client._private_key.cache_clear()


# ---- profile ----------------------------------------------------------------

class TestProfile:
    def test_spec_shape_and_read_only(self, no_key):
        doc = ucp_client.platform_profile()
        assert scorers.is_ucp_profile(doc)
        assert doc["ucp"]["payment_handlers"] == {}   # required, may be empty
        # read-only only: catalog + ask; never cart/checkout/order
        assert set(doc["ucp"]["capabilities"]) == {
            "dev.ucp.shopping.catalog.search", "dev.ucp.shopping.catalog.lookup",
            "dev.ucp.common.ask"}
        assert "keys" not in doc

    def test_keys_published_when_signing(self, signing_key):
        doc = ucp_client.platform_profile()
        (jwk,) = doc["keys"]
        assert jwk["kty"] == "EC" and jwk["crv"] == "P-256" and jwk["alg"] == "ES256"
        assert "d" not in jwk            # never publish the private part

    def test_kid_is_rfc7638_thumbprint(self, signing_key):
        jwk = ucp_client.public_jwk()
        canon = json.dumps({k: jwk[k] for k in ("crv", "kty", "x", "y")},
                           separators=(",", ":"), sort_keys=True)
        want = base64.urlsafe_b64encode(hashlib.sha256(canon.encode()).digest()).rstrip(b"=").decode()
        assert jwk["kid"] == want

    def test_served_by_app(self, no_key):
        import app as appmod
        r = appmod.app.test_client().get(ucp_client.PROFILE_PATH)
        assert r.status_code == 200
        assert scorers.is_ucp_profile(r.get_json())

    def test_not_served_at_store_path(self):
        """/.well-known/ucp is where stores publish; agent-a isn't a store."""
        import app as appmod
        assert appmod.app.test_client().get("/.well-known/ucp").status_code == 404


# ---- signing (verified by an independent RFC 9421 verifier) -----------------

def _parse_sig_input(v):
    label, rest = v.split("=", 1)
    comps = rest[rest.index("(") + 1:rest.index(")")].split()
    comps = [c.strip('"') for c in comps]
    params = dict(p.split("=", 1) for p in rest[rest.index(")") + 1:].strip(";").split(";"))
    return label, comps, {k: v.strip('"') for k, v in params.items()}, rest


def _verify(url, body, headers, jwk):
    from urllib.parse import urlparse
    assert headers["Content-Digest"] == "sha-256=:" + base64.b64encode(hashlib.sha256(body).digest()).decode() + ":"
    label, comps, params, raw_params = _parse_sig_input(headers["Signature-Input"])
    assert params["keyid"] == jwk["kid"]
    u = urlparse(url)
    vals = {"@method": "POST", "@authority": u.netloc.lower(), "@path": u.path,
            "content-digest": headers["Content-Digest"],
            "content-type": headers["Content-Type"], "ucp-agent": headers["UCP-Agent"]}
    base = "\n".join(f'"{c}": {vals[c]}' for c in comps) + f'\n"@signature-params": {raw_params}'
    sig = base64.b64decode(headers["Signature"].split("=:", 1)[1].rstrip(":"))
    assert len(sig) == 64                         # raw r||s, not DER
    r, s = int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")
    pad = lambda x: base64.urlsafe_b64decode(x + "=" * (-len(x) % 4))  # noqa: E731
    pub = ec.EllipticCurvePublicNumbers(int.from_bytes(pad(jwk["x"]), "big"),
                                        int.from_bytes(pad(jwk["y"]), "big"),
                                        ec.SECP256R1()).public_key()
    pub.verify(encode_dss_signature(r, s), base.encode(), ec.ECDSA(hashes.SHA256()))
    return comps


class TestSigning:
    URL = "https://shop.example/api/ucp/mcp"
    BODY = b'{"jsonrpc":"2.0","id":1,"method":"tools/call"}'

    def test_signature_verifies(self, signing_key):
        h = ucp_client.build_headers(self.URL, self.BODY, now=1765000000)
        comps = _verify(self.URL, self.BODY, h, ucp_client.public_jwk())
        assert comps == ["@method", "@authority", "@path", "content-digest",
                         "content-type", "ucp-agent"]
        assert h["UCP-Agent"] == 'profile="https://agent.example/ucp/agent-profile.json"'

    def test_tampered_body_fails(self, signing_key):
        from cryptography.exceptions import InvalidSignature
        h = ucp_client.build_headers(self.URL, self.BODY, now=1765000000)
        h["Content-Digest"] = "sha-256=:" + base64.b64encode(hashlib.sha256(b"x").digest()).decode() + ":"
        with pytest.raises(InvalidSignature):
            _verify(self.URL, b"x", h, ucp_client.public_jwk())

    def test_unsigned_without_key(self, no_key):
        h = ucp_client.build_headers(self.URL, self.BODY)
        assert "Signature" not in h and "UCP-Agent" in h and "Content-Digest" in h


# ---- RDY-048 scorer ---------------------------------------------------------

def _page(name="The Daily Flat - Black", price="100.00", avail="https://schema.org/InStock",
          ucp=None, cur="USD"):
    jl = {"@type": "Product", "name": name,
          "offers": {"@type": "Offer", "price": price, "priceCurrency": cur, "availability": avail}}
    return {"url": "https://shop.example/products/daily-flat", "jsonld": [jl], "ucp_product": ucp}


def _found(title="The Daily Flat - Black", lo=10000, hi=10000, avail=(True,), cur="USD"):
    return {"status": "found", "signed": True, "endpoint": "https://s.myshopify.com/api/ucp/mcp",
            "product": {"title": title,
                        "price_range": {"min": {"amount": lo, "currency": cur},
                                        "max": {"amount": hi, "currency": cur}},
                        "variants": [{"title": "5", "available": a} for a in avail]}}


class TestRdy048:
    def test_all_match_passes(self):
        v, d = scorers.static_ucp_consistency(_page(ucp=_found()))
        assert v == "PASS" and "signed request" in d

    def test_price_mismatch_fails_with_both_values(self):
        v, d = scorers.static_ucp_consistency(_page(price="80.00", ucp=_found()))
        assert v == "FAIL"
        assert "UCP says 100.00 USD" in d and "page product data says 80.0" in d

    def test_price_within_variant_range_passes(self):
        v, _ = scorers.static_ucp_consistency(_page(price="95", ucp=_found(lo=9000, hi=12000)))
        assert v == "PASS"

    def test_stock_contradiction_fails(self):
        v, d = scorers.static_ucp_consistency(
            _page(avail="https://schema.org/OutOfStock", ucp=_found(avail=(True, False))))
        assert v == "FAIL" and "1 of 2" in d

    def test_name_word_order_is_a_match(self):
        v, _ = scorers.static_ucp_consistency(_page(name="Black The Daily Flat", ucp=_found()))
        assert v == "PASS"

    def test_name_mismatch_fails(self):
        v, d = scorers.static_ucp_consistency(_page(name="Dining Set Collection", ucp=_found()))
        assert v == "FAIL" and "Dining Set Collection" in d

    def test_currency_difference_not_compared(self):
        v, d = scorers.static_ucp_consistency(_page(price="150", cur="CAD", ucp=_found()))
        assert v == "PASS" and "not compared" in d

    def test_zero_decimal_currency(self):
        v, _ = scorers.static_ucp_consistency(_page(price="1500", cur="JPY", ucp=_found(lo=1500, hi=1500, cur="JPY")))
        assert v == "PASS"

    @pytest.mark.parametrize("status", ["disabled", "no_ucp", "not_product_page",
                                        "rate_limited", "not_found", "error"])
    def test_non_found_states_are_unknown(self, status):
        v, _ = scorers.static_ucp_consistency(_page(ucp={"status": status}))
        assert v == "UNKNOWN"

    def test_local_mode_unknown(self):
        v, _ = scorers.static_ucp_consistency(_page(ucp=None))
        assert v == "UNKNOWN"


# ---- rate-limited probes are UNKNOWN, not FAIL -------------------------------

class TestProbeBlocked:
    def _p(self, http):
        return {"url": "https://shop.example/products/x", "html": "", "llms_txt_content": "",
                "agent_probe_status": 200, "mcp_json": None, "a2a_agent_card": None,
                "ucp_profile": None, "acp_discovery": None, "_probe_http": http}

    def test_rdy041_429_unknown(self):
        v, d = scorers.static_agent_skills(self._p({"ucp_profile": 429, "acp_discovery": 404}))
        assert v == "UNKNOWN" and "HTTP 429" in d

    def test_rdy041_404_fails(self):
        v, _ = scorers.static_agent_skills(self._p({"ucp_profile": 404, "acp_discovery": 404}))
        assert v == "FAIL"

    def test_rdy034_and_037_429_unknown(self):
        p = self._p({"mcp_json": 429, "a2a_agent_card": 503})
        assert scorers.static_mcp_server_card(p)[0] == "UNKNOWN"
        assert scorers.static_a2a_agent_card(p)[0] == "UNKNOWN"


# ---- lookup_for_page --------------------------------------------------------

class TestLookup:
    PROFILE = {"ucp": {"version": "x", "services": {"dev.ucp.shopping": [
        {"transport": "mcp", "endpoint": "https://s.myshopify.com/api/ucp/mcp"}]}}}

    def test_disabled_by_default(self, monkeypatch):
        monkeypatch.delenv("UCP_COMPARE", raising=False)
        assert ucp_client.lookup_for_page({}, "https://x/products/a")["status"] == "disabled"

    def test_matches_on_handle(self, monkeypatch, no_key):
        monkeypatch.setenv("UCP_COMPARE", "1")
        calls = []

        def fake(endpoint, name, arguments, timeout=20):
            calls.append(arguments["catalog"]["query"])
            return {"http": 200, "error": None, "result": {"products": [
                {"title": "Other", "handle": "other", "url": "https://s/products/other"},
                {"title": "Flat", "handle": "daily-flat", "url": "https://s/products/daily-flat",
                 "price_range": {}, "variants": []}]}}
        monkeypatch.setattr(ucp_client, "call_tool", fake)
        page = {"ucp_profile": self.PROFILE,
                "jsonld": [{"@type": "Product", "name": "The Daily Flat",
                            "offers": {"price": "1"}}]}
        r = ucp_client.lookup_for_page(page, "https://shop.example/products/daily-flat?variant=1")
        assert r["status"] == "found" and r["product"]["handle"] == "daily-flat"
        assert calls == ["The Daily Flat"]

    def test_429_is_rate_limited(self, monkeypatch, no_key):
        monkeypatch.setenv("UCP_COMPARE", "1")
        monkeypatch.setattr(ucp_client, "call_tool",
                            lambda *a, **k: {"http": 429, "error": {"message": "x"}, "result": None})
        r = ucp_client.lookup_for_page({"ucp_profile": self.PROFILE, "jsonld": []},
                                       "https://shop.example/products/a")
        assert r["status"] == "rate_limited"


class TestErrorShapes:
    def test_string_error_data(self):
        """Shopify signature errors put a plain string in error.data (live, Dec 2026)."""
        up = {"status": "error", "error": {"code": -32000, "message": "AuthenticationFailed",
                                           "data": "HTTP signature error: signature_invalid"}}
        v, d = scorers.static_ucp_consistency(_page(ucp=up))
        assert v == "UNKNOWN" and "signature_invalid" in d

    def test_dict_error_data(self):
        up = {"status": "error", "error": {"message": "UCP discovery failed",
                                           "data": {"code": "profile_unreachable"}}}
        v, d = scorers.static_ucp_consistency(_page(ucp=up))
        assert v == "UNKNOWN" and "profile_unreachable" in d


class TestBatchNeverComparesUcp:
    def test_batch_forces_ucp_compare_off(self, monkeypatch):
        import importlib
        monkeypatch.setenv("UCP_COMPARE", "1")
        sys.modules.pop("batch", None)
        importlib.import_module("batch")
        import os
        assert os.environ["UCP_COMPARE"] == "0"
        assert ucp_client.compare_enabled() is False


class TestResultShapes:
    def _resp(self, payload):
        class R:
            status_code = 200
            def json(self_inner):
                return payload
        return R()

    def test_structured_content(self, monkeypatch, no_key):
        """Global Catalog returns result.structuredContent (live, Dec 2026)."""
        import fetch
        monkeypatch.setattr(fetch, "_safe_request", lambda *a, **k: self._resp(
            {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"products": [1]}}}))
        r = ucp_client.call_tool("https://catalog.example/mcp", "search_catalog", {})
        assert r["result"] == {"products": [1]} and r["error"] is None

    def test_text_content(self, monkeypatch, no_key):
        import fetch
        monkeypatch.setattr(fetch, "_safe_request", lambda *a, **k: self._resp(
            {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "{\"products\": []}"}]}}))
        r = ucp_client.call_tool("https://s.example/mcp", "search_catalog", {})
        assert r["result"] == {"products": []}


# ---- RDY-049: the store's own agent vs. its pages ---------------------------

def _ask_page(returns_ans, shipping_ans, ret_text="", ship_text="", page_text=""):
    site = {"returns": [{"url": "https://s.example/policies/refund-policy", "text": ret_text}] if ret_text else [],
            "shipping": [{"url": "https://s.example/pages/shipping", "text": ship_text}] if ship_text else [],
            "http": {}}
    return {"text": page_text, "ucp_ask": {
        "status": "ok", "signed": True, "endpoint": "https://s.myshopify.com/api/ucp/mcp",
        "answers": {"returns": returns_ans, "shipping": shipping_ans}, "site": site}}


# Answer wording as observed live (Dec 2026)
RET_30 = "Merchandise may be returned for a refund or exchange within 30 days of delivery."
SHIP_UNKNOWN = "The store's information does not specify U.S. shipping costs or delivery times."
SITE_RET = "Merchandise may be returned for refund or exchange within 30 days of delivery."
SITE_SHIP = "Free Shipping 5-8 business days once processed. Standard ($8) 3-5 business days once processed."


class TestRdy049:
    def test_agent_doesnt_know_but_site_does_fails(self):
        v, d = scorers.static_vendor_agent_answers(_ask_page(RET_30, SHIP_UNKNOWN, SITE_RET, SITE_SHIP))
        assert v == "FAIL"
        assert "does not specify" in d and "5-8 business days" in d
        assert "Matched: return window 30 days" in d

    def test_all_consistent_passes(self):
        v, d = scorers.static_vendor_agent_answers(_ask_page(
            RET_30, "Standard shipping is $8 and takes 3-5 business days.", SITE_RET, SITE_SHIP))
        assert v == "PASS" and "$8.00" in d

    def test_wrong_return_window_fails(self):
        v, d = scorers.static_vendor_agent_answers(_ask_page(
            "You can return items within 14 days.", "", SITE_RET))
        assert v == "FAIL" and "14 days" in d and "30" in d

    def test_unsupported_shipping_price_fails(self):
        v, d = scorers.static_vendor_agent_answers(_ask_page(
            RET_30, "Standard shipping costs $12.", SITE_RET, SITE_SHIP))
        assert v == "FAIL" and "$12.00" in d

    def test_banner_evidence_is_labelled(self):
        banner = "Free Shipping on Domestic Orders $75+ Sign Up for Email"
        v, d = scorers.static_vendor_agent_answers(_ask_page(
            RET_30, SHIP_UNKNOWN, SITE_RET, ship_text=banner, page_text=banner))
        assert v == "FAIL"
        assert "your site's banner says \"Free Shipping on Domestic Orders $75+\"" in d

    def test_pages_blocked_is_unknown(self):
        p = _ask_page(RET_30, SHIP_UNKNOWN)
        p["ucp_ask"]["site"]["http"] = {"https://s.example/policies/refund-policy": 429}
        v, d = scorers.static_vendor_agent_answers(p)
        assert v == "UNKNOWN" and "429" in d

    def test_nothing_comparable_is_unknown(self):
        v, _ = scorers.static_vendor_agent_answers(_ask_page(
            "We have a generous policy.", "Ships quickly.", "Contact us.", "Questions? Email us."))
        assert v == "UNKNOWN"

    @pytest.mark.parametrize("status", ["disabled", "no_ucp", "rate_limited", "error"])
    def test_non_ok_states_unknown(self, status):
        v, _ = scorers.static_vendor_agent_answers({"ucp_ask": {"status": status}})
        assert v == "UNKNOWN"


class TestAskForPage:
    PROFILE = TestLookup.PROFILE

    def test_disabled_by_default(self, monkeypatch):
        monkeypatch.delenv("UCP_COMPARE", raising=False)
        assert ucp_client.ask_for_page({})["status"] == "disabled"

    def test_collects_both_answers(self, monkeypatch, no_key):
        monkeypatch.setenv("UCP_COMPARE", "1")
        asked = []

        def fake(endpoint, name, arguments, timeout=20):
            asked.append((name, arguments["ask"]["query"]))
            return {"http": 200, "error": None, "result": {"answer": {"plain": "ans " + str(len(asked))}}}
        monkeypatch.setattr(ucp_client, "call_tool", fake)
        r = ucp_client.ask_for_page({"ucp_profile": self.PROFILE})
        assert r["status"] == "ok" and r["answers"] == {"returns": "ans 1", "shipping": "ans 2"}
        assert all(n == "ask_business" for n, _ in asked)

    def test_tool_not_found_is_error(self, monkeypatch, no_key):
        monkeypatch.setenv("UCP_COMPARE", "1")
        monkeypatch.setattr(ucp_client, "call_tool", lambda *a, **k: {
            "http": 200, "result": None,
            "error": {"code": -32602, "message": "Invalid params", "data": "Tool not found: ask_business"}})
        r = ucp_client.ask_for_page({"ucp_profile": self.PROFILE})
        assert r["status"] == "error"
        v, d = scorers.static_vendor_agent_answers({"ucp_ask": r})
        assert v == "UNKNOWN" and "Tool not found" in d


class TestPolicyPageDiscovery:
    def test_login_return_to_not_a_returns_page(self, monkeypatch):
        import fetch
        got = []

        class R:
            status_code = 404
            text = ""
        monkeypatch.setattr(fetch, "_safe_get", lambda url, **k: (got.append(url), R())[1])
        page = {"links": [("/customer_authentication/login?return_to=%2Fproducts%2Fx", "Log in"),
                          ("/pages/shipping", "Shipping"), ("/pages/returns", "Returns")]}
        fetch._policy_texts(page, "https://s.example/products/x", 5)
        assert not any("login" in u for u in got)
        assert "https://s.example/pages/shipping" in got and "https://s.example/pages/returns" in got


class TestRdy049PerTopic:
    """Live answers (Dec 2026) that answer one shipping topic but not the other."""

    def test_free_shipping_answered_time_vague_on_site_passes(self):
        # Cozey: agent gives cost (free) and says timeframe unspecified; the
        # site itself only says "within a few days" -> no miss.
        ans = ("Cozey offers free shipping across all 10 Canadian provinces. Additional costs and "
               "exceptions may apply in very remote areas that delivery partners cannot access. "
               "The store's information does not specify a standard delivery timeframe.")
        site = ("Cozey offers free shipping across all 10 Canadian provinces. Shipping times vary "
                "depending on stock availability, but delivery is typically expected within a few "
                "days once your order is shipped.")
        v, d = scorers.static_vendor_agent_answers(_ask_page(RET_30, ans, SITE_RET, site))
        assert v == "PASS", d
        assert "free shipping" in d

    def test_cost_unknown_with_processing_time_still_fails(self):
        # SKIMS: agent mentions processing days but says cost unspecified;
        # banner states free shipping over $75 -> cost miss.
        ans = ("The store's information does not specify the cost of standard shipping in the U.S. "
               "Standard-shipping orders may take up to 7 business days to process; the total "
               "delivery time is not specified.")
        banner = "Free Shipping on Domestic Orders $75+ Sign Up for Email"
        v, d = scorers.static_vendor_agent_answers(_ask_page(RET_30, ans, SITE_RET, banner, banner))
        assert v == "FAIL" and "shipping cost" in d

    def test_time_unknown_but_site_gives_range_fails(self):
        ans = "Shipping is free. The store's information does not specify delivery times."
        site = "Free Shipping 5-8 business days once processed."
        v, d = scorers.static_vendor_agent_answers(_ask_page(RET_30, ans, SITE_RET, site))
        assert v == "FAIL" and "shipping time" in d and "5-8 business days" in d


class TestQuestionsAndDiscovery:
    def test_shipping_question_follows_currency(self):
        def pg(cur):
            return {"jsonld": [{"@type": "Product", "name": "x",
                                "offers": {"price": "1", "priceCurrency": cur}}]}
        assert "in Canada" in ucp_client._questions_for(pg("CAD"))["shipping"]
        assert "in the US" in ucp_client._questions_for(pg("USD"))["shipping"]
        q = ucp_client._questions_for(pg("EUR"))["shipping"]
        assert " in " not in q.split("cost")[1].split("and")[0]

    def test_shop_subdomain_fallback(self, monkeypatch):
        """Headless store: main domain 404, shop.<domain> serves UCP (cozey.ca, Dec 2026)."""
        import fetch
        prof = {"ucp": {"version": "2026-08-25", "services": {}}}

        def fake_probe(page, key, url, timeout):
            page[key] = prof if url.startswith("https://shop.example.ca/") else None
            page.setdefault("_probe_http", {})[key] = 200 if page[key] else 404
        monkeypatch.setattr(fetch, "_probe_json", fake_probe)
        page = {}
        fetch._probe_ucp(page, "https://www.example.ca", 5)
        assert page["ucp_profile"] == prof
        assert page["ucp_profile_url"] == "https://shop.example.ca/.well-known/ucp"
        assert page["_probe_http"]["ucp_profile"] == 404     # main domain status kept
        v, d = scorers.static_agent_skills({"url": "https://www.example.ca/p", "html": "",
                                            "llms_txt_content": "", "agent_probe_status": 200,
                                            **page})
        assert v == "PASS" and "not on www.example.ca" in d

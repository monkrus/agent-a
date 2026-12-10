"""UCP (Universal Commerce Protocol) and ACP (Agentic Commerce Protocol)
detection: RDY-041 scorer and intel.py."""
import sys
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import scorers  # noqa: E402
import intel  # noqa: E402


def _page(**kw):
    base = {"html": "", "llms_txt_content": "", "agent_probe_status": 200,
            "mcp_json": None, "ucp_profile": None}
    base.update(kw)
    return base


# ---- RDY-041 scorer --------------------------------------------------------

class TestRdy041:
    def test_ucp_profile_endpoint_passes(self):
        v, d = scorers.static_agent_skills(_page(
            ucp_profile={"ucp": {"version": "2026-08-25", "services": {}}}))
        assert v == "PASS"
        assert "/.well-known/ucp" in d

    def test_non_ucp_json_at_endpoint_ignored(self):
        """A catch-all route returning unrelated JSON is not a UCP profile."""
        v, _ = scorers.static_agent_skills(_page(ucp_profile={"error": "not found"}))
        assert v == "FAIL"

    def test_profile_without_ucp_member_ignored(self):
        """Spec requires a top-level `ucp` member."""
        v, _ = scorers.static_agent_skills(_page(
            ucp_profile={"services": {}, "capabilities": {}}))
        assert v == "FAIL"

    def test_ucp_member_missing_version_ignored(self):
        v, _ = scorers.static_agent_skills(_page(ucp_profile={"ucp": {"services": {}}}))
        assert v == "FAIL"

    def test_ucp_list_json_ignored(self):
        v, _ = scorers.static_agent_skills(_page(ucp_profile=[1, 2]))
        assert v == "FAIL"

    def test_universal_commerce_protocol_full_name(self):
        v, d = scorers.static_agent_skills(_page(
            html="<p>We support the Universal Commerce Protocol.</p>"))
        assert v == "PASS"
        assert "not verified" in d

    def test_agentic_commerce_protocol_full_name(self):
        v, d = scorers.static_agent_skills(_page(
            llms_txt_content="Checkout via the Agentic Commerce Protocol."))
        assert v == "PASS"
        assert "ACP" in d

    def test_hyphenated_names(self):
        for text in ("agentic-commerce-protocol", "universal_commerce_protocol"):
            v, _ = scorers.static_agent_skills(_page(html=text))
            assert v == "PASS", text

    def test_profile_wins_over_mention(self):
        _, d = scorers.static_agent_skills(_page(
            html="<p>UCP</p>", ucp_profile={"ucp": {"version": "x", "services": {}}}))
        assert "not verified" not in d


# ---- intel.py --------------------------------------------------------------

class TestIntelLlmsTxt:
    def test_substrings_do_not_match(self):
        r = intel._analyze_llms_txt(
            {"llms_txt": True},
            "Designed by MacPherson. Ships in UCPVC. See our mcpherson line.")
        assert r["protocols"] == []

    def test_real_mentions_match(self):
        r = intel._analyze_llms_txt(
            {"llms_txt": True},
            "Supports UCP, ACP and MCP.")
        assert "UCP (Universal Commerce Protocol)" in r["protocols"]
        assert "ACP (Agentic Commerce Protocol)" in r["protocols"]
        assert "MCP (Model Context Protocol)" in r["protocols"]


class TestIntelAgentCommerce:
    def _ucp(self, page, llms=None):
        return [p for p in intel._detect_agent_commerce(page, llms)
                if p["protocol"] == "UCP"]

    def test_live_profile_is_active(self):
        r = self._ucp({"html": "", "ucp_profile": {"ucp": {"version": "x", "services": {}}}})
        assert r and r[0]["status"] == "active"

    def test_reference_only_is_not_active(self):
        r = self._ucp({"html": '<link href="/.well-known/ucp">', "ucp_profile": None})
        assert r and r[0]["status"] == "referenced"

    def test_nothing_detected(self):
        assert self._ucp({"html": "<p>hi</p>", "ucp_profile": None}) == []


# ---- ACP discovery (/.well-known/acp.json) ---------------------------------

# Shape of the "Minimal Response (Direct Seller)" example in the ACP repo's
# rfcs/rfc.discovery.md.
ACP_MINIMAL = {
    "protocol": {"name": "acp", "version": "2025-09-29",
                 "supported_versions": ["2025-09-29"]},
    "api_base_url": "https://merchant.example.com/api",
    "transports": ["rest"],
    "capabilities": {"services": ["checkout"]},
}


class TestAcpDiscovery:
    def test_discovery_doc_passes(self):
        v, d = scorers.static_agent_skills(_page(acp_discovery=ACP_MINIMAL))
        assert v == "PASS"
        assert "/.well-known/acp.json" in d

    def test_wrong_protocol_name_ignored(self):
        doc = dict(ACP_MINIMAL, protocol={"name": "ucp", "version": "x"})
        v, _ = scorers.static_agent_skills(_page(acp_discovery=doc))
        assert v == "FAIL"

    def test_missing_api_base_url_ignored(self):
        doc = {k: v for k, v in ACP_MINIMAL.items() if k != "api_base_url"}
        v, _ = scorers.static_agent_skills(_page(acp_discovery=doc))
        assert v == "FAIL"

    def test_mention_only_is_not_verified(self):
        _, d = scorers.static_agent_skills(_page(html="<p>We support ACP.</p>"))
        assert "ACP (mentioned, endpoint not verified)" in d

    def test_intel_active(self):
        r = [p for p in intel._detect_agent_commerce(
            {"html": "", "ucp_profile": None, "acp_discovery": ACP_MINIMAL}, None)
            if p["protocol"] == "ACP"]
        assert r and r[0]["status"] == "active"

    def test_intel_absent(self):
        r = [p for p in intel._detect_agent_commerce(
            {"html": "", "ucp_profile": None, "acp_discovery": None}, None)
            if p["protocol"] == "ACP"]
        assert r == []


# ---- agent-a's own UCP platform profile (/.well-known/ucp) -----------------

class TestOwnPlatformProfile:
    def test_served_and_spec_shaped(self):
        import app as appmod
        r = appmod.app.test_client().get("/.well-known/ucp")
        assert r.status_code == 200
        doc = r.get_json()
        assert scorers.is_ucp_profile(doc)
        # spec: payment_handlers is required, MUST be present even when empty
        assert doc["ucp"]["payment_handlers"] == {}

    def test_read_only_capabilities(self):
        import app as appmod
        caps = appmod.UCP_PLATFORM_PROFILE["ucp"]["capabilities"]
        assert set(caps) == {"dev.ucp.shopping.catalog.search",
                             "dev.ucp.shopping.catalog.lookup"}

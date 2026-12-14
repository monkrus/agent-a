#!/usr/bin/env python3
"""
fetch.py — the readiness scanner's "adapter".

In the agent-audit track an adapter speaks to an agent. Here it speaks to a
SITE: given a URL (or a local HTML file for offline tests), return a normalized
`page` dict that both the static probes and the simulated shopper consume.

    page = {
      "url", "status", "html", "text",        # raw + stripped text
      "jsonld": [ ...parsed objects... ],      # all application/ld+json blocks
      "meta": { "og:title", "product:price:amount", ... },
      "title",
      "llms_txt": bool, "robots": str|None,    # only populated for real URLs
    }

Network note: JS-only sites (price rendered client-side) will look "empty" to
this fetcher — which is the correct signal, since most agents/crawlers also do
not run JS. For JS-heavy targets, point `fetch_rendered` at a rendering backend
(ListingIQ already uses Apify; wire that in clients work, not here).
"""
from __future__ import annotations
import ipaddress
import json
import re
import socket
import sys
import time
from html.parser import HTMLParser
from urllib.parse import urlparse, urljoin


# ---- SSRF protection --------------------------------------------------------
def _is_safe_url(url: str) -> bool:
    """Reject URLs targeting private/loopback/link-local/reserved IPs.

    Only http/https allowed. Resolves hostname via DNS and checks every
    returned IP against ipaddress safety predicates.
    """
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    hostname = parsed.hostname
    if not hostname:
        return False
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return _resolve_is_safe(hostname, port)


class _UnsafeURLError(ValueError):
    """Raised when a URL targets a private/internal host."""
    pass


MAX_BODY_BYTES = 8 * 1024 * 1024  # never buffer more than this per response


def _ip_unsafe(ip) -> bool:
    """True for any address an outbound fetch must never reach: private,
    loopback, link-local (incl. cloud metadata 169.254.169.254), reserved,
    carrier-grade NAT (100.64/10), multicast, unspecified — anything that is
    not globally routable. IPv4-mapped IPv6 is unwrapped first."""
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return (not ip.is_global) or ip.is_multicast or ip.is_unspecified


def _resolve_is_safe(hostname: str, port: int = 443) -> bool:
    """Check if a hostname resolves to a safe (non-private) IP.

    Factored out of _is_safe_url so Playwright route guards can reuse it.
    """
    try:
        infos = socket.getaddrinfo(hostname, port)
    except socket.gaierror:
        return False
    for family, _type, _proto, _canon, sockaddr in infos:
        if _ip_unsafe(ipaddress.ip_address(sockaddr[0])):
            return False
    return True


# ---- Connect-time guard (closes DNS rebinding + unguarded fetches) ---------
# _is_safe_url resolves the hostname, then requests/urllib3 resolves it again
# when connecting — a TTL-0 rebinding domain can answer "public" to the first
# lookup and "127.0.0.1" to the second. This guard replaces urllib3's
# create_connection: it resolves once, rejects the connection if ANY address
# is unsafe, and connects to the vetted IP literal (no second lookup). It
# covers every requests/urllib3 connection in the process, including redirect
# hops and helper fetches outside this module.
def _install_connect_guard():
    try:
        import urllib3.util.connection as _uc
    except ImportError:  # pragma: no cover
        return
    if getattr(_uc.create_connection, "_agenta_guard", False):
        return
    _orig = _uc.create_connection

    def _guarded_create_connection(address, *args, **kwargs):
        host, port = address[0], address[1]
        infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        addrs = []
        for _fam, _t, _p, _c, sockaddr in infos:
            ip = ipaddress.ip_address(sockaddr[0].split("%")[0])
            if _ip_unsafe(ip):
                raise _UnsafeURLError(
                    f"blocked connection to non-public address {sockaddr[0]} for {host}")
            addrs.append(sockaddr[0])
        last_err = None
        for ip_literal in dict.fromkeys(addrs):
            try:
                return _orig((ip_literal, port), *args, **kwargs)
            except OSError as e:
                last_err = e
        raise last_err or OSError(f"could not connect to {host}")

    _guarded_create_connection._agenta_guard = True
    _uc.create_connection = _guarded_create_connection


def _check_response_ip(response) -> None:
    """Post-connect DNS rebinding check.

    After a request completes, verify the actual connected IP is safe.
    This closes the TOCTOU window between _is_safe_url (resolve) and
    the actual connection (which may hit a different IP if DNS changes).
    """
    try:
        sock = response.raw._connection.sock
        if sock is None:
            return
        peer = sock.getpeername()
        if peer:
            ip = ipaddress.ip_address(peer[0])
            if _ip_unsafe(ip):
                raise _UnsafeURLError(
                    f"DNS rebinding detected: resolved to private IP {peer[0]}")
    except _UnsafeURLError:
        raise  # re-raise SSRF detection, don't swallow it
    except (AttributeError, OSError, TypeError, ValueError):
        # Socket may be closed or unavailable — can't check, proceed
        pass


def _safe_request(method, url, headers=None, timeout=30, max_redirects=5, **kwargs):
    """HTTP request that re-runs _is_safe_url on every redirect hop.

    Supports GET, HEAD, POST. All outbound requests in fetch.py must go
    through this function (or _safe_get) so every hop is SSRF-checked.
    """
    import requests as _req
    current = url
    for _ in range(max_redirects):
        if not _is_safe_url(current):
            raise _UnsafeURLError(f"unsafe redirect target: {current}")
        kwargs.setdefault("stream", True)
        r = _req.request(method, current, headers=headers, timeout=timeout,
                         allow_redirects=False, **kwargs)
        if r.is_redirect or r.is_permanent_redirect:
            loc = r.headers.get("Location", "")
            current = urljoin(current, loc)
            if isinstance(r, _req.Response):
                r.close()
            continue
        if isinstance(r, _req.Response) and kwargs.get("stream") and not r._content_consumed:
            _read_capped(r, timeout)
        r.url = current
        _check_response_ip(r)
        return r
    raise _UnsafeURLError("too many redirects")


def _read_capped(r, timeout):
    """Buffer a streamed response body with a byte cap and a wall-clock
    deadline. requests' timeout is per socket read, so a slow-drip server
    could otherwise hold a worker thread for a very long time, and a huge
    body could exhaust memory. Over-cap bodies are truncated."""
    import time as _t
    deadline = _t.monotonic() + max(5, timeout)
    buf = bytearray()
    try:
        for chunk in r.iter_content(chunk_size=65536):
            buf.extend(chunk)
            if len(buf) >= MAX_BODY_BYTES or _t.monotonic() > deadline:
                break
    finally:
        r.close()
    r._content = bytes(buf[:MAX_BODY_BYTES])
    r._content_consumed = True


def _safe_get(url, headers=None, timeout=30, max_redirects=5):
    """GET that re-runs _is_safe_url on every redirect hop."""
    return _safe_request("GET", url, headers=headers, timeout=timeout,
                         max_redirects=max_redirects)


# ---- Per-URL fetch cache (prevents rate-limit garbage on rapid rescans) ------
# Keyed on the full normalized URL (scheme + host + path + kept query), not
# just the domain — otherwise two different product pages on the same domain
# would return the first page's data. Per-process; acceptable in multi-worker
# gthread mode since each process has its own cache (item 4 note).
_fetch_cache: dict[str, tuple[float, dict]] = {}  # url -> (timestamp, page)
CACHE_TTL = 120  # seconds
_CACHE_MAX = 200  # evict oldest when exceeded


# ---- minimal HTML -> text + meta + jsonld --------------------------------
class _Extract(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text_parts: list[str] = []
        self.meta: dict[str, str] = {}
        self.jsonld_raw: list[str] = []
        self.links: list[tuple[str, str]] = []  # (href, anchor_text)
        self.images: list[str] = []  # product image URLs/srcs
        self._in_script_ld = False
        self._skip_depth = 0
        self._cur_href = None
        self._cur_anchor: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style"):
            self._skip_depth += 1
            if tag == "script" and a.get("type", "").strip() == "application/ld+json":
                self._in_script_ld = True
                self._ld_buf = []
        elif tag == "meta":
            key = a.get("property") or a.get("name")
            if key and "content" in a:
                self.meta[key.lower()] = a["content"]
        elif tag == "a" and a.get("href"):
            self._cur_href = a["href"]
            self._cur_anchor = []
        elif tag == "img" and self._skip_depth == 0:
            src = a.get("src") or a.get("data-src") or ""
            if src:
                self.images.append(src)

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip_depth = max(0, self._skip_depth - 1)
            if self._in_script_ld:
                self.jsonld_raw.append("".join(self._ld_buf))
                self._in_script_ld = False
        elif tag == "a" and self._cur_href is not None:
            self.links.append((self._cur_href, " ".join(self._cur_anchor).strip()))
            self._cur_href = None
            self._cur_anchor = []

    def handle_data(self, data):
        if self._in_script_ld:
            self._ld_buf.append(data)
            return
        if self._skip_depth > 0:
            return
        s = data.strip()
        if s:
            self.text_parts.append(s)
            if self._cur_href is not None:
                self._cur_anchor.append(s)


def _extract_images(parser_images, meta, jsonld, url):
    """Collect product image URLs from HTML img tags, og:image, and JSON-LD.

    Deduplicates by URL, prioritizes og:image and JSON-LD images first.
    Returns up to 5 unique image URLs (absolute where possible).
    """
    seen = set()
    images = []

    def _add(src):
        if not src or src in seen:
            return
        # Make absolute if relative
        if url and not src.startswith(("http://", "https://", "data:")):
            src = urljoin(url, src)
        if src.startswith("data:"):
            return
        if src not in seen:
            seen.add(src)
            images.append(src)

    # 1. og:image (highest priority — the brand's chosen hero image)
    _add(meta.get("og:image"))

    # 2. JSON-LD image field
    for obj in jsonld:
        if not isinstance(obj, dict):
            continue
        img = obj.get("image")
        if isinstance(img, str):
            _add(img)
        elif isinstance(img, list):
            for i in img:
                _add(i if isinstance(i, str) else (i.get("url") if isinstance(i, dict) else None))
        elif isinstance(img, dict):
            _add(img.get("url"))

    # 3. HTML img tags (from parser)
    for src in parser_images:
        _add(src)

    return images[:5]


def _parse_html(html: str, url: str = "") -> dict:
    p = _Extract()
    try:
        p.feed(html)
    except Exception:
        pass
    jsonld = []
    for raw in p.jsonld_raw:
        try:
            obj = json.loads(raw)
            jsonld.extend(obj if isinstance(obj, list) else [obj])
        except Exception:
            continue
    title = ""
    m = re.search(r"<title[^>]{0,500}>([^<]{0,500})</title>", html, re.I)
    if m:
        title = re.sub(r"\s+", " ", m.group(1)).strip()
    images = _extract_images(p.images, p.meta, jsonld, url)
    return {
        "url": url,
        "html": html,
        "text": "\n".join(p.text_parts),
        "jsonld": jsonld,
        "meta": p.meta,
        "title": title or p.meta.get("og:title", ""),
        "links": p.links,
        "images": images,
    }


def _playwright_ssrf_guard(route):
    """Playwright route handler that aborts requests to private/reserved IPs."""
    req_url = route.request.url
    try:
        parsed = urlparse(req_url)
        if parsed.scheme not in ("http", "https"):
            route.abort("blockedbyclient")
            return
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if parsed.hostname and not _resolve_is_safe(parsed.hostname, port):
            route.abort("blockedbyclient")
            return
    except Exception:
        route.abort("blockedbyclient")
        return
    route.continue_()


import threading as _threading

# Chromium is heavy (CPU/RAM). Cap concurrent renders per worker process so
# attacker-chosen JS-heavy or 429-returning pages can't pile up browsers.
_RENDER_SLOTS = _threading.BoundedSemaphore(2)


def _fetch_rendered(url: str, timeout: int = 30) -> dict | None:
    """Fetch URL with Playwright headless browser. Returns parsed page or None."""
    if not _is_safe_url(url):
        return None
    if not _RENDER_SLOTS.acquire(timeout=15):
        return None  # renderer busy — fall back to the raw HTML
    try:
        return _fetch_rendered_inner(url, timeout)
    finally:
        _RENDER_SLOTS.release()


def _block_websockets(ctx) -> None:
    """Scanner browsers never need WebSockets; route guards don't see them."""
    route_ws = getattr(ctx, "route_web_socket", None)
    if route_ws:
        try:
            route_ws("**/*", lambda ws: ws.close())
        except Exception:
            pass


def _fetch_rendered_inner(url: str, timeout: int = 30) -> dict | None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            ctx = browser.new_context(
                user_agent="agent-a-readiness-scanner/0.1 (+contact)",
                service_workers="block")
            _block_websockets(ctx)
            pg = ctx.new_page()
            # SSRF guard: intercept all requests and abort if target is private
            pg.route("**/*", _playwright_ssrf_guard)
            pg.goto(url, timeout=timeout * 1000, wait_until="domcontentloaded")
            # Wait for JS to render product content
            pg.wait_for_timeout(3000)
            html = pg.content()
            browser.close()
        return _parse_html(html, url)
    except Exception:
        return None


def fetch(target: str, timeout: int = 30, ucp_lookup: bool = True) -> dict:
    """Fetch a URL or read a local .html file -> normalized page dict.

    ucp_lookup=False skips RDY-048's live UCP catalog call (bulk callers);
    otherwise it runs only when UCP_COMPARE is enabled."""
    import os
    render = os.environ.get("RENDER", "").lower() == "playwright"

    if re.match(r"^https?://", target):
        # SSRF guard: reject private/loopback/link-local/metadata IPs
        if not _is_safe_url(target):
            raise _UnsafeURLError(f"URL targets a private or reserved IP: {target}")
        # Check cache — prevent garbage results from rapid repeated scans
        cache_key = target  # full URL, not just domain
        cached = _fetch_cache.get(cache_key)
        if cached:
            ts, cached_page = cached
            if time.time() - ts < CACHE_TTL:
                page = dict(cached_page)
                page["_cached"] = True
                return page
            else:
                del _fetch_cache[cache_key]
        import requests  # local import so offline/file mode needs no network dep
        headers = {"User-Agent": "agent-a-readiness-scanner/0.1 (+contact)"}
        try:
            r = _safe_get(target, headers=headers, timeout=timeout)
        except (requests.exceptions.RequestException, _UnsafeURLError) as e:
            return {"url": target, "status": 0, "html": "", "text": "",
                    "jsonld": [], "meta": {}, "title": "", "links": [],
                    "images": [],
                    "llms_txt": False, "llms_txt_content": None, "robots": None,
                    "cart_api": None, "checkout_probe": None,
                    "checkout_html": None, "homepage_html": None,
                    "sitemap_xml": None, "mcp_json": None,
                    "oauth_discovery": None, "markdown_negotiation": None,
                    "agent_verification": None, "a2a_agent_card": None,
                    "ucp_profile": None, "ucp_profile_url": None, "acp_discovery": None, "ucp_product": None,
                    "ucp_ask": None,
                    "auth_md": None, "link_headers": None, "dns_aid": None,
                    "cart_rate_test": None, "admin_exposure": None,
                    "fetch_time_ms": None,
                    "agent_probe_status": None, "_fetch_error": str(e)}
        # If rate-limited (429), fall back to Playwright (real browser UA)
        if r.status_code == 429:
            rendered = _fetch_rendered(target, timeout)
            if rendered and rendered.get("html"):
                page = _parse_html(rendered["html"], target)
                page["status"] = 200
                page["rendered_html"] = rendered["html"]
                page["rendered_text"] = rendered["text"]
                page["rendered_title"] = rendered["title"]
                page["rendered_jsonld"] = rendered["jsonld"]
                page["rendered_links"] = rendered["links"]
                page["rendered_meta"] = rendered["meta"]
                page["_429_recovered"] = True
                _hl429 = (page.get("html") or "").lower()
                if re.search(r'\bshopify\b', _hl429) or re.search(r'["\'/:.]cdn\.shopify\.com\b', _hl429) or re.search(r'["\'/:.]myshopify\.com\b', _hl429):
                    page["_platform_name"] = "Shopify"
                else:
                    page["_platform_name"] = None
                final_url = target
                origin = f"{urlparse(final_url).scheme}://{urlparse(final_url).netloc}"
                llms_txt, llms_present = _probe_text(urljoin(origin, "/llms.txt"), timeout)
                page["llms_txt"] = llms_present
                page["llms_txt_content"] = llms_txt
                page["robots"] = _get_text(urljoin(origin, "/robots.txt"), timeout)
                page["cart_api"] = _probe_ok(urljoin(origin, "/cart/add.js"), timeout)
                page["checkout_probe"] = _probe_checkout(urljoin(origin, "/checkout"), timeout)
                page["checkout_html"] = page["checkout_probe"]["html"] if page["checkout_probe"] else None
                page["homepage_html"] = _get_text(origin + "/", timeout)
                page["sitemap_xml"] = _get_text(urljoin(origin, "/sitemap.xml"), timeout)
                _probe_json(page, "mcp_json", urljoin(origin, "/.well-known/mcp.json"), timeout)
                page["oauth_discovery"] = _get_json(urljoin(origin, "/.well-known/oauth-authorization-server"), timeout)
                page["markdown_negotiation"] = _probe_markdown_negotiation(target, timeout)
                _probe_json(page, "agent_verification", urljoin(origin, "/.well-known/agent-verification"), timeout)
                _probe_json(page, "a2a_agent_card", urljoin(origin, "/.well-known/agent.json"), timeout)
                _probe_ucp(page, origin, timeout)
                _probe_json(page, "acp_discovery", urljoin(origin, "/.well-known/acp.json"), timeout)
                page["ucp_product"] = (_ucp_lookup(page, final_url) if ucp_lookup
                                     else {"status": "disabled"})
                page["ucp_ask"] = (_ucp_ask(page, final_url, timeout) if ucp_lookup
                                   else {"status": "disabled"})
                page["auth_md"] = _get_text(urljoin(origin, "/auth.md"), timeout)
                page["link_headers"] = _probe_link_headers(target, timeout)
                page["dns_aid"] = _probe_dns_aid(urlparse(final_url).netloc)
                page["cart_rate_test"] = _probe_cart_rate(urljoin(origin, "/cart/add.js"), timeout)
                page["admin_exposure"] = _probe_admin_paths(origin, timeout)
                page["fetch_time_ms"] = None  # not measurable after 429 recovery
                # Don't assume 429 on our scanner UA means agents are blocked —
                # run the real multi-UA probe (GPTBot, ClaudeBot, etc.)
                probe = _probe_as_agent(target, timeout)
                page["agent_probe_status"] = probe["status"]
                page["agent_probe_detail"] = probe
                page["_initial_429"] = True  # record that our scanner was rate-limited
                return page

        page = _parse_html(r.text, target)
        page["status"] = r.status_code
        # Lightweight platform detection for scorer use
        _hl = (page.get("html") or "").lower()
        if re.search(r'\bshopify\b', _hl) or re.search(r'["\'/:.]cdn\.shopify\.com\b', _hl) or re.search(r'["\'/:.]myshopify\.com\b', _hl):
            page["_platform_name"] = "Shopify"
        else:
            page["_platform_name"] = None
        # Use final URL after redirects for origin (e.g. http->https)
        final_url = r.url
        origin = f"{urlparse(final_url).scheme}://{urlparse(final_url).netloc}"
        # T11: probe as agents BEFORE the ~20-request burst below, so the
        # scan's own traffic doesn't trip a rate limit that gets blamed on
        # agent blocking.
        probe = _probe_as_agent(target, timeout)
        page["agent_probe_status"] = probe["status"]
        page["agent_probe_detail"] = probe
        # RDY-049: load the return/shipping pages BEFORE the probe burst below;
        # fetched after it, rate-limited stores answer 429 (seen on rothys.com).
        if ucp_lookup and _ucp_compare_enabled():
            page["_policy_texts"] = _policy_texts(page, final_url, timeout)
        llms_txt, llms_present = _probe_text(urljoin(origin, "/llms.txt"), timeout)
        page["llms_txt"] = llms_present
        page["llms_txt_content"] = llms_txt
        page["robots"] = _get_text(urljoin(origin, "/robots.txt"), timeout)
        page["cart_api"] = _probe_ok(urljoin(origin, "/cart/add.js"), timeout)
        page["checkout_probe"] = _probe_checkout(urljoin(origin, "/checkout"), timeout)
        page["checkout_html"] = page["checkout_probe"]["html"] if page["checkout_probe"] else None
        page["homepage_html"] = _get_text(origin + "/", timeout)
        page["sitemap_xml"] = _get_text(urljoin(origin, "/sitemap.xml"), timeout)
        _probe_json(page, "mcp_json", urljoin(origin, "/.well-known/mcp.json"), timeout)
        page["oauth_discovery"] = _get_json(urljoin(origin, "/.well-known/oauth-authorization-server"), timeout)
        page["markdown_negotiation"] = _probe_markdown_negotiation(target, timeout)
        _probe_json(page, "agent_verification", urljoin(origin, "/.well-known/agent-verification"), timeout)
        _probe_json(page, "a2a_agent_card", urljoin(origin, "/.well-known/agent.json"), timeout)
        _probe_ucp(page, origin, timeout)
        _probe_json(page, "acp_discovery", urljoin(origin, "/.well-known/acp.json"), timeout)
        page["ucp_product"] = (_ucp_lookup(page, final_url) if ucp_lookup
                                     else {"status": "disabled"})
        page["ucp_ask"] = (_ucp_ask(page, final_url, timeout) if ucp_lookup
                           else {"status": "disabled"})
        page["auth_md"] = _get_text(urljoin(origin, "/auth.md"), timeout)
        page["link_headers"] = _probe_link_headers(target, timeout)
        page["dns_aid"] = _probe_dns_aid(urlparse(final_url).netloc)
        page["cart_rate_test"] = _probe_cart_rate(urljoin(origin, "/cart/add.js"), timeout)
        page["admin_exposure"] = _probe_admin_paths(origin, timeout)
        page["fetch_time_ms"] = int(r.elapsed.total_seconds() * 1000)

        # Rendered DOM: Playwright fetch for JS-heavy sites
        # Auto-enable if Playwright is installed and page looks JS-heavy,
        # or always when RENDER=playwright
        should_render = render
        if not should_render:
            # Auto-detect: if page is JS-heavy, try rendered fetch
            html_len = len(page.get("html", ""))
            if html_len > 100:
                import re as _re
                scripts = _re.findall(r"<script[^>]{0,500}>.*?</script>",
                                      page["html"], _re.I | _re.DOTALL)
                script_len = sum(len(s) for s in scripts)
                if script_len / html_len > 0.50:
                    should_render = True
                    page["_auto_render"] = True
        if should_render:
            rendered = _fetch_rendered(target, timeout)
            if rendered:
                page["rendered_html"] = rendered["html"]
                page["rendered_text"] = rendered["text"]
                page["rendered_title"] = rendered["title"]
                page["rendered_jsonld"] = rendered["jsonld"]
                page["rendered_links"] = rendered["links"]
                page["rendered_meta"] = rendered["meta"]
        # Cache successful fetch for this URL
        if page.get("status") == 200:
            # Evict oldest entries when cache exceeds max size
            if len(_fetch_cache) >= _CACHE_MAX:
                oldest_key = min(_fetch_cache, key=lambda k: _fetch_cache[k][0])
                del _fetch_cache[oldest_key]
            _fetch_cache[cache_key] = (time.time(), page)
    else:
        # Local file mode (CLI only, not web-facing)
        safe_name = os.path.basename(target)
        local_dir = os.path.realpath(os.path.dirname(target) or ".")
        fpath = os.path.realpath(os.path.join(local_dir, safe_name))
        if not fpath.startswith(local_dir):
            raise ValueError(f"Path traversal blocked: {target}")
        if not os.path.isfile(fpath):
            raise FileNotFoundError(f"Local file not found: {fpath}")
        _, ext = os.path.splitext(fpath)
        if ext not in (".html", ".htm", ".txt"):
            raise ValueError(f"Unsupported file type: {ext}")
        with open(fpath, "r", encoding="utf-8") as f:
            html = f.read()
        page = _parse_html(html, target)
        page["status"] = 200
        page["_platform_name"] = None
        page["_local_file"] = True
        page["llms_txt"] = None   # unknowable from a single local file
        page["llms_txt_content"] = None
        page["robots"] = None
        page["cart_api"] = None
        page["checkout_probe"] = None
        page["checkout_html"] = None
        page["homepage_html"] = None
        page["sitemap_xml"] = None
        page["mcp_json"] = None
        page["oauth_discovery"] = None
        page["markdown_negotiation"] = None
        page["agent_verification"] = None
        page["a2a_agent_card"] = None
        page["ucp_profile"] = None
        page["acp_discovery"] = None
        page["ucp_product"] = None
        page["ucp_ask"] = None
        page["ucp_profile_url"] = None
        page["auth_md"] = None
        page["link_headers"] = None
        page["dns_aid"] = None
        page["cart_rate_test"] = None
        page["admin_exposure"] = None
        page["fetch_time_ms"] = None
        page["agent_probe_status"] = None
    return page


def _probe_single_ua(url: str, ua: str, timeout: int) -> dict:
    """Probe the URL with a single bot UA, 2-of-3 vote to reduce flakiness.

    Returns a dict with:
      status: HTTP status code (majority vote) or None
      readable_words: word count of response body (0 = challenge/empty)
      challenge: True if response looks like a WAF/bot challenge page
      inconclusive: True if all attempts timed out or failed
    """
    result = {"status": None, "readable_words": 0, "challenge": False,
              "inconclusive": False}

    statuses = []
    last_response = None
    for _ in range(3):
        try:
            r = _safe_get(url, timeout=timeout,
                          headers={"User-Agent": ua})
            statuses.append(r.status_code)
            last_response = r
        except _UnsafeURLError:
            result["inconclusive"] = True
            return result
        except Exception:
            statuses.append(None)
        if len(statuses) >= 2 and statuses.count(statuses[0]) >= 2:
            break  # early exit on agreement

    # Majority vote: pick the most common status
    valid = [s for s in statuses if s is not None]
    if not valid:
        result["inconclusive"] = True
        return result

    from collections import Counter
    result["status"] = Counter(valid).most_common(1)[0][0]

    if last_response is not None:
        try:
            result["retry_after"] = int(last_response.headers.get("Retry-After", ""))
        except (TypeError, ValueError, AttributeError):
            result["retry_after"] = None

    # Analyze response body for challenge signatures and readable content
    if last_response is not None:
        body = last_response.text or ""
        import re as _re
        # Strip tags for word count
        text = _re.sub(r"<[^>]{1,500}>", " ", body)
        words = len(text.split())
        result["readable_words"] = words

        # Detect common WAF/bot challenge pages
        # Match against visible text (tags stripped), not raw HTML — script
        # tags, attributes, and comments contain false-positive keywords
        # (e.g. Shopify's <script id="captcha-bootstrap"> on every store).
        tl = text.lower()
        challenge_sigs = ("cf-challenge", "challenge-platform",
                          "checking your browser", "please verify",
                          "access denied", "bot detection", "ddos protection",
                          "captcha")
        matched = [sig for sig in challenge_sigs if sig in tl]
        # Real challenge pages are thin (< 500 words of visible content).
        # A 5000-word product page mentioning "access denied" in its
        # privacy policy is not a challenge.
        if matched and words < 500:
            result["challenge"] = True
            result["challenge_sigs"] = matched

    return result


# The four AI crawler user-agents to probe
_AGENT_UAS = [
    ("GPTBot", "GPTBot/1.0"),
    ("ClaudeBot", "ClaudeBot/1.0"),
    ("PerplexityBot", "PerplexityBot/1.0"),
    ("OAI-SearchBot", "OAI-SearchBot/1.0"),
]

# Control UA for T11: distinguishes agent-specific blocking from a site-wide
# rate limit triggered by the scan's own request burst.
_BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
_RATE_LIMIT_BACKOFF_S = 15
_RATE_LIMIT_BACKOFF_MAX_S = 60


def _probe_as_agent(url: str, timeout: int) -> dict:
    """Probe the URL with multiple AI crawler UAs, 2-of-3 vote per UA.

    Probes four user-agents sequentially (to avoid triggering rate limits):
    GPTBot, ClaudeBot, PerplexityBot, OAI-SearchBot.

    Returns a dict with:
      status: HTTP status from GPTBot (backwards compat)
      readable_words: word count from GPTBot response
      challenge: True if GPTBot response looks like a WAF/bot challenge
      inconclusive: True if GPTBot probe was inconclusive
      note: 'self-asserted UA, not verified vendor IP'
      per_ua: dict mapping UA name to {status, readable_words, challenge}
      blocked_uas: list of UA names that got 403/429/challenge
      allowed_uas: list of UA names that got 200 without challenge
    """
    result = {"status": None, "readable_words": 0, "challenge": False,
              "inconclusive": False, "note": "self-asserted UA, not verified vendor IP",
              "per_ua": {}, "blocked_uas": [], "allowed_uas": []}
    try:
        import requests  # noqa: F401 — ensure requests is importable
    except ImportError:
        result["inconclusive"] = True
        return result

    blocked = []
    allowed = []

    for ua_name, ua_string in _AGENT_UAS:
        probe = _probe_single_ua(url, ua_string, timeout)
        result["per_ua"][ua_name] = {
            "status": probe["status"],
            "readable_words": probe["readable_words"],
            "challenge": probe["challenge"],
        }

        # Classify: blocked if 403, 429, or challenge detected
        status = probe["status"]
        if probe["challenge"] or status in (403, 429):
            blocked.append(ua_name)
        elif status == 200:
            allowed.append(ua_name)
        # Other statuses (None/inconclusive, 5xx, etc.) go in neither list

    # T11: a 429 is only evidence of agent blocking if a normal browser is
    # NOT rate-limited at the same moment. The scan fires ~20 requests before
    # this probe, which can trip a site-wide (e.g. Shopify) rate limit that
    # hits every client. Control-probe with a browser UA; if it is also 429,
    # back off and re-probe the 429'd agent UAs once. If the limit is still
    # indiscriminate, report it as such instead of "agents blocked".
    rate_limited = [n for n in blocked
                    if result["per_ua"][n]["status"] == 429
                    and not result["per_ua"][n]["challenge"]]
    if rate_limited:
        control = _probe_single_ua(url, _BROWSER_UA, timeout)
        result["control_status"] = control["status"]
        if control["status"] == 429:
            # Honor the site's Retry-After (li-vy.com sends 60), capped
            backoff = max(_RATE_LIMIT_BACKOFF_S, control.get("retry_after") or 0)
            time.sleep(min(backoff, _RATE_LIMIT_BACKOFF_MAX_S))
            ua_strings = dict(_AGENT_UAS)
            for ua_name in rate_limited:
                probe = _probe_single_ua(url, ua_strings[ua_name], timeout)
                result["per_ua"][ua_name] = {
                    "status": probe["status"],
                    "readable_words": probe["readable_words"],
                    "challenge": probe["challenge"],
                }
                if probe["status"] == 200 and not probe["challenge"]:
                    blocked.remove(ua_name)
                    allowed.append(ua_name)
            still_429 = [n for n in rate_limited if n in blocked
                         and result["per_ua"][n]["status"] == 429]
            if still_429:
                control2 = _probe_single_ua(url, _BROWSER_UA, timeout)
                result["control_status"] = control2["status"]
                if control2["status"] == 429:
                    # Everyone is rate-limited — not agent-specific.
                    for n in still_429:
                        blocked.remove(n)
                    result["indiscriminate_429"] = still_429

    result["blocked_uas"] = blocked
    result["allowed_uas"] = allowed

    # Backwards compat: top-level fields use GPTBot result
    gpt_probe = result["per_ua"].get("GPTBot", {})
    result["status"] = gpt_probe.get("status")
    result["readable_words"] = gpt_probe.get("readable_words", 0)
    result["challenge"] = gpt_probe.get("challenge", False)
    # inconclusive only if GPTBot itself was inconclusive
    if gpt_probe.get("status") is None:
        result["inconclusive"] = True

    return result


def _probe_ok(url: str, timeout: int) -> bool:
    try:
        return _safe_get(url, timeout=timeout).status_code == 200
    except Exception:
        return False


def _probe_text(url: str, timeout: int):
    """(text, present) for an optional root file such as /llms.txt.
    present is True on 200, False only on a definite 404/410, and None when
    the answer says nothing about the file (429, 5xx, timeout, network)."""
    try:
        r = _safe_get(url, timeout=timeout)
    except Exception:
        return None, None
    if r.status_code == 200:
        return r.text, True
    if r.status_code in (404, 410):
        return None, False
    return None, None


def _get_text(url: str, timeout: int):
    try:
        r = _safe_get(url, timeout=timeout)
        return r.text if r.status_code == 200 else None
    except Exception:
        return None


def _probe_checkout(url: str, timeout: int) -> dict | None:
    """Probe /checkout WITHOUT following redirects.

    Returns dict with status, location (if redirect), html (if 200),
    final_url, and redirect_reason if redirected to /cart or /account/login.
    """
    try:
        if not _is_safe_url(url):
            return None
        # Initial request WITHOUT following redirects — we need to see the
        # raw redirect to classify it (cart? login? other?)
        import requests as _req
        r = _req.request("GET", url, timeout=timeout, allow_redirects=False,
                         headers={"User-Agent": "agent-a-readiness-scanner/0.1"})
        _check_response_ip(r)
        result = {
            "status": r.status_code,
            "location": r.headers.get("Location"),
            "final_url": url,
            "html": None,
            "redirect_reason": None,
        }
        if r.status_code == 200:
            result["html"] = r.text
        elif r.is_redirect or r.is_permanent_redirect:
            loc = r.headers.get("Location", "")
            abs_loc = urljoin(url, loc)
            result["final_url"] = abs_loc
            if "/cart" in loc.lower():
                result["redirect_reason"] = "redirected_to_cart"
            elif "/account" in loc.lower() or "login" in loc.lower():
                result["redirect_reason"] = "redirected_to_login"
            else:
                result["redirect_reason"] = "redirected_other"
            # Follow one hop via _safe_get to capture the final page content
            try:
                r2 = _safe_get(abs_loc, timeout=timeout,
                               headers={"User-Agent": "agent-a-readiness-scanner/0.1"})
                result["html"] = r2.text if r2.status_code == 200 else None
                result["final_url"] = r2.url
            except Exception:
                pass
        return result
    except Exception:
        return None


def _probe_markdown_negotiation(url: str, timeout: int) -> dict | None:
    """Probe whether the server supports content negotiation for markdown."""
    try:
        r = _safe_get(url, timeout=timeout,
                      headers={"Accept": "text/markdown",
                               "User-Agent": "agent-a-readiness-scanner/0.1"})
        ct = r.headers.get("Content-Type", "")
        return {
            "status": r.status_code,
            "content_type": ct,
            "supports_markdown": "markdown" in ct.lower(),
            "body_length": len(r.text) if r.status_code == 200 else 0,
        }
    except Exception:
        return None


def _get_json(url: str, timeout: int) -> dict | None:
    """Fetch a URL and parse as JSON. Returns parsed dict or None."""
    try:
        r = _safe_get(url, timeout=timeout,
                      headers={"User-Agent": "agent-a-readiness-scanner/0.1"})
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return None


def _probe_json(page: dict, key: str, url: str, timeout: int) -> None:
    """Like _get_json, but also records the HTTP status in
    page["_probe_http"][key] so scorers can tell "not there" (404) from
    "couldn't check" (429/503/network error)."""
    status = 0
    page[key] = None
    try:
        r = _safe_get(url, timeout=timeout,
                      headers={"User-Agent": "agent-a-readiness-scanner/0.1"})
        status = r.status_code
        if status == 200:
            page[key] = r.json()
    except Exception:
        pass
    page.setdefault("_probe_http", {})[key] = status


def _ucp_lookup(page: dict, target_url: str) -> dict | None:
    """RDY-048: look the scanned product up via the store's UCP catalog."""
    try:
        import ucp_client
        return ucp_client.lookup_for_page(page, target_url)
    except Exception as e:  # never let the optional lookup break a scan
        return {"status": "error", "error": {"message": str(e)[:200]}}


def _policy_texts(page: dict, base_url: str, timeout: int) -> dict:
    """Visible text of the store's return and shipping pages (RDY-049).

    Shopify's standard /policies/ pages first, then up to two same-site pages
    linked from the scanned page whose URL or link text mentions shipping /
    returns (e.g. Rothy's rates live on /pages/shipping, not the policy)."""
    origin = f"{urlparse(base_url).scheme}://{urlparse(base_url).netloc}"
    cands = {"returns": ["/policies/refund-policy"],
             "shipping": ["/policies/shipping-policy"]}
    for href, anchor in page.get("links", []) or []:
        raw = (href or "").lower()
        if raw.startswith(("mailto:", "tel:", "#", "javascript:")):
            continue
        # match on the path only: query strings like ?return_to=... on login
        # links aren't return policies (observed on rothys.com)
        h, a = urlparse(raw).path, (anchor or "").lower()
        if "/policies/" in h or any(x in h for x in ("login", "account", "customer_auth", "/cart", "/search")):
            continue
        if "shipping" in h or "delivery" in h or "shipping" in a:
            cands["shipping"].append(href)
        elif "return" in h or "refund" in h or "return" in a or "refund" in a:
            cands["returns"].append(href)
    out = {"returns": [], "shipping": [], "http": {}}
    for kind, urls in cands.items():
        seen = set()
        for u in urls:
            full = urljoin(origin + "/", u).split("#")[0]
            if urlparse(full).netloc != urlparse(origin).netloc or full in seen:
                continue
            seen.add(full)
            if len(seen) > 3:
                break
            status, html = 0, None
            for attempt in range(2):        # one retry: our own probe burst can trip a 429
                try:
                    r = _safe_get(full, timeout=timeout,
                                  headers={"User-Agent": "agent-a-readiness-scanner/0.1 (+contact)"})
                    status = r.status_code
                    html = r.text if status == 200 else None
                except Exception:
                    status = 0
                if status != 429 or attempt:
                    break
                time.sleep(3)
            out["http"][full] = status
            if not html:
                continue
            parsed = _parse_html(html, full)
            if re.search(r"\b404\b|not found", parsed.get("title") or "", re.I):
                continue
            text = parsed.get("text") or ""
            if text:
                out[kind].append({"url": full, "text": text[:40000]})
    return out


def _probe_ucp(page: dict, origin: str, timeout: int) -> None:
    """UCP profile at <origin>/.well-known/ucp; if that isn't a profile, try
    shop.<domain>. Headless Shopify stores serve their custom site on the main
    domain and Shopify on a shop. subdomain (live, Dec 2026: cozey.ca -> 404,
    shop.cozey.ca/.well-known/ucp -> profile). page["ucp_profile_url"] records
    where it was found; page["_probe_http"]["ucp_profile"] keeps the main
    domain's status."""
    main = urljoin(origin, "/.well-known/ucp")
    _probe_json(page, "ucp_profile", main, timeout)
    page["ucp_profile_url"] = main if _looks_like_ucp(page.get("ucp_profile")) else None
    if page["ucp_profile_url"]:
        return
    host = urlparse(origin).hostname or ""
    base = host[4:] if host.startswith("www.") else host
    if not base or base.startswith("shop.") or base.count(".") < 1:
        return
    alt = f"{urlparse(origin).scheme}://shop.{base}/.well-known/ucp"
    probe = {}
    _probe_json(probe, "ucp_profile", alt, timeout)
    if _looks_like_ucp(probe.get("ucp_profile")):
        page["ucp_profile"] = probe["ucp_profile"]
        page["ucp_profile_url"] = alt


def _looks_like_ucp(doc) -> bool:
    ucp = doc.get("ucp") if isinstance(doc, dict) else None
    return isinstance(ucp, dict) and "version" in ucp and "services" in ucp


def _ucp_compare_enabled() -> bool:
    try:
        import ucp_client
        return ucp_client.compare_enabled()
    except Exception:
        return False


def _ucp_ask(page: dict, target_url: str, timeout: int) -> dict | None:
    """RDY-049: ask the store's own agent policy questions, and collect the
    site's policy pages to check the answers against."""
    try:
        import ucp_client
        res = ucp_client.ask_for_page(page, timeout=max(timeout, 60))
        if res.get("status") == "ok":
            res["site"] = page.pop("_policy_texts", None) or _policy_texts(page, target_url, timeout)
        page.pop("_policy_texts", None)
        return res
    except Exception as e:  # never let the optional check break a scan
        return {"status": "error", "error": {"message": str(e)[:200]}}


def _probe_link_headers(url: str, timeout: int) -> dict | None:
    """Check response headers for Link rel=describedby, rel=api-catalog, etc."""
    try:
        r = _safe_request("HEAD", url, timeout=timeout,
                          headers={"User-Agent": "agent-a-readiness-scanner/0.1"})
        link_header = r.headers.get("Link", "")
        return {
            "link_header": link_header or None,
            "has_describedby": "describedby" in link_header.lower(),
            "has_api_catalog": "api-catalog" in link_header.lower() or "api-description" in link_header.lower(),
            "has_search": 'rel="search"' in link_header.lower(),
        } if link_header else {"link_header": None, "has_describedby": False,
                                "has_api_catalog": False, "has_search": False}
    except Exception:
        return None


def _probe_dns_aid(domain: str) -> dict | None:
    """Check DNS TXT records for AI Discovery (DNS-AID) entries.

    Uses dnspython for cross-platform DNS resolution. Returns None on
    resolution errors so the check reports UNKNOWN, not FAIL.
    """
    try:
        import dns.resolver
    except ImportError:
        return None  # dnspython not installed → UNKNOWN

    try:
        answers = dns.resolver.resolve(f"_ai.{domain}", "TXT")
        txt_records = []
        for rdata in answers:
            for s in rdata.strings:
                txt_records.append(s.decode("utf-8", errors="replace"))
        raw = "\n".join(txt_records)
        return {"has_dns_aid": bool(txt_records), "raw": raw[:500] if txt_records else None}
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer, dns.resolver.NoNameservers):
        return {"has_dns_aid": False, "raw": None}
    except Exception:
        return None  # resolution error → UNKNOWN


def _probe_cart_rate(cart_url: str, timeout: int) -> dict | None:
    """Probe cart API endpoint multiple times rapidly to test rate limiting."""
    try:
        statuses = []
        for _ in range(5):
            try:
                r = _safe_request("POST", cart_url, timeout=timeout,
                                  headers={"User-Agent": "agent-a-readiness-scanner/0.1",
                                           "Content-Type": "application/json"},
                                  json={"id": 0, "quantity": 1})
                statuses.append(r.status_code)
            except Exception:
                statuses.append(None)
        rate_limited = any(s == 429 for s in statuses if s)
        all_200 = all(s == 200 for s in statuses if s)
        return {
            "statuses": statuses,
            "rate_limited": rate_limited,
            "all_accepted": all_200 and not rate_limited,
            "endpoint_exists": any(s and s != 404 for s in statuses),
        }
    except Exception:
        return None


def _probe_admin_paths(origin: str, timeout: int) -> dict | None:
    """Check if admin/staff/API paths are exposed without auth.

    Uses a soft-404 baseline: GET a random path first, then only flag
    paths whose response differs materially (status differs, or body
    length differs by >30%).
    """
    try:
        import secrets as _secrets
        headers = {"User-Agent": "agent-a-readiness-scanner/0.1"}

        # Soft-404 baseline: request a path that should not exist
        probe_path = f"/agent-a-probe-{_secrets.token_hex(6)}"
        baseline = {"status": None, "length": 0}
        try:
            rb = _safe_get(origin + probe_path, timeout=timeout, headers=headers)
            baseline = {"status": rb.status_code, "length": len(rb.text)}
        except Exception:
            pass

        paths = ["/admin", "/admin/api", "/staff", "/.env", "/api/products.json"]
        exposed = []
        for p in paths:
            try:
                r = _safe_get(origin + p, timeout=timeout, headers=headers)
                # Skip if response matches soft-404 baseline
                if r.status_code == baseline["status"]:
                    blen = baseline["length"]
                    rlen = len(r.text)
                    if blen > 0 and abs(rlen - blen) / blen < 0.30:
                        continue  # same status, similar body = soft-404
                    if blen == 0 and rlen < 200:
                        continue

                # 200 with content = potentially exposed
                if r.status_code == 200 and len(r.text) > 200:
                    body_lower = r.text.lower()
                    # Special case: /.env — only flag if body has KEY=VALUE lines
                    if p == "/.env":
                        kv_lines = [ln for ln in r.text.splitlines()
                                    if re.match(r'^[A-Z_][A-Z0-9_]*\s*=', ln)]
                        if not kv_lines:
                            continue  # not a real .env file
                    # Special case: login/auth pages are not exposed admin
                    # Shopify /admin returns 200 with a login form — not a real exposure
                    if p.startswith("/admin") or p == "/staff":
                        login_signals = ["password", "log in", "login", "sign in",
                                         "accounts/login", "auth", "shopify.com/authentication"]
                        if any(s in body_lower for s in login_signals):
                            continue  # login page, not exposed admin
                    exposed.append({"path": p, "status": r.status_code})
            except Exception:
                continue
        return {"exposed_paths": exposed, "checked": len(paths),
                "baseline_status": baseline["status"],
                "baseline_length": baseline["length"]}
    except Exception:
        return None


def is_dead_page(page: dict) -> str | None:
    """Return an error message if the page is a 404 or soft-404, else None."""
    status = page.get("status")
    # 429 = rate-limited, not dead — let the scan proceed so RDY-031 can report it
    if status and status >= 400 and status != 429:
        if status == 403:
            return (
                "HTTP 403 — this site is blocking AI agent traffic. "
                "Your page returns 403 Forbidden when accessed by AI shopping agents "
                "(GPTBot, ClaudeBot, PerplexityBot, OAI-SearchBot). No agent can read "
                "your product data, extract prices, or help customers shop. "
                "This is typically caused by CDN/WAF rules (Cloudflare, Akamai, Shopify "
                "bot protection) that block non-browser user-agents. "
                "To fix: allowlist AI agent user-agents in your CDN/WAF settings, "
                "or contact your platform provider to enable agent access. "
                "Score: 0/100 — agents cannot access your site."
            )
        return f"HTTP {status} — this URL returned an error. Please check the URL and try again."

    title = (page.get("title") or "").lower()
    soft_404_signals = ["not found", "404", "page doesn't exist",
                        "page does not exist", "no longer available"]
    for signal in soft_404_signals:
        if signal in title:
            return (f"This page appears to be a 404 (title: \"{page.get('title')}\"). "
                    "The product may have been removed or the URL may be wrong. "
                    "Please try a different product URL.")

    # Almost-empty page body (< 50 chars of visible text) likely means dead page
    text = page.get("text", "")
    if len(text.strip()) < 50 and status == 200:
        return ("This page has almost no visible content — it may be a removed product "
                "or a JavaScript-only page that didn't load. Please check the URL.")

    return None


def is_collection_page(page: dict) -> str | None:
    """Return a warning if the page looks like a collection/category, not a PDP."""
    url = page.get("url", "")

    # URL signals
    url_lower = url.lower()
    collection_paths = ("/collections/", "/categories/", "/category/",
                        "/collection/", "/shop/all", "/shop?")
    is_collection_url = any(p in url_lower for p in collection_paths)

    # Content signals: no Product JSON-LD but multiple product links
    from shopper import _jsonld_offers
    obj, _ = _jsonld_offers(page)
    has_product_jsonld = obj is not None

    product_links = sum(1 for href, _ in page.get("links", [])
                        if "/products/" in href.lower() or "/product/" in href.lower())

    if is_collection_url and not has_product_jsonld:
        return (f"This URL looks like a collection page, not a product page. "
                f"The scanner is designed for product pages (PDPs). "
                f"Try scanning a specific product URL instead "
                f"(e.g. one of the {product_links} product links found on this page)."
                if product_links > 1 else
                "This URL looks like a collection page, not a product page. "
                "The scanner is designed for product pages (PDPs). "
                "Try scanning a specific product URL instead.")

    if not has_product_jsonld and product_links >= 5:
        return (f"This page has no Product JSON-LD but links to {product_links} products — "
                f"it may be a category or listing page. The scanner works best on "
                f"individual product pages (PDPs).")

    return None


if __name__ == "__main__":
    page = fetch(sys.argv[1])
    print(json.dumps({k: (v if k not in ("html", "text") else f"<{len(v)} chars>")
                      for k, v in page.items()}, indent=2)[:2000])


_install_connect_guard()

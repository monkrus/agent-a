"""Product category detection for scans (lingerie first).

Only product-identity fields are used (page title, JSON-LD product name and
category, breadcrumb names) so prose like descriptions can't tag a store.
"""
from __future__ import annotations

import re
from urllib.parse import urlparse

_LINGERIE = re.compile(
    r"\b(bras?|bralettes?|lingerie|panty|panties|thongs?|bodysuits?|chemises?|babydolls?|"
    r"corsets?|garters?|negligees?|knickers|balconettes?|plunge bra)\b", re.I)
_SPORTS_BRA = re.compile(r"\bsports?\s+bras?\b", re.I)


def _is_lingerie(text: str) -> bool:
    hits = _LINGERIE.findall(text or "")
    if not hits:
        return False
    # "sports bra" alone is activewear, not lingerie.
    return bool(_LINGERIE.search(_SPORTS_BRA.sub(" ", text)))


def _identity_fields(page: dict) -> list[str]:
    fields = [page.get("title") or ""]
    stack = list(page.get("jsonld") or [])
    while stack:
        obj = stack.pop()
        if isinstance(obj, list):
            stack.extend(obj)
            continue
        if not isinstance(obj, dict):
            continue
        if isinstance(obj.get("@graph"), list):
            stack.extend(obj["@graph"])
        types = obj.get("@type")
        types = types if isinstance(types, list) else [types]
        if any(t in ("Product", "ProductGroup") for t in types):
            for key in ("name", "category"):
                val = obj.get(key)
                if isinstance(val, str):
                    fields.append(val)
        if "BreadcrumbList" in types:
            for item in obj.get("itemListElement") or []:
                if isinstance(item, dict):
                    name = item.get("name") or (item.get("item") or {}).get("name") \
                        if isinstance(item.get("item"), dict) else item.get("name")
                    if isinstance(name, str):
                        fields.append(name)
    return fields


def detect_category(page: dict) -> str | None:
    """Category of the scanned product page, or None. Today: "lingerie" only."""
    if any(_is_lingerie(f) for f in _identity_fields(page or {})):
        return "lingerie"
    return None


def category_for_scan(data: dict) -> str | None:
    """Category of a stored scan: meta.category, then a lingerie seed vertical,
    then whole-word keywords in the target URL path (older scans)."""
    meta = (data or {}).get("meta") or {}
    if meta.get("category"):
        return meta["category"]
    if (meta.get("vertical") or "").lower() == "lingerie":
        return "lingerie"
    path = urlparse(meta.get("target") or "").path
    if _is_lingerie(re.sub(r"[-_/]+", " ", path)):
        return "lingerie"
    return None

"""Category studies: which brands an AI assistant names for shopper questions.

Raw answers stay local (gitignored clients/<category>-study/answers/). This
module builds a public, summary-level JSON from them and loads it for pages.
Counts are computed here, never typed by hand (CLAUDE.md rule 6).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

STUDIES_DIR = Path(__file__).parent / "studies"
_SAFE_NAME = re.compile(r"^[a-z0-9-]+$")


def _pattern(term: str) -> re.Pattern:
    # Whole word. Single-word terms are case-sensitive so common words
    # ("Skin", "Lonely", "Pepper") only match when written as a name.
    flags = 0 if " " not in term.strip() else re.I
    return re.compile(r"(?<!\w)" + re.escape(term.strip()) + r"(?!\w)", flags)


def build_summary(answers_dir: Path, brands: list[dict], category: str, post_url: str) -> dict:
    """Count, per brand, how many answers name it (once per answer)."""
    files = sorted(Path(answers_dir).glob("*.json"))
    records = [json.loads(f.read_text(encoding="utf-8")) for f in files]
    matchers = [(b, [_pattern(t) for t in [b["name"], *b.get("aliases", [])]]) for b in brands]
    counts = []
    for b, pats in matchers:
        n = sum(1 for r in records if any(p.search(r.get("answer", "")) for p in pats))
        if n:
            counts.append({"name": b["name"], "domain": b.get("domain"), "mentions": n})
    counts.sort(key=lambda x: (-x["mentions"], x["name"]))
    questions = []
    for r in records:
        if r.get("question") and r["question"] not in questions:
            questions.append(r["question"])
    first = records[0] if records else {}
    stamps = sorted(r.get("timestamp", "") for r in records if r.get("timestamp"))
    return {
        "category": category,
        "model": first.get("model"),
        "location": (first.get("location") or {}).get("country"),
        "run_date": stamps[0][:10] if stamps else None,
        "questions": questions,
        "answers_total": len(records),
        "answers_without_search": sum(
            1 for r in records if (r.get("usage_total") or {}).get("web_search_requests", 0) == 0),
        "brands": counts,
        "quotes": [],
        "post_url": post_url,
    }


def build_example(answers_dir: Path, brand: dict, label: str, question: str, lines: int = 12) -> dict:
    """Anonymised example for one brand: how many answers named it, plus the
    first `lines` lines (verbatim) of the first answer to `question`."""
    records = [json.loads(f.read_text(encoding="utf-8")) for f in sorted(Path(answers_dir).glob("*.json"))]
    pats = [_pattern(t) for t in [brand["name"], *brand.get("aliases", [])]]
    mentions = sum(1 for r in records if any(p.search(r.get("answer", "")) for p in pats))
    answer = next((r["answer"] for r in records if r.get("question") == question), "")
    return {"label": label, "mentions": mentions, "question": question,
            "answer_excerpt": "\n".join(answer.splitlines()[:lines]).strip()}


def load_study(category: str) -> dict | None:
    """Published study for a category, or None if absent/invalid."""
    if not category or not _SAFE_NAME.match(category):
        return None
    try:
        data = json.loads((STUDIES_DIR / f"{category}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("brands"), list):
        return None
    # Pages divide by these; a study without them can't be rendered.
    if not data.get("questions") or not isinstance(data.get("answers_total"), int) or data["answers_total"] < 1:
        return None
    return data

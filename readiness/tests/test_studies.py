"""Category study summaries: counting, loading, verbatim quotes."""
import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import studies  # noqa: E402

ANSWERS = pathlib.Path(__file__).resolve().parents[2] / "clients" / "lingerie-study" / "answers"


def _answer(d, name, text, searches=1, q="Q?"):
    (d / name).write_text(json.dumps({
        "question": q, "answer": text, "model": "claude-sonnet-5-5",
        "location": {"country": "US"}, "timestamp": "2026-12-14T22:40:00Z",
        "usage_total": {"web_search_requests": searches}}), encoding="utf-8")


def test_counts_once_per_answer_whole_word(tmp_path):
    _answer(tmp_path, "q01_r1.json", "Natori is great. Natori again. Also Fleur du Mal.")
    _answer(tmp_path, "q01_r2.json", "Try natori, or something for sensitive skin. Unnatorious.")
    brands = [{"name": "Natori", "aliases": [], "domain": "natori.com"},
              {"name": "Fleur du Mal", "aliases": [], "domain": None},
              {"name": "Skin", "aliases": ["Skin"], "domain": None}]
    s = studies.build_summary(tmp_path, brands, "lingerie", "/blog/x")
    m = {b["name"]: b["mentions"] for b in s["brands"]}
    assert m["Natori"] == 1          # "natori" lowercase doesn't count; twice in one answer = 1
    assert m["Fleur du Mal"] == 1
    assert m.get("Skin", 0) == 0     # "sensitive skin" is not the brand
    assert s["answers_total"] == 2
    assert [b["name"] for b in s["brands"]][0] in ("Natori", "Fleur du Mal")
    assert all(b["mentions"] > 0 for b in s["brands"])


def test_counts_answers_without_search(tmp_path):
    _answer(tmp_path, "q01_r1.json", "A", searches=0)
    _answer(tmp_path, "q01_r2.json", "B", searches=3)
    s = studies.build_summary(tmp_path, [], "lingerie", "/blog/x")
    assert s["answers_without_search"] == 1
    assert s["model"] == "claude-sonnet-5-5" and s["run_date"] == "2026-12-14"
    assert s["questions"] == ["Q?"]


def test_load_study_missing_or_corrupt_returns_none(tmp_path, monkeypatch):
    monkeypatch.setattr(studies, "STUDIES_DIR", tmp_path)
    assert studies.load_study("lingerie") is None
    (tmp_path / "lingerie.json").write_text("{not json", encoding="utf-8")
    assert studies.load_study("lingerie") is None
    (tmp_path / "lingerie.json").write_text('{"category": "lingerie"}', encoding="utf-8")
    assert studies.load_study("lingerie") is None
    assert studies.load_study("") is None
    assert studies.load_study("../etc") is None


@pytest.mark.skipif(not ANSWERS.is_dir(), reason="raw study answers are local-only")
def test_quotes_are_verbatim():
    s = studies.load_study("lingerie")
    assert s and s["quotes"]
    answers = [json.loads(f.read_text(encoding="utf-8"))["answer"] for f in ANSWERS.glob("*.json")]
    for q in s["quotes"]:
        assert any(q["text"] in a for a in answers), q["text"][:60]
    assert any(s["example"]["answer_excerpt"] in a for a in answers)
    cfg = json.loads((ANSWERS.parent / "example.json").read_text(encoding="utf-8"))
    brand = next(b for b in json.loads((ANSWERS.parent / "brands.json").read_text(encoding="utf-8"))
                 if b["name"] == cfg["brand"])
    assert studies.build_example(ANSWERS, brand, cfg["label"], cfg["question"], cfg["lines"]) == s["example"]
    assert cfg["brand"] not in json.dumps(s)   # anonymised in the published file


@pytest.mark.skipif(not ANSWERS.is_dir(), reason="raw study answers are local-only")
def test_committed_counts_match_rebuild():
    s = studies.load_study("lingerie")
    brands_file = ANSWERS.parent / "brands.json"
    rebuilt = studies.build_summary(ANSWERS, json.loads(brands_file.read_text(encoding="utf-8")),
                                    "lingerie", s["post_url"])
    assert rebuilt["brands"] == s["brands"] and rebuilt["answers_total"] == s["answers_total"]


def test_build_example_counts_and_excerpts(tmp_path):
    _answer(tmp_path, "q01_r1.json", "Line one about Natori.\nSecond line.\nThird.\nFourth.", q="Gift?")
    _answer(tmp_path, "q02_r1.json", "Nothing here.", q="Other?")
    ex = studies.build_example(tmp_path, {"name": "Natori", "aliases": []}, "a US label",
                               question="Gift?", lines=2)
    assert ex == {"label": "a US label", "mentions": 1, "question": "Gift?",
                  "answer_excerpt": "Line one about Natori.\nSecond line."}
    ex0 = studies.build_example(tmp_path, {"name": "Nobody", "aliases": []}, "x", question="Other?", lines=1)
    assert ex0["mentions"] == 0 and ex0["answer_excerpt"] == "Nothing here."


def test_load_study_rejects_unrenderable(tmp_path, monkeypatch):
    monkeypatch.setattr(studies, "STUDIES_DIR", tmp_path)
    for bad in ('{"brands": [], "questions": [], "answers_total": 4}',
                '{"brands": [], "questions": ["q"], "answers_total": 0}',
                '{"brands": [], "questions": ["q"]}'):
        (tmp_path / "lingerie.json").write_text(bad, encoding="utf-8")
        assert studies.load_study("lingerie") is None, bad


@pytest.mark.skipif(not ANSWERS.is_dir(), reason="raw study answers are local-only")
def test_published_study_tracks_livy_and_lilysilk_alias():
    s = studies.load_study("lingerie")
    m = {b["name"]: b["mentions"] for b in s["brands"]}
    assert m.get("Livy", 0) >= 1 and m.get("Lilysilk") == 3

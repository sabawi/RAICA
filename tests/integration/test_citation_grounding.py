"""
Tests for research/citation_grounding.ground_citations — the output-side fabricated/rotted link guard.

Includes the GOLDEN reply-409 scenario (live @Ask answer that cited two fabricated BBC URLs + one
fabricated Al Jazeera URL — none in evidence, all 404 — alongside two real Wikipedia URLs).

Run: python -m pytest tests/integration/test_citation_grounding.py -q
 or: python tests/integration/test_citation_grounding.py
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
import pytest

from research.citation_grounding import (
    extract_cited_links,
    extract_cited_urls,
    extract_urls,
    ground_citations,
    normalize_url,
    restore_evidence_urls,
    trim_url_punctuation,
)


def _a(url, text):
    return f'<a target="_blank" href="{url}" rel="noopener noreferrer">{text}</a>'


# ---- GOLDEN: reply-409 ----
WIKI1 = "https://en.wikipedia.org/wiki/2026_Iran_war"
WIKI2 = "https://en.wikipedia.org/wiki/Gaza_peace_plan"
FAKE_BBC1 = "https://www.bbc.com/news/articles/c4g0n1v7n5eo"
FAKE_BBC2 = "https://www.bbc.com/news/articles/c5y6v5p0zrvo"
FAKE_AJ = "https://www.aljazeera.com/news/2026/6/16/iran-says-israeli-occupation-in-lebanon-would-breach-us-deal"


def test_golden_reply409_strips_fabricated_keeps_real():
    answer = (
        f"<p>Iran signed the deal {_a(WIKI1, '2026 Iran war - Wikipedia')} and a Gaza plan "
        f"{_a(WIKI2, 'Gaza peace plan - Wikipedia')}.</p>"
        f"<p>The BBC reported it {_a(FAKE_BBC1, 'BBC story 1')} and {_a(FAKE_BBC2, 'BBC story 2')}, "
        f"with Al Jazeera adding {_a(FAKE_AJ, 'Al Jazeera report')}.</p>"
    )
    evidence = [WIKI1, WIKI2]  # only the real Wikipedia URLs were gathered
    res = ground_citations(answer, evidence, on_unsourced="flag")
    out, st = res["text"], res["stats"]
    # real Wikipedia links survive verbatim
    assert _a(WIKI1, "2026 Iran war - Wikipedia") in out
    assert _a(WIKI2, "Gaza peace plan - Wikipedia") in out
    # fabricated links are gone, but their visible text stays
    for u in (FAKE_BBC1, FAKE_BBC2, FAKE_AJ):
        assert f'href="{u}"' not in out
    assert "BBC story 1" in out and "Al Jazeera report" in out
    assert st["fabricated"] == 3 and st["valid"] == 2 and st["rotted"] == 0
    # the 2nd paragraph had links but 0 valid after grounding -> flagged
    assert st["items_unsourced"] == 1 and "⚠️" in out


def test_lossless_when_all_valid():
    answer = f"<p>A {_a(WIKI1, 'one')} and B {_a(WIKI2, 'two')}.</p>"
    res = ground_citations(answer, [WIKI1, WIKI2])
    assert res["text"] == answer  # byte-for-byte unchanged when nothing is wrong
    assert res["stats"]["fabricated"] == 0 and res["stats"]["items_unsourced"] == 0


def test_rotted_vs_fabricated():
    # WIKI1 was gathered but is now dead (provider rotted) -> 'rotted'; FAKE_BBC1 never gathered -> 'fabricated'
    answer = f"<p>X {_a(WIKI1, 'real-but-dead')} Y {_a(FAKE_BBC1, 'invented')}.</p>"
    res = ground_citations(answer, [WIKI1], dead_urls=[WIKI1])
    st = res["text"], res["stats"]
    assert res["stats"]["rotted"] == 1 and res["stats"]["fabricated"] == 1 and res["stats"]["valid"] == 0
    assert 'href="' not in res["text"]  # both links dropped
    assert "real-but-dead" in res["text"] and "invented" in res["text"]  # attributions kept


def test_url_normalization_matches_tracking_and_www():
    cited = "https://www.bbc.com/news/articles/cXYZ?at_medium=RSS&at_campaign=rss"
    gathered = "https://bbc.com/news/articles/cXYZ"
    assert normalize_url(cited) == normalize_url(gathered)
    answer = f"<p>News {_a(cited, 'headline')}.</p>"
    res = ground_citations(answer, [gathered])
    assert res["stats"]["valid"] == 1 and res["stats"]["fabricated"] == 0
    assert f'href="{cited}"' in res["text"]  # kept (tracking params on the cited form preserved)


def test_markdown_links():
    answer = f"Real [wiki]({WIKI1}) and fake [bbc]({FAKE_BBC1})."
    res = ground_citations(answer, [WIKI1])
    assert res["stats"]["valid"] == 1 and res["stats"]["fabricated"] == 1
    assert f"[wiki]({WIKI1})" in res["text"]   # valid markdown link kept verbatim
    assert FAKE_BBC1 not in res["text"]        # fabricated url stripped
    assert "fake bbc." in res["text"]          # fabricated link -> its plain text "bbc"


def test_quorum_drop_removes_unsourced_block():
    answer = f"<p>Sourced {_a(WIKI1, 'w')}.</p><p>Unsourced {_a(FAKE_BBC1, 'f')}.</p>"
    res = ground_citations(answer, [WIKI1], on_unsourced="drop")
    assert "Sourced" in res["text"] and "Unsourced" not in res["text"]
    assert res["stats"]["items_unsourced"] == 1


def test_shadow_returns_original_with_stats():
    answer = f"<p>{_a(FAKE_BBC1, 'f')}</p>"
    res = ground_citations(answer, [WIKI1], shadow=True)
    assert res["text"] == answer  # unchanged in shadow
    assert res["stats"]["fabricated"] == 1  # but the problem is measured


def test_no_links_is_noop():
    answer = "<p>Just prose, no citations.</p>"
    res = ground_citations(answer, [WIKI1])
    assert res["text"] == answer and res["stats"]["items_total"] == 0


# ---- SI-128: parenthesized URLs (Wikipedia disambiguation, Elsevier/Lancet DOIs) ----
WIKI_PAREN = "https://en.wikipedia.org/wiki/Thomas_McKeown_(physician)"
DOI_PAREN = "https://doi.org/10.1016/S2542-5196(21)00123-4"
FAKE_PAREN = "https://en.wikipedia.org/wiki/Nonexistent_Person_(historian)"


def test_parenthesized_wikipedia_and_doi_markdown_links_valid_kept_verbatim():
    answer = (
        f"See [Thomas McKeown]({WIKI_PAREN}) and "
        f"[Lancet Planetary Health]({DOI_PAREN}) for details."
    )
    assert extract_cited_urls(answer) == [WIKI_PAREN, DOI_PAREN]
    assert extract_cited_links(answer) == [
        ("Thomas McKeown", WIKI_PAREN),
        ("Lancet Planetary Health", DOI_PAREN),
    ]
    res = ground_citations(answer, [WIKI_PAREN, DOI_PAREN])
    assert res["text"] == answer  # lossless when valid
    assert res["stats"]["valid"] == 2 and res["stats"]["fabricated"] == 0


def test_parenthesized_fabricated_markdown_link_stripped_without_stray_paren():
    answer = f"Unverified bio [Fake Historian]({FAKE_PAREN}) and real [McKeown]({WIKI_PAREN})."
    res = ground_citations(answer, [WIKI_PAREN])
    assert res["stats"]["valid"] == 1 and res["stats"]["fabricated"] == 1
    assert res["stats"]["stripped_urls"] == [("fabricated", FAKE_PAREN)]
    assert res["text"] == f"Unverified bio Fake Historian and real [McKeown]({WIKI_PAREN})."


def test_markdown_link_inside_prose_parentheses_preserves_outer_paren():
    valid_prose = f"Mortality fell earlier (see [Thomas McKeown]({WIKI_PAREN}))."
    res_valid = ground_citations(valid_prose, [WIKI_PAREN])
    assert res_valid["text"] == valid_prose
    assert res_valid["stats"]["valid"] == 1 and res_valid["stats"]["fabricated"] == 0

    fake_prose = f"Claimed bio (see [Fake Historian]({FAKE_PAREN}))."
    res_fake = ground_citations(fake_prose, [WIKI_PAREN], on_unsourced="off")
    assert res_fake["text"] == "Claimed bio (see Fake Historian)."
    assert res_fake["stats"]["fabricated"] == 1


def test_extract_urls_balanced_parens_and_prose_delimiters():
    blob = (
        f"📄 SOURCE: Thomas McKeown (physician)\n"
        f"🔗 CITATION URL: {WIKI_PAREN}\n"
        f"Inline prose (see {WIKI_PAREN}).\n"
        f"Period inside parens (see {WIKI_PAREN}.)\n"
        f"Markdown [Lancet]({DOI_PAREN}), trailing comma.\n"
        f"Plain in parens (see https://example.com/a) and adjacent "
        f"(https://example.com/b)(https://example.com/c).\n"
        f"Bold **https://example.com/d** and JSON {{\"u\": \"{DOI_PAREN}\"}}.\n"
        f"Table | https://example.com/e|col2 |\n"
        f"Apostrophe https://en.wikipedia.org/wiki/O'Brien and dict {{'u':'https://example.com/f','k':'v'}}.\n"
    )
    got = extract_urls(blob)
    assert WIKI_PAREN in got, got
    assert DOI_PAREN in got, got
    assert "https://example.com/a" in got, got
    assert "https://example.com/b" in got, got
    assert "https://example.com/c" in got, got
    assert "https://example.com/d" in got, got
    assert "https://example.com/e" in got, got
    assert "https://en.wikipedia.org/wiki/O'Brien" in got, got
    assert "https://example.com/f" in got, got
    # None of the extracted URLs may carry clipped parens or trailing prose punctuation
    assert all(not u.endswith((")", ".", ",", "*", "|", "'")) or u.endswith("(physician)") for u in got), got


def test_trim_url_punctuation_preserves_balanced_parens():
    assert trim_url_punctuation(f"{WIKI_PAREN}.") == WIKI_PAREN
    assert trim_url_punctuation(f"{WIKI_PAREN})") == WIKI_PAREN
    assert trim_url_punctuation(f"{WIKI_PAREN}).") == WIKI_PAREN
    assert trim_url_punctuation("https://example.com/a)") == "https://example.com/a"
    assert trim_url_punctuation(f"{DOI_PAREN},") == DOI_PAREN


def test_engine_to_ground_citations_producer_consumer_parenthesized_urls():
    """Producer-consumer contract: URLs extracted by DeepResearchEngine._dispatch_round
    must match the URLs parsed by ground_citations() and pipeline._low_cred_cited_section."""
    import asyncio
    from research.engine import DeepResearchEngine
    from research.pipeline import _low_cred_cited_section

    tool_output = (
        f"📄 SOURCE: Thomas McKeown (physician)\n"
        f"🔗 CITATION URL: {WIKI_PAREN}\n"
        f"CONTENT: Historical demography study also referencing ({DOI_PAREN}).\n"
    )

    async def fake_gen(*a, **kw):
        if False:
            yield ""

    async def fake_dispatch(source, query):
        return tool_output

    eng = DeepResearchEngine(fake_gen, fake_dispatch, {"sources": {"allowed": ["search_web"]}})
    items = asyncio.run(
        eng._dispatch_round(
            [{"sub_question_id": "sq1", "source": "search_web", "query": "McKeown"}],
            round_num=1,
            executed=set(),
        )
    )
    ev_urls = {u for e in items for u in (e.get("urls") or [])}
    assert WIKI_PAREN in ev_urls, ev_urls
    assert DOI_PAREN in ev_urls, ev_urls

    answer = (
        f"Evidence from [Thomas McKeown]({WIKI_PAREN}) and "
        f"[Lancet]({DOI_PAREN}) confirms the timeline."
    )
    res = ground_citations(answer, ev_urls)
    assert res["text"] == answer
    assert res["stats"]["valid"] == 2 and res["stats"]["fabricated"] == 0

    lc = _low_cred_cited_section(
        answer,
        {"en.wikipedia.org": "low_credibility"},
        {"en.wikipedia.org": "test reason"},
    )
    assert f"({WIKI_PAREN})" in lc, lc


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print(f"PASS: {fn.__name__}")
    print("ALL TESTS PASSED")


# ── SI-130: a link cited without the query string it was gathered with ───────────────────────────────────────
YAHOO = "https://finance.yahoo.com/news/nvidia-earnings-123.html"
GATHERED = YAHOO + "?fr=sycsrp_catchall"


def test_a_link_cited_without_its_query_string_is_not_fabricated():
    """2026-12-30: seven real sources were stripped from one report because search had returned them with
    ?fr=sycsrp_catchall and the writer cited them without it."""
    answer = f"Up 5% [Yahoo]({YAHOO}), <a href=\"{YAHOO}\">again</a>."
    text, changed = restore_evidence_urls(answer, [GATHERED, WIKI1])
    assert changed == 2 and text.count(GATHERED) == 2
    res = ground_citations(text, [GATHERED, WIKI1])
    assert res["stats"]["fabricated"] == 0 and res["text"].count(GATHERED) == 2


@pytest.mark.parametrize("cited,evidence", [
    ("https://finance.yahoo.com/news/invented-999.html", [GATHERED]),                    # another page
    (YAHOO + "?id=7", [GATHERED]),                                                       # another query
    ("https://site.example/watch", ["https://site.example/watch?v=1", "https://site.example/watch?v=2"]),  # which?
    ("https://finance.yahoo.com/", [GATHERED]),                                          # only the site
])
def test_only_a_certain_match_is_restored(cited, evidence):
    """The guard must still catch invented links: no query-blind matching beyond the one unambiguous case."""
    answer = f"See [this]({cited})."
    assert restore_evidence_urls(answer, evidence) == (answer, 0)
    assert ground_citations(answer, evidence)["stats"]["fabricated"] == 1


def test_a_restored_link_opens_the_page_that_was_read():
    """Merely accepting https://site.example/watch would leave the reader with a link to nothing."""
    page = "https://site.example/watch?v=abc"
    assert restore_evidence_urls("[clip](https://site.example/watch)", [page]) == (f"[clip]({page})", 1)


def test_exact_citations_are_left_exactly_as_written():
    answer = f"[a]({WIKI1}) and [b]({YAHOO}) text"
    assert restore_evidence_urls(answer, [WIKI1, YAHOO, GATHERED]) == (answer, 0)
    assert restore_evidence_urls("", [WIKI1]) == ("", 0) and restore_evidence_urls(answer, []) == (answer, 0)

# CHANGELOG v1.0.0.363 — 2026-12-16

## Deep Research Verifier Table Grouping & Balanced-Parenthesis URL Grounding (SI-127, SI-128)

### Fixed
- **SI-127 (`research/synthesis.py`):**
  - Added `GROUPING FOR DENSE TABLES & METRIC LISTS` policy guidance in `ResearchSynthesizer.verify()` so dense multi-entity tables and multi-metric readouts are consolidated into one grouped claim per entity/row/section instead of emitting 500+ atomic cell-level JSON objects (~206 KB / 146s / `65536` cap truncation).
  - Preserves full verification rigor by explicitly requiring any `contradicted` or `unverified` individual figure to be split out as its own standalone claim so discrepancies are never buried inside a `supported` group, and keeps `note` concise (`<= 15 words`).
- **SI-128 (`research/citation_grounding.py`, `research/engine.py`, `research/pipeline.py`, `research/nondr_citation_audit.py`, `research/synthesis.py`):**
  - Added shared balanced-parenthesis URL utilities (`extract_urls`, `trim_url_punctuation`, `_iter_md_links`, `_sub_md_links`) in `research/citation_grounding.py` so URLs containing balanced parentheses — such as Wikipedia disambiguation links (`https://en.wikipedia.org/wiki/Thomas_McKeown_(physician)`) and Elsevier/Lancet DOIs (`https://doi.org/10.1016/S2542-5196(21)00123-4`) — are extracted and grounded intact without swallowing enclosing prose/Markdown `)` delimiters or leaving stray `)` characters when fabricated links are stripped.
  - Wired all five URL consumers across DR evidence gathering (`engine.py`), citation grounding & liveness (`citation_grounding.py`), low-credibility citation footnoting (`pipeline.py`), non-DR shadow citation auditing (`nondr_citation_audit.py`), and Layer-B source-relevance URL extraction (`synthesis.py`) to the shared helpers.

### Tests
- Expanded Tier-0 gate `tests/integration/test_citation_grounding.py` with 6 new SI-128 tests covering balanced-paren Wikipedia/DOI valid & fabricated links, links wrapped in prose parens, `extract_urls` / `trim_url_punctuation` edge cases, and a producer-consumer contract test from `DeepResearchEngine._dispatch_round` → `ground_citations()` + `pipeline._low_cred_cited_section`.
- Expanded `tests/integration/test_nondr_citation_audit.py` (parenthesized evidence + answer URLs) and `tests/unit/test_synthesis_integrity_directives.py` (`test_si127_verifier_table_grouping_directive_shipped`).
- Verified `53/53` pytest, `11/11` Tier-0 benchmark gates (including `test_version_sync.py` `19/19`), and `tests/smoke/tool_smoke.py`.

### Dependencies / Migration
- None (`requirements.txt` and `config/llm_config.defaults.yaml` unchanged).

### Rollback
- `./scripts/deploy.sh --rollback` (returns to `v1.0.0.362` / `a516b2a`).

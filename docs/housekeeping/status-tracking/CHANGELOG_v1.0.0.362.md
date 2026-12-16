# CHANGELOG v1.0.0.362 — 2026-12-16

## DeepSeek-V4.1-Flash-1214 Readiness, Delivery & Think Isolation, Concurrency Hardening, and Context/Output Headroom (SI-123..SI-126)

### Summary
Hardens RAICA for `deepseek-v4.1-flash:1214-cloud` and heavy Deep Research workloads, resolving four production-grade defects uncovered during 4-way model benchmarking and live OpenWebUI/NewX DR testing, plus fixing silent `num_ctx=8192` fallbacks on the `arbitrator` and `tool_calling` lanes and expanding DR synthesis/verification output caps to `65536`.

### Fixed
- **SI-123 (`user_tools/sandboxed_executor.py`, `fastapi_server_complete.py`):**
  - Eliminated greedy `\[.*...*\]` placeholder regex false positives that matched across Markdown `[Title](URL)` citations inside real 115KB+ reports, destroying PDFs and silently dropping `.html` attachments.
  - Added `_authoritative_content` bypass, `< 500`-char stub length bound, and anchored single-token `fullmatch` placeholder patterns; `_deliver_document` now passes `_authoritative_content=True` and refuses to count `deferred=True` as a created file.
- **SI-124 (`llm_providers/ollama.py`, `llm_providers/param_map.py`, `research/engine.py`, `agents/coding_agent/llm_client.py`):**
  - Stopped `OllamaProvider.generate_stream` from re-inlining Ollama's `thinking` field as `<think>...</think>` into RAICA's response stream/context (now logged locally as hidden char count), eliminating JSON parser pollution and context bloat.
  - Removed shared `self._thinking_started` instance state race across concurrent streams, wired `generate_stream` through `param_map.apply_to_payload` (honoring `max_tokens`), and added `_warn_if_truncated` parity.
  - Added Ollama think-level normalization (`bool`, `low|medium|high|max`, mapping `xhigh -> max` and disable aliases to `False`) in `param_map.py`, defense-in-depth `<think>`/`<thinking>`/`<reasoning>` stripping in `research/engine.py:extract_json_object`, and safe `bool` coercion for `ollama.Client.chat(think=...)` in `agents/coding_agent/llm_client.py`.
- **`arbitrator` & `tool_calling` `num_ctx=8192` fallback (`config/llm_config.defaults.yaml`, `llm_providers/manager.py`, `config_server_cli.py`):**
  - Added `context_window_size: 200000` to both `llm.tool_calling.config` and `arbitrator.config` in release defaults (auto-added to existing site configs via `utils/config_migrate.py` and exposed in the NewX Admin UI).
  - Added a runtime inheritance guard in `LLMManager.initialize()` so secondary lanes on the same provider inherit `primary`'s `context_window_size` if omitted (explicit lane values still win).
  - Updated `config_server_cli.py:set_alias()` to preserve an existing role's `context_window_size` when an alias omits it.
- **SI-125 (`fastapi_server_complete.py`, `research/gate.py`):**
  - Extracted shared `_is_openwebui_meta_task()` (matching legacy OpenWebUI task phrases plus the structural `### Task:` + `<chat_history>` envelope) and evaluated it BEFORE the Deep Research gate, preventing OpenWebUI title/tag/follow-up requests from spawning duplicate full Deep Research pipelines (297s → 2.2s).
  - Added defense-in-depth UI meta-task calibration and explicit `think=False` in `research/gate.py`.
- **SI-126 (`fastapi_server_complete.py`, `config/llm_config.defaults.yaml`):**
  - Added `_SingleFlightPaperJudge` (`asyncio.Lock` + `think=False`) to eliminate the check-then-await thundering herd where 16 concurrent `published_papers_search` calls fired 16 identical domain-judge LLM requests in the same second (tripping Ollama Cloud HTTP 429).
  - Added config-driven `deep_research.engine.loop.paper_search_max_concurrent: 3` semaphore to curb academic API (OpenAlex / Semantic Scholar / Crossref) burst 429s.
  - Added per-event-loop single-flight locking, `Semaphore(2)` concurrency bound, 512-entry cache bound, and `think=False` in `_select_news_categories_llm()`.
- **DR Output Cap Headroom (`config/llm_config.defaults.yaml`):**
  - Raised `deep_research.engine.synthesis.max_answer_tokens` and `deep_research.engine.verification.max_tokens` defaults from `32000` → `65536`.

### Tests
- New Tier-0 gate `tests/integration/test_si123_si124_delivery_and_think.py` (registered in `tests/benchmark/run_benchmark.py`): covers SI-123 placeholder guard, SI-124 de-inlining & concurrent `think=True`/`think="xhigh"` streams + `param_map` + `extract_json_object` + coding_agent SDK coercion, Ollama wire `options.num_ctx` on arbitrator & tool_calling, SI-125 pre-DR meta-task bypass, SI-126 single-flight paper judge & bounded news-category concurrency, and 65536/concurrency config invariants.
- Expanded `tests/unit/test_arbitrator_max_tokens_from_config.py` (`context_window_size` defaults/live config + `LLMManager` inheritance & override precedence) and updated `tests/unit/test_evidence_budget_priority.py` (`>= 32000` floor).
- Verified live on local `:5000` with `deepseek-v4.1-flash:1214-cloud`: `S2_dr_delivery` (PDF + HTML intact), live `SI-124` (`think=True`, `"high"`, `"xhigh"`), live `SI-125` (`2.19s` title bypass), 5 heavy DRs (including `@Ask` 5-stock charting DR with 20/20 inline NewX chart cards), `tests/smoke/tool_smoke.py`, and full Tier 0 (`11/11 PASS`).

### Dependencies / Migration
- **Python dependencies:** None added (`requirements.txt` unchanged).
- **Config migration (automatic on startup via `utils/config_migrate.py`, `config_version: 2`):**
  - Automatically adds three new keys to existing site `config/llm_config.yaml` without altering any site-owned values:
    - `llm.tool_calling.config.context_window_size: 200000`
    - `arbitrator.config.context_window_size: 200000`
    - `deep_research.engine.loop.paper_search_max_concurrent: 3`
  - Operators upgrading an existing site to `deepseek-v4.1-flash:1214-cloud` and `65536` DR caps update their site-owned `config/llm_config.yaml` atomically via `utils.config_migrate.atomic_write` (preserving `0444`).

### Rollback
- Code rollback: `./scripts/deploy.sh --rollback` (returns to `v1.0.0.361` / `a95b37f` and verifies `raica.service`).
- Site config rollback: restore timestamped pre-upgrade backup via `utils.config_migrate.atomic_write` and `sudo systemctl restart raica.service`.

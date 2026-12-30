# CHANGELOG v1.0.0.364 — 2026-12-30

## Charts for Agent-oo1, a server that stays responsive, and three quieter failures (SI-129 to SI-133)

Found by analyzing two stock reports Agent-oo1 requested on 2026-12-30 (555 s and 405 s, one research round each
instead of 2-4, 13 of 36 sources timed out in the first, seven real citations removed, no charts).

### Added
- **Caller name (`client`) on `/v1`, `/llama3_1b/stream` and `/v1/chat/completions` (SI-129).** Callers listed in
  `charts.hosted.clients` get their charts from RAICA: `utils/hosted_charts.py` stores them, `GET /charts/media/<id>`
  serves them. **The NewX path is unchanged:** a request without a listed name uploads to the same address with the same
  header and body as before. Design: `docs/DESIGN_unified_artifact_pathway.md`.

### Fixed
- **The server froze while stocks were analyzed (SI-133, `user_tools/comprehensive_stock_analyzer.py`).** The analyzer
  ran on the event loop, one ticker after another. It now runs in worker threads, `stock_analyzer.max_concurrent` (4) at
  a time. 20 tickers: 223 s with the server frozen, now 70 s with a longest pause of 0.26 s.
- **Same cause, other places:** the citation link check (`research/pipeline.py`), SEC filings
  (`user_tools/sec_edgar_tool.py`, `utils/sec_edgar_client.py`), chart programs (`user_tools/analytical_visualizer.py`).
- **Real citations removed as fabricated (SI-130, `research/citation_grounding.py`, `research/pipeline.py`).** A link
  cited without the query string it was gathered with is restored to the gathered address.
- **Local embeddings failed from 2026-12-22 to 12-30 (SI-131, `utils/embeddings_api.py`).** Loading the model took
  longer than the 15 s limit, Ollama dropped the load, and each retry began again. A call to Ollama now also gets
  `timeout.model_load` seconds.
- **Blank error messages (SI-131, `http_helpers.py`, `utils/embeddings_api.py`, `document_interrogator.py`).** A timeout
  was logged as "provider HTTP 0: " or "failed: 0"; the log now names the cause.
- **142 charts drawn for a NewX that was not running (SI-132, `utils/chart_publisher.py`).** When no connection can be
  opened, drawing and uploading pause for `charts.newx_retry_seconds` (30).

### Configuration (added automatically at the next start; no existing value changes)
`charts.hosted` (clients, directory, retention_hours, max_files), `charts.newx_retry_seconds`,
`stock_analyzer.max_concurrent`, `embeddings_api.local.timeout.model_load`,
`document_interrogator.embedding.timeout.model_load`.

### Tests
- New: `tests/unit/test_hosted_charts.py`, `tests/unit/test_event_loop_stays_free.py`; extended:
  `tests/unit/test_embeddings_api.py`, `tests/integration/test_citation_grounding.py`.
- The new tests fail on v1.0.0.363. Nine defects planted in a scratch copy (for example "every caller hosted", "cache
  shared between destinations") were each caught.
- End to end on a separate server: one Agent-oo1 request (8 charts downloaded, none sent to NewX) and one NewX-style
  request (8 uploads to a stand-in NewX, usual markers) at the same time.

### Dependencies / Migration
- None. Agent-oo1 needs its matching change (`send_raica_prompt` sends `client` and downloads the charts).

### Rollback
- `./scripts/deploy.sh --rollback` (returns to `v1.0.0.363` / `1d725c0`). The added settings are ignored by older code.

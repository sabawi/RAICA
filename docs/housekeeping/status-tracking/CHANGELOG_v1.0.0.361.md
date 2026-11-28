# CHANGELOG v1.0.0.361 — 2026-11-28

## A web page asking RAICA to wait is no longer waited on (SI-122)

### Why
NewX mailed "the AI bots cannot reach their model" 8 times in a week (11-23..28) while RAICA was up. Each alert was one
bot call (mostly @TechNews) that NewX abandoned after 360 s. In all three incidents still in RAICA's log, the request's
`search_web` page fetch of one site went silent for ~15 minutes, then logged `429 Too Many Requests` and dropped the
page. `utils/public_fetch.session` passed an integer retry count to requests, which becomes urllib3
`Retry(total=3)` with `respect_retry_after_header=True`: on a 429/503 carrying `Retry-After`, urllib3 sleeps for the
site's value (uncapped, not bounded by the socket timeout) and tries again, up to three times.

### Fixed
- `public_fetch.session` retries failed connections and reads exactly as before (`Retry(total=n)`), but never retries
  an HTTP answer and never sleeps on `Retry-After` (`status=0`, `respect_retry_after_header=False`). A page answering
  429 or 503 returns at once; every caller already treats a status >= 400 as a failed fetch (source dropped).
- Applies to every `public_fetch` user: `search_web` extraction, news feeds, `lookup_website`, link checks,
  `fetch_image`, document image fetches.

### Tests
- `tests/utilities/test_public_fetch.py::test_a_site_asking_to_wait_is_answered_at_once_never_slept_on` (429 and 503,
  `Retry-After: 4`): one request, under 2 s, status returned. FAILS on 1.0.0.360 (4 requests, ~12 s); goes red again
  with the old integer planted back.
- Retry settings compared field by field with the old `Retry.from_int(3)`: only `status` and
  `respect_retry_after_header` differ.

### Dependencies / migration
- None. No configuration change (`public_fetch.connect_retries` keeps its meaning).

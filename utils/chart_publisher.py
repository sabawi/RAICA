"""
Publish a generated chart and return the URL that goes in its [[chart:...]] marker.

WHERE a chart goes depends on WHO asked (v1.0.0.364, set_chart_client):
  • a caller that names itself (`"client": "<name>"` in the request) and is listed in
    `charts.hosted.clients` → RAICA keeps the picture and serves it (utils/hosted_charts.py,
    GET /charts/media/<id>). Nothing is sent to NewX.
  • everyone else, including every NewX request (NewX sends no name) → NewX's upload, exactly as before.

NewX: POST the PNG to its /internal/chart-upload endpoint (Option B, Phase 3).

Config-driven + flag-gated (config/llm_config.yaml `charts:` block for enabled + upload URL; the shared
secret is a .env secret, CHART_UPLOAD_SECRET, matching NewX). Never raises — returns None on any failure
or when disabled, so a chart problem or a NewX hiccup can never break the analysis/answer.

Production load guards (v1.0.0.171), both enforced in `get_or_publish_chart` — the single choke-point:
  • Same-window cache keyed by (ticker, display_days): a daily-bar chart is identical within a short
    window, so a popular ticker renders once per `cache_ttl_seconds` (default 30 min) and every later
    request — any user, and repeats inside one response — reuses the minted URL (no render, no upload).
  • Per-response cap (`max_per_response`, default 6): a hard fail-safe so no single user response can
    render an unbounded number of charts. Over the cap → no chart (text is unaffected). The counter is a
    shared mutable budget on a contextvar, reset per response, so it aggregates across sequential AND
    concurrently-gathered tool calls in the same response.
"""
import io
import os
import time
import logging
import threading
import contextvars

import requests

logger = logging.getLogger(__name__)

# The client name of the CURRENT request, when RAICA hosts its charts; None = charts go to NewX (default).
_hosted_client: "contextvars.ContextVar" = contextvars.ContextVar("raica_chart_hosted_client", default=None)


def set_chart_client(client, announce: bool = True) -> bool:
    """Record who asked, once per request. True when RAICA hosts this caller's charts.

    An absent or unlisted name changes nothing: those charts go to NewX as they always have."""
    from utils import hosted_charts
    name = client.strip() if isinstance(client, str) else ''
    hosted = bool(name) and name in hosted_charts.clients()
    _hosted_client.set(name if hosted else None)
    if not announce:
        return hosted
    if hosted:
        logger.info("🪪 caller %r: charts are hosted by RAICA (not sent to NewX)", name)
    elif name:
        logger.info("🪪 caller %r is not in charts.hosted.clients: charts use the default NewX path", name[:60])
    return hosted


def _charts_config():
    """(enabled, upload_url, secret, verify_tls). Fail-closed: enabled+url+secret must all be present.

    Deployment (.env) overrides take PRECEDENCE over the yaml so the SAME committed config works across
    environments and survives a deploy's `git checkout -- config` (v1.0.0.175):
      • RAICA_CHARTS_ENABLED  (true/false) → overrides `charts.enabled`
      • NEWX_CHART_UPLOAD_URL             → overrides `charts.newx_upload_url`
      • CHART_UPLOAD_SECRET               → the shared secret (always .env; never in yaml)
    Live (sabawi.net) NewX runs HTTP on :9876 (TLS terminated upstream) → set the URL to
    http://localhost:9876/...; local dev uses the yaml https default. verify_tls defaults True (secure),
    is irrelevant for http, and is set false for the loopback self-signed https case.
    """
    try:
        from utils.config_loader import config_loader
        cfg = (config_loader.load_config().get('charts', {}) or {})
    except Exception:
        cfg = {}
    _env_enabled = os.getenv('RAICA_CHARTS_ENABLED')
    enabled = (_env_enabled.strip().lower() == 'true') if _env_enabled is not None else bool(cfg.get('enabled', False))
    url = (os.getenv('NEWX_CHART_UPLOAD_URL') or cfg.get('newx_upload_url') or '').strip()
    secret = os.getenv('CHART_UPLOAD_SECRET', '').strip()
    verify_tls = bool(cfg.get('verify_tls', True))
    return enabled, url, secret, verify_tls


def charts_enabled() -> bool:
    """True when a chart made now has somewhere to go: the feature is on AND (RAICA hosts this caller's
    charts, or NewX's endpoint URL and shared secret are both configured)."""
    enabled, url, secret, _ = _charts_config()
    if _hosted_client.get():
        return bool(enabled)
    return bool(enabled and url and secret)


# --- NewX unreachable: stop drawing charts nobody can receive ----------------------------------------
# 2026-12-30: NewX was down and one research request drew and tried to upload 142 charts. A failed upload
# releases its budget slot, so the per-response caps never applied. When no connection can be opened at all
# (an error answer, a slow one or one cut off half-way proves NewX is up) uploads pause for `charts.newx_retry_seconds`, then ONE is tried
# again. The timestamp is what makes a second attempt inside the pause impossible.
_down_lock = threading.Lock()
_newx_down_until = {}   # upload url -> epoch when the next attempt is allowed


def _newx_retry_seconds() -> float:
    from utils.config_loader import config_loader
    return float((config_loader.load_config().get('charts', {}) or {}).get('newx_retry_seconds') or 0)


def _never_connected(e: Exception) -> bool:
    """True when nothing was listening at the address, as opposed to NewX answering badly."""
    from urllib3.exceptions import NewConnectionError
    reason = getattr(e.args[0], 'reason', None) if e.args else None
    return isinstance(e, requests.exceptions.ConnectTimeout) or isinstance(reason, NewConnectionError)


def _newx_paused(url: str) -> bool:
    with _down_lock:
        return time.time() < _newx_down_until.get(url, 0)


def _note_newx_unreachable(url: str) -> None:
    pause = _newx_retry_seconds()
    if pause <= 0:
        return
    with _down_lock:
        _newx_down_until[url] = time.time() + pause
    logger.warning("chart_publisher: NewX is unreachable; no chart is drawn or uploaded for %.0fs", pause)


def _destination_paused() -> bool:
    return not _hosted_client.get() and _newx_paused(_charts_config()[1])


def chart_display_days(default: int = 126) -> int:
    """Trading sessions to show on the main chart (config/llm_config.yaml charts.display_days)."""
    try:
        from utils.config_loader import config_loader
        return int((config_loader.load_config().get('charts', {}) or {}).get('display_days', default))
    except Exception:
        return default


def _budget_cfg(min_default: int = 2, soft_default: int = 10, hard_default: int = 30, ttl_default: int = 1800):
    """(min_charts_per_stock, soft_cap, hard_cap, cache_ttl_seconds) from config/llm_config.yaml charts.

    min_charts_per_stock — each stock is GUARANTEED this many charts (main + a sub-chart), reserved before
      the shared pool, even in a large basket (the main chart is requested first so it's always reserved).
    soft_cap (max_per_response) — beyond each stock's minimum, EXTRA sub-charts are granted only while the
      running total is below this; a few-stock query draws rich extras, a big basket mostly gets minimums.
    hard_cap — absolute ceiling on total charts per response (guards a huge basket)."""
    try:
        from utils.config_loader import config_loader
        cfg = (config_loader.load_config().get('charts', {}) or {})
        return (int(cfg.get('min_charts_per_stock', min_default)),
                int(cfg.get('max_per_response', soft_default)),
                int(cfg.get('hard_cap_per_response', hard_default)),
                int(cfg.get('cache_ttl_seconds', ttl_default)))
    except Exception:
        return min_default, soft_default, hard_default, ttl_default


# --- same-window URL cache (process-global, thread-safe) --------------------------------------------
_cache_lock = threading.Lock()
_url_cache = {}   # (TICKER, display_days, variant, destination) -> (url, expiry_epoch)


def _cache_get(key):
    with _cache_lock:
        v = _url_cache.get(key)
        if not v:
            return None
        url, exp = v
        if time.time() >= exp:
            _url_cache.pop(key, None)
            return None
        return url


def _cache_put(key, url, ttl):
    with _cache_lock:
        _url_cache[key] = (url, time.time() + max(0, ttl))


# --- per-response chart budget (shared mutable object on a contextvar) -------------------------------
class _Budget:
    __slots__ = ("per_ticker", "total", "lock")

    def __init__(self):
        self.per_ticker = {}   # TICKER -> charts committed this response (for the per-stock minimum guarantee)
        self.total = 0
        self.lock = threading.Lock()


_response_budget: "contextvars.ContextVar" = contextvars.ContextVar("raica_chart_budget", default=None)


def reset_response_charts():
    """Start a fresh per-response chart budget. Call once at the start of each user response so the
    `max_per_response` cap counts from zero (set before any tool dispatch so gathered tool calls share it)."""
    _response_budget.set(_Budget())


def get_or_publish_chart(ticker: str, display_days: int, render_fn, variant: str = None):
    """Cache- and cap-aware chart publishing (the single entry point callers should use).

    render_fn is a zero-arg callable that produces PNG bytes (deferred so a cache hit skips rendering).
    `variant` distinguishes different charts for the SAME (ticker, display_days) — e.g. an event
    sub-chart keyed by its type+date — so they don't collide in the cache (default None = the main chart).
    Returns the same-origin URL to embed in a [[chart:...]] marker, or None (disabled / capped / failed).
    """
    if not charts_enabled():
        return None
    if _destination_paused():
        return None
    # The destination is part of the key: a NewX URL means nothing to a hosted caller, and the reverse.
    key = (str(ticker).upper(), int(display_days), variant, 'hosted' if _hosted_client.get() else 'newx')

    # 1) cache hit → reuse, no render/upload, no budget spend
    hit = _cache_get(key)
    if hit:
        logger.info(f"chart cache HIT {key[0]}@{key[1]}d → {hit}")
        return hit

    # 2) per-response budget: GUARANTEE each stock its first `min_charts_per_stock` charts (main + a sub —
    #    the main is requested first so it's always reserved), then hand EXTRA sub-charts from a shared pool
    #    (soft_cap) to whichever stocks race first, under an absolute hard ceiling. Reserve the slot up front
    #    so concurrently-gathered tool calls can't overshoot. Every stock gets its minimum regardless of order.
    min_per_stock, soft_cap, hard_cap, ttl = _budget_cfg()
    budget = _response_budget.get()
    tkr = key[0]
    if budget is not None:
        with budget.lock:
            if budget.total >= hard_cap:
                logger.info(f"chart hard cap reached ({budget.total}/{hard_cap}) — skipping chart for {tkr}")
                return None
            per = budget.per_ticker.get(tkr, 0)
            # extra chart (this stock already has its minimum) is allowed only while the shared pool has room
            if per >= min_per_stock and budget.total >= soft_cap:
                logger.info(f"chart cap reached ({tkr}: {per}/{min_per_stock} min, total {budget.total}/soft "
                            f"{soft_cap}) — skipping extra chart")
                return None
            budget.per_ticker[tkr] = per + 1
            budget.total += 1

    # 3) render (deferred) + publish; cache the URL on success, release the reserved slot on failure
    url = None
    try:
        png = render_fn()
        url = publish_chart(png, f"{key[0]}_{variant or 'technical'}") if png else None
    except Exception as e:  # noqa: BLE001 — a chart failure must never break the caller
        logger.info(f"get_or_publish_chart error for {key[0]}: {e}")
    if url:
        _cache_put(key, url, ttl)
    elif budget is not None:
        with budget.lock:
            budget.per_ticker[tkr] = max(0, budget.per_ticker.get(tkr, 1) - 1)
            budget.total = max(0, budget.total - 1)
    return url


def publish_chart(png_bytes, filename_hint: str = "chart", timeout: float = 15.0):
    """Store the picture where the current caller can fetch it; return its URL, or None (failure/disabled).

    A hosted caller's picture stays in RAICA; any other goes to NewX, which mints a same-origin media URL."""
    if not png_bytes:
        return None
    enabled, url, secret, verify_tls = _charts_config()
    if _hosted_client.get():
        if not enabled:
            return None
        try:
            from utils import hosted_charts
            return hosted_charts.save(png_bytes)
        except Exception as e:  # noqa: BLE001 — never break the caller
            logger.warning(f"chart_publisher: could not host the chart: {type(e).__name__}: {e}")
            return None
    if not (enabled and url and secret) or _newx_paused(url):
        return None
    try:
        files = {'file': (f"{filename_hint}.png", io.BytesIO(png_bytes), 'image/png')}
        r = requests.post(url, files=files, headers={'X-Chart-Upload-Secret': secret},
                          timeout=timeout, verify=verify_tls)
        if r.status_code == 200:
            return (r.json() or {}).get('url') or None
        logger.warning(f"chart_publisher: upload failed HTTP {r.status_code}: {r.text[:120]}")
    except Exception as e:  # noqa: BLE001 — never break the caller
        logger.warning(f"chart_publisher: upload error: {e}")
        if _never_connected(e):
            _note_newx_unreachable(url)
    return None

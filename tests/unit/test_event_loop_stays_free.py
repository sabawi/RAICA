"""Slow work must not stop the server from answering anyone else.

2026-12-30: the stock analyzer ran its Yahoo requests, web search and chart drawing directly on the event loop.
Twenty tickers in a row held it for 171s and 223s: every other request waited, research sources timed out
without ever being tried, and both reports ended after one of their 2-4 rounds.

Each test runs the real code with only its slow outside call replaced by a sleep, and counts how often the
loop got to run meanwhile. No network. Run: ./venv/bin/python -m pytest -q tests/unit/test_event_loop_stays_free.py
"""
import asyncio
import os
import sys
import threading
import time
from unittest import mock

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

import user_tools.comprehensive_stock_analyzer as A  # noqa: E402
from utils.config_loader import config_loader  # noqa: E402

config_loader.load_config()     # read once, as the server does at start-up; parsing it takes 0.35s

SLOW = 0.4


async def _longest_freeze(work):
    """Run `work` and return (its result, the longest time the loop was unable to run anything else)."""
    longest, done = 0.0, False

    async def watch():
        nonlocal longest
        while not done:
            t = time.monotonic()
            await asyncio.sleep(0.01)
            longest = max(longest, time.monotonic() - t)
    watcher = asyncio.create_task(watch())
    await asyncio.sleep(0.02)
    result = await work
    done = True
    await watcher
    return result, longest


def _slow(result, seen=None):
    def call(*a, **kw):
        time.sleep(SLOW)
        if seen is not None:
            seen.append((a, kw))
        return result
    return call


# ── stock analyzer ──────────────────────────────────────────────────────────────────────────────────────────
def test_the_detector_sees_a_frozen_loop():
    """Positive control: without this, a detector that never fires would pass every test below."""
    async def freezes():
        time.sleep(SLOW)
    assert asyncio.run(_longest_freeze(freezes()))[1] >= SLOW


def test_the_stock_analyzer_leaves_the_loop_free():
    tool = A.ComprehensiveStockAnalyzerTool()
    with mock.patch.object(tool, '_get_real_time_data', _slow({'error': 'stop here'})):
        result, freeze = asyncio.run(_longest_freeze(tool.execute(ticker='AAPL')))
    assert result['error'] == 'stop here'
    assert freeze < SLOW / 2


def test_tickers_run_in_parallel_up_to_the_configured_limit():
    """In a row, 20 tickers of 12s do not fit into the 180s a research source is given."""
    limit = config_loader.load_config()['stock_analyzer']['max_concurrent']
    running, most, lock = 0, 0, threading.Lock()

    def fetch(ticker):
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        time.sleep(0.1)
        with lock:
            running -= 1
        return {'error': ticker}
    tool = A.ComprehensiveStockAnalyzerTool()

    async def many():
        return await asyncio.gather(*(tool.execute(ticker=f'T{i}') for i in range(limit * 3)))
    with mock.patch.object(tool, '_get_real_time_data', fetch):
        results = asyncio.run(many())
    assert most == limit
    assert [r['error'] for r in results] == [f'T{i}' for i in range(limit * 3)]


def test_the_worker_knows_whose_request_it_is():
    """The chart budget and the chart destination are per-request values; a plain thread would not see them, and
    Agent-oo1's charts would go to NewX."""
    from utils import chart_publisher as P
    seen = []

    def fetch(ticker):
        seen.append((ticker, P._hosted_client.get(), P._response_budget.get()))
        return {'error': 'x'}
    tool = A.ComprehensiveStockAnalyzerTool()

    async def request(ticker, client):
        P.reset_response_charts()
        P._hosted_client.set(client)
        await tool.execute(ticker=ticker)
        return ticker, client, P._response_budget.get()

    async def both():
        return await asyncio.gather(request('A', 'agent-oo1'), request('B', None))
    with mock.patch.object(tool, '_get_real_time_data', fetch):
        expected = asyncio.run(both())
    assert sorted(seen, key=lambda t: t[0]) == expected
    assert expected[0][2] is not expected[1][2]


@pytest.mark.parametrize('before', [None, '/some/zoneinfo'])
def test_overlapping_tickers_put_the_timezone_path_back(monkeypatch, before):
    """The path is process-wide. Each ticker used to save and restore it alone, so in parallel the second one
    saved the first one's temporary value and left it in place."""
    from utils.platform import EnvironmentManager
    if before is None:
        monkeypatch.delenv('PYTHONTZPATH', raising=False)
    else:
        monkeypatch.setenv('PYTHONTZPATH', before)
    monkeypatch.setattr(EnvironmentManager, 'setup_tzdata_path',
                        staticmethod(lambda: os.environ.__setitem__('PYTHONTZPATH', '/venv/zoneinfo')))
    during = []

    class Ticker:
        def __init__(self, symbol):
            time.sleep(0.05 if symbol == 'FIRST' else 0.25)
            during.append(os.environ.get('PYTHONTZPATH'))
            raise ValueError('stop here')
    monkeypatch.setattr(A.yf, 'Ticker', Ticker)
    monkeypatch.setattr(config_loader, 'load_config', lambda: {'stock_analyzer': {'fetch_retries': 1}})
    tool = A.ComprehensiveStockAnalyzerTool()
    first = threading.Thread(target=tool._get_real_time_data, args=('FIRST',))
    second = threading.Thread(target=tool._get_real_time_data, args=('SECOND',))
    first.start()
    time.sleep(0.02)
    second.start()
    first.join()
    second.join()
    assert during == ['/venv/zoneinfo'] * 2
    assert os.environ.get('PYTHONTZPATH') == before


def test_a_failing_timezone_setup_does_not_unbalance_the_next_ticker(monkeypatch):
    from utils.platform import EnvironmentManager
    monkeypatch.setattr(EnvironmentManager, 'setup_tzdata_path', staticmethod(lambda: 1 / 0))
    assert 'error' in A.ComprehensiveStockAnalyzerTool()._get_real_time_data('AAPL')
    assert A._tzdata_from_venv._users == 0


# ── the other tools and steps that waited on the loop ───────────────────────────────────────────────────────
def test_the_sec_tool_leaves_the_loop_free():
    from user_tools.sec_edgar_tool import SECEdgarTool
    seen = []
    tool = SECEdgarTool()
    with mock.patch('user_tools.sec_edgar_tool.FeatureFlags.ENABLE_SEC_EDGAR', True), \
            mock.patch.object(tool.client, 'get_company_filings', _slow([], seen)):
        _, freeze = asyncio.run(_longest_freeze(tool.execute(ticker='AAPL')))
    assert len(seen) == 1 and freeze < SLOW / 2


def test_sec_lookups_never_overlap():
    """They share one HTTP session, which belongs to one event loop, and the clock that keeps RAICA under
    sec.gov's request limit."""
    from utils.sec_edgar_client import SECEdgarClient
    client, running, most = SECEdgarClient(), 0, 0

    async def lookup(*a):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.05)
        running -= 1
        return []

    async def many():
        await asyncio.gather(*(asyncio.to_thread(client.get_company_filings, 'A', ['10-K']) for _ in range(4)))
    with mock.patch.object(client, '_get_company_filings_async', lookup):
        asyncio.run(many())
    assert most == 1


def test_running_a_chart_program_leaves_the_loop_free():
    from user_tools.analytical_visualizer import AnalyticalVisualizerTool
    tool = AnalyticalVisualizerTool()
    code = {'success': True, 'code': f'import time; time.sleep({SLOW * 2})', 'filename': 'x.png', 'output_path': 'x.png'}
    _, freeze = asyncio.run(_longest_freeze(tool.execute_visualization_code(code)))
    assert freeze < SLOW


async def _finish_report(pipeline, link_liveness, check, url):
    """The real pipeline with research and writing already done: one gathered page, cited without its query."""
    class Engine:
        def __init__(self, *a):
            pass

        async def run(self, *a, **kw):
            return {'evidence': [{'urls': [url + '?fr=feed'], 'content': 'x'}], 'metadata': {}}

    class Synthesizer(Engine):
        async def run(self, *a, **kw):
            return {'final_answer': f'Read the [story]({url}).', 'metadata': {}}
    config = {'normalize_request': False,
              'citation_grounding': {'enabled': True, 'verify_live': {'enabled': True, 'shadow': False}}}
    with mock.patch.object(pipeline, 'DeepResearchEngine', Engine), \
            mock.patch.object(pipeline, 'ResearchSynthesizer', Synthesizer), \
            mock.patch.object(link_liveness, 'filter_live_article_urls', check):
        return (await pipeline.run_deep_research_pipeline(None, None, config, 'q'))['answer']


def test_the_citation_link_check_leaves_the_loop_free():
    """It fetches every cited page (32s for one report) while the report is being finished."""
    from research import link_liveness, pipeline
    url, checked = 'https://site.example/story', []

    def check(urls, **kw):
        time.sleep(SLOW)
        checked.extend(urls)
        return set(urls)
    text, freeze = asyncio.run(_longest_freeze(_finish_report(pipeline, link_liveness, check, url)))
    assert freeze < SLOW / 2
    assert checked == [url + '?fr=feed']
    assert f'[story]({url}?fr=feed)' in text          # and the reader gets the address that was gathered

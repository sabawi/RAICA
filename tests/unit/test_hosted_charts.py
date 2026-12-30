"""Charts go to whoever asked: a named caller's charts stay in RAICA, everyone else's go to NewX unchanged.

2026-12-30: Agent-oo1 asked for a stock report. RAICA could not tell it from NewX, tried 142 times to upload
charts to NewX (which was not running), drew each of them first, and Agent-oo1 received none.

Nothing leaves this machine: `requests.post` is replaced in every test and an unexpected call fails it.
Run: ./venv/bin/python -m pytest -q tests/unit/test_hosted_charts.py
"""
import asyncio
import io
import os
import re
import sys
import time
from unittest import mock

import pytest
import requests

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from utils import chart_publisher as P  # noqa: E402
from utils import hosted_charts as H  # noqa: E402
import fastapi_server_complete as F  # noqa: E402  (here, not in a test: it reads the real config when imported)

NEWX = 'https://newx.invalid/internal/chart-upload'
HOSTED_URL = re.compile(r'/charts/media/[0-9a-f]{32}\.png')


def _png(size=(4, 4)):
    from PIL import Image
    buf = io.BytesIO()
    Image.new('RGB', size, 'red').save(buf, 'PNG')
    return buf.getvalue()


PNG = _png()
REAL_POST = requests.post


class NewX:
    """Stands in for requests.post. `error` = raise it; `status` = answer with it."""

    def __init__(self):
        self.calls, self.error, self.status = [], None, 200

    def __call__(self, url, **kw):
        self.calls.append((url, kw, [(n, f.read(), t) for n, f, t in kw['files'].values()]))
        if self.error:
            raise self.error
        r = mock.Mock(status_code=self.status, text='')
        r.json.return_value = {'url': '/static/images/media/%032x.png' % len(self.calls)}
        return r


@pytest.fixture
def newx(tmp_path, monkeypatch):
    cfg = {'charts': {'enabled': True, 'newx_upload_url': NEWX, 'verify_tls': False, 'min_charts_per_stock': 2,
                      'max_per_response': 10, 'hard_cap_per_response': 30, 'cache_ttl_seconds': 1800,
                      'newx_retry_seconds': 30,
                      'hosted': {'clients': ['agent-oo1'], 'directory': str(tmp_path / 'charts'),
                                 'retention_hours': 1, 'max_files': 3}}}
    for name in ('RAICA_CHARTS_ENABLED', 'NEWX_CHART_UPLOAD_URL'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('CHART_UPLOAD_SECRET', 'test-only')
    P._url_cache.clear()
    P._newx_down_until.clear()
    P.set_chart_client(None)
    fake = NewX()
    fake.cfg, fake.dir = cfg, tmp_path / 'charts'
    with mock.patch('utils.config_loader.config_loader.load_config', return_value=cfg), \
            mock.patch('requests.post', fake):
        yield fake
    P.set_chart_client(None)
    P._url_cache.clear()
    P._newx_down_until.clear()


# ── who asked decides ───────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize('client', [None, '', '  ', 'someone-else', 'AGENT-OO1', 7, ['agent-oo1'], {'a': 1}])
def test_everyone_not_listed_uses_newx_exactly_as_before(newx, client):
    """The RAICA-to-NewX connection must not change: same address, same header, same body, same returned URL."""
    assert P.set_chart_client(client) is False
    assert P.publish_chart(PNG, 'AAPL_technical') == '/static/images/media/%032x.png' % 1
    (url, kw, sent), = newx.calls
    assert url == NEWX
    assert kw['headers'] == {'X-Chart-Upload-Secret': 'test-only'}
    assert list(kw['files']) == ['file'] and sent == [('AAPL_technical.png', PNG, 'image/png')]
    assert kw['verify'] is False and kw['timeout'] == 15.0
    assert not newx.dir.exists()


def test_a_listed_caller_gets_a_hosted_chart_and_newx_is_not_contacted(newx):
    assert P.set_chart_client('agent-oo1') is True
    url = P.publish_chart(PNG)
    assert HOSTED_URL.fullmatch(url)
    assert H.path_for(url.rsplit('/', 1)[1]).read_bytes() == PNG
    assert newx.calls == []


def test_a_listed_caller_needs_no_newx_settings(newx, monkeypatch):
    """Agent-oo1 must get charts on a machine where NewX was never set up."""
    monkeypatch.delenv('CHART_UPLOAD_SECRET')
    assert P.charts_enabled() is False
    P.set_chart_client('agent-oo1')
    assert P.charts_enabled() is True and P.publish_chart(PNG)
    newx.cfg['charts']['enabled'] = False
    assert P.charts_enabled() is False and P.publish_chart(PNG) is None


def test_without_a_hosted_block_every_caller_uses_newx(newx):
    del newx.cfg['charts']['hosted']
    assert P.set_chart_client('agent-oo1') is False
    assert P.publish_chart(PNG).startswith('/static/')
    assert H.path_for('a' * 32 + '.png') is None


def test_the_two_destinations_never_share_a_cached_url(newx):
    """The cache was keyed by ticker only: NewX would have been handed a URL only RAICA serves, or the reverse."""
    first = P.get_or_publish_chart('AAPL', 126, lambda: PNG)
    P.set_chart_client('agent-oo1')
    second = P.get_or_publish_chart('AAPL', 126, lambda: PNG)
    assert first.startswith('/static/') and HOSTED_URL.fullmatch(second)
    assert P.get_or_publish_chart('AAPL', 126, lambda: 1 / 0) == second
    P.set_chart_client(None)
    assert P.get_or_publish_chart('AAPL', 126, lambda: 1 / 0) == first
    assert len(newx.calls) == 1


def test_two_requests_at_once_keep_their_own_destination(newx):
    async def request(client):
        P.set_chart_client(client)
        await asyncio.sleep(0.01)
        return await asyncio.to_thread(P.publish_chart, PNG)

    async def both():
        return await asyncio.gather(request('agent-oo1'), request(None), request('agent-oo1'), request(None))
    a, b, c, d = asyncio.run(both())
    assert HOSTED_URL.fullmatch(a) and HOSTED_URL.fullmatch(c)
    assert b.startswith('/static/') and d.startswith('/static/')


def _refused():
    """The real error of a real refused connection (nothing listens on this port)."""
    import socket
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
    try:
        REAL_POST(f'http://127.0.0.1:{port}/', timeout=3)
    except requests.exceptions.ConnectionError as e:
        return e
    raise AssertionError('the connection was not refused')


# ── NewX unreachable ────────────────────────────────────────────────────────────────────────────────────────
def test_unreachable_newx_is_tried_once_per_pause_and_nothing_is_drawn(newx, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(P.time, 'time', lambda: now[0])
    newx.error = _refused()
    drawn = []

    def draw():
        drawn.append(1)
        return PNG
    P.reset_response_charts()
    for i in range(50):
        assert P.get_or_publish_chart(f'T{i}', 126, draw) is None
        assert P.publish_chart(PNG) is None
    assert len(newx.calls) == 1 and len(drawn) == 1
    now[0] += 31                                     # NewX came back: the next chart goes through
    newx.error = None
    assert P.get_or_publish_chart('AAPL', 126, draw).startswith('/static/')


@pytest.mark.parametrize('failure', [500, 403, requests.exceptions.ReadTimeout('slow'),
                                     requests.exceptions.ConnectionError('Connection aborted.')])
def test_a_newx_that_answers_is_never_paused(newx, failure):
    """An error answer or one slow upload proves NewX is there; the next chart may well work."""
    if isinstance(failure, int):
        newx.status = failure
    else:
        newx.error = failure
    assert P.publish_chart(PNG) is None
    newx.status, newx.error = 200, None
    assert P.publish_chart(PNG).startswith('/static/')


def test_a_newx_outage_does_not_stop_hosted_charts(newx):
    newx.error = _refused()
    assert P.publish_chart(PNG) is None
    P.set_chart_client('agent-oo1')
    assert P.get_or_publish_chart('AAPL', 126, lambda: PNG)


# ── the store ───────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize('name', ['', '../../.env', '..%2f.env', 'a' * 32, 'a' * 32 + '.py', 'A' * 32 + '.png',
                                  '.' + 'a' * 32 + '.png.tmp', 'a' * 32 + '.png\n', '/etc/passwd'])
def test_only_names_the_store_creates_can_be_fetched(newx, name):
    newx.dir.mkdir()
    (newx.dir / 'secret.txt').write_text('x')
    assert H.path_for(name) is None


def test_something_that_is_not_a_picture_is_never_stored(newx):
    P.set_chart_client('agent-oo1')
    assert P.publish_chart(b'<html>not a picture</html>') is None
    assert not newx.dir.exists() or list(newx.dir.iterdir()) == []


def test_old_pictures_are_removed_and_the_count_is_limited(newx):
    newx.dir.mkdir()
    keep = newx.dir / 'notes.txt'                    # not ours: never deleted
    keep.write_text('x')
    os.utime(keep, (1, 1))
    old = newx.dir / ('0' * 32 + '.png')
    old.write_bytes(PNG)
    os.utime(old, (time.time() - 7200,) * 2)
    names = []
    for i in range(5):
        names.append(H.save(PNG).rsplit('/', 1)[1])
        os.utime(newx.dir / names[-1], (time.time() - 100 + i,) * 2)
    assert not old.exists() and keep.exists()
    assert [H.path_for(n) is not None for n in names] == [False, False, True, True, True]


# ── through the server's own routes ─────────────────────────────────────────────────────────────────────────
def test_the_server_serves_a_hosted_chart_and_nothing_else(newx):
    from fastapi.testclient import TestClient
    P.set_chart_client('agent-oo1')
    url = P.publish_chart(PNG)
    client = TestClient(F.app)                       # no `with`: the start-up jobs must not run
    r = client.get(url)
    assert (r.status_code, r.headers['content-type'], r.content) == (200, 'image/png', PNG)
    assert client.get('/charts/media/' + 'f' * 32 + '.png').status_code == 404
    assert client.get('/charts/media/..%2f..%2fversion.py').status_code == 404


def test_the_marker_repair_accepts_a_hosted_chart_and_does_not_read_it_as_a_source(newx):
    """The writer sometimes damages a marker; the repair finds the original by its /media/<hex>. part. And a
    full http address would be collected as evidence, so the marker holds a path."""
    from research.citation_grounding import extract_urls
    P.set_chart_client('agent-oo1')
    marker = f'[[chart:{P.publish_chart(PNG)}|align=center|caption="AAPL"]]'
    assert F._CHART_HASH_RE_SRV.search(marker)
    assert extract_urls(marker) == []


@pytest.mark.parametrize('body,expected', [({'client': 'agent-oo1'}, 'agent-oo1'), ({}, None)])
def test_the_openai_route_carries_the_callers_name_to_the_pipeline(newx, body, expected):
    """The request model ignores unknown fields, so an undeclared `client` would vanish without a trace. NewX
    uses this route and sends no name: its request must reach the pipeline without the field."""
    from fastapi.testclient import TestClient
    seen = []

    async def pipeline(native_request_data, model):
        seen.append(native_request_data)
        yield b''
    with mock.patch.object(F, 'openai_direct_stream', pipeline):
        TestClient(F.app).post('/v1/chat/completions', json={
            'model': 'RAICA-Model1', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': False, **body})
    assert len(seen) == 1
    assert seen[0].get('client') == expected and ('client' in seen[0]) == bool(expected)

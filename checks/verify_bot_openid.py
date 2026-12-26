# -*- coding: utf-8 -*-
"""Offline checks for asynchronous/retrying bot OpenID lookup (no real network)."""
import asyncio
import io
import sys
import time
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import official_bot_adapter as adapter


class Resp:
    def __init__(self, status, body, delay=0):
        self.status, self.body, self.delay = status, body, delay

    async def __aenter__(self):
        if self.delay:
            await asyncio.sleep(self.delay)
        return self

    async def __aexit__(self, *a):
        return False

    async def json(self):
        return self.body

    async def text(self):
        return self.body if isinstance(self.body, str) else str(self.body)


class Session:
    plan = []
    calls = []

    def __init__(self, *a, **kw):
        self._plan = Session.plan

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def get(self, url, headers=None, timeout=None):
        Session.calls.append((url, headers, timeout))
        if not self._plan:
            raise AssertionError('unexpected OpenID HTTP request')
        item = self._plan.pop(0)
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, tuple) and len(item) == 3:
            status, body, delay = item
            return Resp(status, body, delay)
        status, body = item
        return Resp(status, body)


def reset(plan, *, token=True):
    adapter.BOT_OPENID = None
    adapter.LAST_BOT_OPENID_ERROR = ''
    adapter._bot_openid_bg_task = None
    adapter._bot_openid_lock = None
    adapter._bot_openid_lock_loop = None
    adapter._bot_openid_next_retry_at = 0.0
    adapter.ACCESS_TOKEN = 'offline-token' if token else None
    adapter.TOKEN_EXPIRE_TIME = time.time() + 3600 if token else 0
    Session.plan = list(plan)
    Session.calls = []


async def run_with_session(coro):
    with patch.object(adapter.aiohttp, 'ClientSession', Session):
        return await coro


def main():
    assert adapter.BOT_OPENID_FETCH_ATTEMPTS == 3
    assert adapter.BOT_OPENID_RETRY_DELAY == 1.5

    # 1) timeout twice -> success on third; default delay 1.5s twice.
    reset([asyncio.TimeoutError('Read timeout'), asyncio.TimeoutError('Read timeout'), (200, {'id': 'BOT_OPENID_OK'})])
    sleeps = []
    real_sleep = asyncio.sleep

    async def fake_sleep(sec):
        sleeps.append(sec)
        await real_sleep(0)

    out = io.StringIO()

    async def one():
        with redirect_stdout(out):
            return await run_with_session(adapter.get_bot_openid())
    with patch.object(adapter.asyncio, 'sleep', fake_sleep):
        result = asyncio.run(one())
    assert result == 'BOT_OPENID_OK' and adapter.BOT_OPENID == 'BOT_OPENID_OK'
    assert len(Session.calls) == 3 and sleeps == [1.5, 1.5], (sleeps, len(Session.calls))
    assert 'WARNING' in out.getvalue() and '第1/3次' in out.getvalue() and '机器人自身 OpenID' in out.getvalue()

    # 2) three consecutive timeouts: return default empty, keep error, do not raise.
    reset([asyncio.TimeoutError('Read timeout')] * 3)
    out = io.StringIO()

    async def two():
        with redirect_stdout(out):
            return await run_with_session(adapter.get_bot_openid(delay=0))
    assert asyncio.run(two()) == ''
    assert adapter.BOT_OPENID is None and 'Read timeout' in adapter.LAST_BOT_OPENID_ERROR
    assert len(Session.calls) == 3 and '连续 3 次获取机器人 OpenID 失败' in out.getvalue()

    # 3) HTTP 5xx/401 style failure also retries and reports last response.
    reset([(500, 'temporary error'), (200, {'id': 'SECOND_TRY'})])
    out = io.StringIO()

    async def three():
        with redirect_stdout(out):
            return await run_with_session(adapter.get_bot_openid(delay=0))
    assert asyncio.run(three()) == 'SECOND_TRY'
    assert len(Session.calls) == 2 and adapter.LAST_BOT_OPENID_ERROR == ''

    # 4) cache hit never touches HTTP.
    reset([])
    adapter.BOT_OPENID = 'CACHED_OPENID'
    assert asyncio.run(run_with_session(adapter.get_bot_openid(delay=0))) == 'CACHED_OPENID'
    assert Session.calls == []

    # 5) sync accessor outside loop never blocks and never does network I/O.
    reset([])
    start = time.perf_counter()
    assert adapter.get_bot_openid_sync() == ''
    assert time.perf_counter() - start < 0.1 and Session.calls == []

    # 6) inside a loop, sync accessor returns immediately but schedules a background task.
    reset([(200, {'id': 'BACKGROUND_ID'}, 0.15)])

    async def bg_test():
        start = time.perf_counter()
        with patch.object(adapter.aiohttp, 'ClientSession', Session):
            val = adapter.get_bot_openid_sync()
            task = adapter._bot_openid_bg_task
            elapsed = time.perf_counter() - start
            assert val == '' and elapsed < 0.1 and task is not None
            await task
        assert adapter.BOT_OPENID == 'BACKGROUND_ID'
    asyncio.run(bg_test())

    # 7) blocking token fetch is offloaded to a thread; event loop remains responsive.
    reset([(200, {'id': 'TOKEN_THREAD_ID'})], token=False)
    old_ensure = adapter.ensure_token
    def slow_token():
        time.sleep(0.2)
        adapter.ACCESS_TOKEN = 'slow-token'
        return 'slow-token'
    adapter.ensure_token = slow_token
    try:
        async def token_test():
            ticks = 0
            stop = False
            async def ticker():
                nonlocal ticks
                while not stop:
                    ticks += 1
                    await asyncio.sleep(0.02)
            t = asyncio.create_task(ticker())
            result = await run_with_session(adapter.get_bot_openid(retries=1, delay=0))
            stop = True
            await t
            assert result == 'TOKEN_THREAD_ID' and ticks >= 3, (result, ticks)
            assert Session.calls and Session.calls[0][1]['Authorization'] == 'QQBot slow-token'
        asyncio.run(token_test())
    finally:
        adapter.ensure_token = old_ensure

    # 8) both official startup paths schedule the background prewarm.
    for filename in ('official_bot_adapter.py', '云朵主程序彩色日志版.py'):
        source = (ROOT / filename).read_text(encoding='utf-8')
        assert 'ensure_bot_openid_background()' in source.split('async def official_bot_main', 1)[1]
    print('BOT OPENID CHECKS PASSED')


if __name__ == '__main__':
    main()

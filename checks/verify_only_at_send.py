# -*- coding: utf-8 -*-
"""Offline regression for 网页「只 @ 人」发送（真实 _send_message_official_impl 路径）。

覆盖：
  1. 纯 @（文本为空、at_openids 有完整 member_openid）→ 不被“消息为空”拦截，
     走 msg_type=2 Markdown，markdown.content 含 <qqbot-at-user id="..."/>。
  2. 空文本 + 空 @ → 仍拒绝“消息为空，跳过发送”。
  3. 空文本 + @ 目标无法解析完整 member_openid（纯数字假号且无映射）→ 明确报解析失败，不冒充“消息为空”。
  4. 文本 + @ → 文本与 @ 标签同一条消息发送。
"""
import ast
import asyncio
import json
import os
import sys
import time
import types
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import web_panel as panel
import official_bot_adapter as adapter  # noqa: F401

NAMES = {'send_message_official', '_send_message_official_impl', '_提取官方消息id', '_提取官方错误'}
_tree = ast.parse((ROOT / '云朵主程序彩色日志版.py').read_text(encoding='utf-8'))
_nodes = [n for n in _tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in NAMES]
mod = types.ModuleType('qai_main_offline_atonly')
mod.__file__ = str(ROOT / '云朵主程序彩色日志版.py')
G = mod.__dict__
G.update({
    'os': os, 'time': time, 'asyncio': asyncio, 're': __import__('re'), 'aiohttp': aiohttp,
    'web_panel': panel, 'LAST_SEND_ERROR': '', 'ensure_token': lambda: 'offline-token',
    '_是否系统消息': lambda *a: True, 'openid_to_int': lambda x: '123',
})
sys.modules[mod.__name__] = mod
exec(compile(ast.Module(body=_nodes, type_ignores=[]), 'offline-main-atonly', 'exec'), G)

A = 'AT_ONLY_GROUP_OPAQUE'
OID = 'ROBOT1.0_AT_ONLY_MEMBER_OPENID_0123456789=='
TAG = '<qqbot-at-user id="%s" />' % OID


class Resp:
    def __init__(self, status, body=None):
        self.status = status
        self.body = body or {}
        self.headers = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def text(self):
        return json.dumps(self.body, ensure_ascii=False)


class Session:
    def __init__(self, handler):
        self.handler = handler

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def post(self, url, **kw):
        return Resp(*self.handler('POST', str(url), kw.get('json')))


@asynccontextmanager
async def fake_http(handler):
    with patch.object(aiohttp, 'ClientSession', lambda *a, **kw: Session(handler)):
        yield


def reset():
    panel._msgs.clear()
    panel._pending_bots.clear()
    panel._recalled_ids.clear()
    panel._recalled_meta.clear()
    panel._bot_order.clear()
    while not panel._queue.empty():
        panel._queue.get_nowait()
    G['LAST_SEND_ERROR'] = ''
    mod.LAST_SEND_ERROR = ''


def _payloads_from(handler_calls):
    # handler 收到的是 (method, url, json_payload)
    return [pl for (_m, _u, pl) in handler_calls if _u.endswith('/messages') and isinstance(pl, dict)]


async def test_only_at_sends_markdown():
    reset()
    calls = []

    def handler(method, url, payload):
        calls.append((method, url, payload))
        return (200, {'id': 'AT_ONLY_MSG_1'})

    async def fake_persist(*a, **kw):
        return None

    with patch.object(panel, 'persist_bot_message', fake_persist), \
            patch.object(asyncio, 'sleep', lambda *a, **k: None):
        with patch.object(adapter, 'get_bot_openid_sync', lambda: ''):
            async with fake_http(handler):
                r = await G['send_message_official']('', group_openid=A, at_openids=[OID],
                                                     bypass_check=True, no_retry=True)
    _ok = r[0] if isinstance(r, tuple) else bool(r)
    _err = r[1] if isinstance(r, tuple) and len(r) > 1 else ''
    assert _ok is True, (r,)
    payloads = _payloads_from(calls)
    assert len(payloads) == 1, payloads
    p = payloads[0]
    assert p.get('msg_type') == 2, p
    md = (p.get('markdown') or {}).get('content') or ''
    assert TAG in md, md
    # 只 @ 人不该被当成“消息为空”
    assert '消息为空' not in str(_err), _err
    # 中控台记录了这条 @ 消息
    msgs = panel.get_messages(50, group_openid_filter=A)
    assert msgs and msgs[-1].get('msg_id') == 'AT_ONLY_MSG_1', msgs
    assert OID in (msgs[-1].get('mentioned_openids') or []), msgs[-1].get('mentioned_openids')
    print('PASS 纯 @（文本为空）→ msg_type=2 Markdown 含新 @ 标签，未被空消息拦截')


async def test_only_at_with_text():
    reset()
    calls = []

    def handler(method, url, payload):
        calls.append((method, url, payload))
        return (200, {'id': 'AT_TEXT_MSG_1'})

    with patch.object(panel, 'persist_bot_message', lambda *a, **kw: None), \
            patch.object(asyncio, 'sleep', lambda *a, **k: None):
        with patch.object(adapter, 'get_bot_openid_sync', lambda: ''):
            async with fake_http(handler):
                r = await G['send_message_official']('看这个', group_openid=A, at_openids=[OID],
                                                     bypass_check=True, no_retry=True)
    assert (r[0] if isinstance(r, tuple) else bool(r)) is True, r
    md = (_payloads_from(calls)[0].get('markdown') or {}).get('content') or ''
    assert TAG in md and '看这个' in md, md
    print('PASS 文本 + @ → 文本与 @ 标签同一条消息')


async def test_empty_text_and_empty_at_still_rejected():
    reset()
    calls = []

    def handler(method, url, payload):
        calls.append((method, url, payload))
        return (200, {'id': 'SHOULD_NOT_SEND'})

    with patch.object(asyncio, 'sleep', lambda *a, **k: None):
        with patch.object(adapter, 'get_bot_openid_sync', lambda: ''):
            async with fake_http(handler):
                r1 = await G['send_message_official']('   ', group_openid=A, bypass_check=True, no_retry=True)
                r2 = await G['send_message_official']('', group_openid=A, at_openids=[], bypass_check=True, no_retry=True)
    for _r in (r1, r2):
        _ok = _r[0] if isinstance(_r, tuple) else bool(_r)
        _err = _r[1] if isinstance(_r, tuple) and len(_r) > 1 else ''
        assert _ok is False, (_r,)
        # 失败原因可能通过返回值或模块级 LAST_SEND_ERROR 暴露
        assert '消息为空' in str(_err) or '消息为空' in str(G.get('LAST_SEND_ERROR', '')), (_r, G.get('LAST_SEND_ERROR'))
    assert not calls, [c[1] for c in calls]
    print('PASS 空文本 + 空 @ → 仍拒绝“消息为空，跳过发送”，不误发')


async def test_only_at_unresolvable_target_reports_reason():
    reset()
    calls = []

    def handler(method, url, payload):
        calls.append((method, url, payload))
        return (200, {'id': 'SHOULD_NOT_SEND'})

    with patch.object(asyncio, 'sleep', lambda *a, **k: None):
        with patch.object(adapter, 'get_bot_openid_sync', lambda: ''):
            async with fake_http(handler):
                # 纯数字假号且 user_id_map 无映射 → 解析不出完整 member_openid
                r = await G['send_message_official']('', group_openid=A, at_openids=['12345'],
                                                     bypass_check=True, no_retry=True)
    _ok = r[0] if isinstance(r, tuple) else bool(r)
    _err = r[1] if isinstance(r, tuple) and len(r) > 1 else ''
    _reason = str(_err) + '|' + str(G.get('LAST_SEND_ERROR', ''))
    assert _ok is False, (r,)
    assert 'member_openid' in _reason, (r, G.get('LAST_SEND_ERROR'))
    assert '消息为空' not in _reason, _reason
    assert not calls, [c[1] for c in calls]
    print('PASS 纯 @ 但目标无完整 openid → 明确报解析失败，不冒充“消息为空”，不误发')


async def main():
    await test_only_at_sends_markdown()
    await test_only_at_with_text()
    await test_empty_text_and_empty_at_still_rejected()
    await test_only_at_unresolvable_target_reports_reason()
    print('ONLY-AT SEND CHECKS PASSED')


if __name__ == '__main__':
    asyncio.run(main())

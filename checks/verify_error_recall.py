# -*- coding: utf-8 -*-
"""Offline regression for real error passthrough and recall truthfulness."""
import ast, asyncio, json, sys, time, types
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch
import aiohttp

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import web_panel as panel
import official_bot_adapter as adapter
NAMES = {'send_message_official', '_send_message_official_impl', '_提取官方消息id', '_提取官方错误', '_异常详情'}
tree = ast.parse((ROOT / '云朵主程序彩色日志版.py').read_text(encoding='utf-8'))
nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in NAMES]
mod = types.ModuleType('qai_main_offline'); mod.__file__ = str(ROOT / '云朵主程序彩色日志版.py'); mod.LAST_SEND_ERROR = ''
G = mod.__dict__
G.update({'os': __import__('os'), 'time': time, 'asyncio': asyncio, 're': __import__('re'), 'aiohttp': aiohttp,
          'web_panel': panel, 'LAST_SEND_ERROR': '', '_是否系统消息': lambda *a: True,
          'openid_to_int': lambda x: '123'})
sys.modules[mod.__name__] = mod
exec(compile(ast.Module(body=nodes, type_ignores=[]), 'offline-main', 'exec'), G)
G['ensure_token'] = lambda: 'offline-token'

A = 'GROUP_ALPHA_FULL_OPAQUE'
class Resp:
    def __init__(self, status, body): self.status = status; self.body = body; self.headers = {}
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def text(self): return json.dumps(self.body, ensure_ascii=False)
    async def json(self): return self.body
class Session:
    def __init__(self, handler): self.handler = handler
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    def post(self, url, **kw): return Resp(*self.handler('POST', str(url), kw.get('json')))
    def delete(self, url, **kw): return Resp(*self.handler('DELETE', str(url), None))
@asynccontextmanager
async def fake_http(handler):
    with patch.object(aiohttp, 'ClientSession', lambda *a, **kw: Session(handler)):
        yield

def reset():
    panel._msgs.clear(); panel._pending_bots.clear(); panel._recalled_ids.clear(); panel._recalled_meta.clear(); panel._bot_order.clear()
    while not panel._queue.empty(): panel._queue.get_nowait()
    G['LAST_SEND_ERROR'] = ''; mod.LAST_SEND_ERROR = ''

async def test_errors():
    reset()
    status = [403, {'code': 11244, 'err_code': 40034105, 'message': '群主没开主动发言权限'}]
    with patch.object(adapter, 'get_bot_openid_sync', lambda: ''):
        async with fake_http(lambda method, url, body: tuple(status) if url.endswith('/messages') else (200, {})):
            ok = await G['send_message_official']('hello', group_openid=A, bypass_check=True, no_retry=True)
            assert ok is False and '40034105' in G['LAST_SEND_ERROR'] and '群主没开主动发言权限' in G['LAST_SEND_ERROR'], (ok, G['LAST_SEND_ERROR'])
            mod.LAST_SEND_ERROR = G['LAST_SEND_ERROR']
            panel._send_fn = lambda text, group_openid=None, at_openids=None: G['send_message_official'](text, group_openid=group_openid, at_openids=at_openids, bypass_check=True, no_retry=True)
            result = await panel.do_send(A, 'hello')
            assert result[0] is False and '40034105' in result[1] and '群主没开主动发言权限' in result[1], result
            assert len(panel.get_messages()) == 0
            assert 'HTTP 403' in result[1]
            print('PASS send code/message passthrough')
        # 4xx error without permission code still returned, no generic "发送失败".
        async with fake_http(lambda *a: (400, {'code': 11244, 'err_code': 40034026, 'message': 'event expired'})):
            await G['send_message_official']('hello', group_openid=A, bypass_check=True, no_retry=True)
            r = await panel.do_send(A, 'hello')
            assert r[0] is False and '40034026' in r[1] and r[1] != '发送失败', r
            print('PASS generic error retains Tencent code')
        async with fake_http(lambda *a: (400, {'err_code': 40034105, 'message': 'no permission'})):
            await G['send_message_official']('hello', group_openid=A, bypass_check=True, no_retry=True)
            r = await panel.do_send(A, 'hello')
            assert r[0] is False and '40034105' in r[1], r

async def test_recall():
    reset()
    main_tree = ast.parse((ROOT / '云朵主程序彩色日志版.py').read_text(encoding='utf-8'))
    dn = next(n for n in main_tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'delete_official_group_message')
    wg = {'official_bot_adapter': adapter}; exec(compile(ast.Module(body=[dn], type_ignores=[]), 'x', 'exec'), wg)
    async def cb(goid, mid, admin=''):
        return await wg['delete_official_group_message'](goid, mid)
    for status, body, expected in [(400, {'err_code': 40064004, 'message': '撤回超时'}, '40064004'),
                                   (400, {'err_code': 40064010, 'message': '已撤回'}, '40064010'),
                                   (403, {'err_code': 40062003, 'message': '无权限'}, '40062003')]:
        async with fake_http(lambda *a, s=status, b=body: (s, b)):
            ok, err = await adapter.delete_official_group_message(A, 'MID')
            assert ok is False and expected in err
            _main_recall = await cb(A, 'MID')
            assert _main_recall[0] is False and expected in _main_recall[1] and 'NameError' not in _main_recall[1]
    seq = [400, {'err_code': 40064004, 'message': '撤回超时'}]
    print('PASS recall NameError delegation resolved and error preserved')
    panel._msgs[:] = [{'msg_id': 'MID', 'group_id': '101', 'group_openid': A, 'recalled': False}]
    panel._group_openid_resolver = lambda g: A
    panel._recall_fn = lambda goid, mid, admin='': wg['delete_official_group_message'](goid, mid)
    with patch.object(panel, '_persist_recalled_file', lambda: None):
        async with fake_http(lambda *a: tuple(seq)):
            r = await panel.do_recall('101', 'MID')
            assert r[0] is False and '40064004' in r[1] and panel._msgs[0]['recalled'] is False and 'MID' not in panel._recalled_ids
        print('PASS async recall failure not marked recalled')
        async with fake_http(lambda *a: (204, {})):
            r = await panel.do_recall('101', 'MID')
            assert r[0] is True and panel._msgs[0]['recalled'] is True and 'MID' in panel._recalled_ids
            assert panel._msgs[0].get('recalled_at') and panel._msgs[0].get('recalled_by')
            assert 'MID' in panel._recalled_meta
            print('PASS confirmed recall success marks recalled with recalled_at/recalled_by')
        # 40064010 幂等：官方说"该消息已撤回" → 也视为已撤回，缓存与持久化都标
        panel._msgs[:] = [{'msg_id': 'MID', 'group_id': '101', 'group_openid': A, 'recalled': False}]
        panel._recalled_ids.discard('MID'); panel._recalled_meta.pop('MID', None)
        seq40064010 = [400, {'err_code': 40064010, 'message': '该消息已被撤回'}]
        with patch.object(panel, '_persist_recalled_file', lambda: None):
            async with fake_http(lambda *a: tuple(seq40064010)):
                r = await panel.do_recall('101', 'MID')
                assert r[0] is False and '40064010' in r[1], r
                assert r[2].get('recalled') is True, r[2]
                assert panel._msgs[0]['recalled'] is True, panel._msgs[0]
                assert panel._msgs[0].get('recalled_at') and panel._msgs[0].get('recalled_by')
                assert 'MID' in panel._recalled_ids and 'MID' in panel._recalled_meta
                print('PASS 40064010 idempotent -> recalled marked + persisted')
    # 持久化格式：dict {msg_id: {"at","by"}}，兼容旧 list[str]
    tmp = ROOT / 'data' / '_chk_recall_reboot.json'
    panel.RECALLED_FILE = str(tmp)
    try:
        panel._msgs[:] = []
        panel._recalled_ids.clear(); panel._recalled_meta.clear()
        panel._recalled_ids.add('MID1'); panel._recalled_meta['MID1'] = {'at': '2026-12-26 14:00:00', 'by': 'admin'}
        panel._persist_recalled_file()
        data = json.loads(tmp.read_text(encoding='utf-8'))
        assert isinstance(data, dict) and 'MID1' in data and data['MID1'].get('by') == 'admin', data
        # 模拟重启：清空内存，从文件恢复
        panel._recalled_ids.clear(); panel._recalled_meta.clear()
        panel._load_recalled_file()
        assert 'MID1' in panel._recalled_ids and panel._recalled_meta.get('MID1', {}).get('by') == 'admin'
        # 旧 list 格式兼容
        tmp.write_text(json.dumps(['MID_OLD']), encoding='utf-8')
        panel._recalled_ids.clear(); panel._recalled_meta.clear()
        panel._load_recalled_file()
        assert 'MID_OLD' in panel._recalled_ids
        print('PASS recalled.json new dict format + old list format both load')
    finally:
        try: tmp.unlink()
        except Exception: pass

async def main():
    await test_errors(); await test_recall(); print('ERROR/RECALL CHECKS PASSED')
if __name__ == '__main__': asyncio.run(main())

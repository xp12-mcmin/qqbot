# -*- coding: utf-8 -*-
"""Offline checks for the single mixed welcome default and split fallback."""
import ast, asyncio, json, sys, tempfile, time
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch
import aiohttp

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import web_panel as panel
_TMP = Path(tempfile.gettempdir())
panel.LOG_FILE = str(_TMP / 'qai_offline_group_messages.log')
panel.IMAGE_URL_FILE = str(_TMP / 'qai_offline_image_urls.json')
panel.AVATAR_MAP_FILE = str(_TMP / 'qai_offline_avatars.json')
panel.RECALLED_FILE = str(_TMP / 'qai_offline_recalled.json')

NAMES = {'发送图文入群欢迎', '_send_message_official_impl', 'send_message_official',
         '_提取官方消息id', '_提取官方错误', '_异常详情', 'upload_image_official_group'}
tree = ast.parse((ROOT / '云朵主程序彩色日志版.py').read_text(encoding='utf-8'))
nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in NAMES]
assert {n.name for n in nodes} == NAMES
G = {'os': __import__('os'), 'time': time, 'asyncio': asyncio, 're': __import__('re'),
     'aiohttp': aiohttp, 'web_panel': panel, 'LAST_SEND_ERROR': '',
     '_默认欢迎图': str(ROOT / 'checks/welcome_fixture.png'), '_是否系统消息': lambda *a: True,
     'openid_to_int': lambda x: '123'}
exec(compile(ast.Module(body=nodes, type_ignores=[]), 'offline-main', 'exec'), G)
send, welcome = G['send_message_official'], G['发送图文入群欢迎']
G['ensure_token'] = lambda: 'offline-token'
import official_bot_adapter as adapter
for k in ('calc_md5', 'calc_sha1', 'calc_md5_10m'):
    G[k] = getattr(adapter, k)
GOOD = 'ROBOT1.0_COMPLETE_MEMBER_OPENID_0123456789a/tail=='
A = 'ALPHA_FULL_OPAQUE'
IMG = ROOT / 'checks' / 'welcome_fixture.png'
if not IMG.exists():
    IMG.write_bytes(b'fixture image bytes')

class Resp:
    def __init__(self, status, body):
        self.status = status; self.body = body; self.headers = {'ETag': 'offline-etag'}
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def text(self): return self.body if isinstance(self.body, str) else json.dumps(self.body, ensure_ascii=False)
    async def json(self): return json.loads(self.body) if isinstance(self.body, str) else self.body

class FakeSession:
    def __init__(self, handler): self.handler = handler
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    def post(self, url, **kw): return self._req('POST', url, kw.get('json'))
    def put(self, url, **kw): return self._req('PUT', url, None)
    def delete(self, url, **kw): return self._req('DELETE', url, None)
    def _req(self, method, url, body):
        status, payload = self.handler(method, str(url).split('?')[0], body)
        return Resp(status, payload)

@asynccontextmanager
async def fake_http(handler):
    with patch.object(aiohttp, 'ClientSession', lambda *a, **kw: FakeSession(handler)):
        yield

def reset():
    panel._msgs.clear(); panel._pending_bots.clear(); panel._recalled_ids.clear(); panel._bot_order.clear()
    while not panel._queue.empty(): panel._queue.get_nowait()
    G['LAST_SEND_ERROR'] = ''; adapter._msg_seq_counter.clear(); adapter.group_id_map['101'] = A
    adapter.register_group_msg_id('101', 'ORIGIN_MSG_ID')
    Path(panel.LOG_FILE).write_text('', encoding='utf-8')
    panel._image_url_map.clear()

async def one(mixed=True):
    reset(); calls = []
    def handler(method, url, body):
        calls.append((method, url, body))
        if url.endswith('/upload_prepare'):
            return 200, {'upload_id': 'u1', 'block_size': 8, 'parts': [{'index': 1, 'presigned_url': 'https://upload.invalid/p'}]}
        if method == 'PUT' or url.endswith('/upload_part_finish'):
            return 200, {}
        if url.endswith('/files'):
            return 200, {'file_info': 'FILE_INFO_FAKE'}
        if url.endswith('/messages'):
            n = len([c for c in calls if c[0] == 'POST' and c[1].endswith('/messages')])
            if mixed:
                assert body.get('msg_type') == 7 and 'media' in body and 'content' in body, body
                return 200, {'id': 'REAL_MIXED'}
            if n == 1:
                return 400, {'code': 22006, 'message': '消息类型与内容不匹配'}
            if n == 2:
                assert body.get('msg_type') == 7 and 'content' not in body
                return 200, {'id': 'REAL_IMG'}
            assert body.get('msg_type') == 0 and '<@' + GOOD + '>' in body.get('content', '')
            return 200, {'id': 'REAL_TEXT'}
        raise AssertionError((method, url))
    with patch.object(adapter, 'get_bot_openid_sync', lambda: ''):
        async with fake_http(handler):
            ok = await asyncio.wait_for(welcome(A, GOOD, 图片路径=str(IMG)), 5)
            assert ok, G['LAST_SEND_ERROR']
            hist = panel.get_messages()
            msgs = [c for c in calls if c[1].endswith('/messages')]
            uploads = [c for c in calls if c[1].endswith('/upload_prepare')]
            print(('MIXED' if mixed else 'FALLBACK'), 'ok=', ok, 'history=', len(hist), 'posts=', len(msgs), 'uploads=', len(uploads))
            print(' payload=', {k: v for k, v in msgs[0][2].items() if k != 'media'})
            for h in hist:
                print(' history:', h['type'], 'text=', repr(h['text'][:72]), 'images=', h['images'], 'mentions=', h['mentions'], 'id=', h['msg_id'])
            if mixed:
                assert len(msgs) == 1 and len(hist) == 1
                h = hist[0]
                assert h['text'].startswith('<@' + GOOD + '>') and '进入时间' in h['text']
                assert h['images'] == h['local_paths'] == [str(IMG)]
                assert h['mentions'][0]['member_openid'] == GOOD and h['mentioned_openids'] == [GOOD]
                assert h['msg_id'] == 'REAL_MIXED'
                log_lines = Path(panel.LOG_FILE).read_text(encoding='utf-8').splitlines()
                assert len(log_lines) == 1 and 'REAL_MIXED' in log_lines[0] and GOOD in log_lines[0] and 'welcome_fixture.png' in log_lines[0]
                pld = msgs[0][2]
                assert pld['msg_type'] == 7 and pld['media'] == {'file_info': 'FILE_INFO_FAKE'}
                assert pld['content'].startswith('<@' + GOOD + '>') and '进入时间' in pld['content']
                assert pld['mentions'] == [{'openid': GOOD, 'is_your_bot': False}]
                assert 'media' not in msgs[0][2].get('content', '')
                assert msgs[0][2].get('msg_seq') == 1 and msgs[0][2].get('msg_id') == 'ORIGIN_MSG_ID'
            else:
                assert len(msgs) == 3 and len(hist) == 2 and len(uploads) == 2
                assert [m['msg_id'] for m in hist] == ['REAL_IMG', 'REAL_TEXT']
                print('ALL MESSAGE KEYS', [list(m[2].keys()) for m in msgs])
                assert [m[2]['msg_seq'] if 'msg_seq' in m[2] else None for m in msgs] == [1, 2, 3]

async def main():
    await one(True); await one(False)
    print('MIXED WELCOME CHECKS PASSED')
if __name__ == '__main__': asyncio.run(main())

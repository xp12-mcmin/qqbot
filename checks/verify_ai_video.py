# -*- coding: utf-8 -*-
"""Offline regression for !生成视频 (Agnes Video 2.5 Flash + QQ rich-media + quota)."""
import asyncio
import io
import json
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'checks'))

import ai_video
import official_bot_adapter as adapter
import web_panel as panel
import verify_send_image as base
from verify_bot_send_record import temp_dir

A = 'VIDEO_GEN_GROUP_OPAQUE'
AGNES_URL = 'https://cos-platform-outputs.agnes-ai.cn/videos/agnes-video-2.5/task_FAKE.mp4'


async def fake_persist(*a, **kw):
    return None


def reset():
    base.reset()


async def test_quota():
    with temp_dir() as td:
        ai_video.QUOTA_FILE = os.path.join(td, 'video_quota.json')
        ok1, u1, lim = ai_video.check_and_consume_quota('u1')
        ok2, u2, _ = ai_video.check_and_consume_quota('u1')
        ok3, u3, _ = ai_video.check_and_consume_quota('u1')
        ok4, u4, _ = ai_video.check_and_consume_quota('u1')
        assert (ok1, ok2, ok3, ok4) == (True, True, True, False), (u1, u2, u3, u4)
        assert (u1, u2, u3, u4) == (1, 2, 3, 3)
        assert lim == 3
        # 超管不限
        for _ in range(5):
            assert ai_video.check_and_consume_quota('admin1', is_admin=True)[0] is True
        # 不同用户独立
        assert ai_video.check_and_consume_quota('u2')[1] == 1
        # 按天重置
        data = json.loads(Path(ai_video.QUOTA_FILE).read_text(encoding='utf-8'))
        data['date'] = '2000-01-01'
        Path(ai_video.QUOTA_FILE).write_text(json.dumps(data), encoding='utf-8')
        assert ai_video.check_and_consume_quota('u1') == (True, 1, 3)
    print('PASS quota: 3/day per user, DEFAULT_ADMINS unlimited, daily reset, persisted JSON')


async def test_create_and_poll():
    calls = []

    class FakeResp:
        status = 200
        def __init__(self, data):
            self._d = data
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        async def text(self):
            return json.dumps(self._d)
        async def json(self):
            return self._d

    class FakeSession:
        def __init__(self, *a, **kw):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        def post(self, url, json=None, headers=None):
            calls.append(('POST', url, dict(json or {})))
            return FakeResp({'id': 'task_X', 'task_id': 'task_X', 'video_id': 'task_X', 'status': 'queued'})
        def get(self, url, params=None, headers=None):
            calls.append(('GET', url, dict(params or {})))
            state = len([c for c in calls if c[0] == 'GET'])
            # internal_status/internal_progress 故意保持 pending/0，验证以 status/progress 为准
            if state == 1:
                return FakeResp({'status': 'in_progress', 'progress': 10,
                                 'internal_status': 'pending', 'internal_progress': 0, 'url': None})
            return FakeResp({'status': 'completed', 'progress': 100,
                             'internal_status': 'pending', 'internal_progress': 0, 'url': AGNES_URL})

    av = ai_video.AIVideo()
    av.api_key = 'fake-key'
    av.base_url = 'https://api.agnes-ai.cn/v1'
    with patch.object(ai_video.aiohttp, 'ClientSession', FakeSession), \
            patch.object(ai_video.asyncio, 'sleep', base.nosleep):
        ok, url = await av.generate('a cute white cat')
    assert ok is True and url == AGNES_URL, (ok, url)
    post = [c for c in calls if c[0] == 'POST'][0]
    assert post[1].endswith('/videos') and post[2]['model'] == 'agnes-video-2.5-flash', post
    assert post[2]['size'] == '720P' and post[2]['seconds'] == '4' and post[2]['n'] == 1, post
    assert post[2]['mode'] == 'text' and 'videos' not in post[2], post
    gets = [c for c in calls if c[0] == 'GET']
    assert len(gets) >= 2, gets
    assert all('/agnesapi' in c[1] and c[2].get('video_id') == 'task_X'
               and c[2].get('model_name') == 'agnes-video-2.5-flash' for c in gets), gets
    print('PASS Agnes create (video_id) + poll (/agnesapi, status/progress, top-level url)')


async def test_url_direct_upload():
    seen = []

    def handler(method, url, kw):
        if url.endswith('/files'):
            seen.append(('files', kw.get('json')))
            return base.Resp(200, {'file_info': 'URL_VIDEO_FI_1'})
        if url.endswith('/messages'):
            seen.append(('messages', kw.get('json')))
            return base.Resp(200, {'id': 'REAL_VIDEO_MSG_ID'})
        raise AssertionError(url)

    with patch.object(adapter, 'ensure_token', lambda: 'offline-token'), \
            patch.object(panel, 'persist_bot_message', fake_persist), \
            patch.object(asyncio, 'sleep', base.nosleep):
        async with base.fake_http(handler):
            with redirect_stdout(io.StringIO()):
                fi, err = await adapter.upload_video_from_url_official_group(A, AGNES_URL, 'agnes_video.mp4')
                assert fi == 'URL_VIDEO_FI_1' and err is None, (fi, err)
                seq, _ = await adapter.分配msg_seq('EVT_VIDEO_1')
                ok, err = await adapter.发送群消息_显式seq(
                    A, 'EVT_VIDEO_1', seq, msg_type=7, file_info=fi,
                    media_kind='video', file_name='agnes_video.mp4',
                    media_url=AGNES_URL, title='一只小猫', link=AGNES_URL)
    assert ok is True and err is None, (ok, err)
    files = [p for k, p in seen if k == 'files']
    msgs = [p for k, p in seen if k == 'messages']
    assert len(files) == 1 and files[0]['file_type'] == 2 and files[0]['url'] == AGNES_URL, files
    assert len(msgs) == 1 and msgs[0]['msg_type'] == 7 and msgs[0]['media']['file_info'] == 'URL_VIDEO_FI_1', msgs
    assert isinstance(msgs[0]['msg_seq'], int)
    m = panel.get_messages()
    assert len(m) == 1 and m[0]['type'] == 'video' and m[0]['msg_id'] == 'REAL_VIDEO_MSG_ID', m
    assert m[0]['videos'][0]['link'] == AGNES_URL, m[0]['videos'][0]
    print('PASS QQ url direct upload file_type=2 -> msg_type=7 -> console type=video + real msgid + url/title')


async def test_main_send_video_fallback():
    """AST-extract _发送群视频双模式: direct fails -> download + binary upload + real msgid."""
    src = (ROOT / '云朵主程序彩色日志版.py').read_text(encoding='utf-8')
    import ast
    tree = ast.parse(src)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and any(
        isinstance(m, ast.AsyncFunctionDef) and m.name == '_ai_video' for m in n.body))
    fn = next(m for m in cls.body if isinstance(m, ast.AsyncFunctionDef) and m.name == '_发送群视频双模式')
    G2 = {'os': os, 'time': __import__('time'), 'random': __import__('random'),
          'json': json, 'DEFAULT_ADMINS': set(), 'asyncio': asyncio}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), 'offline-ai-video-send', 'exec'), G2)

    class Obj:
        _official_mode = True
        _official_group_openid_cache = {'999': A}
        _发送群视频双模式 = G2['_发送群视频双模式']

    class FakeResp:
        status = 200
        def __init__(self, data):
            self._d = data
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        async def read(self):
            return b'FAKE_MP4_BYTES'
        async def text(self):
            return json.dumps(self._d)
        async def json(self):
            return self._d

    class FakeSession:
        def __init__(self, *a, **kw):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        def get(self, url, **kw):
            return FakeResp(None)
        def post(self, url, **kw):
            if url.endswith('/messages'):
                return FakeResp({'id': 'FALLBACK_MSG_ID'})
            raise AssertionError(url)

    seen = []

    async def fake_direct(goid, url, fname):
        seen.append(('direct', goid, url))
        return None, 'HTTP 400 富媒体文件下载失败'

    async def fake_upload(goid, data, fname):
        seen.append(('upload', goid, data, fname))
        return 'LOCAL_FI_1'

    async def fake_alloc(mid, *a, **kw):
        return 3, []

    async def fake_send(goid, mid, seq, **kw):
        seen.append(('send', goid, mid, seq, kw))
        await adapter._adapter_record_bot_sent(
            success=True, source='发送群消息_显式seq', group_openid=goid,
            msg_type='video', msg_id='FALLBACK_MSG_ID', media_type='video',
            media_name=kw.get('file_name') or '', media_size=kw.get('file_size') or 0,
            media_url=kw.get('media_url') or '', title=kw.get('title') or '', link=kw.get('link') or '')
        return True, None

    with patch.object(adapter, 'upload_video_from_url_official_group', fake_direct), \
            patch.object(adapter, 'upload_video_official_group', fake_upload), \
            patch.object(adapter, '分配msg_seq', fake_alloc), \
            patch.object(adapter, '发送群消息_显式seq', fake_send), \
            patch.object(ai_video.aiohttp, 'ClientSession', FakeSession), \
            patch.object(panel, 'persist_bot_message', fake_persist):
        with redirect_stdout(io.StringIO()):
            ok, err = await Obj()._发送群视频双模式('999', '12345', AGNES_URL, msg_id='EVT_3', title='测试视频')
    assert ok is True and err is None, (ok, err)
    assert [s[0] for s in seen] == ['direct', 'upload', 'send'], seen
    assert seen[1][2] == b'FAKE_MP4_BYTES'
    assert seen[2][3] == 3 and seen[2][4]['msg_type'] == 7 and seen[2][4]['file_info'] == 'LOCAL_FI_1'
    assert seen[2][4]['link'] == AGNES_URL
    m = panel.get_messages()
    assert len(m) >= 1 and m[-1]['type'] == 'video' and m[-1]['msg_id'] == 'FALLBACK_MSG_ID', m
    print('PASS URL direct fails -> download + binary upload -> msg_type=7 increasing msg_seq + console record')


async def main():
    old_q = ai_video.QUOTA_FILE
    try:
        await test_quota()
        await test_create_and_poll()
        await test_url_direct_upload()
        await test_main_send_video_fallback()
    finally:
        ai_video.QUOTA_FILE = old_q
    print('AI VIDEO CHECKS PASSED')


if __name__ == '__main__':
    asyncio.run(main())

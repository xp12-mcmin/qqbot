# -*- coding: utf-8 -*-
"""Offline regression for Bilibili video bot-message recording in the web console.

Covers:
  1. adapter.send_video_official_group (called by main 发送视频) records type=video via
     web_panel.record_bot_sent: title, source link, filename, size, local path in audit,
     real msgid, sender=bot/云朵, time, group_openid.
  2. main 发送视频 passes title/source_url/local_path through to the adapter's recorder.
  3. Restart: persisted log reloads the video message with title/link/type=video/is_bot.
"""
import asyncio
import ast
import io
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'checks'))

import official_bot_adapter as adapter
import web_panel as panel
import verify_send_image as base
from verify_bot_send_record import temp_dir

A = 'VIDEO_RECORD_OPAQUE'
VIDEO_URL = 'https://www.bilibili.com/video/BV1xx411c7mD'
TITLE = '【B站】测试视频标题'


async def fake_persist(*a, **kw):
    return None


def reset():
    base.reset()


async def test_adapter_video_record_fields():
    reset()
    seen = []

    def handler(method, url, kw):
        if url.endswith('/messages'):
            seen.append(kw.get('json') or {})
            return base.Resp(200, {'id': 'ROBOT_VIDEO_MSG_1'})
        raise AssertionError(url)

    async def fake_upload(goid, data, filename, **kw):
        return 'VIDEO_FI_1'

    buf = io.StringIO()
    with patch.object(adapter, 'ensure_token', lambda: 'offline-token'), \
            patch.object(adapter, 'upload_video_official_group', fake_upload), \
            patch.object(panel, 'persist_bot_message', fake_persist), \
            patch.object(asyncio, 'sleep', base.nosleep):
        async with base.fake_http(handler):
            with redirect_stdout(buf):
                ok, err = await adapter.send_video_official_group(
                    A, b'fake-mp4-data', 'BV1xx411c7mD.mp4', msg_id='EVT_BILI', msg_seq=2,
                    title=TITLE, source_url=VIDEO_URL, local_path=r'C:\cache\BV1xx411c7mD.mp4')
    assert ok is True and err is None, (ok, err)
    assert len(seen) == 1 and seen[0]['msg_type'] == 7 and seen[0]['media']['file_info'] == 'VIDEO_FI_1', seen
    assert seen[0].get('msg_id') == 'EVT_BILI' and seen[0].get('msg_seq') == 2

    msgs = panel.get_messages()
    assert len(msgs) == 1, msgs
    m = msgs[0]
    assert m['type'] == 'video' and m['msg_id'] == 'ROBOT_VIDEO_MSG_1', m
    assert m['is_bot'] is True and m.get('sender') == 'bot' and m.get('nickname') == '云朵', m
    assert m['group_openid'] == A and m.get('time'), m
    assert len(m.get('videos') or []) == 1, m.get('videos')
    v = m['videos'][0]
    assert v['title'] == TITLE and v['link'] == VIDEO_URL, v
    assert v['file'] == 'BV1xx411c7mD.mp4' and v['size'] == len(b'fake-mp4-data'), v
    assert v.get('url') == '', v
    assert m.get('title') == TITLE and m.get('link') == VIDEO_URL, {k: m.get(k) for k in ('title', 'link')}
    audit = panel.get_bot_send_audit(1)[-1]
    assert audit['success'] is True and audit['type'] == 'video' and audit['sender'] == 'bot', audit
    assert audit['group_openid'] == A and audit['msg_id'] == 'ROBOT_VIDEO_MSG_1', audit
    assert audit['title'] == TITLE and audit['link'] == VIDEO_URL, audit
    assert audit['local_path'] == r'C:\cache\BV1xx411c7mD.mp4' and audit['filename'] == 'BV1xx411c7mD.mp4', audit
    assert audit['size'] == len(b'fake-mp4-data') and audit['time'] and audit['media'] == VIDEO_URL, audit
    print('PASS adapter.send_video_official_group -> unified record type=video + title/link/local_path/filename/size/msgid/time')


async def test_main_send_video_passes_metadata():
    """AST-extract main 发送视频, stub adapter I/O, assert it forwards title/link/local_path."""
    reset()
    src = (ROOT / '云朵主程序彩色日志版.py').read_text(encoding='utf-8')
    tree = ast.parse(src)
    fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == '发送视频')
    calls = []

    async def stub_has_video(path):
        return True, 'stub'

    async def stub_transcode(path):
        return path

    G2 = {'_mp4含视频流': stub_has_video, '转码为mp4': stub_transcode}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), 'offline-send-video', 'exec'), G2)

    async def fake_alloc(mid, *a, **kw):
        return 1, []

    async def fake_text(goid, mid, seq, **kw):
        calls.append(('text', kw.get('content')))
        return True, None

    async def fake_video(goid, data, filename, **kw):
        calls.append(('video', goid, filename, kw))
        await adapter._adapter_record_bot_sent(
            success=True, source='send_video_official_group', group_openid=goid,
            msg_type='video', msg_id='BILI_VIDEO_MSG_9', media_type='video',
            media_name=filename, media_size=len(data), title=kw.get('title') or '',
            link=kw.get('source_url') or '', local_path=kw.get('local_path') or '')
        return True, None

    with temp_dir() as td:
        mp4 = os.path.join(td, 'BV1xx411c7mD.mp4')
        Path(mp4).write_bytes(b'offline-video-bytes')
        with patch.object(adapter, '分配msg_seq', fake_alloc), \
                patch.object(adapter, '发送群消息_显式seq', fake_text), \
                patch.object(adapter, 'send_video_official_group', fake_video), \
                patch.object(panel, 'persist_bot_message', fake_persist):
            with redirect_stdout(io.StringIO()):
                ok = await G2['发送视频'](A, 'EVT_BILI_2', mp4, TITLE, 'user', 视频链接=VIDEO_URL)
        assert ok is True
        vc = [c for c in calls if c[0] == 'video']
        assert len(vc) == 1, calls
        _, goid, filename, kw = vc[0]
        assert goid == A and filename == 'BV1xx411c7mD.mp4', (goid, filename)
        assert kw.get('title') == TITLE and kw.get('source_url') == VIDEO_URL, kw
        assert kw.get('local_path') == mp4, kw
    msgs = panel.get_messages()
    assert len(msgs) == 1 and msgs[0]['type'] == 'video' and msgs[0]['msg_id'] == 'BILI_VIDEO_MSG_9', msgs
    assert msgs[0]['videos'][0]['title'] == TITLE and msgs[0]['videos'][0]['link'] == VIDEO_URL
    print('PASS main 发送视频 forwards title/link/local_path -> adapter -> record_bot_sent type=video')


async def test_video_restart_history():
    reset()
    old_log = panel.LOG_FILE
    old_lock = panel._persist_lock

    async def fake_upload(goid, data, filename, **kw):
        return 'VIDEO_FI_RESTART'

    def handler(method, url, kw):
        if url.endswith('/messages'):
            return base.Resp(200, {'id': 'RESTART_VIDEO_MSG_1'})
        raise AssertionError(url)

    try:
        with temp_dir() as td:
            panel.LOG_FILE = os.path.join(td, 'group_messages.log')
            panel._persist_lock = None
            with patch.object(adapter, 'ensure_token', lambda: 'offline-token'), \
                    patch.object(adapter, 'upload_video_official_group', fake_upload), \
                    patch.object(asyncio, 'sleep', base.nosleep):
                async with base.fake_http(handler):
                    with redirect_stdout(io.StringIO()):
                        ok, err = await adapter.send_video_official_group(
                            A, b'video-bytes-for-restart', 'BV_RESTART.mp4', msg_id='EVT_R',
                            msg_seq=1, title=TITLE, source_url=VIDEO_URL,
                            local_path=r'C:\cache\BV_RESTART.mp4')
            assert ok is True
            lines = Path(panel.LOG_FILE).read_text(encoding='utf-8').splitlines()
            assert len(lines) == 1 and '发送者类型=bot' in lines[0] and 'RESTART_VIDEO_MSG_1' in lines[0], lines
            # simulate restart: clear memory and reload history from persisted log
            panel._msgs.clear(); panel._pending_bots.clear(); panel._bot_order.clear(); panel._recalled_ids.clear(); panel._recalled_meta.clear()
            while not panel._queue.empty():
                panel._queue.get_nowait()
            loaded = panel._load_history_from_log()
            assert loaded == 1, loaded
            hist = panel.get_messages()
            assert len(hist) == 1, hist
            m = hist[0]
            assert m['is_bot'] is True and m['type'] == 'video' and m['msg_id'] == 'RESTART_VIDEO_MSG_1', m
            assert m.get('sender') == 'bot' and m.get('nickname') == '云朵', m
            v = m['videos'][0]
            assert v['title'] == TITLE and v['link'] == VIDEO_URL, v
            assert v['file'] == 'BV_RESTART.mp4' and v['size'] == len(b'video-bytes-for-restart'), v
            assert m.get('title') == TITLE and m.get('link') == VIDEO_URL, m
            print('PASS restart from persisted log keeps bot video message with title/link/filename/size/msgid')
    finally:
        panel.LOG_FILE = old_log
        panel._persist_lock = old_lock
    reset()


async def main():
    await test_adapter_video_record_fields()
    await test_main_send_video_passes_metadata()
    await test_video_restart_history()
    print('BOT VIDEO RECORD CHECKS PASSED')


if __name__ == '__main__':
    asyncio.run(main())

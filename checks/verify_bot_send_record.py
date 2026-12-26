# -*- coding: utf-8 -*-
"""Offline regression for unified bot-send recording in the web console.

Covers:
  1. adapter.send-group-message paths (used by 抽奖/签到/点歌 etc.) go through
     web_panel.record_bot_sent -> console message cache with sender=bot, type, text,
     filename/size, media/url, real msgid, time.
  2. main send_message_official success still records (text/file/voice/image) via the same function.
  3. Failures record a failure status (audit + failure log), never a fake success message.
  4. Persisted history reload (simulated restart) still shows bot text/image/file/voice messages.
"""
import asyncio
import contextlib
import io
import json
import os
import shutil
import sys
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'checks'))

import official_bot_adapter as adapter
import web_panel as panel
import verify_send_image as base

G = base.G
A = 'RECORD_FULL_OPAQUE'  # 避免 "group_" 前缀被 清洗群openid 去掉


def reset():
    base.reset()


def wire():
    panel._send_fn = lambda text, group_openid=None, at_openids=None, official_msg_seq=None, markdown=None, media_file_info=None, media_kind=None, media_name=None, media_size=None, media_duration=None: G['send_message_official'](
        text, group_openid=group_openid, at_openids=at_openids, bypass_check=True, no_retry=True,
        official_msg_seq=official_msg_seq, markdown=markdown, media_file_info=media_file_info,
        media_kind=media_kind, media_name=media_name, media_size=media_size,
        media_duration=media_duration)


async def fake_persist(*a, **kw):
    return None


@contextlib.contextmanager
def temp_dir():
    """工作区内的临时目录（避免系统 temp 在沙箱里无法 chmod 清理）。"""
    p = ROOT / 'data' / ('_chk_' + uuid.uuid4().hex[:8])
    p.mkdir(parents=True, exist_ok=True)
    try:
        yield str(p)
    finally:
        shutil.rmtree(p, ignore_errors=True)


async def test_adapter_seq_records_all_types():
    reset()
    ids = iter(['ADAPTER_TEXT_MSG_1', 'ADAPTER_IMAGE_MSG_1', 'ADAPTER_FILE_MSG_1'])
    payloads = []

    def handler(method, url, kw):
        if url.endswith('/messages'):
            payloads.append(kw.get('json') or {})
            return base.Resp(200, {'id': next(ids)})
        raise AssertionError(url)

    buf = io.StringIO()
    with patch.object(adapter, 'ensure_token', lambda: 'offline-token'), \
            patch.object(panel, 'persist_bot_message', fake_persist), \
            patch.object(asyncio, 'sleep', base.nosleep):
        async with base.fake_http(handler):
            with redirect_stdout(buf):
                ok, err = await adapter.发送群消息_显式seq(A, 'EVT_1', 1, msg_type=0, content='签到成功 +1')
                assert ok, err
                ok, err = await adapter.发送群消息_显式seq(A, 'EVT_2', 1, msg_type=7, file_info='FI_IMG',
                                                          media_kind='image', file_name='抽奖.png',
                                                          file_size=123, media_url='/tmp/lottery.png')
                assert ok, err
                ok, err = await adapter.发送群消息_显式seq(A, 'EVT_3', 1, msg_type=7, file_info='FI_FILE',
                                                          media_kind='file', file_name='签到名单.txt',
                                                          file_size=321, media_url='/tmp/sign.txt')
                assert ok, err
    msgs = panel.get_messages()
    assert len(msgs) == 3, [(m.get('type'), m.get('msg_id')) for m in msgs]
    # text
    m = next(x for x in msgs if x.get('msg_id') == 'ADAPTER_TEXT_MSG_1')
    assert m['is_bot'] is True and m['type'] == 'text' and m['text'] == '签到成功 +1'
    assert m['group_openid'] == A and m.get('time') and m.get('sender') == 'bot' and m.get('nickname') == '云朵'
    # image
    m = next(x for x in msgs if x.get('msg_id') == 'ADAPTER_IMAGE_MSG_1')
    assert m['is_bot'] is True and m['type'] == 'image' and '/tmp/lottery.png' in m['images'], m
    # file
    m = next(x for x in msgs if x.get('msg_id') == 'ADAPTER_FILE_MSG_1')
    assert m['is_bot'] is True and m['type'] == 'file', m
    assert m['files'] and m['files'][0]['filename'] == '签到名单.txt' and m['files'][0]['size'] == 321, m['files']
    assert m['files'][0]['type'] == 'file' and m['files'][0]['url'] == '/tmp/sign.txt', m['files'][0]
    # unified audit entries carry the required fields (group_openid, sender, type, filename/size, media, msgid, time)
    audit = panel.get_bot_send_audit(5)
    assert len(audit) == 3, audit
    for r in audit:
        assert r['group_openid'] == A and r['sender'] == 'bot' and r['success'] is True
        assert r['msg_id'] and r['time'] and r['type'] in ('text', 'image', 'file') and 'text' in r and 'source' in r
    f_rec = audit[-1]
    assert f_rec['filename'] == '签到名单.txt' and f_rec['size'] == 321 and f_rec['media'] == '/tmp/sign.txt', f_rec
    assert '发送群消息_显式seq' in f_rec['source']
    assert payloads[0]['content'] == '签到成功 +1' and payloads[1]['media']['file_info'] == 'FI_IMG'
    print('PASS adapter 发送群消息_显式seq text/image/file -> unified record_bot_sent cache + audit with all fields')


async def test_adapter_failure_records_failure_state():
    reset()
    err_body = {'code': 11244, 'err_code': 40034105, 'message': '群未开启机器人主动发言权限'}
    calls = []

    def handler(method, url, kw):
        calls.append(kw.get('json'))
        return base.Resp(403, err_body, reason='Forbidden')

    with temp_dir() as td:
        fail_log = os.path.join(td, 'bot_send_failures.log')
        with patch.object(adapter, 'ensure_token', lambda: 'offline-token'), \
                patch.object(panel, 'persist_bot_message', fake_persist), \
                patch.object(panel, 'BOT_SEND_FAILURE_FILE', fail_log), \
                patch.object(asyncio, 'sleep', base.nosleep):
            async with base.fake_http(handler):
                ok, err = await adapter.发送群消息_显式seq(A, 'EVT_FAIL', 1, msg_type=0, content='失败的签到消息')
        assert ok is False and '40034105' in str(err), (ok, err)
        assert panel.get_messages() == [], 'failed send must never enter normal message cache'
        audit = panel.get_bot_send_audit(1)[-1]
        assert audit['success'] is False and '40034105' in audit['error'], audit
        assert audit['group_openid'] == A and audit['sender'] == 'bot' and audit['msg_id'] == ''
        lines = Path(fail_log).read_text(encoding='utf-8').splitlines()
        assert lines and json.loads(lines[-1])['success'] is False and '40034105' in lines[-1], lines
    print('PASS adapter send failure -> failure status recorded (audit + failures.log), no fake success cache')


async def test_main_send_message_official_records_and_failure():
    reset(); wire()
    ids = iter(['MAIN_TEXT_MSG_1'])

    def good_handler(method, url, kw):
        if url.endswith('/messages'):
            return base.Resp(200, {'id': next(ids)})
        raise AssertionError(url)

    with patch.object(panel, 'persist_bot_message', fake_persist), \
            patch.object(asyncio, 'sleep', base.nosleep):
        async with base.fake_http(good_handler):
            with redirect_stdout(io.StringIO()):
                ok = await G['send_message_official']('主出口文本', group_openid=A, bypass_check=True, no_retry=True)
    assert ok is True
    msgs = panel.get_messages()
    assert len(msgs) == 1 and msgs[0]['is_bot'] and msgs[0]['msg_id'] == 'MAIN_TEXT_MSG_1' and msgs[0]['text'] == '主出口文本', msgs
    assert panel.get_bot_send_audit(1)[-1]['success'] is True
    assert panel.get_bot_send_audit(1)[-1]['source'] == 'send_message_official'

    # Failure path must also be recorded as failure, not success cache.
    reset(); wire()
    with temp_dir() as td:
        with patch.object(panel, 'persist_bot_message', fake_persist), \
                patch.object(panel, 'BOT_SEND_FAILURE_FILE', os.path.join(td, 'f.log')), \
                patch.object(asyncio, 'sleep', base.nosleep):
            async with base.fake_http(lambda *a: base.Resp(403, {'err_code': 40034105, 'message': 'no permission'})):
                with redirect_stdout(io.StringIO()):
                    ok = await G['send_message_official']('失败的主出口文本', group_openid=A, bypass_check=True, no_retry=True)
        assert ok is False
        assert panel.get_messages() == []
        a = panel.get_bot_send_audit(1)[-1]
        assert a['success'] is False and '40034105' in a['error'] and a['text'] == '失败的主出口文本', a
    print('PASS main send_message_official success/failure both reach the unified recorder')


async def test_restart_history_keeps_bot_messages():
    """Persist bot text/image/file/voice via record_bot_sent -> clear memory -> reload from log."""
    reset()
    old_log = panel.LOG_FILE
    old_lock = panel._persist_lock
    try:
        with temp_dir() as td:
            panel.LOG_FILE = os.path.join(td, 'group_messages.log')
            panel._persist_lock = None
            with redirect_stdout(io.StringIO()):
                await panel.record_bot_sent('重启后仍可见的机器人文本', group_openid=A, nickname='云朵',
                                            success=True, msg_id='RESTART_TXT_1', source='test')
                await panel.record_bot_sent('', group_openid=A, nickname='云朵', success=True,
                                            msg_type='image', media_type='image',
                                            media_url='/tmp/restart_img.png', media_file='/tmp/restart_img.png',
                                            msg_id='RESTART_IMG_1', source='test')
                await panel.record_bot_sent('', group_openid=A, nickname='云朵', success=True,
                                            msg_type='file', media_type='file', media_name='重启文件.pdf',
                                            media_size=4096, msg_id='RESTART_FILE_1', source='test')
                await panel.record_bot_sent('', group_openid=A, nickname='云朵', success=True,
                                            msg_type='voice', media_type='voice', media_name='重启语音.wav',
                                            media_size=2048, media_duration=12, msg_id='RESTART_VOICE_1', source='test')
            log_lines = Path(panel.LOG_FILE).read_text(encoding='utf-8').splitlines()
            assert len(log_lines) == 4, log_lines
            assert all('发送者类型=bot' in x for x in log_lines), log_lines
            # simulate restart: clear memory caches and reload history from the persisted log
            panel._msgs.clear(); panel._pending_bots.clear(); panel._bot_order.clear(); panel._recalled_ids.clear(); panel._recalled_meta.clear()
            while not panel._queue.empty():
                panel._queue.get_nowait()
            loaded = panel._load_history_from_log()
            assert loaded == 4, loaded
            hist = panel.get_messages()
            by_id = {m.get('msg_id'): m for m in hist}
            assert set(by_id) == {'RESTART_TXT_1', 'RESTART_IMG_1', 'RESTART_FILE_1', 'RESTART_VOICE_1'}, by_id.keys()
            assert all(m.get('is_bot') is True for m in hist), [(m.get('msg_id'), m.get('is_bot')) for m in hist]
            assert by_id['RESTART_TXT_1']['type'] == 'text' and by_id['RESTART_TXT_1']['text'] == '重启后仍可见的机器人文本'
            assert by_id['RESTART_IMG_1']['type'] == 'image' and by_id['RESTART_IMG_1']['images'] == ['/tmp/restart_img.png']
            fm = by_id['RESTART_FILE_1']
            assert fm['type'] == 'file' and fm['files'] and fm['files'][0]['filename'] == '重启文件.pdf', fm.get('files')
            vm = by_id['RESTART_VOICE_1']
            assert vm['type'] == 'voice' and vm['voices'], vm
    finally:
        panel.LOG_FILE = old_log
        panel._persist_lock = old_lock
    reset()
    print('PASS restart history reload still shows bot text/image/file/voice messages with bot sender and msgid')


async def main():
    await test_adapter_seq_records_all_types()
    await test_adapter_failure_records_failure_state()
    await test_main_send_message_official_records_and_failure()
    await test_restart_history_keeps_bot_messages()
    print('BOT SEND RECORD CHECKS PASSED')


if __name__ == '__main__':
    asyncio.run(main())

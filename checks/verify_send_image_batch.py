# -*- coding: utf-8 -*-
"""Offline regression for web-console multi-image batch send.

Covers:
  1. POST /api/send_image accepts an `images` array with all 3 images (not just the first).
  2. Backend uploads + sends each image through the official rich-media flow, msg_seq increments per image.
  3. All-success -> 3 bot image messages recorded with distinct official msgids.
  4. Partial failure -> failed image's concrete reason returned; successes still recorded;
     result list is index-aligned so the frontend can keep only failed previews.
"""
import asyncio
import base64
import io
import json
import os
import sys
import threading
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'checks'))

import web_panel as panel
import verify_send_image as base

G = base.G
A = 'GROUP_BATCH_FULL_OPAQUE'
TEMP_DIR = base.TEMP_DIR


def reset():
    base.reset()


def wire():
    """Same callback wiring as official_bot_main (now forwards official_msg_seq)."""
    panel._send_fn = lambda text, group_openid=None, at_openids=None, official_msg_seq=None: G['send_message_official'](
        text, group_openid=group_openid, at_openids=at_openids, bypass_check=True, no_retry=True,
        official_msg_seq=official_msg_seq)


def _temp_snapshot():
    return {p.name for p in TEMP_DIR.iterdir() if p.is_file()} if TEMP_DIR.exists() else set()


def _temp_cleanup(before):
    if TEMP_DIR.exists():
        for p in TEMP_DIR.iterdir():
            if p.is_file() and p.name not in before:
                try:
                    p.unlink()
                except Exception:
                    pass


async def fake_persist(*a, **kw):
    return None


def make_handler(state, fail_size=None, counter_prefix='FILE_INFO'):
    def handler(method, url, kw):
        payload = kw.get('json') or {}
        if url.endswith('/upload_prepare'):
            state.setdefault('preupload_sizes', []).append(payload.get('file_size'))
            if fail_size is not None and str(payload.get('file_size')) == str(fail_size):
                return base.Resp(502, text='{"code":502,"message":"preupload boom"}', reason='Bad Gateway')
            return base.Resp(200, {'upload_id': 'UP%d' % len(state['preupload_sizes']), 'block_size': 1024,
                                   'parts': [{'presigned_url': 'https://cos.example.com/put?sign=x', 'index': 1}]})
        if url.startswith('https://cos.example.com/put'):
            return base.Resp(200, text='', headers={'ETag': '"etag"'})
        if url.endswith('/upload_part_finish'):
            return base.Resp(200, {'code': 0})
        if url.endswith('/files'):
            state['finalize'] = state.get('finalize', 0) + 1
            return base.Resp(200, {'file_info': '%s_%d' % (counter_prefix, state['finalize'])})
        if url.endswith('/messages'):
            state.setdefault('message_payloads', []).append(payload)
            n = len(state['message_payloads'])
            return base.Resp(200, {'id': 'ROBOT_BATCH_MSG_%d' % n, 'timestamp': '2026-12-26T11:00:00+08:00'})
        raise AssertionError('unexpected QQ request: ' + url)

    return handler


async def test_batch_all_success():
    reset()
    wire()
    state = {}
    before = _temp_snapshot()
    imgs = [{'image': base.png_dataurl(1000 + i), 'filename': 'p%d.png' % i} for i in range(3)]
    buf = io.StringIO()
    with patch.object(panel, 'persist_bot_message', fake_persist), \
            patch.object(asyncio, 'sleep', base.nosleep):
        async with base.fake_http(make_handler(state)) as calls:
            with redirect_stdout(buf):
                ok, err, meta = await panel.do_send_images(A, imgs)
    assert ok is True and err == '发送成功', (ok, err, meta)
    assert meta['total'] == 3 and meta['sent'] == 3 and len(meta['results']) == 3, meta
    assert all(r['ok'] for r in meta['results']), meta['results']
    seqs = [r['msg_seq'] for r in meta['results']]
    assert seqs == list(range(seqs[0], seqs[0] + 3)), seqs
    assert len(state['message_payloads']) == 3, state['message_payloads']
    assert [p.get('msg_seq') for p in state['message_payloads']] == seqs, state['message_payloads']
    assert all(p['msg_type'] == 7 for p in state['message_payloads'])
    assert [p['media']['file_info'] for p in state['message_payloads']] == ['FILE_INFO_1', 'FILE_INFO_2', 'FILE_INFO_3']
    assert len(calls) == 3 * 4 + 3, len(calls)  # per image: prepare+put+finish+finalize, then 3 messages
    msgs = [m for m in panel.get_messages() if m.get('is_bot') and m.get('type') == 'image']
    assert len(msgs) == 3, msgs
    assert len({m['msg_id'] for m in msgs}) == 3, [m['msg_id'] for m in msgs]
    log = buf.getvalue()
    assert '批量图片发送开始' in log and '共3张' in log and '成功3张 失败0张' in log, log[-500:]
    assert 'msg_seq=' in log
    _temp_cleanup(before)
    print('PASS batch 3 images: all uploaded and sent sequentially with increasing msg_seq, 3 msgids recorded')


async def test_batch_partial_failure():
    reset()
    wire()
    state = {}
    before = _temp_snapshot()
    # sizes: 1000, 1001, 1002 -> fail the middle one at upload_prepare
    imgs = [{'image': base.png_dataurl(1000 + i), 'filename': 'q%d.png' % i} for i in range(3)]
    buf = io.StringIO()
    with patch.object(panel, 'persist_bot_message', fake_persist), \
            patch.object(asyncio, 'sleep', base.nosleep):
        async with base.fake_http(make_handler(state, fail_size=1001)) as calls:
            with redirect_stdout(buf):
                ok, err, meta = await panel.do_send_images(A, imgs)
    assert ok is False, (ok, err)
    assert err.startswith('已发送 2 张，1 张失败：'), err
    assert 'HTTP 502' in err and 'preupload boom' in err, err
    results = meta['results']
    assert [r['ok'] for r in results] == [True, False, True], results
    assert results[1]['error'] and 'preupload boom' in results[1]['error'], results[1]
    assert results[0]['error'] == '' and results[2]['error'] == ''
    assert meta['sent'] == 2 and meta['total'] == 3
    seqs = [r['msg_seq'] for r in results]
    assert seqs == list(range(seqs[0], seqs[0] + 3)), seqs
    assert [p.get('msg_seq') for p in state['message_payloads']] == [seqs[0], seqs[2]], state['message_payloads']
    msgs = [m for m in panel.get_messages() if m.get('is_bot') and m.get('type') == 'image']
    assert len(msgs) == 2, msgs
    log = buf.getvalue()
    assert '成功2张 失败1张' in log, log[-500:]
    _temp_cleanup(before)
    print('PASS partial failure: 2 sent, 1 failed with concrete reason, results are index-aligned for frontend')


async def test_single_image_compat():
    """Old single-image field still goes through do_send_image and gets a msg_seq too."""
    reset()
    wire()
    state = {}
    before = _temp_snapshot()
    with patch.object(panel, 'persist_bot_message', fake_persist), \
            patch.object(asyncio, 'sleep', base.nosleep):
        async with base.fake_http(make_handler(state)) as calls:
            ok, err, meta = await panel.do_send_image(A, base.png_dataurl(2000), 'one.png')
    assert ok is True, (ok, err)
    assert len(state['message_payloads']) == 1
    assert isinstance(state['message_payloads'][0].get('msg_seq'), int)
    _temp_cleanup(before)
    print('PASS single-image backward compatible path still works and carries msg_seq')


async def test_http_images_array():
    """HTTP endpoint: one POST carrying `images` array -> all 3 sent, per-image results returned."""
    reset()
    srv = panel.ThreadingHTTPServer(('127.0.0.1', 0), panel.Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    sid = 'sid_img_batch_regression'
    panel._sessions.add(sid)
    sent = []

    async def fake_send(text, group_openid=None, at_openids=None, official_msg_seq=None):
        sent.append((text, group_openid, official_msg_seq))
        return (True, 'MSGID_%s' % official_msg_seq)

    old_send = panel._send_fn
    panel._send_fn = fake_send
    before = _temp_snapshot()
    try:
        imgs = [{'image': base.png_dataurl(1000 + i), 'filename': 'h%d.png' % i} for i in range(3)]
        payload = json.dumps({'group_openid': 'GROUP_HTTP_BATCH', 'images': imgs}).encode()
        status, body, _ = base._slow_post(port, '/api/send_image?sid=' + sid, payload, delay=0.001)
        j = json.loads(body)
        assert status == 200 and j.get('ok') is True, (status, j)
        assert j.get('total') == 3 and len(j.get('results', [])) == 3, j
        assert all(r['ok'] for r in j['results']), j['results']
        seqs = [r['msg_seq'] for r in j['results']]
        assert seqs == list(range(seqs[0], seqs[0] + 3)), seqs
        assert len(sent) == 3, sent
        assert [s[2] for s in sent] == seqs, sent
        assert all(s[0].startswith('[CQ:image,file=file:///') for s in sent), sent
        assert len({s[0] for s in sent}) == 3, 'each image must have its own temp path'
        print('PASS HTTP /api/send_image images[] -> 3 distinct images forwarded with increasing msg_seq')
    finally:
        panel._send_fn = old_send
        panel._sessions.discard(sid)
        srv.shutdown()
        srv.server_close()
        _temp_cleanup(before)


async def main():
    await test_batch_all_success()
    await test_batch_partial_failure()
    await test_single_image_compat()
    await test_http_images_array()
    print('SEND IMAGE BATCH CHECKS PASSED')


if __name__ == '__main__':
    asyncio.run(main())

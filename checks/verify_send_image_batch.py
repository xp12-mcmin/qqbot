# -*- coding: utf-8 -*-
"""Offline regression for web-console multi-image + Markdown send.

Covers:
  1. Every image is uploaded to 素材管理 for a qqbot-media:// reference.
  2. All references + text go into ONE markdown.content, sent ONCE as msg_type=2 with msg_seq=1.
  3. Success records ONE web-panel bot message carrying all local images and the official msgid.
  4. Only when that single multi-image Markdown send fails does it fall back to
     "one Markdown + remaining images one by one" and log the concrete fallback reason.
  5. Per-image validation / 素材管理 failures keep only the failed items (results index-aligned).
  6. HTTP /api/send_image accepts `images` + `text` + `at_openids` in one request.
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

import official_bot_adapter as adapter
import web_panel as panel
import verify_send_image as base

G = base.G
A = 'GROUP_BATCH_FULL_OPAQUE'
REF = 'qqbot-media://image/v1/TOKEN_%d'
TEMP_DIR = base.TEMP_DIR


def reset():
    base.reset()


def wire():
    """Same callback wiring as official_bot_main (forwards official_msg_seq + markdown)."""
    panel._send_fn = lambda text, group_openid=None, at_openids=None, official_msg_seq=None, markdown=None: G['send_message_official'](
        text, group_openid=group_openid, at_openids=at_openids, bypass_check=True, no_retry=True,
        official_msg_seq=official_msg_seq, markdown=markdown)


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


def make_upload(fail_indices=(), calls=None):
    calls = calls if calls is not None else []

    async def _upload(data, filename='image.png'):
        idx = len(calls)
        calls.append({'data_len': len(data), 'filename': filename})
        if idx in fail_indices:
            return None
        return REF % idx

    return _upload, calls


def make_handler(state, reject_multi_markdown=False, fail_messages=None):
    """Fake QQ HTTP: /messages records payloads; rich-media upload steps return file_info."""
    def handler(method, url, kw):
        payload = kw.get('json') or {}
        if url.endswith('/upload_prepare'):
            state.setdefault('upload_prepare', 0)
            state['upload_prepare'] += 1
            return base.Resp(200, {'upload_id': 'UP%d' % state['upload_prepare'], 'block_size': 1024,
                                   'parts': [{'presigned_url': 'https://cos.example.com/put?sign=x', 'index': 1}]})
        if url.startswith('https://cos.example.com/put'):
            return base.Resp(200, text='', headers={'ETag': '"etag"'})
        if url.endswith('/upload_part_finish'):
            return base.Resp(200, {'code': 0})
        if url.endswith('/files'):
            state['finalize'] = state.get('finalize', 0) + 1
            return base.Resp(200, {'file_info': 'FILE_INFO_%d' % state['finalize']})
        if url.endswith('/messages'):
            state.setdefault('message_payloads', []).append(payload)
            n = len(state['message_payloads'])
            if payload.get('msg_type') == 2 and reject_multi_markdown:
                content = (payload.get('markdown') or {}).get('content') or ''
                if content.count('qqbot-media://') > 1:
                    return base.Resp(400, {'code': 11244, 'err_code': 40035010,
                                           'message': 'markdown supports only one image'}, reason='Bad Request')
            if fail_messages and fail_messages(payload):
                return base.Resp(400, {'code': 11244, 'err_code': 40035010, 'message': 'forced message failure'},
                                 reason='Bad Request')
            return base.Resp(200, {'id': 'ROBOT_BATCH_MSG_%d' % n, 'timestamp': '2026-12-26T11:00:00+08:00'})
        raise AssertionError('unexpected QQ request: ' + url)

    return handler


def bot_msgs():
    return [m for m in panel.get_messages() if m.get('is_bot')]


async def test_single_markdown_all_success():
    reset()
    wire()
    state = {}
    before = _temp_snapshot()
    upload, upload_calls = make_upload()
    imgs = [{'image': base.png_dataurl(1000 + i), 'filename': 'p%d.png' % i} for i in range(3)]
    TEXT = '**加粗标题** 你好\n第二行'
    AT = 'MEMBER_OPENID_FULL_ABC123'
    buf = io.StringIO()
    with patch.object(adapter, 'upload_media_image', upload), \
            patch.object(panel, 'persist_bot_message', fake_persist), \
            patch.object(asyncio, 'sleep', base.nosleep):
        async with base.fake_http(make_handler(state)) as calls:
            with redirect_stdout(buf):
                ok, err, meta = await panel.do_send_images(A, imgs, at_openids=[AT], text=TEXT)
    assert ok is True and err == '发送成功', (ok, err, meta)
    assert meta['mode'] == 'markdown' and meta['text_sent'] is True, meta
    assert meta['total'] == 3 and meta['sent'] == 3
    assert [r['ok'] for r in meta['results']] == [True, True, True]
    assert [r['msg_seq'] for r in meta['results']] == [1, 1, 1], meta['results']

    # 每张图片分别上传素材管理（文件名扩展名按真实格式修正后仍是 .png）
    assert len(upload_calls) == 3, upload_calls
    assert [c['data_len'] for c in upload_calls] == [1000, 1001, 1002], upload_calls

    # 只发一次 /messages，没有走逐张富媒体
    payloads = state['message_payloads']
    assert len(payloads) == 1, payloads
    p = payloads[0]
    assert p.get('msg_type') == 2 and p.get('msg_seq') == 1, p
    assert 'msg_id' not in p
    md = (p.get('markdown') or {}).get('content') or ''
    for i in range(3):
        assert (REF % i) in md, (i, md)
    assert md.index(REF % 0) < md.index(REF % 1) < md.index(REF % 2), md
    assert md.rstrip().endswith(TEXT), md
    assert ('<qqbot-at-user id="%s" />' % AT) in md, md
    assert 'upload_prepare' not in state, 'should not fall back to rich-media when markdown succeeds'

    # 网页记录：1 条机器人消息，带同一个官方 msgid 和全部 3 张本地图
    msgs = bot_msgs()
    assert len(msgs) == 1, [(m.get('msg_id'), m.get('text'), m.get('images')) for m in msgs]
    m = msgs[0]
    assert m.get('msg_id') == 'ROBOT_BATCH_MSG_1', m
    assert m.get('type') == 'image', m
    assert len(m.get('images') or []) == 3, m.get('images')
    assert len(m.get('local_paths') or []) == 3, m.get('local_paths')
    assert len(set(m['images'])) == 3 and all(os.path.exists(x) for x in m['images']), m['images']
    assert '加粗标题' in (m.get('text') or '') and '第二行' in (m.get('text') or ''), m.get('text')

    log = buf.getvalue()
    assert '已上传素材管理' in log and '发送单条 Markdown 图文' in log and '单条 Markdown 图文发送成功' in log, log[-800:]
    assert '降级' not in log
    _temp_cleanup(before)
    print('PASS 3 images + Markdown text -> 3 素材管理 refs in ONE msg_type=2 Markdown, msg_seq=1, one web msgid')


async def test_fallback_when_multi_markdown_rejected():
    reset()
    wire()
    state = {}
    before = _temp_snapshot()
    upload, upload_calls = make_upload()
    imgs = [{'image': base.png_dataurl(1000 + i), 'filename': 'p%d.png' % i} for i in range(3)]
    TEXT = '说明文字'
    buf = io.StringIO()
    with patch.object(adapter, 'upload_media_image', upload), \
            patch.object(panel, 'persist_bot_message', fake_persist), \
            patch.object(asyncio, 'sleep', base.nosleep):
        async with base.fake_http(make_handler(state, reject_multi_markdown=True)) as calls:
            with redirect_stdout(buf):
                ok, err, meta = await panel.do_send_images(A, imgs, text=TEXT)
    assert ok is True and err == '发送成功', (ok, err, meta)
    assert meta['mode'] == 'fallback' and meta['text_sent'] is True, meta
    assert [r['ok'] for r in meta['results']] == [True, True, True], meta['results']
    payloads = state['message_payloads']
    md_payloads = [p for p in payloads if p.get('msg_type') == 2]
    rich_payloads = [p for p in payloads if p.get('msg_type') == 7]
    # 第一次：3 图合并 Markdown（msg_seq=1）被拒 -> 降级：先发文字+@ Markdown，再 3 张逐条富媒体图片
    assert len(payloads) == 5 and len(md_payloads) == 2 and len(rich_payloads) == 3, \
        [(p.get('msg_type'), p.get('msg_seq')) for p in payloads]
    first_md = md_payloads[0]['markdown']['content']
    assert first_md.count('qqbot-media://') == 3 and payloads[0].get('msg_seq') == 1, first_md
    fb_md = md_payloads[1]['markdown']['content']
    assert fb_md == TEXT and 'qqbot-media://' not in fb_md, fb_md
    seqs = [p.get('msg_seq') for p in payloads]
    assert seqs[0] == 1 and seqs[1:] == list(range(seqs[1], seqs[1] + 4)), seqs
    assert len(set(seqs)) == 5, seqs
    assert state.get('upload_prepare') == 3 and state.get('finalize') == 3, state
    msgs = bot_msgs()
    assert len(msgs) == 4, [(m.get('msg_id'), m.get('type')) for m in msgs]
    assert len({m.get('msg_id') for m in msgs}) == 4
    assert msgs[0]['type'] == 'text' and TEXT in msgs[0]['text'], msgs[0]
    assert [m['type'] for m in msgs[1:]] == ['image', 'image', 'image']
    log = buf.getvalue()
    assert '降级为「先文字+@ Markdown，再逐张富媒体图片」' in log, log[-1500:]
    assert '原因=' in log and 'markdown supports only one image' in log, log[-1500:]
    assert '40035010' in log
    _temp_cleanup(before)
    print('PASS multi-image Markdown rejected -> logs reason, degrades to text Markdown first then 3 rich-media images (increasing msg_seq)')


async def test_partial_upload_fallback():
    reset()
    wire()
    state = {}
    before = _temp_snapshot()
    upload, upload_calls = make_upload(fail_indices=(2,))
    imgs = [{'image': base.png_dataurl(1000 + i), 'filename': 'p%d.png' % i} for i in range(3)]
    buf = io.StringIO()
    with patch.object(adapter, 'upload_media_image', upload), \
            patch.object(panel, 'persist_bot_message', fake_persist), \
            patch.object(asyncio, 'sleep', base.nosleep):
        async with base.fake_http(make_handler(state)) as calls:
            with redirect_stdout(buf):
                ok, err, meta = await panel.do_send_images(A, imgs, text='图文')
    assert ok is True and err == '发送成功', (ok, err, meta)
    assert meta['mode'] == 'fallback' and meta['text_sent'] is True
    assert [r['ok'] for r in meta['results']] == [True, True, True], meta['results']
    payloads = state['message_payloads']
    md_payloads = [p for p in payloads if p.get('msg_type') == 2]
    rich_payloads = [p for p in payloads if p.get('msg_type') == 7]
    assert len(md_payloads) == 1 and len(rich_payloads) == 1 and len(payloads) == 2, payloads
    md = md_payloads[0]['markdown']['content']
    assert md.count('qqbot-media://') == 2 and '图文' in md, md
    assert md_payloads[0].get('msg_seq') == 1
    log = buf.getvalue()
    assert '素材管理上传失败' in log and '10MB' in log, log[-1200:]
    assert len(bot_msgs()) == 2
    _temp_cleanup(before)
    print('PASS 2 素材 refs combined into one Markdown; the image without ref degraded to rich media individually')


async def test_invalid_image_kept_as_only_failure():
    reset()
    wire()
    state = {}
    before = _temp_snapshot()
    upload, upload_calls = make_upload()
    heic = b'\x00\x00\x00\x18ftypheic' + b'\x00' * 64
    imgs = [{'image': base.png_dataurl(1000), 'filename': 'a.png'},
            {'image': 'data:image/heic;base64,' + base64.b64encode(heic).decode(), 'filename': 'b.HEIC'},
            {'image': base.png_dataurl(1002), 'filename': 'c.png'}]
    buf = io.StringIO()
    with patch.object(adapter, 'upload_media_image', upload), \
            patch.object(panel, 'persist_bot_message', fake_persist), \
            patch.object(asyncio, 'sleep', base.nosleep):
        async with base.fake_http(make_handler(state)) as calls:
            with redirect_stdout(buf):
                ok, err, meta = await panel.do_send_images(A, imgs, text='带一张坏图')
    assert ok is False, (ok, err, meta)
    assert err.startswith('已发送 2 张，1 张失败：') and 'HEIC' in err, err
    results = meta['results']
    assert [r['ok'] for r in results] == [True, False, True], results
    assert results[1]['error'] and 'HEIC' in results[1]['error'], results[1]
    assert meta['text_sent'] is True
    assert len(upload_calls) == 2, upload_calls
    payloads = state['message_payloads']
    assert len(payloads) == 1 and payloads[0]['msg_type'] == 2, payloads
    assert payloads[0]['msg_seq'] == 1
    assert payloads[0]['markdown']['content'].count('qqbot-media://') == 2
    _temp_cleanup(before)
    print('PASS invalid HEIC image reported by index while other 2 images + text sent in one Markdown')


async def test_http_images_array_with_text():
    reset()
    srv = panel.ThreadingHTTPServer(('127.0.0.1', 0), panel.Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    sid = 'sid_img_batch_regression'
    panel._sessions.add(sid)
    sent = []

    async def fake_send(text, group_openid=None, at_openids=None, official_msg_seq=None, markdown=None):
        sent.append({'text': text, 'group_openid': group_openid, 'seq': official_msg_seq,
                     'markdown': markdown, 'at': at_openids})
        return (True, 'HTTP_MD_MSG_1')

    old_send = panel._send_fn
    panel._send_fn = fake_send
    before = _temp_snapshot()
    upload, upload_calls = make_upload()
    try:
        imgs = [{'image': base.png_dataurl(1000 + i), 'filename': 'h%d.png' % i} for i in range(3)]
        payload = json.dumps({'group_openid': 'GROUP_HTTP_BATCH', 'images': imgs,
                              'text': '**三图**一条消息', 'at_openids': ['MEMBER_X']}).encode()
        with patch.object(adapter, 'upload_media_image', upload):
            status, body, _ = base._slow_post(port, '/api/send_image?sid=' + sid, payload, delay=0.001)
        j = json.loads(body)
        assert status == 200 and j.get('ok') is True, (status, j)
        assert j.get('mode') == 'markdown' and j.get('text_sent') is True, j
        assert j.get('total') == 3 and len(j.get('results', [])) == 3, j
        assert all(r['ok'] for r in j['results']) and [r['msg_seq'] for r in j['results']] == [1, 1, 1], j
        assert len(sent) == 1, sent
        s = sent[0]
        assert s['seq'] == 1 and s['markdown'].count('qqbot-media://') == 3, s
        assert '**三图**一条消息' in s['markdown'] and '<qqbot-at-user id="MEMBER_X" />' in s['markdown'], s
        print('PASS HTTP /api/send_image images[]+text -> single Markdown send, msg_seq=1, text_sent=True')
    finally:
        panel._send_fn = old_send
        panel._sessions.discard(sid)
        srv.shutdown()
        srv.server_close()
        _temp_cleanup(before)


async def test_images_only_markdown_not_skipped_as_empty():
    """2 张图、无文字：正文去掉 CQ 码后为空，但 markdown.content 有图片引用，不能走“消息为空，跳过发送”。"""
    reset()
    wire()
    state = {}
    before = _temp_snapshot()
    upload, upload_calls = make_upload()
    imgs = [{'image': base.png_dataurl(1000 + i), 'filename': 'p%d.png' % i} for i in range(2)]
    buf = io.StringIO()
    with patch.object(adapter, 'upload_media_image', upload), \
            patch.object(panel, 'persist_bot_message', fake_persist), \
            patch.object(asyncio, 'sleep', base.nosleep):
        async with base.fake_http(make_handler(state)) as calls:
            with redirect_stdout(buf):
                ok, err, meta = await panel.do_send_images(A, imgs, text='')
    assert ok is True and err == '发送成功', (ok, err, meta)
    assert meta['mode'] == 'markdown' and meta['text_sent'] is True, meta
    payloads = state.get('message_payloads') or []
    assert len(payloads) == 1 and payloads[0].get('msg_type') == 2 and payloads[0].get('msg_seq') == 1, payloads
    md = payloads[0]['markdown']['content']
    assert md.count('qqbot-media://') == 2, md
    log = buf.getvalue()
    assert '消息为空' not in log, log[-1200:]
    assert '单条 Markdown 图文发送成功' in log
    msgs = bot_msgs()
    assert len(msgs) == 1 and msgs[0].get('msg_id') == 'ROBOT_BATCH_MSG_1', msgs
    assert len(msgs[0].get('images') or []) == 2, msgs[0].get('images')
    assert not any(str(m.get('msg_id', '')).startswith('local_') for m in msgs)
    _temp_cleanup(before)
    print('PASS 2 images with no text -> NOT skipped as empty; one msg_type=2 Markdown sent, real msgid recorded')


async def test_two_images_with_text_success():
    """需求场景：2 张图 + 文字 -> 一条 Markdown，网页记录非空真实 msgid。"""
    reset()
    wire()
    state = {}
    before = _temp_snapshot()
    upload, upload_calls = make_upload()
    imgs = [{'image': base.png_dataurl(1000 + i), 'filename': 'p%d.png' % i} for i in range(2)]
    TEXT = '看看这两张图 **重点**'
    buf = io.StringIO()
    with patch.object(adapter, 'upload_media_image', upload), \
            patch.object(panel, 'persist_bot_message', fake_persist), \
            patch.object(asyncio, 'sleep', base.nosleep):
        async with base.fake_http(make_handler(state)) as calls:
            with redirect_stdout(buf):
                ok, err, meta = await panel.do_send_images(A, imgs, text=TEXT)
    assert ok is True and err == '发送成功', (ok, err, meta)
    payloads = state['message_payloads']
    assert len(payloads) == 1 and payloads[0]['msg_type'] == 2 and payloads[0]['msg_seq'] == 1
    md = payloads[0]['markdown']['content']
    assert md.count('qqbot-media://') == 2 and TEXT in md, md
    msgs = bot_msgs()
    assert len(msgs) == 1, msgs
    assert msgs[0].get('msg_id') == 'ROBOT_BATCH_MSG_1' and msgs[0].get('msg_id'), msgs[0]
    assert len(msgs[0].get('images') or []) == 2
    _temp_cleanup(before)
    print('PASS 2 images + text -> ONE Markdown message; web record has non-empty real msgid and 2 images')


async def test_http_200_without_msgid_is_failure():
    """官方 HTTP 200 但没返回 msgid：不能当成功，不能写中控台缓存（含 local_ 假 id / 残缺 CQ 文本）。"""
    reset()
    wire()
    state = {}
    before = _temp_snapshot()
    upload, upload_calls = make_upload()
    imgs = [{'image': base.png_dataurl(1000 + i), 'filename': 'p%d.png' % i} for i in range(2)]
    buf = io.StringIO()

    def handler(method, url, kw):
        payload = kw.get('json') or {}
        if url.endswith('/upload_prepare'):
            state['pre'] = state.get('pre', 0) + 1
            return base.Resp(200, {'upload_id': 'UP%d' % state['pre'], 'block_size': 1024,
                                   'parts': [{'presigned_url': 'https://cos.example.com/put?sign=x', 'index': 1}]})
        if url.startswith('https://cos.example.com/put'):
            return base.Resp(200, text='', headers={'ETag': '"etag"'})
        if url.endswith('/upload_part_finish'):
            return base.Resp(200, {'code': 0})
        if url.endswith('/files'):
            return base.Resp(200, {'file_info': 'FILE_INFO_NOID'})
        if url.endswith('/messages'):
            state.setdefault('payloads', []).append(payload)
            # 模拟官方 200 但回执没有 id
            return base.Resp(200, {'code': 0, 'message': 'ok'})
        raise AssertionError(url)

    with patch.object(adapter, 'upload_media_image', upload), \
            patch.object(panel, 'persist_bot_message', fake_persist), \
            patch.object(asyncio, 'sleep', base.nosleep):
        async with base.fake_http(handler) as calls:
            with redirect_stdout(buf):
                ok, err, meta = await panel.do_send_images(A, imgs, text='文字')
    assert ok is False, (ok, err, meta)
    assert meta['text_sent'] is False, meta
    assert [r['ok'] for r in meta['results']] == [False, False], meta['results']
    assert all('msgid' in (r.get('error') or '') for r in meta['results']), meta['results']
    assert err.startswith('已发送 0 张，2 张失败：') and 'msgid' in err, err
    assert bot_msgs() == [], 'must not cache a failed send: %r' % (bot_msgs(),)
    log = buf.getvalue()
    assert '缺真实 msgid' in log, log[-1500:]
    assert '✅ 单条 Markdown 图文发送成功' not in log and '单条 Markdown 图文发送成功' not in log, log[-1500:]
    assert '消息为空' not in log
    # 没有写缓存，也就不可能有 local_ 假 msgid 或残缺的 [CQ:image,file=file: 文本
    assert '[中控台] 💾 缓存消息' not in log, log[-1500:]
    _temp_cleanup(before)
    print('PASS HTTP 200 without msgid -> all marked failed, nothing cached, no false success')


async def test_adapter_empty_message_is_failure():
    reset()
    G['LAST_SEND_ERROR'] = ''
    # 无 markdown 且正文为空 -> 适配层返回失败（不是 True），上层拿到 False + 原因
    ok = await G['send_message_official']('', group_openid=A, bypass_check=True, no_retry=True)
    assert ok is False and '消息为空' in G['LAST_SEND_ERROR'], (ok, G['LAST_SEND_ERROR'])
    ok = await G['send_message_official']('hi', group_openid=A, bypass_check=True, no_retry=True, markdown='')
    assert ok is False and 'Markdown 内容为空' in G['LAST_SEND_ERROR'], (ok, G['LAST_SEND_ERROR'])
    print('PASS adapter empty message / empty Markdown returns failure (not True)')


async def main():
    await test_single_markdown_all_success()
    await test_fallback_when_multi_markdown_rejected()
    await test_partial_upload_fallback()
    await test_invalid_image_kept_as_only_failure()
    await test_http_images_array_with_text()
    await test_images_only_markdown_not_skipped_as_empty()
    await test_two_images_with_text_success()
    await test_http_200_without_msgid_is_failure()
    await test_adapter_empty_message_is_failure()
    print('SEND IMAGE BATCH CHECKS PASSED')


if __name__ == '__main__':
    asyncio.run(main())

# -*- coding: utf-8 -*-
"""Offline regression for web-console "@someone + image (+ text)" sending.

Covers:
  1. Combined Markdown (msg_type=2, msg_seq=1) contains text + raw <qqbot-at-user id="完整openid" />
     + qqbot-media image refs; old <@openid> not used.
  2. @ only (placeholder stripped by frontend -> empty text) + image still sends @ tag, not image-only.
  3. Fallback split order: FIRST text+@ Markdown, THEN images individually with increasing msg_seq.
  4. If the text+@ fallback fails, images are NOT sent alone (no swallowing the @); real reason returned.
  5. Invalid qqbot-media ref is rejected -> image falls back to rich media; text+@ still sent first.
  6. Console record keeps text/tag, @openid, image paths and real msgid.
"""
import asyncio
import io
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
import verify_send_image_batch as batch

A = 'AT_IMAGE_BATCH_OPAQUE'
OID = 'ROBOT1.0_FULL_MEMBER_OPENID_0123456789a/tail=='
TAG = '<qqbot-at-user id="%s" />' % OID
TEXT = '看看这张图 **重点**'


def reset():
    base.reset()


def success_handler(state):
    def handler(method, url, kw):
        if url.endswith('/messages'):
            state.setdefault('payloads', []).append(kw.get('json') or {})
            n = len(state['payloads'])
            return base.Resp(200, {'id': 'AT_IMG_MSG_%d' % n})
        raise AssertionError(url)

    return handler


def temp_before():
    return batch._temp_snapshot()


async def test_text_at_image_single_markdown():
    reset(); batch.wire()
    state = {}
    before = temp_before()
    upload, calls = batch.make_upload()
    imgs = [{'image': base.png_dataurl(1000), 'filename': 'a.png'}]
    buf = io.StringIO()
    with patch.object(adapter, 'upload_media_image', upload), \
            patch.object(panel, 'persist_bot_message', batch.fake_persist), \
            patch.object(asyncio, 'sleep', base.nosleep):
        async with base.fake_http(success_handler(state)):
            with redirect_stdout(buf):
                ok, err, meta = await panel.do_send_images(A, imgs, at_openids=[OID], text=TEXT)
    assert ok is True and err == '发送成功', (ok, err, meta)
    assert meta['text_sent'] is True
    payloads = state['payloads']
    assert len(payloads) == 1, payloads
    p = payloads[0]
    assert p.get('msg_type') == 2 and p.get('msg_seq') == 1, p
    md = p['markdown']['content']
    assert TAG in md and TEXT in md and (batch.REF % 0) in md, md
    assert '<@' not in md and '&lt;' not in md and 'qqbot-at-user' in md, md
    # text + @ + image all in the SAME Markdown, not split
    assert not any(x.get('msg_type') == 7 for x in payloads)
    msgs = batch.bot_msgs()
    assert len(msgs) == 1, msgs
    m = msgs[0]
    assert m['msg_id'] == 'AT_IMG_MSG_1' and m['type'] == 'image', m
    assert OID in (m.get('mentioned_openids') or []), m.get('mentioned_openids')
    assert any(x.get('member_openid') == OID for x in (m.get('mentions') or [])), m.get('mentions')
    assert TEXT.split()[0] in (m.get('text') or '') and TAG in (m.get('text') or ''), m.get('text')
    assert len(m.get('images') or []) == 1 and len(m.get('local_paths') or []) == 1, m
    batch._temp_cleanup(before)
    print('PASS text + @ + image -> ONE msg_type=2 Markdown (raw new @ tag, text, qqbot-media ref), record keeps @/images/msgid')


async def test_at_only_plus_image_not_lost():
    """Frontend strips the @ placeholder -> text ''; @ must still be sent, not swallowed."""
    reset(); batch.wire()
    state = {}
    before = temp_before()
    upload, calls = batch.make_upload()
    imgs = [{'image': base.png_dataurl(1001), 'filename': 'b.png'}]
    with patch.object(adapter, 'upload_media_image', upload), \
            patch.object(panel, 'persist_bot_message', batch.fake_persist), \
            patch.object(asyncio, 'sleep', base.nosleep):
        async with base.fake_http(success_handler(state)):
            with redirect_stdout(io.StringIO()):
                ok, err, meta = await panel.do_send_images(A, imgs, at_openids=[OID], text='')
    assert ok is True and err == '发送成功', (ok, err, meta)
    assert meta['text_sent'] is True, meta
    payloads = state['payloads']
    assert len(payloads) == 1 and payloads[0]['msg_type'] == 2 and payloads[0]['msg_seq'] == 1, payloads
    md = payloads[0]['markdown']['content']
    assert md.count('qqbot-media://') == 1 and TAG in md, md
    assert md.rstrip().endswith(TAG), md
    m = batch.bot_msgs()[0]
    assert OID in (m.get('mentioned_openids') or []) and m.get('msg_id') == 'AT_IMG_MSG_1', m
    batch._temp_cleanup(before)
    print('PASS @ only (placeholder removed, text="") + image -> @ tag still sent with image in one Markdown')


async def test_at_only_text_send_allowed():
    """do_send with empty text but a @ target must not be rejected as an empty message."""
    reset(); batch.wire()
    calls = []

    def send_fn(text, group_openid=None, at_openids=None, **kw):
        calls.append((text, group_openid, at_openids))
        return True

    panel._send_fn = send_fn
    ok, err, meta = await panel.do_send(A, '', at_openids=[OID])
    assert ok is True and err == '发送成功', (ok, err, meta)
    assert calls and calls[0][0] == '' and calls[0][2] == [OID], calls
    assert panel.get_bot_send_audit(1) or True

    # both empty: still rejected
    ok2, err2, _ = await panel.do_send(A, '   ', at_openids=None)
    assert ok2 is False and '发送内容为空' in err2, (ok2, err2)
    ok3, err3, _ = await panel.do_send(A, '', at_openids=[''])
    assert ok3 is False and '发送内容为空' in err3, (ok3, err3)
    print('PASS do_send allows only-@ text send; empty text + empty @ still rejected')


async def test_fallback_text_at_first_then_images():
    reset(); batch.wire()
    state = {}
    before = temp_before()
    upload, calls = batch.make_upload()
    imgs = [{'image': base.png_dataurl(1000 + i), 'filename': 'p%d.png' % i} for i in range(2)]
    buf = io.StringIO()
    with patch.object(adapter, 'upload_media_image', upload), \
            patch.object(panel, 'persist_bot_message', batch.fake_persist), \
            patch.object(asyncio, 'sleep', base.nosleep):
        async with base.fake_http(batch.make_handler(state, reject_multi_markdown=True)):
            with redirect_stdout(buf):
                ok, err, meta = await panel.do_send_images(A, imgs, at_openids=[OID], text='')
    assert ok is True and err == '发送成功', (ok, err, meta)
    assert meta['mode'] == 'fallback' and meta['text_sent'] is True, meta
    assert [r['ok'] for r in meta['results']] == [True, True], meta['results']
    payloads = state['message_payloads']
    assert [p.get('msg_type') for p in payloads] == [2, 2, 7, 7], [p.get('msg_type') for p in payloads]
    # first attempt was the combined markdown (rejected); first successful message is text+@ markdown
    combined, text_md, img1, img2 = payloads
    assert combined['markdown']['content'].count('qqbot-media://') == 2 and TAG in combined['markdown']['content']
    assert text_md['markdown']['content'] == TAG, text_md['markdown']['content']
    seqs = [p.get('msg_seq') for p in payloads]
    assert seqs[0] == 1 and seqs[1:] == list(range(seqs[1], seqs[1] + 3)), seqs
    assert text_md['msg_seq'] < img1['msg_seq'] < img2['msg_seq']
    msgs = batch.bot_msgs()
    assert len(msgs) == 3, [(m.get('msg_id'), m.get('type')) for m in msgs]
    assert msgs[0]['type'] == 'text' and TAG in msgs[0]['text'] and OID in msgs[0]['mentioned_openids'], msgs[0]
    assert [m['type'] for m in msgs[1:]] == ['image', 'image']
    log = buf.getvalue()
    assert '降级为「先文字+@ Markdown，再逐张富媒体图片」' in log, log[-1200:]
    batch._temp_cleanup(before)
    print('PASS multi-image Markdown rejected -> text+@ Markdown FIRST, then 2 images with increasing msg_seq')


async def test_fallback_text_at_failure_does_not_send_images_alone():
    reset(); batch.wire()
    state = {}

    def reject_md(method, url, kw):
        if url.endswith('/messages'):
            payload = kw.get('json') or {}
            state.setdefault('payloads', []).append(payload)
            if payload.get('msg_type') == 2:
                return base.Resp(400, {'code': 11244, 'err_code': 40035010,
                                       'message': 'markdown multi at+image not supported'})
            return base.Resp(200, {'id': 'IMG_SHOULD_NOT_HAPPEN'})
        raise AssertionError(url)

    upload, calls = batch.make_upload()
    imgs = [{'image': base.png_dataurl(1000 + i), 'filename': 'p%d.png' % i} for i in range(2)]
    buf = io.StringIO()
    with patch.object(adapter, 'upload_media_image', upload), \
            patch.object(panel, 'persist_bot_message', batch.fake_persist), \
            patch.object(asyncio, 'sleep', base.nosleep):
        async with base.fake_http(reject_md):
            with redirect_stdout(buf):
                ok, err, meta = await panel.do_send_images(A, imgs, at_openids=[OID], text=TEXT)
    assert ok is False, (ok, err, meta)
    assert meta['text_sent'] is False and [r['ok'] for r in meta['results']] == [False, False], meta
    payloads = state['payloads']
    assert [p.get('msg_type') for p in payloads] == [2, 2], \
        'text+@ failed => must not send image-only rich media messages: %r' % [p.get('msg_type') for p in payloads]
    assert 'markdown multi at+image not supported' in (meta['results'][0].get('error') or ''), meta['results']
    assert '40035010' in err or 'markdown multi at+image not supported' in err, err
    assert batch.bot_msgs() == [], 'failed text+@ and un-sent images must not be cached as success'
    assert '不单独发图片' in buf.getvalue()
    print('PASS text+@ fallback fails -> images NOT sent alone, real reason surfaced, nothing fake-cached')


async def test_invalid_media_ref_falls_back_to_rich_media():
    reset(); batch.wire()
    state = {}
    before = temp_before()

    async def bad_ref_upload(data, filename='image.png'):
        return 'NOT_A_QQBOT_MEDIA_REF'

    imgs = [{'image': base.png_dataurl(1000 + i), 'filename': 'p%d.png' % i} for i in range(2)]
    buf = io.StringIO()
    with patch.object(adapter, 'upload_media_image', bad_ref_upload), \
            patch.object(panel, 'persist_bot_message', batch.fake_persist), \
            patch.object(asyncio, 'sleep', base.nosleep):
        async with base.fake_http(batch.make_handler(state)):
            with redirect_stdout(buf):
                ok, err, meta = await panel.do_send_images(A, imgs, at_openids=[OID], text=TEXT)
    assert ok is True and err == '发送成功', (ok, err, meta)
    payloads = state['message_payloads']
    assert payloads[0]['msg_type'] == 2 and payloads[0]['markdown']['content'].count('qqbot-media://') == 0, payloads[0]
    assert TAG in payloads[0]['markdown']['content'] and TEXT in payloads[0]['markdown']['content']
    assert [p.get('msg_type') for p in payloads[1:]] == [7, 7], [p.get('msg_type') for p in payloads]
    assert 'NOT_A_QQBOT_MEDIA_REF' not in str(payloads)
    log = buf.getvalue()
    assert '素材引用无效' in log, log[-1200:]
    batch._temp_cleanup(before)
    print('PASS invalid qqbot-media ref rejected -> no bad ref in Markdown; text+@ Markdown then rich-media images')


async def main():
    await test_text_at_image_single_markdown()
    await test_at_only_plus_image_not_lost()
    await test_fallback_text_at_first_then_images()
    await test_fallback_text_at_failure_does_not_send_images_alone()
    await test_invalid_media_ref_falls_back_to_rich_media()
    await test_at_only_text_send_allowed()
    print('AT + IMAGE SEND CHECKS PASSED')


if __name__ == '__main__':
    asyncio.run(main())

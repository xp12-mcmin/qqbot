# -*- coding: utf-8 -*-
"""Offline regression for web-console file + voice sending.

Covers:
  1. Local file -> file_type=4 chunked upload (prepare -> PUT parts -> part_finish -> merge) -> msg_type=7 file card.
  2. File URL -> POST /files with url (no upload_prepare) -> msg_type=7 file card.
  3. Console record: type=file, name, size, real msgid; temp files cleaned.
  4. Failed upload/send returns Tencent code + message, never caches a fake success.
  5. Short wav -> file_type=3 voice -> msg_type=7 voice bubble with msg_seq + real msgid + console record.
  6. Over duration limit -> skips voice, file_type=4 fallback with notice "语音超限，已转文件发送".
  7. Voice send returns 40093013 -> automatic file_type=4 fallback with the same notice, next msg_seq.
  8. Both voice and file fallback fail -> failure, no cache.
  9. HTTP routes /api/send_file and /api/send_voice accept the front-end payloads.
"""
import asyncio
import base64
import io
import json
import os
import sys
import threading
import wave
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
A = 'GROUP_FILE_VOICE_OPAQUE'
UPLOAD_TMP_DIR = ROOT / 'data' / 'temp_uploads'


def reset():
    base.reset()


def wire():
    """Match official_bot_main's callback wiring (includes media_file_info params)."""
    panel._send_fn = lambda text, group_openid=None, at_openids=None, official_msg_seq=None, markdown=None, media_file_info=None, media_kind=None, media_name=None, media_size=None, media_duration=None: G['send_message_official'](
        text, group_openid=group_openid, at_openids=at_openids, bypass_check=True, no_retry=True,
        official_msg_seq=official_msg_seq, markdown=markdown, media_file_info=media_file_info,
        media_kind=media_kind, media_name=media_name, media_size=media_size,
        media_duration=media_duration)


async def fake_persist(*a, **kw):
    return None


def snapshot_uploads():
    return {p.name for p in UPLOAD_TMP_DIR.iterdir() if p.is_file()} if UPLOAD_TMP_DIR.exists() else set()


def cleanup_uploads(before):
    if UPLOAD_TMP_DIR.exists():
        for p in UPLOAD_TMP_DIR.iterdir():
            if p.is_file() and p.name not in before:
                try:
                    p.unlink()
                except Exception:
                    pass


def wav_bytes(seconds=1.2, rate=8000):
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b'\x00\x00' * int(rate * seconds))
    return buf.getvalue()


def dataurl(data, mime='application/octet-stream'):
    return 'data:%s;base64,%s' % (mime, base64.b64encode(data).decode())


def bot_msgs():
    return [m for m in panel.get_messages() if m.get('is_bot')]


class FakeQQ:
    """Stateful fake QQ API for chunked file/voice upload + message send."""

    def __init__(self, block_size=4, fail_prepare=None, fail_part=None, fail_files=None,
                 fail_message_fids=None, final_ids=None, message_ids=None):
        self.block_size = block_size
        self.fail_prepare = fail_prepare or {}
        self.fail_part = fail_part or None
        self.fail_files = fail_files or {}
        self.fail_message_fids = fail_message_fids or {}
        self.final_ids = final_ids or {}
        self.message_ids = message_ids or {}
        self.state = {
            'prepare': [], 'puts': [], 'finishes': [], 'files': [], 'messages': [],
            'chunks': [], 'upload_ids': [], 'n': 0, 'msg_n': 0,
        }
        self._file_seq = 0
        self._msg_seq = 0
        self._parts = {}

    def handler(self, method, url, kw):
        payload = kw.get('json') or {}
        st = self.state
        if url.endswith('/upload_prepare'):
            st['prepare'].append(payload)
            ft = payload.get('file_type')
            if ft in self.fail_prepare:
                return self.fail_prepare[ft]
            self._file_seq += 1
            uid = 'UP_%d' % self._file_seq
            size = int(payload.get('file_size') or 0)
            bs = self.block_size or size or 1
            n = max(1, (size + bs - 1) // bs)
            parts = [{'index': i + 1, 'presigned_url': 'https://cos.example.com/part/%s/%d' % (uid, i + 1)}
                     for i in range(n)]
            self._parts[uid] = (bs, payload)
            st['upload_ids'].append(uid)
            return base.Resp(200, {'upload_id': uid, 'block_size': bs, 'parts': parts})
        if url.startswith('https://cos.example.com/part/'):
            st['puts'].append({'url': url, 'size': len(kw.get('data') or b'')})
            if self.fail_part and self.fail_part(url):
                return base.Resp(500, text='part put failed')
            return base.Resp(200, text='', headers={'ETag': '"etag"'})
        if url.endswith('/upload_part_finish'):
            st['finishes'].append(payload)
            return base.Resp(200, {'code': 0})
        if url.endswith('/files'):
            st['files'].append(payload)
            ft = payload.get('file_type')
            if ft in self.fail_files:
                return self.fail_files[ft]
            if payload.get('url'):
                return base.Resp(200, {'file_info': self.final_ids.get('url:' + payload['url'], 'URL_FILE_INFO')})
            uid = payload.get('upload_id')
            return base.Resp(200, {'file_info': self.final_ids.get(uid, 'FI_%s' % uid)})
        if url.endswith('/messages'):
            st['messages'].append(payload)
            st['msg_n'] += 1
            fid = (payload.get('media') or {}).get('file_info')
            if fid in self.fail_message_fids:
                return self.fail_message_fids[fid]
            self._msg_seq += 1
            mid = self.message_ids.get(fid, 'ROBOT_MEDIA_MSG_%d' % self._msg_seq)
            return base.Resp(200, {'id': mid, 'timestamp': '2026-12-26T12:00:00+08:00'})
        raise AssertionError('unexpected QQ request: ' + url)


def patched(adapter_upload=None):
    """Common patches: adapter.ensure_token offline, persist no-op, asyncio.sleep no-op."""
    from contextlib import ExitStack
    stack = ExitStack()
    stack.enter_context(patch.object(adapter, 'ensure_token', lambda: 'offline-token'))
    stack.enter_context(patch.object(panel, 'persist_bot_message', fake_persist))
    stack.enter_context(patch.object(asyncio, 'sleep', base.nosleep))
    return stack


async def test_local_file_chunked_success():
    reset(); wire()
    qq = FakeQQ(block_size=4, final_ids={'UP_1': 'FILE_INFO_CHUNKED'}, message_ids={'FILE_INFO_CHUNKED': 'ROBOT_FILE_MSG_001'})
    data = b'0123456789'  # 10 bytes -> chunks 4,4,2
    before = snapshot_uploads()
    buf = io.StringIO()
    with patched():
        async with base.fake_http(qq.handler) as calls:
            with redirect_stdout(buf):
                ok, err, meta = await panel.do_send_file(A, file_dataurl=dataurl(data), filename='报告.pdf')
    assert ok is True and err == '发送成功', (ok, err, meta)
    assert meta['msg_id'] == 'ROBOT_FILE_MSG_001' and meta['file_name'] == '报告.pdf' and meta['file_size'] == 10, meta
    st = qq.state
    assert len(st['prepare']) == 1, st['prepare']
    prep = st['prepare'][0]
    assert prep['file_type'] == 4 and prep['file_name'] == '报告.pdf' and prep['file_size'] == '10', prep
    assert prep.get('md5') and prep.get('sha1') and prep.get('md5_10m'), prep
    assert [p['size'] for p in st['puts']] == [4, 4, 2], st['puts']
    assert [f['part_index'] for f in st['finishes']] == [1, 2, 3], st['finishes']
    import hashlib
    assert [f['block_size'] for f in st['finishes']] == ['4', '4', '2'], st['finishes']
    assert st['finishes'][0]['md5'] == hashlib.md5(data[:4]).hexdigest()
    assert st['finishes'][2]['md5'] == hashlib.md5(data[8:]).hexdigest()
    assert len(st['files']) == 1 and st['files'][0]['file_type'] == 4
    assert st['files'][0]['upload_id'] == 'UP_1' and st['files'][0]['srv_send_msg'] is False, st['files'][0]
    assert len(st['messages']) == 1, st['messages']
    msg = st['messages'][0]
    assert msg['msg_type'] == 7 and msg['media']['file_info'] == 'FILE_INFO_CHUNKED', msg
    assert msg.get('msg_seq') == meta.get('official_msg_seq') and isinstance(msg.get('msg_seq'), int), msg

    msgs = bot_msgs()
    assert len(msgs) == 1, msgs
    m = msgs[0]
    assert m['msg_id'] == 'ROBOT_FILE_MSG_001' and m['type'] == 'file', m
    assert m['files'] == [{'type': 'file', 'name': '报告.pdf', 'filename': '报告.pdf', 'size': 10,
                           'url': '', 'media': '报告.pdf'}], m['files']
    # 顶层也保存 type=file / filename / size / media
    assert m['type'] == 'file' and m['filename'] == '报告.pdf' and m['size'] == 10, m
    assert 'media' in m and 'url' in m, m
    assert m['text'] == '', m['text']
    log = buf.getvalue()
    assert 'file_type=4' in log and '分片 1/3' in log and '✅ 文件发送成功' in log and 'ROBOT_FILE_MSG_001' in log, log[-1000:]
    assert snapshot_uploads() == before, 'temp upload file must be cleaned after sending'
    print('PASS local file: file_type=4 chunked upload -> msg_type=7 file card -> records name/size/msgid, temp cleaned')


async def test_file_url_and_error():
    reset(); wire()
    url = 'https://example.com/docs/%E6%89%8B%E5%86%8C.pdf?x=1'
    qq = FakeQQ(final_ids={'url:' + url: 'URL_FI_1'}, message_ids={'URL_FI_1': 'ROBOT_URL_FILE_MSG'})
    buf = io.StringIO()
    with patched():
        async with base.fake_http(qq.handler) as calls:
            with redirect_stdout(buf):
                ok, err, meta = await panel.do_send_file(A, file_url=url)
    assert ok is True and err == '发送成功', (ok, err, meta)
    assert not qq.state['prepare'], 'URL upload must not use upload_prepare'
    assert len(qq.state['files']) == 1, qq.state['files']
    fp = qq.state['files'][0]
    assert fp.get('url') == url and fp.get('file_type') == 4 and fp.get('srv_send_msg') is False, fp
    assert 'file_data' not in fp
    assert qq.state['messages'][0]['media']['file_info'] == 'URL_FI_1'
    m = bot_msgs()[0]
    assert m['type'] == 'file' and m['msg_id'] == 'ROBOT_URL_FILE_MSG' and m['files'][0]['name'] == '手册.pdf', m
    assert m['files'][0]['filename'] == '手册.pdf' and m['files'][0]['type'] == 'file', m['files'][0]
    assert m['files'][0]['url'] == url and m['files'][0]['media'] == url, m['files'][0]
    assert m['filename'] == '手册.pdf' and m['url'] == url and m['media'] == url, m
    print('PASS file URL -> POST /files {url} -> msg_type=7 file card -> console record')

    # URL upload error carries Tencent err_code/message; no message send, no cache record.
    reset(); wire()
    bad = FakeQQ(fail_files={4: base.Resp(400, {'err_code': 850026, 'message': '下载原始文件失败'}, reason='Bad Request')})
    buf = io.StringIO()
    with patched():
        async with base.fake_http(bad.handler) as calls:
            with redirect_stdout(buf):
                ok, err, meta = await panel.do_send_file(A, file_url='https://example.com/missing.pdf')
    assert ok is False and '850026' in err and '下载原始文件失败' in err, (ok, err)
    assert not bad.state['messages'], bad.state['messages']
    assert bot_msgs() == []
    print('PASS file URL failure surfaces Tencent 850026/message and does not send/cache')

    # Invalid scheme rejected before any request.
    r = await panel.do_send_file(A, file_url='ftp://example.com/a.zip')
    assert r[0] is False and 'http' in r[1].lower(), r
    print('PASS invalid file URL scheme rejected with clear reason')


async def test_file_upload_error_no_cache():
    reset(); wire()
    qq = FakeQQ(fail_files={4: base.Resp(400, {'err_code': 850031, 'message': '上传文件超过大小限制'}, reason='Bad Request')})
    before = snapshot_uploads()
    with patched():
        async with base.fake_http(qq.handler) as calls:
            ok, err, meta = await panel.do_send_file(A, file_dataurl=dataurl(b'x' * 8), filename='big.bin')
    assert ok is False and '850031' in err and '上传文件超过大小限制' in err, (ok, err)
    assert not qq.state['messages'] and bot_msgs() == []
    assert snapshot_uploads() == before
    print('PASS file merge HTTP 400 -> problem code/message surfaced, no message sent/cached, temp cleaned')


async def test_voice_short_success():
    reset(); wire()
    wav = wav_bytes(1.2, 8000)
    qq = FakeQQ(block_size=len(wav), final_ids={'UP_1': 'VOICE_FI_1'}, message_ids={'VOICE_FI_1': 'ROBOT_VOICE_MSG_1'})
    before = snapshot_uploads()
    buf = io.StringIO()
    with patched():
        async with base.fake_http(qq.handler) as calls:
            with redirect_stdout(buf):
                ok, err, meta = await panel.do_send_voice(A, dataurl(wav, 'audio/wav'), '你好.wav')
    assert ok is True and err == '发送成功', (ok, err, meta)
    assert meta['mode'] == 'voice' and meta['fallback'] is False and meta['notice'] == '', meta
    assert meta['msg_id'] == 'ROBOT_VOICE_MSG_1', meta
    assert abs(float(meta['duration']) - 1.2) < 0.05, meta['duration']
    st = qq.state
    assert len(st['prepare']) == 1 and st['prepare'][0]['file_type'] == 3, st['prepare']
    assert st['files'][0]['file_type'] == 3, st['files']
    assert len(st['messages']) == 1 and st['messages'][0]['msg_type'] == 7, st['messages']
    assert st['messages'][0]['media']['file_info'] == 'VOICE_FI_1'
    assert st['messages'][0].get('msg_seq') == meta['official_msg_seq']
    msgs = bot_msgs()
    assert len(msgs) == 1, msgs
    m = msgs[0]
    assert m['msg_id'] == 'ROBOT_VOICE_MSG_1' and m['type'] == 'voice', m
    assert m['voices'] and m['voices'][0]['duration'] == 1 and m['voices'][0]['file'] == '你好.wav', m['voices']
    assert snapshot_uploads() == before, 'voice temp file must be cleaned'
    log = buf.getvalue()
    assert 'file_type=3' in log and '语音发送成功' in log and 'ROBOT_VOICE_MSG_1' in log, log[-1000:]
    assert '降级' not in log
    print('PASS short wav (1.2s) -> file_type=3 voice -> msg_type=7 voice bubble, msg_seq + msgid recorded, temp cleaned')


async def test_voice_over_limit_direct_file():
    reset(); wire()
    wav = wav_bytes(1.2, 8000)
    qq = FakeQQ(block_size=len(wav), final_ids={'UP_1': 'FILE_VOICE_FALLBACK_1'},
                message_ids={'FILE_VOICE_FALLBACK_1': 'ROBOT_VOICE_FILE_MSG_1'})
    before = snapshot_uploads()
    buf = io.StringIO()
    with patched(), patch.object(panel, '_probe_audio_duration', lambda p: 301.0):
        async with base.fake_http(qq.handler) as calls:
            with redirect_stdout(buf):
                ok, err, meta = await panel.do_send_voice(A, dataurl(wav, 'audio/wav'), 'long.wav')
    assert ok is True and err == '发送成功', (ok, err, meta)
    assert meta['fallback'] is True and meta['notice'] == '语音超限，已转文件发送' and meta['mode'] == 'file', meta
    assert [p['file_type'] for p in qq.state['prepare']] == [4], qq.state['prepare']
    assert qq.state['files'][0]['file_type'] == 4
    assert qq.state['messages'][0]['media']['file_info'] == 'FILE_VOICE_FALLBACK_1'
    m = bot_msgs()[0]
    assert m['type'] == 'file' and m['msg_id'] == 'ROBOT_VOICE_FILE_MSG_1', m
    assert m['files'][0]['name'] == 'long.wav' and m['files'][0]['size'] == len(wav), m['files']
    log = buf.getvalue()
    assert '超过语音条限制' in log and '语音超限，已转文件发送' in log, log[-1200:]
    assert snapshot_uploads() == before
    print('PASS voice >300s -> skip file_type=3, file_type=4 fallback, notice "语音超限，已转文件发送"')


async def test_voice_40093013_fallback():
    reset(); wire()
    wav = wav_bytes(1.2, 8000)
    qq = FakeQQ(block_size=len(wav),
                final_ids={'UP_1': 'VOICE_FI_BAD', 'UP_2': 'FILE_FALLBACK_2'},
                message_ids={'FILE_FALLBACK_2': 'ROBOT_VOICE_FILE_MSG_2'})
    qq.fail_message_fids['VOICE_FI_BAD'] = base.Resp(
        400, {'code': 11244, 'err_code': 40093013, 'message': '语音时长超限'}, reason='Bad Request')
    before = snapshot_uploads()
    buf = io.StringIO()
    with patched():
        async with base.fake_http(qq.handler) as calls:
            with redirect_stdout(buf):
                ok, err, meta = await panel.do_send_voice(A, dataurl(wav, 'audio/wav'), 'clip.wav')
    assert ok is True and err == '发送成功', (ok, err, meta)
    assert meta['fallback'] is True and meta['notice'] == '语音超限，已转文件发送' and meta['mode'] == 'file', meta
    assert meta['msg_id'] == 'ROBOT_VOICE_FILE_MSG_2'
    assert [p['file_type'] for p in qq.state['prepare']] == [3, 4], qq.state['prepare']
    assert len(qq.state['messages']) == 2, qq.state['messages']
    first, second = qq.state['messages']
    assert first['media']['file_info'] == 'VOICE_FI_BAD' and second['media']['file_info'] == 'FILE_FALLBACK_2'
    assert isinstance(first.get('msg_seq'), int) and isinstance(second.get('msg_seq'), int)
    assert second['msg_seq'] == first['msg_seq'] + 1, (first.get('msg_seq'), second.get('msg_seq'))
    msgs = bot_msgs()
    assert len(msgs) == 1, ['failed voice attempt must not be cached', msgs]
    assert msgs[0]['type'] == 'file' and msgs[0]['msg_id'] == 'ROBOT_VOICE_FILE_MSG_2', msgs[0]
    log = buf.getvalue()
    assert '40093013' in log and '语音超限，已转文件发送' in log, log[-1500:]
    assert snapshot_uploads() == before
    print('PASS voice send 40093013 -> auto file_type=4 fallback with increasing msg_seq + notice; failed attempt not cached')


async def test_voice_all_fail_no_fake_success():
    reset(); wire()
    wav = wav_bytes(0.2, 8000)
    qq = FakeQQ(block_size=len(wav),
                fail_prepare={3: base.Resp(400, {'err_code': 850031, 'message': '上传文件超过大小限制'}),
                              4: base.Resp(400, {'err_code': 850019, 'message': '不支持的文件格式'})})
    before = snapshot_uploads()
    buf = io.StringIO()
    with patched():
        async with base.fake_http(qq.handler) as calls:
            with redirect_stdout(buf):
                ok, err, meta = await panel.do_send_voice(A, dataurl(wav, 'audio/wav'), 'bad.wav')
    assert ok is False, (ok, err, meta)
    assert '850031' in err and '850019' in err, err
    assert qq.state['messages'] == [] and bot_msgs() == []
    assert meta.get('msg_id') in ('', None)
    assert snapshot_uploads() == before
    print('PASS voice upload+file fallback both fail -> ok False with both Tencent codes, nothing cached')

    # unsupported audio format
    r = await panel.do_send_voice(A, dataurl(b'this is not audio'), 'x.txt')
    assert r[0] is False and '仅支持 mp3/wav/ogg/silk' in r[1], r
    print('PASS unsupported voice format rejected with clear reason')


async def test_http_routes():
    reset()
    srv = panel.ThreadingHTTPServer(('127.0.0.1', 0), panel.Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    sid = 'sid_file_voice_regression'
    panel._sessions.add(sid)
    seen = []

    async def fake_send(text, group_openid=None, at_openids=None, official_msg_seq=None, markdown=None,
                        media_file_info=None, media_kind=None, media_name=None, media_size=None, media_duration=None):
        seen.append({'goid': group_openid, 'seq': official_msg_seq, 'fi': media_file_info, 'kind': media_kind,
                     'name': media_name, 'size': media_size, 'duration': media_duration})
        return (True, 'HTTP_MEDIA_OK')

    old_send = panel._send_fn
    panel._send_fn = fake_send
    before = snapshot_uploads()

    async def fake_upload(goid, data, filename, file_type):
        return 'HTTP_FI_%s' % file_type, ''

    try:
        with patch.object(panel, '_group_upload_chunked', fake_upload):
            fid_payload = json.dumps({'group_openid': 'GROUP_HTTP', 'filename': 'a.txt',
                                      'file_data': dataurl(b'hello')}).encode()
            status, body, _ = base._slow_post(port, '/api/send_file?sid=' + sid, fid_payload, delay=0)
            j = json.loads(body)
            assert status == 200 and j.get('ok') is True, (status, j)
            assert j.get('file_name') == 'a.txt' and j.get('file_size') == 5, j
            assert seen and seen[-1]['kind'] == 'file' and seen[-1]['fi'] == 'HTTP_FI_4', seen

            wav = wav_bytes(0.6, 8000)
            vpayload = json.dumps({'group_openid': 'GROUP_HTTP', 'filename': 'v.wav',
                                   'voice_data': dataurl(wav, 'audio/wav')}).encode()
            status, body, _ = base._slow_post(port, '/api/send_voice?sid=' + sid, vpayload, delay=0)
            j = json.loads(body)
            assert status == 200 and j.get('ok') is True, (status, j)
            assert seen[-1]['kind'] in ('voice', 'file') and seen[-1]['fi'].startswith('HTTP_FI_'), seen[-1]
            print('PASS HTTP /api/send_file + /api/send_voice routes wired to unified send with metadata')
    finally:
        panel._send_fn = old_send
        panel._sessions.discard(sid)
        srv.shutdown()
        srv.server_close()
        cleanup_uploads(before)


async def main():
    await test_local_file_chunked_success()
    await test_file_url_and_error()
    await test_file_upload_error_no_cache()
    await test_voice_short_success()
    await test_voice_over_limit_direct_file()
    await test_voice_40093013_fallback()
    await test_voice_all_fail_no_fake_success()
    await test_http_routes()
    print('SEND FILE/VOICE CHECKS PASSED')


if __name__ == '__main__':
    asyncio.run(main())

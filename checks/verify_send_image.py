# -*- coding: utf-8 -*-
"""Offline regression for web-console image sending.

Covers:
  1. POST /api/send_image accepts a base64 payload larger than 1MB (the old body limit
     closed the connection mid-upload and the browser reported "网络错误").
  2. Oversized request bodies get an explicit 413 JSON reason instead of a dropped connection.
  3. Image format/size validation gives specific reasons (HEIC, unknown, >20MB, bad base64).
  4. QQ upload 5xx/timeout/network errors are logged with URL/status/body/timeout/traceback,
     retried once with a 30s timeout, and the concrete reason reaches the web-panel caller.
  5. A successful upload+send records the official msgid in the web-panel message store.
"""
import ast
import asyncio
import base64
import io
import json
import os
import socket
import sys
import threading
import time
import types
from contextlib import asynccontextmanager, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import web_panel as panel
import official_bot_adapter as adapter  # noqa: F401  (imported by send_message_official at runtime)

NAMES = {'send_message_official', '_send_message_official_impl', 'upload_image_official_group',
         '_提取官方消息id', '_提取官方错误'}
_tree = ast.parse((ROOT / '云朵主程序彩色日志版.py').read_text(encoding='utf-8'))
_nodes = [n for n in _tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in NAMES]
mod = types.ModuleType('qai_main_offline_img')
mod.__file__ = str(ROOT / '云朵主程序彩色日志版.py')
G = mod.__dict__
G.update({'os': os, 'time': time, 'asyncio': asyncio, 're': __import__('re'), 'aiohttp': aiohttp,
          'web_panel': panel, 'LAST_SEND_ERROR': '', 'LAST_IMAGE_UPLOAD_ERROR': '',
          'ensure_token': lambda: 'offline-token', '_是否系统消息': lambda *a: True,
          'openid_to_int': lambda x: '123', 'hashlib': __import__('hashlib'),
          'calc_md5': lambda d: __import__('hashlib').md5(d).hexdigest(),
          'calc_sha1': lambda d: __import__('hashlib').sha1(d).hexdigest(),
          'calc_md5_10m': lambda d: __import__('hashlib').md5(d[:10002432]).hexdigest()})
sys.modules[mod.__name__] = mod
exec(compile(ast.Module(body=_nodes, type_ignores=[]), 'offline-main-img', 'exec'), G)
assert {n.name for n in _nodes} == NAMES

A = 'GROUP_ALPHA_FULL_OPAQUE'
PNG_HEAD = b'\x89PNG\r\n\x1a\n'
TEMP_DIR = ROOT / 'data' / 'temp_images'


def png_dataurl(size=2000):
    data = PNG_HEAD + b'\x00' * max(0, size - len(PNG_HEAD))
    return 'data:image/png;base64,' + base64.b64encode(data).decode()


class Resp:
    def __init__(self, status, body=None, text=None, headers=None, reason=''):
        self.status = status
        self.body = body
        self._text = text
        self.headers = headers or {}
        self.reason = reason

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def text(self):
        if self._text is not None:
            return self._text
        return json.dumps(self.body, ensure_ascii=False)

    async def json(self):
        return self.body


class Session:
    def __init__(self, handler):
        self.handler = handler

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def post(self, url, **kw):
        return self.handler('POST', str(url), kw)

    def put(self, url, **kw):
        return self.handler('PUT', str(url), kw)


@asynccontextmanager
async def fake_http(handler):
    calls = []

    def wrapped(method, url, kw):
        calls.append((method, url, kw))
        return handler(method, url, kw)

    with patch.object(aiohttp, 'ClientSession', lambda *a, **kw: Session(wrapped)):
        yield calls


async def nosleep(*a, **k):
    return None


def reset():
    panel._msgs.clear()
    panel._pending_bots.clear()
    panel._recalled_ids.clear()
    panel._bot_order.clear()
    while not panel._queue.empty():
        panel._queue.get_nowait()
    G['LAST_SEND_ERROR'] = ''
    G['LAST_IMAGE_UPLOAD_ERROR'] = ''
    mod.LAST_SEND_ERROR = ''
    mod.LAST_IMAGE_UPLOAD_ERROR = ''


def wire_panel_send():
    """Same callback wiring as official_bot_main: web_panel -> main send_message_official."""
    panel._send_fn = lambda text, group_openid=None, at_openids=None, official_msg_seq=None: G['send_message_official'](
        text, group_openid=group_openid, at_openids=at_openids, bypass_check=True, no_retry=True,
        official_msg_seq=official_msg_seq)


def _new_temp_files(before):
    try:
        now = {p.name for p in TEMP_DIR.iterdir() if p.is_file()}
    except FileNotFoundError:
        return []
    return [TEMP_DIR / n for n in (now - before)]


def _cleanup(paths):
    for p in paths:
        try:
            p.unlink()
        except Exception:
            pass


async def test_validation():
    reset()
    called = []

    async def fake_send(text, group_openid=None, at_openids=None):
        called.append(text)
        return (True, 'M')

    panel._send_fn = fake_send

    heic = b'\x00\x00\x00\x18ftypheic' + b'\x00' * 64
    r = await panel.do_send_image(A, 'data:image/heic;base64,' + base64.b64encode(heic).decode(), 'IMG_0001.HEIC')
    assert r[0] is False and 'HEIC' in r[1] and 'JPG/PNG' in r[1], r
    print('PASS HEIC rejected with concrete reason')

    r = await panel.do_send_image(A, 'data:image/png;base64,' + base64.b64encode(b'not an image' * 8).decode(), 'x.png')
    assert r[0] is False and '不支持的图片格式' in r[1], r
    print('PASS unknown image magic rejected with concrete reason')

    big = PNG_HEAD + b'\x00' * (20 * 1024 * 1024)
    r = await panel.do_send_image(A, 'data:image/png;base64,' + base64.b64encode(big).decode(), 'huge.png')
    assert r[0] is False and '图片过大' in r[1] and '20 MB' in r[1], r
    print('PASS >20MB image rejected with size / limit reason')

    r = await panel.do_send_image(A, 'data:image/png;base64,abc', 'bad.png')
    assert r[0] is False and '解码失败' in r[1], r
    print('PASS malformed base64 rejected with decode reason')

    assert not called, called
    assert len(panel.get_messages()) == 0


def _read_http_response(sock):
    data = b''
    while b'\r\n\r\n' not in data:
        chunk = sock.recv(65536)
        if not chunk:
            break
        data += chunk
    head, _, rest = data.partition(b'\r\n\r\n')
    if not head:
        raise AssertionError('empty HTTP response (connection dropped before reply)')
    status = int(head.split(b' ')[1])
    headers = {}
    for line in head.split(b'\r\n')[1:]:
        k, _, v = line.partition(b':')
        headers[k.decode().lower()] = v.strip().decode()
    length = int(headers.get('content-length') or 0)
    while len(rest) < length:
        chunk = sock.recv(65536)
        if not chunk:
            break
        rest += chunk
    return status, rest, headers


def _slow_post(port, path, payload, chunk=65536, delay=0.002):
    """Send headers + body in chunks like a browser uploading a big base64 image."""
    sock = socket.create_connection(('127.0.0.1', port), timeout=20)
    try:
        head = (f'POST {path} HTTP/1.1\r\nHost: 192.168.1.4:8088\r\n'
                f'Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n'
                f'Connection: close\r\n\r\n').encode()
        sock.sendall(head)
        for i in range(0, len(payload), chunk):
            sock.sendall(payload[i:i + chunk])
            if delay:
                time.sleep(delay)
        return _read_http_response(sock)
    finally:
        sock.close()


async def test_http_body_limit():
    reset()
    srv = panel.ThreadingHTTPServer(('127.0.0.1', 0), panel.Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    sid = 'sid_img_regression'
    panel._sessions.add(sid)
    sent = []

    async def fake_send(text, group_openid=None, at_openids=None):
        sent.append((text, group_openid))
        return (True, 'OK')

    old_send = panel._send_fn
    panel._send_fn = fake_send
    before = {p.name for p in TEMP_DIR.iterdir() if p.is_file()} if TEMP_DIR.exists() else set()
    try:
        # 900KB image -> base64 JSON ~1.2MB (> old 1MB limit)
        payload = json.dumps({'group_openid': 'GROUP_HTTP', 'filename': 'phone.png',
                              'image': png_dataurl(900 * 1024)}).encode()
        assert len(payload) > (1 << 20), len(payload)
        status, body, _ = _slow_post(port, f'/api/send_image?sid={sid}', payload)
        j = json.loads(body)
        assert status == 200 and j.get('ok') is True, (status, j)
        assert len(sent) == 1, sent
        cq = sent[0][0]
        assert cq.startswith('[CQ:image,file=file:///') and sent[0][1] == 'GROUP_HTTP', sent
        tmp = cq.split('file:///', 1)[1].rsplit(']', 1)[0]
        assert os.path.isfile(tmp) and os.path.getsize(tmp) == 900 * 1024, tmp
        print('PASS 1.2MB base64 image POST accepted and forwarded (old 1MB limit fixed)')

        # Oversized body: explicit 413 JSON, client can read it (no dropped connection).
        old_limit = panel.MAX_IMAGE_BODY_BYTES
        panel.MAX_IMAGE_BODY_BYTES = 200000
        try:
            big = json.dumps({'group_openid': 'GROUP_HTTP', 'filename': 'big.png',
                              'image': png_dataurl(300 * 1024)}).encode()
            status, body, _ = _slow_post(port, f'/api/send_image?sid={sid}', big)
            j = json.loads(body)
            assert status == 413 and '请求体过大' in j.get('error', '') and '20 MB' in j.get('error', ''), (status, j)
            assert len(sent) == 1
            print('PASS oversized request body returns explicit 413 reason')
        finally:
            panel.MAX_IMAGE_BODY_BYTES = old_limit

        # Ordinary text endpoint's 1MB limit is unchanged.
        old_limit = panel.MAX_JSON_BODY_BYTES
        panel.MAX_JSON_BODY_BYTES = 1000
        try:
            status, body, _ = _slow_post(port, f'/api/send?sid={sid}',
                                         json.dumps({'group_openid': 'G', 'text': 'x' * 2000}).encode(), delay=0)
            assert status == 413 and '请求体过大' in json.loads(body).get('error', ''), (status, body[:200])
        finally:
            panel.MAX_JSON_BODY_BYTES = old_limit
    finally:
        panel._send_fn = old_send
        panel._sessions.discard(sid)
        srv.shutdown()
        srv.server_close()
        _cleanup(_new_temp_files(before))


async def test_upload_failure_reason():
    reset()
    wire_panel_send()
    dataurl = png_dataurl()
    before = {p.name for p in TEMP_DIR.iterdir() if p.is_file()} if TEMP_DIR.exists() else set()

    def handler(method, url, kw):
        if url.endswith('/upload_prepare'):
            return Resp(502, text='{"code":502,"message":"bad gateway upstream"}', reason='Bad Gateway')
        raise AssertionError('must stop after preupload failure: ' + url)

    buf = io.StringIO()
    with patch.object(asyncio, 'sleep', nosleep):
        async with fake_http(handler) as calls:
            with redirect_stdout(buf):
                r = await panel.do_send_image(A, dataurl, 'fail.png')
    log = buf.getvalue()
    assert r[0] is False, r
    err = r[1]
    assert '图片上传失败' in err and 'HTTP 502' in err and 'bad gateway upstream' in err, err
    assert 'upload_prepare' in err and 'total=30s' in err, err
    assert len(calls) == 2, len(calls)  # one retry
    for method, url, kw in calls:
        assert method == 'POST' and url.endswith('/upload_prepare')
        to = kw.get('timeout')
        assert to.total == 30 and to.connect == 10 and to.sock_read == 30, (to.total, to.connect, to.sock_read)
    assert 'status=502' in log and '响应体=' in log and 'bad gateway upstream' in log, log
    assert 'timeout=(total=30s connect=10s sock_read=30s)' in log
    assert 'https://api.bot.qq.com/v2/groups/' + A + '/upload_prepare' in log
    assert 'Traceback (most recent call last)' in log and '第2/2次' in log, log
    assert G['LAST_SEND_ERROR'] == err, (G['LAST_SEND_ERROR'], err)
    _cleanup(_new_temp_files(before))
    print('PASS upload HTTP 5xx logs full details, retries once, and returns concrete reason')


async def test_upload_timeout_and_network():
    reset()
    wire_panel_send()
    dataurl = png_dataurl()
    before = {p.name for p in TEMP_DIR.iterdir() if p.is_file()} if TEMP_DIR.exists() else set()

    def timeout_handler(method, url, kw):
        raise asyncio.TimeoutError('simulated read timeout')

    buf = io.StringIO()
    with patch.object(asyncio, 'sleep', nosleep):
        async with fake_http(timeout_handler) as calls:
            with redirect_stdout(buf):
                r = await panel.do_send_image(A, dataurl, 'timeout.png')
    log = buf.getvalue()
    assert r[0] is False and '超时' in r[1] and 'total=30s' in r[1], r
    assert 'upload_prepare' in r[1]
    assert len(calls) == 2
    assert 'TimeoutError' in log and 'Traceback (most recent call last)' in log and 'simulated read timeout' in log, log
    print('PASS upload timeout logs exception/timeout/url and retries')

    def network_handler(method, url, kw):
        raise aiohttp.ClientConnectionError('connection reset by peer')

    buf = io.StringIO()
    with patch.object(asyncio, 'sleep', nosleep):
        async with fake_http(network_handler) as calls:
            with redirect_stdout(buf):
                r = await panel.do_send_image(A, dataurl, 'net.png')
    log = buf.getvalue()
    assert r[0] is False and 'ClientConnectionError' in r[1] and 'connection reset by peer' in r[1] and 'upload_prepare' in r[1], r
    assert 'Traceback (most recent call last)' in log
    assert len(calls) == 2
    _cleanup(_new_temp_files(before))
    print('PASS upload network error returns concrete exception details')


async def test_success_records_msgid():
    reset()
    wire_panel_send()
    dataurl = png_dataurl()
    before = {p.name for p in TEMP_DIR.iterdir() if p.is_file()} if TEMP_DIR.exists() else set()
    MSGID = 'ROBOT_IMAGE_MSG_0001'
    persisted = []

    async def fake_persist(*a, **kw):
        persisted.append((a, kw))

    def ok_handler(method, url, kw):
        if url.endswith('/upload_prepare'):
            return Resp(200, {'upload_id': 'UP1', 'block_size': 1024,
                              'parts': [{'presigned_url': 'https://cos.example.com/put?sign=abc', 'index': 1}]})
        if url.startswith('https://cos.example.com/put'):
            return Resp(200, text='', headers={'ETag': '"etag-1"'})
        if url.endswith('/upload_part_finish'):
            return Resp(200, {'code': 0})
        if url.endswith('/files'):
            return Resp(200, {'file_info': 'FILE_INFO_TOKEN'})
        if url.endswith('/messages'):
            return Resp(200, {'id': MSGID, 'timestamp': '2026-12-26T10:00:00+08:00'})
        raise AssertionError(url)

    buf = io.StringIO()
    with patch.object(panel, 'persist_bot_message', fake_persist):
        with patch.object(asyncio, 'sleep', nosleep):
            async with fake_http(ok_handler) as calls:
                with redirect_stdout(buf):
                    r = await panel.do_send_image(A, dataurl, 'ok.png')
    log = buf.getvalue()
    assert r[0] is True, (r, log)
    assert r[1] == '发送成功', r
    assert len(calls) == 5, [(c[0], c[1]) for c in calls]
    for method, url, kw in calls:
        to = kw.get('timeout')
        if url.endswith('/messages'):
            assert to.total == 20, to.total
        elif url.startswith('https://cos.example.com/put'):
            assert to.total == 30 and to.connect == 10, (to.total, to.connect)
        else:
            assert to.total == 30 and to.connect == 10 and to.sock_read == 30, (to.total, to.connect, to.sock_read)
    msgs = panel.get_messages()
    hits = [m for m in msgs if m.get('msg_id') == MSGID]
    assert hits, msgs
    hit = hits[0]
    assert hit.get('is_bot') is True and hit.get('type') == 'image', hit
    assert hit.get('group_openid') == A or hit.get('group_id') == '123', hit
    assert persisted and persisted[-1][1].get('msg_id') == MSGID, persisted
    assert '✅ 图片发送成功' in log and MSGID in log and 'msgid=' in log, log
    _cleanup(_new_temp_files(before))
    print('PASS successful image send records official msgid in web-panel store and log')


def test_frontend_uses_relative_upload_url():
    h = panel.INDEX_HTML
    assert "api('/api/send_image'" in h
    # 只校验「上传调用本身」没有写死主机；页面里合法的服务名（如 localhost.run 隧道）不算硬编码主机
    _i = h.index("api('/api/send_image'")
    _call = h[max(0, _i - 200):_i + 400]
    assert '127.0.0.1' not in _call, _call[:200]
    assert 'localhost:' not in _call and 'http://localhost' not in _call, _call[:200]
    print('PASS frontend posts to relative /api/send_image (no hardcoded host)')


async def main():
    test_frontend_uses_relative_upload_url()
    await test_validation()
    await test_http_body_limit()
    await test_upload_failure_reason()
    await test_upload_timeout_and_network()
    await test_success_records_msgid()
    print('SEND IMAGE CHECKS PASSED')


if __name__ == '__main__':
    asyncio.run(main())

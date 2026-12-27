# -*- coding: utf-8 -*-
"""中控台群黑名单接口离线验证（临时副本 + 真实 HTTP，不碰线上进程）。"""
import importlib.util
import json
import shutil
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
import urllib.request

sys.stdout.reconfigure(encoding='utf-8')
ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix='qai-bang-panel-'))
for name in ('web_panel.py', 'group_ban.py', 'config.json'):
    shutil.copyfile(ROOT / name, TMP / name)
(TMP / 'data').mkdir(parents=True, exist_ok=True)
(TMP / 'data' / 'banned_groups.json').write_text('{}\n', encoding='utf-8')

sys.path.insert(0, str(TMP))
spec = importlib.util.spec_from_file_location('panel', TMP / 'web_panel.py')
panel = importlib.util.module_from_spec(spec)
sys.modules['panel'] = panel
spec.loader.exec_module(panel)

_port = 30971
server = ThreadingHTTPServer(('127.0.0.1', _port), panel.Handler)
panel._srv = server
# 临时注入一个仅本测试有效的登录口令（不写盘）
pwd = 'offline-test-password'
panel._load_password_hash = lambda: 'x:y'
panel.verify_password = lambda candidate: candidate == pwd
panel._sessions.clear()
threading.Thread(target=server.serve_forever, daemon=True).start()

def http(method, path, body=None, sid=''):
    url = f'http://127.0.0.1:{_port}{path}' + (f'?sid={sid}' if sid else '')
    data = json.dumps(body or {}).encode() if method == 'POST' else None
    req = urllib.request.Request(url, data=data, method=method,
                                headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=8) as resp:
        return resp.status, json.loads(resp.read().decode('utf-8'))

try:
    # 登录拿 sid
    code, body = http('POST', '/api/auth/login', {'password': pwd})
    assert code == 200 and body.get('ok'), body
    sid = body['sid']
    print('[1] 中控台登录 OK')

    # 查询（空）
    code, body = http('GET', '/api/group_ban', sid=sid)
    assert code == 200 and body['ok'] and body['groups'] == [], body
    print('[2] GET /api/group_ban 空表 OK')

    # 无 web-admin 前缀 → 403 语义
    code, body = http('POST', '/api/group_ban', {'action': 'add', 'group': '1050299345947',
                                                 'admin': 'guest'}, sid=sid)
    assert body.get('ok') is False, body
    print('[3] 非 web-admin 拒绝 OK:', body.get('error'))

    # 加入
    code, body = http('POST', '/api/group_ban', {'action': 'add', 'group': '1050299345947',
                                                 'reason': '中控台测试', 'admin': 'web-admin#abc123'},
                      sid=sid)
    assert code == 200 and body['ok'], body
    print('[4] 中控台加入 OK:', body.get('message'))
    disk = json.loads((TMP / 'data' / 'banned_groups.json').read_text(encoding='utf-8'))
    assert '1050299345947' in disk and disk['1050299345947']['protocol'] == 'dashboard'
    assert disk['1050299345947']['operator'].startswith('web-admin')
    print('[5] 落盘字段 OK:', json.dumps(disk['1050299345947'], ensure_ascii=False))

    # 列表带出来
    code, body = http('GET', '/api/group_ban', sid=sid)
    assert body['groups'] and body['groups'][0]['key'] == '1050299345947'
    print('[6] GET 列出记录 OK')

    # 移出
    code, body = http('POST', '/api/group_ban', {'action': 'remove', 'group': '1050299345947',
                                                 'admin': 'web-admin#abc123'}, sid=sid)
    assert body['ok'] and body['groups'] == [], body
    print('[7] 中控台移出 OK')

    # 未登录拒绝（401）
    try:
        http('POST', '/api/group_ban', {'action': 'add', 'group': '1', 'admin': 'web-admin#x'})
        raise AssertionError('未登录竟然通过了')
    except urllib.error.HTTPError as e:
        assert e.code == 401, e.code
        assert json.loads(e.read().decode('utf-8')).get('error') == '未登录'
    print('[8] 未登录写入拒绝 401 OK')

    print('\n中控台接口全部通过 ✅')
finally:
    server.shutdown()
    server.server_close()
    shutil.rmtree(TMP, ignore_errors=True)

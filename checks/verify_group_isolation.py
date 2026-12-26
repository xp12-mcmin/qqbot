# -*- coding: utf-8 -*-
"""Offline regression for strict per-group message isolation in web_panel.

Covers:
  1. get_messages(group_openid_filter=...) only returns that group's messages even when
     numeric group_id collides; unknown openid returns [] (never all groups).
  2. HTTP /api/messages?group_openid=... filters strictly; /api/mute/status?group_openid=... too.
  3. Every stored history entry carries group_openid (resolved from group_id when missing).
  4. file:/// URIs / CQ codes are not kept as ordinary message text.
"""
import asyncio
import json
import sys
import threading
import time
import urllib.parse
import urllib.request
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import web_panel as panel


def reset():
    panel._msgs.clear()
    panel._pending_bots.clear()
    panel._recalled_ids.clear()
    panel._recalled_meta.clear()
    panel._bot_order.clear()
    while not panel._queue.empty():
        panel._queue.get_nowait()
    panel._sessions.discard('sid_group_iso')


def mk(mid, goid, gid, text, *, type='text', **kw):
    e = {
        'time': '12:00:00', 'group_id': gid, 'group_openid': goid, 'msg_id': mid,
        'text': text, 'nickname': '测试', 'is_bot': False, 'type': type,
        'recalled': False, 'images': [], 'local_paths': [], 'files': [], 'forwards': [],
        'voices': [], 'videos': [], 'history_key': time.time_ns(), 'sender': 'user',
    }
    e.update(kw)
    return e


def test_get_messages_strict_filter():
    reset()
    a1 = mk('A_TXT', 'GO_A', '101', '群A的文字')
    a2 = mk('A_FILE', 'GO_A', '101', '', type='file',
            files=[{'type': 'file', 'name': 'A.txt', 'filename': 'A.txt', 'size': 3, 'url': '', 'media': 'A.txt'}])
    a3 = mk('A_IMG', 'GO_A', '101', '', type='image', images=['/tmp/A.png'], local_paths=['/tmp/A.png'])
    b1 = mk('B_TXT', 'GO_B', '101', '群B的文字')   # 故意与A共用同一数字 group_id
    b2 = mk('B_FILE', 'GO_B', '101', '', type='file',
            files=[{'type': 'file', 'name': 'B.txt', 'filename': 'B.txt', 'size': 4, 'url': '', 'media': 'B.txt'}])
    b3 = mk('B_VOICE', 'GO_B', '101', '', type='voice', voices=[{'url': '', 'duration': 2, 'file': 'B.wav'}])
    with panel._lock:
        panel._msgs[:] = [a1, a2, a3, b1, b2, b3]

    got_a = panel.get_messages(100, group_openid_filter='GO_A')
    assert [m['msg_id'] for m in got_a] == ['A_TXT', 'A_FILE', 'A_IMG'], [m['msg_id'] for m in got_a]
    assert all(m['group_openid'] == 'GO_A' for m in got_a)
    assert got_a[1]['files'][0]['filename'] == 'A.txt' and got_a[2]['images'] == ['/tmp/A.png']

    got_b = panel.get_messages(100, group_openid_filter='GO_B')
    assert [m['msg_id'] for m in got_b] == ['B_TXT', 'B_FILE', 'B_VOICE'], [m['msg_id'] for m in got_b]
    assert all(m['group_openid'] == 'GO_B' for m in got_b)
    assert all('A.txt' not in json.dumps(m, ensure_ascii=False) for m in got_b)
    assert all('B.txt' not in json.dumps(m, ensure_ascii=False) for m in got_a)

    # 不存在的 group_openid 必须返回空，绝不退化成“全部群”
    assert panel.get_messages(100, group_openid_filter='GO_UNKNOWN') == []
    # 同时给 group + group_openid 时以 group_openid 为准（不能因为共享数字群号串群）
    got_mix = panel.get_messages(100, group_filter='101', group_openid_filter='GO_A')
    assert [m['msg_id'] for m in got_mix] == ['A_TXT', 'A_FILE', 'A_IMG'], [m['msg_id'] for m in got_mix]
    print('PASS get_messages strict group_openid filter (colliding numeric group_id, unknown -> [], media stay in own group)')


def test_http_messages_and_mute_filters():
    reset()
    with panel._lock:
        panel._msgs[:] = [mk('HA', 'GO_A', '101', 'A only'), mk('HB', 'GO_B', '101', 'B only')]
    srv = panel.ThreadingHTTPServer(('127.0.0.1', 0), panel.Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    panel._sessions.add('sid_group_iso')
    base = 'http://127.0.0.1:%d' % port

    def get_json(path):
        with urllib.request.urlopen(base + path, timeout=10) as r:
            return json.loads(r.read().decode('utf-8'))

    try:
        j = get_json('/api/messages?limit=200&group_openid=GO_A&sid=sid_group_iso')
        assert j['ok'] and [m['msg_id'] for m in j['messages']] == ['HA'], j
        j = get_json('/api/messages?limit=200&group_openid=GO_B&sid=sid_group_iso')
        assert [m['msg_id'] for m in j['messages']] == ['HB'], j
        j = get_json('/api/messages?limit=200&group_openid=GO_NOPE&sid=sid_group_iso')
        assert j['ok'] and j['messages'] == [], j

        fake_mutes = [
            {'group_openid': 'GO_A', 'member_openid': 'M_A', 'remaining_seconds': 100, 'reason': '', 'username': ''},
            {'group_openid': 'GO_B', 'member_openid': 'M_B', 'remaining_seconds': 100, 'reason': '', 'username': ''},
        ]
        with patch.object(panel, 'get_mute_status', lambda: fake_mutes):
            j = get_json('/api/mute/status?group_openid=GO_A&sid=sid_group_iso')
            assert j['ok'] and [m['member_openid'] for m in j['mutes']] == ['M_A'], j
            j = get_json('/api/mute/status?group_openid=GO_B&sid=sid_group_iso')
            assert [m['member_openid'] for m in j['mutes']] == ['M_B'], j
        print('PASS HTTP /api/messages and /api/mute/status filter strictly by group_openid')
    finally:
        reset()
        srv.shutdown()
        srv.server_close()


def test_stored_records_always_have_group_openid():
    reset()
    old_resolver = panel._group_openid_resolver
    panel._group_openid_resolver = lambda g: {'101': 'GO_A_RESOLVED', '202': 'GO_202'}.get(str(g), '')
    try:
        out = StringIO()
        with redirect_stdout(out):
            panel._store_message({
                'post_type': 'message', 'message_type': 'group', 'group_id': '101',
                'user_id': '1', 'message': 'hello', 'raw_message': 'hello',
                'sender': {'nickname': '用户'},
            })
        got = panel.get_messages(100, group_openid_filter='GO_A_RESOLVED')
        assert len(got) == 1 and got[0]['text'] == 'hello', got
        assert got[0]['group_openid'] == 'GO_A_RESOLVED' and got[0]['group_id'] == '101', got[0]

        # file:/// URI / CQ 码不能当普通文本显示
        with redirect_stdout(StringIO()):
            panel._store_message({
                'post_type': 'message', 'message_type': 'group', 'group_id': '101',
                'user_id': '1', 'message': '资料在这 file:///C:/tmp/A.pdf 请查收',
                'raw_message': '资料在这 file:///C:/tmp/A.pdf 请查收',
                'sender': {'nickname': '用户'},
            })
        got = panel.get_messages(100, group_openid_filter='GO_A_RESOLVED')
        assert len(got) == 2 and 'file:///' not in got[-1]['text'], got[-1]
        assert got[-1]['text'] == '资料在这 请查收', repr(got[-1]['text'])

        # 历史日志缺 group_openid 时也要补回来
        line = panel._build_bot_log_line('历史文本', '202', '', '云朵', '', '', '', 'HIST_M1', True, False)
        ent = panel._parse_log_line(line)
        assert ent and ent.get('group_openid') == 'GO_202', ent
        print('PASS stored/parsed history always carries group_openid; file URI stripped from text')
    finally:
        panel._group_openid_resolver = old_resolver
        reset()


def test_same_msgid_updates_in_place():
    """同 msg_id 的消息（后续补充附件/更新内容）必须就地更新，不能追加成重复条目。
    否则前端按 msg_id 增量定位时第二条永不渲染 —— 表现为"消息更新了但网页没收到"。"""
    reset()

    def um(text, mid, **kw):
        d = {"post_type": "message", "message_type": "group", "user_id": "1", "group_id": "101",
             "message": text, "raw_message": text, "message_id": mid,
             "self_id": "4010985066", "sender": {"user_id": "1", "nickname": "小明"},
             "_official_user_openid": "OID1", "_official_group_openid": "GO_A",
             "_official_msg_id": mid, "_official_msg_type": "group_silent"}
        d.update(kw)
        return d

    with redirect_stdout(StringIO()):
        panel._store_message(um("图片来了", "MID_X"))
        # 同一 msg_id 后续补充图片（例如附件下载/本地化完成后再次入库）
        panel._store_message(um("图片来了", "MID_X", _attachment_image_urls=["/new.png"],
                                _attachments=[{"content_type": "image/png", "url": "/new.png"}]))
    msgs = panel.get_messages(50, group_openid_filter='GO_A')
    assert len(msgs) == 1, [(m.get('msg_id'), m.get('images')) for m in msgs]
    assert msgs[0]['msg_id'] == 'MID_X', msgs[0]
    assert '/new.png' in (msgs[0].get('images') or []), msgs[0].get('images')
    # 不同 msg_id 仍各自独立，不能互相覆盖
    with redirect_stdout(StringIO()):
        panel._store_message(um("另一条", "MID_Y"))
    got = panel.get_messages(50, group_openid_filter='GO_A')
    ids = [m['msg_id'] for m in got]
    assert ids == ['MID_X', 'MID_Y'] and len(ids) == len(set(ids)), ids
    # 同 msg_id 但不同群 → 不合并（群隔离）
    with redirect_stdout(StringIO()):
        panel._store_message(um("同id别群", "MID_X", _official_group_openid="GO_B"))
    got_b = panel.get_messages(50, group_openid_filter='GO_B')
    assert len(got_b) == 1 and got_b[0]['text'] == '同id别群', got_b
    got_a = panel.get_messages(50, group_openid_filter='GO_A')
    assert len(got_a) == 2, got_a
    print('PASS 同 msg_id 就地更新（附件合并、不重复渲染），不同 msg_id 独立，跨群不误合并')


def main():
    test_get_messages_strict_filter()
    test_http_messages_and_mute_filters()
    test_stored_records_always_have_group_openid()
    test_same_msgid_updates_in_place()
    print('GROUP ISOLATION CHECKS PASSED')


if __name__ == '__main__':
    main()

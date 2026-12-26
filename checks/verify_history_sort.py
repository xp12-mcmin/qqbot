# -*- coding: utf-8 -*-
"""Offline regression for get_messages mixed history_key sorting and log restore."""
import io
import json
import sys
import tempfile
import threading
import time
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import web_panel as panel


def entry(mid, key_marker, *, include=True):
    e = {'time': '12:00:00', 'group_id': '101', 'group_openid': 'OPENID', 'msg_id': mid,
         'text': '消息' + mid, 'nickname': '测试', 'is_bot': False, 'type': 'text',
         'recalled': False, 'images': [], 'local_paths': [], 'files': [], 'forwards': [], 'voices': [], 'videos': []}
    if include:
        e['history_key'] = key_marker
    return e


def reset(msgs):
    with panel._lock:
        panel._msgs[:] = msgs
        panel._bot_order.clear()
    panel._msg_seq[0] = 0
    panel._recalled_ids.clear()
    panel._recalled_meta.clear()


def test_mixed_sort():
    reset([entry('a', 20), entry('b', '10'), entry('c', 'bad-key'), entry('d', None, include=False),
           'not-a-dict', entry('e', 3.9), entry('f', '-5')])
    out = io.StringIO()
    with redirect_stdout(out):
        got = panel.get_messages(100)
    ids = [m['msg_id'] for m in got]
    assert ids == ['c', 'd', 'f', 'e', 'b', 'a'], ids
    assert all(type(m.get('history_key')) is int for m in panel._msgs if isinstance(m, dict))
    assert all(type(m.get('history_key')) is int for m in got)
    assert len(panel._msgs) == 6, 'non-dict bad row should be skipped, good rows kept'
    log = out.getvalue()
    assert 'WARNING' in log and 'history_key' in log and 'not-a-dict' in log or '跳过' in log
    before = out.getvalue()
    with redirect_stdout(out):
        got2 = panel.get_messages(100)
    assert [m['msg_id'] for m in got2] == ids
    assert out.getvalue() == before, 'bad keys should be corrected once, not log on every poll'
    # outer guard: invalid limit must return empty list, not raise out of HTTP handler
    with redirect_stdout(out):
        assert panel.get_messages('bad-limit') == []
    assert 'WARNING get_messages' in out.getvalue()


def test_log_restore():
    original_log = panel.LOG_FILE
    original_msgs = list(panel._msgs)
    _tmp_log = Path(tempfile.gettempdir()) / f'qai_history_sort_test_{time.time_ns()}.log'
    try:
        panel.LOG_FILE = str(_tmp_log)
        line1 = panel._build_bot_log_line('欢迎文本', '101', 'OPENID', '云朵', '', '', '', 'M1', True, False)
        line2 = panel._build_bot_log_line('第二条', '101', 'OPENID', '云朵', '', '', '', 'M2', True, False)
        _tmp_log.write_text(line1 + '\nbroken line\n' + line2 + '\n', encoding='utf-8')
        reset([])
        out = io.StringIO()
        with redirect_stdout(out):
            loaded = panel._load_history_from_log(100)
            got = panel.get_messages(100)
        assert loaded == 2, (loaded, out.getvalue())
        assert [m['msg_id'] for m in got] == ['M1', 'M2'], got
        assert [m['text'] for m in got] == ['欢迎文本', '第二条']
        assert all(type(m['history_key']) is int for m in got)
        assert 'Traceback' not in out.getvalue()
    finally:
        panel.LOG_FILE = original_log
        reset(original_msgs)
        try:
            _tmp_log.unlink(missing_ok=True)
        except OSError:
            pass


def test_append_key_type():
    reset([])
    panel._append_bot_entry(entry('x', '123', include=True))
    assert panel._msgs[-1]['history_key'] == 123 and type(panel._msgs[-1]['history_key']) is int
    reset([])
    out = io.StringIO()
    with redirect_stdout(out):
        panel._append_bot_entry(entry('y', 'invalid', include=True))
    assert panel._msgs[-1]['history_key'] == 0 and type(panel._msgs[-1]['history_key']) is int
    assert 'WARNING' in out.getvalue()


def main():
    test_mixed_sort()
    test_log_restore()
    test_append_key_type()
    print('HISTORY SORT CHECKS PASSED')


if __name__ == '__main__':
    main()

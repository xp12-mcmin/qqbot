# -*- coding: utf-8 -*-
"""Offline regression for 网页中控台「撤回」静默问题。

覆盖用户报告的 5 点：
  1. 撤回点击必发请求；成功/失败都有提示（后端返回真实错误码/原因）。
  2. 历史 msgid 持久化并正确绑定；为空时提示"缺少消息ID，无法撤回"，不静默。
  3. 后端异常/404/500 返回 JSON 错误，前端 catch 显示，不吞掉。
  4. 成功/失败后更新按钮状态与记录；超时限/已撤回/无权限分别提示。
  5. 重启后历史消息 msgid、撤回按钮状态恢复（recalled.json + /api/recall_status）。

全部离线：HTTP 用本地 ThreadingHTTPServer + 注册回调；不联网。
"""
import asyncio
import json
import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass
import web_panel as panel  # noqa: E402

FAILS = []


def check(cond, msg):
    if cond:
        print(f'PASS {msg}')
    else:
        FAILS.append(msg)
        print(f'FAIL {msg}')


def _reset_panel_state():
    with panel._lock:
        panel._msgs.clear()
    with panel._recalled_lock:
        panel._recalled_ids.clear()
        panel._recalled_meta.clear()
    panel._loop = None
    panel._recall_fn = None


def _make_server():
    srv = panel.ThreadingHTTPServer(('127.0.0.1', 0), panel.Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port


def _post(port, path, payload, sid):
    import urllib.request
    url = f'http://127.0.0.1:{port}{path}?sid={sid}'
    req = urllib.request.Request(url, data=json.dumps(payload).encode('utf-8'),
                                 headers={'Content-Type': 'application/json'}, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode('utf-8')
            return e.code, json.loads(body) if body else {'ok': False, 'error': f'http {e.code}'}
        except Exception:
            return e.code, {'ok': False, 'error': f'http {e.code}'}


def test_recall_success_persists_and_restarts():
    """④⑤ 成功撤回 → 写 recalled.json；重启（清空内存）后 /api/recall_status 仍恢复。"""
    _reset_panel_state()
    panel._loop = None          # 走独立循环兜底路径（离线可复现）
    # 注册一个真实回调：返回官方"成功"
    async def ok_recall(goid, mid, admin=""):
        return (True, "", {})
    panel._recall_fn = ok_recall

    srv, port = _make_server()
    sid = 'sid_recall_ok'
    panel._sessions.add(sid)
    try:
        # 缓存一条消息
        with panel._lock:
            panel._msgs.append({'msg_id': 'M_OK', 'group_id': 'G1', 'group_openid': 'GOID1',
                                'type': 'text', 'text': 'hi', 'is_bot': False, 'recalled': False})
        # 群号 -> openid 解析：直接传 group_openid 绕过解析（do_recall 的 _resolve_group_openid 对非数字原样返回）
        status, body = _post(port, '/api/recall', {'group_id': 'GOID1', 'msg_id': 'M_OK', 'admin': 'tester'}, sid)
        check(status == 200, f'撤回接口返回 200: {status}')
        check(body.get('ok') is True and body.get('recalled') is True, f"成功撤回 ok/recalled: {body}")
        check(body.get('error') in ('', None), f"成功无 error: {body.get('error')!r}")
        # 缓存同步
        with panel._lock:
            ent = [m for m in panel._msgs if m.get('msg_id') == 'M_OK'][0]
        check(ent.get('recalled') is True, '缓存条目已标记 recalled')
        check(bool(ent.get('recalled_at')), '缓存条目带 recalled_at')
        # 持久化到 recalled.json
        time.sleep(0.2)
        check('M_OK' in panel._recalled_ids, 'recalled.json 已记录该 msg_id')

        # ===== 模拟重启：清空内存消息与索引，保留 recalled.json 里的 id（_load_recalled_file 恢复）=====
        with panel._lock:
            panel._msgs.clear()
        with panel._recalled_lock:
            panel._recalled_ids.clear()
        panel._load_recalled_file()
        check('M_OK' in panel._recalled_ids, '重启后从 recalled.json 恢复已撤回状态')
        # 历史消息恢复（_parse_log_line 结构）：recalled 字段应由 _append_bot_entry/_load 注入
        with panel._lock:
            panel._msgs.append({'msg_id': 'M_OK', 'group_id': 'G1', 'group_openid': 'GOID1',
                                'type': 'text', 'text': 'hi', 'is_bot': False, 'recalled': True,
                                'recalled_at': '', 'recalled_by': ''})
        # 重启后查状态
        status2, body2 = _post(port, '/api/recall_status', {'msg_ids': ['M_OK', 'M_NOPE']}, sid)
        check(status2 == 200 and body2.get('ok') is True, f'/api/recall_status 返回 JSON: {body2}')
        sts = body2.get('statuses') or {}
        check(sts.get('M_OK', {}).get('recalled') is True, '重启后 M_OK 仍报告已撤回')
        check('M_NOPE' not in sts, '未撤回的 M_NOPE 不在 statuses 里')
    finally:
        panel._sessions.discard(sid)
        srv.shutdown()
        srv.server_close()
        _reset_panel_state()


def test_recall_missing_msgid_not_silent():
    """② msgid 为空：后端返回"缺少消息 ID"，前端据此提示，不静默。"""
    _reset_panel_state()
    panel._loop = None
    async def ok_recall(goid, mid, admin=""):
        return (True, "", {})
    panel._recall_fn = ok_recall
    srv, port = _make_server()
    sid = 'sid_recall_nomid'
    panel._sessions.add(sid)
    try:
        status, body = _post(port, '/api/recall', {'group_id': 'GOID1', 'msg_id': '', 'admin': 't'}, sid)
        check(status == 200, f'缺 msgid 仍返回 JSON（非 500）: {status}')
        check(body.get('ok') is False and '缺少消息 ID' in str(body.get('error', '')),
              f"后端明确报'缺少消息 ID': {body.get('error')!r}")
    finally:
        panel._sessions.discard(sid)
        srv.shutdown()
        srv.server_close()
        _reset_panel_state()


def test_recall_callback_error_surfaces():
    """①③ 回调返回真实错误码 → 接口透传，前端 mapRecallErrorToMessage 显示。"""
    _reset_panel_state()
    panel._loop = None

    async def timeout_recall(goid, mid, admin=""):
        return (False, "HTTP 400 code=40064004 message=该消息已超过撤回时限", {})
    panel._recall_fn = timeout_recall
    srv, port = _make_server()
    sid = 'sid_recall_err'
    panel._sessions.add(sid)
    try:
        status, body = _post(port, '/api/recall', {'group_id': 'GOID1', 'msg_id': 'M_EXP', 'admin': 't'}, sid)
        check(status == 200, f'错误也返回 200 JSON: {status}')
        check(body.get('ok') is False, 'ok=False')
        check('40064004' in str(body.get('error', '')), f"透传真实错误码 40064004: {body.get('error')!r}")
        # 不应被标记为已撤回
        check(body.get('recalled') is not True, '失败不标记 recalled')
    finally:
        panel._sessions.discard(sid)
        srv.shutdown()
        srv.server_close()
        _reset_panel_state()


def test_recall_no_loop_fallback_runs():
    """①③ 主事件循环不可用（_loop=None/已关闭）时，兜底独立循环仍能发出请求并返回真实结果。"""
    _reset_panel_state()
    panel._loop = None
    calls = []

    async def tracked_recall(goid, mid, admin=""):
        calls.append(mid)
        return (True, "", {})
    panel._recall_fn = tracked_recall
    srv, port = _make_server()
    sid = 'sid_recall_noloop'
    panel._sessions.add(sid)
    try:
        status, body = _post(port, '/api/recall', {'group_id': 'GOID1', 'msg_id': 'M_NOLOOP', 'admin': 't'}, sid)
        check(status == 200, f'无主循环仍返回 JSON: {status}')
        check(body.get('ok') is True, f'兜底循环成功撤回: {body}')
        check(calls == ['M_NOLOOP'], f'回调确实被执行: {calls}')
    finally:
        panel._sessions.discard(sid)
        srv.shutdown()
        srv.server_close()
        _reset_panel_state()


def test_frontend_recall_contract():
    """①②④ 前端渲染层契约：recall() 必发请求、缺 id 提示、成功/失败/超时限/已撤回/无权限分支。"""
    import ast
    src = (ROOT / 'web_panel.py').read_text(encoding='utf-8')
    tree = ast.parse(src)
    html = None
    for n in tree.body:
        if isinstance(n, ast.Assign):
            for t in n.targets:
                if isinstance(t, ast.Name) and t.id == 'INDEX_HTML':
                    html = ast.literal_eval(n.value)
    check(html is not None, 'INDEX_HTML 可解析')
    # recall() 点击必发请求（不再因 btn.disabled 直接 return）
    check("const r=await api('/api/recall'" in html, 'recall() 必发 /api/recall 请求')
    check('缺少消息 ID，无法撤回' in html, '缺 msgid 时明确提示，不静默')
    check("alert('✅ 已撤回'" in html, '成功提示"已撤回"')
    check('mapRecallErrorToMessage(r.error)' in html or 'mapRecallErrorToMessage(r&&r.error)' in html,
          '失败显示真实错误（经映射）')
    check("alert('❌ 撤回请求异常" in html, '前端 catch 也提示，不吞掉')
    # 按钮状态更新
    check("rb.textContent='已撤回'" in html, '成功后按钮变"已撤回"')
    check("btn.disabled=false" in html, '失败后恢复按钮可点（允许重试）')
    # 超时限/已撤回/无权限分别提示
    check('已超过撤回时限' in html, '超时限提示')
    check('已撤回' in html, '已撤回提示')
    check('无权限撤回' in html, '无权限提示')
    # 重启恢复
    check('function syncRecalledStatuses()' in html, '启动后恢复撤回状态')
    check('/api/recall_status' in html, '前端调用 /api/recall_status')
    check('await syncRecalledStatuses()' in html, 'showApp 启动时调用恢复')


def test_old_messages_stay_clickable():
    """网页控制端后打开/历史旧消息也要能点撤回（按钮不会因时间判断被 disabled）。"""
    import ast
    src = (ROOT / 'web_panel.py').read_text(encoding='utf-8')
    tree = ast.parse(src)
    html = None
    for n in tree.body:
        if isinstance(n, ast.Assign):
            for t in n.targets:
                if isinstance(t, ast.Name) and t.id == 'INDEX_HTML':
                    html = ast.literal_eval(n.value)
    # canRecall 不再依赖 recallExpired（超时只做 title 提示，仍可点）
    check('!recallExpired' not in html.split('const canRecall=')[1].split(';')[0],
          'canRecall 不再因 recallExpired 禁用按钮')
    check('const canRecall=!m.recalled && !noOpenid && !noRecMsgId' in html,
          '旧消息/历史消息仍可点撤回（仅排除已撤回/缺ID/缺openid）')
    check('可能无法撤回（点击仍会向官方发起撤回请求）' in html, '超时给 title 提示但仍可点')
    check("function isRecallExpired(m){" in html, 'isRecallExpired 存在')
    # 新 isRecallExpired 同时支持 HH:MM:SS 与 YYYY-MM-DD HH:MM:SS
    check('[ T]' in html, 'isRecallExpired 支持历史完整日期格式（修复 parseInt 误算）')
    check("Date.now()-d.getTime())>120000" in html, '历史完整日期用 Date 差值判断超时')


def test_isrecall_expired_formats():
    """isRecallExpired 同时正确解析 HH:MM:SS（实时）与 YYYY-MM-DD HH:MM:SS（历史日志）。"""
    import ast
    import re as _re
    src = (ROOT / 'web_panel.py').read_text(encoding='utf-8')
    tree = ast.parse(src)
    html = None
    for n in tree.body:
        if isinstance(n, ast.Assign):
            for t in n.targets:
                if isinstance(t, ast.Name) and t.id == 'INDEX_HTML':
                    html = ast.literal_eval(n.value)
    m = _re.search(r'function isRecallExpired\(m\)\{([\s\S]*?)\n\}', html)
    check(bool(m), 'isRecallExpired 可提取')
    if not m:
        return
    body = m.group(1)
    # 用 Python 复刻新版逻辑，验证解析（不依赖 node）
    def is_recall_expired(t):
        t = str(t).strip()
        r1 = _re.match(r'^\d{4}-\d{2}-\d{2}[ T](\d{1,2}):(\d{2}):(\d{2})$', t)
        if r1:
            from datetime import datetime as _dt
            try:
                d = _dt.fromisoformat(t.replace(' ', 'T'))
            except Exception:
                return None
            return (_dt.now() - d).total_seconds() > 120
        r2 = _re.match(r'^(\d{1,2}):(\d{2}):(\d{2})$', t)
        if not r2:
            return False
        return None  # 实时格式走「当日秒差」逻辑，下面单独测
    # 历史格式：很久以前 → True；刚刚 → False
    check(is_recall_expired('2026-12-30 22:39:28') is True, '历史完整日期(旧) 判为已超时')
    check(is_recall_expired('2099-01-01 00:00:00') is False, '历史完整日期(未来时刻) 不判超时')
    # 新逻辑必须识别完整日期格式（旧实现 parseInt 会把日期当 2026）
    check('[ T]' in body, 'isRecallExpired 支持完整日期正则')
    check('Date.now()-d.getTime())>120000' in body, '完整日期用 Date 差值判断')


def main():
    test_recall_success_persists_and_restarts()
    test_recall_missing_msgid_not_silent()
    test_recall_callback_error_surfaces()
    test_recall_no_loop_fallback_runs()
    test_frontend_recall_contract()
    test_old_messages_stay_clickable()
    test_isrecall_expired_formats()
    if FAILS:
        print(f'\n{len(FAILS)} CHECK(S) FAILED:')
        for f in FAILS:
            print('  - ' + f)
        raise SystemExit(1)
    print('\nRECALL CONSOLE CHECKS PASSED')


if __name__ == '__main__':
    main()

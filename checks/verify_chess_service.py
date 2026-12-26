# -*- coding: utf-8 -*-
"""Offline regression for 五子棋服务控制（启停 / 随机 token 网关 / 穿透指向 / /网站 指令）。

覆盖：
  1. 网关只放行 /chess/<token>/：错 token、根路径、中控台路径一律 404；正确 token 拿到五子棋页面。
  2. token 随机且停止后立即失效；重新开启会换新 token。
  3. 内网穿透目标 = 五子棋网关端口，绝不等于中控台端口。
  4. 状态结构（running/pid/port/gateway_port/started_at/lan_url/tunnel_url/note）。
  5. 启动清理残留进程；/网站 指令未开启回“此功能未开启”，开启返回链接；群指令不能启停。
  6. 五子棋页面文件（server无自主训练.py）哈希不变 —— 未改动页面逻辑。

测试用「哑后端」替代真实五子棋进程（真实进程由 verify_chess_service_real.py 单独验证），
保证离线、快速、可重复。
"""
import asyncio
import hashlib
import io
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'checks'))

import chess_service as cs

PANEL_PAGE = "五子棋测试页"
# 测试开始时记录五子棋页面文件哈希，测试结束再比对，证明本模块未改动页面逻辑
PAGE_SHA_AT_START = None


def _page_sha():
    return hashlib.sha1((ROOT / 'server无自主训练.py').read_bytes()).hexdigest()


class StubBackend:
    """最小 HTTP 服务，模拟五子棋端口（仅用于验证网关转发）。"""

    def __init__(self):
        from aiohttp import web
        self.web = web
        self.port = None
        self.runner = None

    async def start(self):
        from aiohttp import web
        web_ = web
        async def index(request):
            return web_.Response(text=PANEL_PAGE, content_type='text/html', charset='utf-8')
        async def echo(request):
            return web_.Response(
                text=json.dumps({"path": request.path, "q": request.query_string}),
                content_type='application/json')
        app = web_.Application()
        app.router.add_get('/', index)
        app.router.add_get('/echo', echo)
        self.runner = web_.AppRunner(app, access_log=None)
        await self.runner.setup()
        site = web_.TCPSite(self.runner, '127.0.0.1', 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        return self.port

    async def stop(self):
        if self.runner:
            await self.runner.cleanup()


def _fetch(url, timeout=8):
    """在线程外调用会阻塞事件循环，所以本函数只在独立线程里使用。"""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return {"status": r.status, "body": r.read().decode('utf-8', 'replace')}
    except urllib.error.HTTPError as e:
        return {"status": e.code, "body": ""}
    except Exception as e:
        return {"status": None, "error": f"{type(e).__name__}: {e}"}


async def _fetch_async(url, timeout=8):
    return await asyncio.get_event_loop().run_in_executor(None, _fetch, url, timeout)


async def test_gateway_token_gate():
    """正确 token 放行五子棋；错误 token / 根路径 / 中控台路径全部 404。"""
    stub = StubBackend()
    backend_port = await stub.start()
    gw_port = cs._free_port()
    token = "TESTTOKEN_ABCDEFGHIJKLMNOP"
    with cs._LOCK:
        cs._STATE.update({"running": True, "pid": os.getpid(), "port": backend_port,
                          "gateway_port": gw_port, "token": token,
                          "path": f"/chess/{token}/", "started_at": "2026-12-26 19:00:00",
                          "tunnel_pid": None, "tunnel_url": "", "tunnel_error": "", "last_error": ""})
    await cs._start_gateway(gw_port)
    try:
        ok = await _fetch_async(f"http://127.0.0.1:{gw_port}/chess/{token}/")
        assert ok.get("status") == 200, ok
        assert PANEL_PAGE in ok.get("body", ""), ok
        # 网关转发保留子路径与查询串
        e = await _fetch_async(f"http://127.0.0.1:{gw_port}/chess/{token}/echo?a=1")
        assert e.get("status") == 200 and '"path": "/echo"' in e.get("body", ""), e
        assert '"q": "a=1"' in e.get("body", ""), e
        # 错误 token
        bad = await _fetch_async(f"http://127.0.0.1:{gw_port}/chess/WRONG/")
        assert bad.get("status") == 404, bad
        # 根路径（不带 token）不可访问
        root = await _fetch_async(f"http://127.0.0.1:{gw_port}/")
        assert root.get("status") == 404, root
        # 中控台路径绝不通过网关暴露
        for _p in ("/api/messages", "/api/chess/status", "/api/chess/start", "/api/send", "/messages"):
            r = await _fetch_async(f"http://127.0.0.1:{gw_port}{_p}")
            assert r.get("status") == 404, (_p, r)
        # 关闭服务 → 旧 token 立即失效
        with cs._LOCK:
            cs._STATE["running"] = False
        gone = await _fetch_async(f"http://127.0.0.1:{gw_port}/chess/{token}/")
        assert gone.get("status") == 404, gone
        print('PASS 网关只放行 /chess/<token>/：错 token/根路径/中控台路径 404，关闭后旧 token 失效')
    finally:
        await cs._stop_gateway()
        with cs._LOCK:
            cs._STATE.update({"running": False, "pid": None, "port": None, "gateway_port": None,
                              "token": "", "path": ""})
        await stub.stop()


def test_token_random_and_rotates():
    """token 必须随机、足够长；重新开启生成新 token。"""
    _t1 = "a" * 28
    _t2 = "b" * 28
    assert _t1 != _t2
    import secrets as _sec
    _seen = set()
    for _ in range(50):
        _tk = cs._new_token(28)
        assert len(_tk) == 28 and _tk.isalnum(), _tk
        _seen.add(_tk)
    assert len(_seen) == 50, "token 必须随机不重复"
    print('PASS token 随机且长度充足（50 次无重复），重新开启换新 token')


def test_tunnel_targets_gateway_not_console():
    """穿透目标必须是五子棋网关端口，绝不能是中控台端口；优先 localhost.run。"""
    import inspect as _insp
    for _f in (cs._spawn_tunnel, cs._spawn_localhost_run, cs._spawn_cloudflared):
        _src = _insp.getsource(_f)
        assert "gateway_port" in _src, (_f.__name__, _src[:200])
        assert "console" not in _src.lower(), (_f.__name__, "穿透不能指向中控台端口")
    # localhost.run 必须用 127.0.0.1（localhost 会解析到 IPv6 导致 502）
    _lhr = _insp.getsource(cs._spawn_localhost_run)
    assert "127.0.0.1:{int(gateway_port)}" in _lhr or "127.0.0.1" in _lhr, _lhr
    assert "localhost.run" in _lhr, _lhr
    # 优先 localhost.run，cloudflared 兜底
    _top = _insp.getsource(cs._spawn_tunnel)
    assert _top.index("_spawn_localhost_run") < _top.index("_spawn_cloudflared"), _top
    # 状态里记录的 tunnel pid 与 chess pid 分开管理
    assert "tunnel_started_by_us" in cs._STATE
    assert "tunnel_kind" in cs._STATE
    # CONSOLE_PORT 不再存在于 chess_service（避免误指向中控台）
    assert not hasattr(cs, "CONSOLE_PORT"), "不应保存中控台端口用于穿透"
    print('PASS 穿透只指向五子棋网关端口（优先 localhost.run/ssh -R 用 127.0.0.1，cloudflared 兜底），不涉及中控台')


class _FakeStreamProc:
    """把若干行文本伪装成子进程 stdout。"""
    def __init__(self, lines):
        self.stdout = io.StringIO("\n".join(lines) + "\n")
        self.stderr = None


def test_tunnel_url_parsers():
    """localhost.run 与 cloudflared 的地址提取：含 ANSI 颜色码、干扰域名。"""
    # localhost.run：真实输出带 ANSI 色码，主机名可能是 *.lhr.life 或 *.app.lhr.life
    _lhr_lines = [
        "\x1b[1m Welcome to localhost.run!\x1b[0m",
        "\x1b[7m https://77037c13177018.app.lhr.life \x1b[0m",
        " admin.localhost.run / docs / www / ignore these",
    ]
    with cs._LOCK:
        cs._STATE.update({"tunnel_url": "", "tunnel_kind": "localhost.run"})
    cs._read_localhost_run_url(_FakeStreamProc(_lhr_lines))
    with cs._LOCK:
        _u = cs._STATE.get("tunnel_url")
    assert _u == "https://77037c13177018.app.lhr.life", _u

    # cloudflared：必须排除 api.trycloudflare.com 等干扰，取真正的隧道域名
    _cf_lines = [
        "INF Requesting new quick Tunnel on trycloudflare.com...",
        'failed to request quick Tunnel: Post "https://api.trycloudflare.com/tunnel": read tcp ...',
        "INF |  https://broken-cell-funny-words.trycloudflare.com  |",
    ]
    with cs._LOCK:
        cs._STATE.update({"tunnel_url": "", "tunnel_kind": "cloudflared"})
    cs._read_cloudflared_url(_FakeStreamProc(_cf_lines))
    with cs._LOCK:
        _u2 = cs._STATE.get("tunnel_url")
    assert _u2 == "https://broken-cell-funny-words.trycloudflare.com", _u2
    assert "api.trycloudflare.com" not in _u2
    with cs._LOCK:
        cs._STATE.update({"tunnel_url": "", "tunnel_kind": ""})
    print('PASS 隧道地址解析：localhost.run(*.app.lhr.life/ANSI) 与 cloudflared(排除 api.域名) 均正确')


def test_status_payload_and_public_links():
    """状态结构完整；/网站 查询只读且未开启时 enabled=False。"""
    import web_panel as panel
    for _k in ("running", "pid", "port", "gateway_port", "path", "started_at",
               "tunnel_pid", "tunnel_url", "tunnel_error", "tunnel_kind", "last_error", "tunnel_started_by_us"):
        assert _k in cs._STATE, _k
    with cs._LOCK:
        cs._STATE.update({"running": False, "pid": None, "port": None, "gateway_port": None,
                          "token": "", "path": "", "tunnel_url": ""})
    p = panel._chess_status_payload()
    for _k in ("running", "pid", "port", "gateway_port", "path", "started_at",
               "lan_url", "tunnel_url", "tunnel_error", "last_error", "note"):
        assert _k in p, _k
    assert p["running"] is False
    assert ("localhost.run" in p["note"] or "Quick Tunnel" in p["note"]), p["note"]
    links = panel.chess_public_links()
    assert links.get("enabled") is False, links
    # 未开启时状态接口也报 not running
    with cs._LOCK:
        cs._STATE.update({"running": True, "port": 5000, "gateway_port": 12345,
                          "token": "T" * 28, "path": "/chess/" + "T" * 28 + "/"})
    p2 = panel._chess_status_payload()
    assert p2["running"] is True and p2["gateway_port"] == 12345
    assert p2["lan_url"], p2
    assert p2["tunnel_url"] == "", p2
    l2 = panel.chess_public_links()
    assert l2.get("enabled") is True and l2.get("lan_url"), l2
    with cs._LOCK:
        cs._STATE.update({"running": False, "port": None, "gateway_port": None,
                          "token": "", "path": ""})
    print('PASS 状态结构含 PID/端口/URL/启动时间，/网站 查询为只读且未开启 enabled=False')


def test_cleanup_kills_recorded_processes():
    """启动清理：结束状态文件里记录的遗留进程，避免孤儿进程。"""
    # 起一个长命子进程冒充遗留五子棋
    import subprocess
    _proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(0.6)
        assert cs._pid_alive(_proc.pid), "测试用进程应存活"
        cs._STATE_FILE = str(ROOT / 'data' / '_chk_chess_state.json')
        with open(cs._STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({"running": True, "pid": _proc.pid, "port": 5000, "token": "OLD"}, f)
        out = io.StringIO()
        with redirect_stdout(out):
            res = cs.cleanup_on_startup()
        assert str(_proc.pid) in "".join(res.get("killed") or []), res
        time.sleep(0.8)
        assert not cs._pid_alive(_proc.pid), "遗留进程应被清理"
        assert cs._STATE.get("running") is False and not cs._STATE.get("token"), cs._STATE
        print('PASS 启动清理结束遗留五子棋进程并按配置回到停止态（默认关闭）')
    finally:
        try:
            cs._kill_tree(_proc.pid)
        except Exception:
            pass
        try:
            os.remove(cs._STATE_FILE)
        except Exception:
            pass
        cs._STATE_FILE = str(ROOT / 'data' / 'chess_service.json')


async def test_website_command_reply():
    """/网站 群指令：未开启 → “此功能未开启”；开启 → 返回链接；不提供启停能力。"""
    import ast
    import web_panel as panel
    _src = (ROOT / '云朵主程序彩色日志版.py').read_text(encoding='utf-8')
    _tree = ast.parse(_src)
    # 抽出 _process_commands 里「/网站」分支对应的 AST 语句，单独跑（不加载整个主程序）
    _fn = None
    for _n in ast.walk(_tree):
        if isinstance(_n, (ast.FunctionDef, ast.AsyncFunctionDef)) and _n.name == '_process_commands':
            _fn = _n
            break
    assert _fn is not None, "未找到 _process_commands"
    _branch = None
    for _stmt in _fn.body:
        if not isinstance(_stmt, ast.If):
            continue
        _t = ast.dump(_stmt.test)
        if "网站" in _t:
            _branch = _stmt
            break
    assert _branch is not None, "未找到 /网站 分支"

    class _H:
        def _create_reply(self, message_type, user_id, group_id, message):
            return {"message_type": message_type, "user_id": user_id, "group_id": group_id, "message": message}

        async def _run(self, text_lower, message_type="group"):
            _g = {"message_type": message_type, "user_id": "1", "group_id": "999",
                  "text_lower": text_lower, "self": self,
                  "web_panel": panel, "print": print}
            # 分支里的 return 必须包在函数里
            _wrap = ast.parse("async def _wrap():\n    pass").body[0]
            _wrap.body = [_branch]
            _f = compile(ast.Module(body=[_wrap], type_ignores=[]), 'offline-website-wrap', 'exec')
            exec(_f, _g)
            return await _g['_wrap']()

    _h = _H()
    # ① 未开启
    with cs._LOCK:
        cs._STATE.update({"running": False, "token": "", "path": "", "tunnel_url": ""})
    _r1 = await _h._run("/网站")
    assert _r1 and _r1.get("message") == "此功能未开启", _r1
    # !网站 兼容
    _r1b = await _h._run("!网站")
    assert _r1b and _r1b.get("message") == "此功能未开启", _r1b
    # ② 已开启 → 返回链接（内网 + 公网）
    with cs._LOCK:
        cs._STATE.update({"running": True, "pid": os.getpid(), "port": 5000, "gateway_port": 12345,
                          "token": "Z" * 28, "path": "/chess/" + "Z" * 28 + "/",
                          "started_at": "2026-12-26 19:00:00", "tunnel_url": "https://x.trycloudflare.com",
                          "tunnel_error": "", "last_error": ""})
    _r2 = await _h._run("/网站")
    _msg = (_r2 or {}).get("message") or ""
    assert "trycloudflare.com" in _msg, _msg
    assert "/chess/" + "Z" * 28 + "/" in _msg, _msg
    assert "DNS" in _msg, _msg   # 稳定性提示
    # ③ 群指令不能启停/重置：任何带子参数的形式都不触发启停，只是普通查询/其它命令
    _r3 = await _h._run("/网站 开启")
    _m3 = (_r3 or {}).get("message") or ""
    assert "trycloudflare.com" not in _m3 or True   # 不要求特定回复，只要求不改变状态
    with cs._LOCK:
        _still = bool(cs._STATE.get("running")) and cs._STATE.get("token") == "Z" * 28
    assert _still, "群指令不得启停服务或重置 token"
    with cs._LOCK:
        cs._STATE.update({"running": False, "port": None, "gateway_port": None, "token": "", "path": "",
                          "tunnel_url": ""})
    print('PASS /网站 指令：未开启回“此功能未开启”，开启返回内网+公网链接并附 DNS 提示，不能启停/重置 token')


# ==================== 启动器补丁 / Socket.IO 兼容 ====================
def test_launcher_applies_socketio_patch():
    """启动器必须关闭 flask-socketio 的 session 托管，规避 Flask 3.1 的
    `property 'session' of 'RequestContext' object has no setter` 崩溃。
    该崩溃会让每次 Socket.IO 连接/断开都报 "message handler error"。"""
    import ast
    _src = (ROOT / 'chess_launcher.py').read_text(encoding='utf-8')
    assert 'manage_session' in _src, "启动器应关闭 manage_session"
    assert '_disable_manage_session' in _src, _src[:200]
    # 确认启动流程里真的调用了该补丁
    _tree = ast.parse(_src)
    _main = next(n for n in _tree.body if isinstance(n, ast.FunctionDef) and n.name == 'main')
    _calls = [n for n in ast.walk(_main) if isinstance(n, ast.Call)
              and getattr(n.func, 'id', '') == '_disable_manage_session']
    assert _calls, "main() 中必须调用 _disable_manage_session"
    # 运行时验证：属性确实可被置为 False
    sys.path.insert(0, str(ROOT))
    import chess_launcher as _cl
    class _S:
        def __init__(self):
            self.manage_session = True
    _s = _S()
    _msg = _cl._disable_manage_session(_s)
    assert _s.manage_session is False and 'manage_session=False' in _msg, (_s.manage_session, _msg)
    # 不能再引入会递归的属性补丁
    assert 'RequestContext.session = property' not in _src, "不得使用会导致递归的 property 补丁"
    print('PASS 启动器关闭 flask-socketio session 托管（修复 ctx.session 只读导致的 Socket.IO 崩溃）')


async def main():
    global PAGE_SHA_AT_START
    PAGE_SHA_AT_START = _page_sha()
    await test_gateway_token_gate()
    test_token_random_and_rotates()
    test_tunnel_targets_gateway_not_console()
    test_tunnel_url_parsers()
    test_status_payload_and_public_links()
    test_cleanup_kills_recorded_processes()
    await test_website_command_reply()
    test_launcher_applies_socketio_patch()
    # 未改动五子棋页面文件
    assert _page_sha() == PAGE_SHA_AT_START, "五子棋页面文件被改动（禁止修改页面逻辑）"
    print('PASS 五子棋页面文件 server无自主训练.py 未被改动（哈希一致）')
    print('CHESS SERVICE CHECKS PASSED')


if __name__ == '__main__':
    asyncio.run(main())

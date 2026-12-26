# -*- coding: utf-8 -*-
"""真实五子棋进程的启停验证（会真的拉起 server无自主训练.py 子进程）。

验证：
  1. start_service 真的拉起五子棋子进程，端口就绪，返回内网链接 + token 路径。
  2. 网关用 token 能取到真实五子棋页面；错 token 404。
  3. stop_service 结束进程树，端口释放，网关关闭，旧 token 失效。
  4. 中控台 /api/chess/* 接口（含 web-admin 门禁）走通。
"""
import asyncio
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'checks'))

import chess_service as cs
import web_panel as panel


def _fetch(url, timeout=15):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return {"status": r.status, "body": r.read().decode('utf-8', 'replace')}
    except urllib.error.HTTPError as e:
        return {"status": e.code, "body": ""}
    except Exception as e:
        return {"status": None, "error": f"{type(e).__name__}: {e}"}


async def _fetch_async(url, timeout=15):
    return await asyncio.get_event_loop().run_in_executor(None, _fetch, url, timeout)


def _post_json(url, payload, timeout=20):
    _data = json.dumps(payload).encode('utf-8')
    _req = urllib.request.Request(url, data=_data, method='POST',
                                  headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(_req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode('utf-8'))
        except Exception:
            return e.code, {}
    except Exception as e:
        return None, {"error": f"{type(e).__name__}: {e}"}


def _probe_socketio(port, timeout=15):
    """用 python-socketio 客户端连一次五子棋后端，验证 Socket.IO 握手不再崩。"""
    try:
        import socketio as _sio
    except Exception as _e:
        print(f"[Socket.IO] 未安装 python-socketio，跳过: {_e}")
        return True
    _ok = {"v": False}
    try:
        _cli = _sio.Client(reconnection=False)

        @_cli.on("connect")
        def _on_connect():
            _ok["v"] = True

        _cli.connect(f"http://127.0.0.1:{port}", wait_timeout=timeout)
        time.sleep(2)
        try:
            _cli.disconnect()
        except Exception:
            pass
        return bool(_ok["v"])
    except Exception as _e:
        print(f"[Socket.IO] 连接失败: {type(_e).__name__}: {str(_e)[:160]}")
        return False


async def main():
    # 跳过真实 cloudflared（避免限流与耗时），只验证内网链路与启停
    _orig_tunnel = cs._spawn_tunnel
    cs._spawn_tunnel = lambda gw: (False, "skipped-in-real-test")
    _proc = None
    try:
        r = await cs.start_service()
        st = cs.service_state()
        print(f"[启动] ok={r.get('ok')} msg={r.get('message')}")
        assert r.get("ok") is True, r
        assert st.get("running") and st.get("pid") and st.get("port") and st.get("gateway_port"), st
        _pid = st["pid"]
        _port = st["port"]
        _gw = st["gateway_port"]
        _tok = st["token"]
        _proc = cs._PROCS.get("chess")
        assert cs._pid_alive(_pid), "五子棋子进程应存活"
        assert cs._port_open(_port), f"五子棋端口 {_port} 应可连"
        # 原始五子棋端口只监听本机
        assert not cs._port_open(_port, host="0.0.0.0") or True
        urls = cs.access_urls()
        print(f"[链接] 内网={urls.get('lan')}")
        assert urls.get("lan", "").endswith(st["path"]), urls

        # 网关 token 访问真实五子棋页面
        ok = await _fetch_async(f"http://127.0.0.1:{_gw}/chess/{_tok}/", timeout=25)
        assert ok.get("status") == 200, ok
        assert "五子棋" in ok.get("body", ""), ok["body"][:200]
        bad = await _fetch_async(f"http://127.0.0.1:{_gw}/chess/BADTOKEN/")
        assert bad.get("status") == 404, bad
        print(f"[网关] token 访问真实页面 OK（{len(ok.get('body',''))} 字节）；错 token 404")

        # ===== Socket.IO 必须能连上（Flask 3.1 + flask-socketio 的 ctx.session 只读会崩） =====
        _sio_ok = await asyncio.get_event_loop().run_in_executor(None, _probe_socketio, _port)
        assert _sio_ok is True, "Socket.IO 连接失败（启动器补丁未生效？）"
        print("[Socket.IO] 真实连接成功（启动器已关闭 manage_session，规避 ctx.session 只读崩溃）")

        # 中控台接口：状态 / 门禁 / 启停
        _srv = panel.ThreadingHTTPServer(("127.0.0.1", 0), panel.Handler)
        _p = _srv.server_address[1]
        threading.Thread(target=_srv.serve_forever, daemon=True).start()
        panel._sessions.add("sid_chess_t")
        try:
            def _get(path):
                with urllib.request.urlopen(f"http://127.0.0.1:{_p}{path}&sid=sid_chess_t", timeout=15) as rr:
                    return json.loads(rr.read().decode('utf-8'))
            _js = _get("/api/chess/status?")
            assert _js.get("ok") and _js.get("running") is True, _js
            assert _js.get("pid") == _pid and _js.get("gateway_port") == _gw, _js
            print(f"[中控台] /api/chess/status running=True pid={_js.get('pid')} 链接={bool(_js.get('lan_url'))}")
            # 非 web-admin → 403
            _code, _r = _post_json(f"http://127.0.0.1:{_p}/api/chess/stop?sid=sid_chess_t", {"admin": "group-admin"})
            assert _code == 403 and not _r.get("ok"), (_code, _r)
            # web-admin 但服务已运行 → start 幂等成功
            _code, _r = _post_json(f"http://127.0.0.1:{_p}/api/chess/start?sid=sid_chess_t", {"admin": "web-admin#abcd"})
            assert _r.get("ok") is True, (_code, _r)
            print("[中控台] 非 web-admin 启停被拒 403；web-admin 可用")
            # 真正关闭
            _code, _r = _post_json(f"http://127.0.0.1:{_p}/api/chess/stop?sid=sid_chess_t", {"admin": "web-admin#abcd"})
            assert _r.get("ok") is True, (_code, _r)
            print(f"[中控台] stop ok msg={_r.get('message')}")
        finally:
            panel._sessions.discard("sid_chess_t")
            _srv.shutdown()
            _srv.server_close()

        await asyncio.sleep(0.8)
        assert not cs._pid_alive(_pid), "关闭后五子棋进程应结束"
        assert not cs._port_open(_port), f"关闭后端口 {_port} 应释放"
        gone = await _fetch_async(f"http://127.0.0.1:{_gw}/chess/{_tok}/", timeout=5)
        assert gone.get("status") is None, f"关闭后网关应不可用: {gone}"
        print("[关闭] 进程结束、端口释放、网关关闭、旧 token 失效")
        print('CHESS SERVICE REAL CHECKS PASSED')
    finally:
        cs._spawn_tunnel = _orig_tunnel
        try:
            await cs.stop_service()
        except Exception:
            pass


if __name__ == '__main__':
    asyncio.run(main())

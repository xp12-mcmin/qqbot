# -*- coding: utf-8 -*-
"""五子棋服务控制（启停 / 随机访问 token / Cloudflare Quick Tunnel / 状态查询）。

架构（关键点：**内网穿透只指向五子棋网关端口，绝不指向中控台端口**）：

    浏览器 ──► 五子棋网关(0.0.0.0:GATEWAY_PORT)  ──► 五子棋后端(127.0.0.1:CHESS_PORT)
                    │  只路由 /chess/<token>/...
                    └── cloudflared tunnel --url http://localhost:GATEWAY_PORT

  · 五子棋后端由 chess_launcher.py 子进程拉起，只监听 127.0.0.1，页面逻辑零改动。
  · 网关校验随机 token；token 不匹配 / 服务已关闭 → 404。
  · 中控台端口从不作为隧道目标，也不被代理。
  · 全异步：子进程启停放线程池；HTTP/WS 代理用 aiohttp，不阻塞主程序消息收发。
  · 状态写 data/chess_service.json；机器人启动时清理遗留进程/穿透。
"""
import asyncio
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time

_BASE = os.path.dirname(os.path.abspath(__file__))
_STATE_FILE = os.path.join(_BASE, "data", "chess_service.json")
_LAUNCHER = os.path.join(_BASE, "chess_launcher.py")

_LOCK = threading.RLock()
_STATE = {
    "running": False,
    "pid": None,
    "port": None,
    "gateway_port": None,
    "token": "",
    "path": "",
    "started_at": "",
    "tunnel_pid": None,
    "tunnel_url": "",
    "tunnel_started_by_us": False,
    "tunnel_error": "",
    "tunnel_kind": "",
    "last_error": "",
    "logs": [],
}
_PROCS = {"chess": None, "tunnel": None}

_HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade",
}


def _log(msg: str):
    try:
        print(f"[五子棋服务] {msg}")
    except Exception:
        pass
    with _LOCK:
        _STATE.setdefault("logs", []).append(f"{time.strftime('%H:%M:%S')} {msg}")
        _STATE["logs"] = _STATE["logs"][-60:]


def _new_token(n: int = 28) -> str:
    """生成定长随机 URL-safe token（去掉 -/_ 后按需补足，保证长度=n 且只含字母数字）。"""
    _buf = ""
    _alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    while len(_buf) < n:
        _buf += "".join(c for c in secrets.token_urlsafe(32) if c in _alphabet)
    return _buf[:n]


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


def _port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.6) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except Exception:
        return False


def _save_state():
    try:
        with _LOCK:
            _data = {k: v for k, v in _STATE.items() if k != "logs"}
        os.makedirs(os.path.dirname(_STATE_FILE), exist_ok=True)
        with open(_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(_data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        _log(f"⚠️ 状态写入失败: {e}")


def _load_state() -> dict:
    try:
        if os.path.exists(_STATE_FILE):
            with open(_STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f) or {}
    except Exception:
        pass
    return {}


def _pid_alive(pid) -> bool:
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        # 优先 ctypes：tasklist 在受限环境可能被拒绝
        try:
            import ctypes
            from ctypes import wintypes
            _k = ctypes.windll.kernel32
            _h = _k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if _h:
                try:
                    _code = wintypes.DWORD()
                    if _k.GetExitCodeProcess(_h, ctypes.byref(_code)):
                        return _code.value == 259  # STILL_ACTIVE
                    return True
                finally:
                    _k.CloseHandle(_h)
            return False
        except Exception:
            pass
    try:
        if os.name == "nt":
            _out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                                  capture_output=True, text=True, timeout=5)
            return str(pid) in (_out.stdout or "")
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _kill_tree(pid) -> bool:
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0:
        return False
    _ok = False
    # ① 优先 ctypes TerminateProcess（taskkill 在受限环境可能被拒绝）
    if os.name == "nt":
        try:
            _ok = _terminate_pid_ctypes(pid) or _ok
        except Exception:
            pass
    try:
        if os.name == "nt":
            _r = subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                                capture_output=True, text=True, timeout=15)
            _ok = _ok or (_r.returncode == 0)
        else:
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except Exception:
                os.kill(pid, signal.SIGKILL)
            _ok = True
    except Exception as e:
        _log(f"⚠️ 结束进程 {pid} 失败: {e}")
    return _ok


def _terminate_pid_ctypes(pid: int) -> bool:
    """用 Win32 TerminateProcess 结束进程（含兜底；不依赖 taskkill 权限）。"""
    try:
        import ctypes
        _k = ctypes.windll.kernel32
        PROCESS_TERMINATE = 0x0001
        _h = _k.OpenProcess(PROCESS_TERMINATE, False, int(pid))
        if not _h:
            return False
        try:
            return bool(_k.TerminateProcess(_h, 1))
        finally:
            _k.CloseHandle(_h)
    except Exception:
        return False


def _kill_launcher_leftovers() -> int:
    """兜底：结束命令行里带 chess_launcher.py 的遗留进程。"""
    killed = 0
    if os.name != "nt":
        return 0
    try:
        _out = subprocess.run(["wmic", "process", "get", "ProcessId,CommandLine", "/FORMAT:csv"],
                              capture_output=True, text=True, timeout=20)
        for _line in (_out.stdout or "").splitlines():
            if "chess_launcher.py" not in _line:
                continue
            _m = re.findall(r",(\d+)\s*$", _line.strip())
            if _m:
                _kill_tree(_m[-1])
                killed += 1
    except Exception:
        pass
    return killed


def _read_tunnel_url(proc):
    """读取隧道输出，按当前 tunnel_kind 提取公网地址（cloudflared 或 localhost.run）。"""
    with _LOCK:
        _kind = _STATE.get("tunnel_kind") or "cloudflared"
    if _kind == "localhost.run":
        _read_localhost_run_url(proc)
        return
    _read_cloudflared_url(proc)


def _read_localhost_run_url(proc):
    """从 `ssh -R ... nokey@localhost.run` 输出里取 https://*.lhr.life（可能带 .app.）。
    输出含 ANSI 颜色码，先剥掉再匹配；忽略官网/管理域名。"""
    _pat = re.compile(r"https://([a-z0-9][a-z0-9-]*)\.(?:app\.)?lhr\.life", re.IGNORECASE)
    _deny = {"admin", "localhost", "www", "docs", "blog"}
    try:
        _stream = proc.stdout or proc.stderr
        if _stream is None:
            return
        for _line in iter(_stream.readline, ""):
            _s = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", _line or "")
            for _m in _pat.finditer(_s):
                _host = _m.group(1).lower()
                if _host in _deny:
                    continue
                _url = _m.group(0)
                with _LOCK:
                    if not _STATE.get("tunnel_url"):
                        _STATE["tunnel_url"] = _url
                        _log(f"🌐 localhost.run 地址: {_url}")
                        _save_state()
                return
    except Exception:
        pass


def _read_cloudflared_url(proc):
    """从 cloudflared 输出里取真正的 Quick Tunnel 地址。
    注意排除 API/官网域名（api.trycloudflare.com、www.trycloudflare.com 等），
    只接受真正的临时隧道主机名（形如 https://xxx-yyy-zzz.trycloudflare.com）。"""
    _pat = re.compile(r"https://([a-z0-9][a-z0-9-]{2,})\.trycloudflare\.com", re.IGNORECASE)
    _deny = {"api", "www", "update", "cloudflare", "dash", "one", "developers", "blog"}
    try:
        _stream = proc.stdout or proc.stderr
        if _stream is None:
            return
        for _line in iter(_stream.readline, ""):
            _s = _line or ""
            # 只跳过 API/官网类行；真正隧道 URL 也可能与 "Requesting" 同行之前出现，所以不整行跳过
            for _m in _pat.finditer(_s):
                _host = _m.group(1).lower()
                if _host in _deny:
                    continue
                _url = "https://" + _host + ".trycloudflare.com"
                with _LOCK:
                    if not _STATE.get("tunnel_url"):
                        _STATE["tunnel_url"] = _url
                        _log(f"🌐 Quick Tunnel 地址: {_url}")
                        _save_state()
                return
    except Exception:
        pass


# ==================== 公网入口检查 ====================
_PUBLIC_PROBE = {"running": False, "reason": "", "retry_after": 0.0}
_EXPLICIT_PROXY = (os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or "") if os.environ.get("QAI_CHESS_USE_PROXY") == "1" else ""


def _probe_public_game(mode, origin, path, tunnel_kind="cloudflared", expected_path=None, max_time=15):
    """核对源站，并由隧道再验证传输；失败只记录状态，不伪装成登录成功。"""
    import aiohttp
    import json

    async def _probe():
        timeout = aiohttp.ClientTimeout(total=max_time, connect=6, sock_read=4)
        async with aiohttp.ClientSession(trust_env=False, timeout=timeout) as session:
            if mode == "hosted":
                # 某些免费边缘会阻止裸升级，但正常页面发起的浏览器升级可能仍可用，不能据此下发失效地址。
                from urllib.parse import urlsplit, urlunsplit
                parts = urlsplit(origin)
                probe = urlunsplit(("wss", parts.netloc, path + "socket.io/", "EIO=4&transport=websocket", "")) + _new_token(12)
                headers = {"Origin": parts.scheme + "://" + parts.netloc}
                async with session.ws_connect(probe, headers=headers, heartbeat=None,
                                              timeout=aiohttp.ClientWSTimeout(ws_receive=8)) as ws:
                    return (await ws.receive(timeout=8)).data
            async with session.get(origin + path + "?check=" + _new_token(12)) as resp:
                body = await resp.text(errors="replace")
                if resp.status != 200 or '/socket.io/' not in body or 'EIO=4' not in body:
                    return f"网页返回 HTTP {resp.status}"
                html_session = resp.url.raw_path.split("?")[0].rsplit("/chess/", 1)[-1]
                if expected_path and html_session != expected_path:
                    return "隧道未转发当前游戏路径"
            if mode == "ws":
                return ""
            headers = ({"Origin": origin} if origin == f"http://127.0.0.1:{origin.rsplit(':', 1)[-1]}"
                       else {"Origin": origin, "Referer": origin + path})
            async with session.post(origin + path + "socket.io/?EIO=4&transport=polling", headers=headers) as resp:
                text = await resp.text(errors="replace")
                if resp.status != 200 or not text.startswith('0{'):
                    return f"握手返回 HTTP {resp.status}"
                sid = json.loads(text[1:])["sid"]
            probe = origin + path + "socket.io/?EIO=4&transport=polling&sid=" + sid
            try:
                async with session.post(probe, data='40', headers=headers) as resp:
                    if resp.status != 200 or (await resp.text()).strip() != 'ok':
                        return f"会话响应 HTTP {resp.status}"
            finally:
                try:
                    async with session.post(probe, data='1') as resp:
                        await resp.read()
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    pass
        return ""

    try:
        return asyncio.run(_probe())
    except Exception as e:
        return type(e).__name__


def _verify_public_access(gateway_port, expected_origin):
    """等待新入口可达；过期或被替换的检查不得发布旧链接。"""
    path = current_path()
    key = path.split("/")[2] if path.startswith("/chess/") else ""
    expected_path = path[len("/chess/"):].split("/", 1)[1] if key else ""
    if not key:
        _PUBLIC_PROBE["retry_after"] = 0
        return None, "五子棋访问路径不存在"
    origin = f"http://127.0.0.1:{int(gateway_port)}"
    with _LOCK:
        tunnel_kind = _STATE.get("tunnel_kind") or "cloudflared"
    first_mode = "hosted" if tunnel_kind == "cloudflared" else "handshake"
    reason = _probe_public_game("ws", origin, path, expected_path=expected_path)
    if reason:
        return None, f"公网入口检查未通过（{reason}）"
    reason = _probe_public_game(first_mode, origin, path)
    await_until = time.monotonic() + 35
    while time.monotonic() < await_until and token_valid(key):
        with _LOCK:
            current = _STATE.get("tunnel_url") or ""
            if _STATE.get("tunnel_error") or not current:
                _PUBLIC_PROBE["retry_after"] = time.monotonic() + 6
                return None, "隧道暂时不可用"
            origin_host = current
        reason = _probe_public_game("handshake", origin, path, expected_path=expected_path)
        if not reason:
            with _LOCK:
                if origin_host == _STATE.get("tunnel_url") and token_valid(key):
                    _STATE.update(tunnel_error="")
                    _save_state()
                    _log("✅ 公网入口已连通，静态页面与握手探测通过")
                    return current, ""
        time.sleep(0.9)
    _PUBLIC_PROBE["retry_after"] = time.monotonic() + 12
    return None, f"公网入口暂不可用（{reason or '握手超时'}）"


# ==================== 状态 / 链接 ====================

def service_state() -> dict:
    with _LOCK:
        _s = dict(_STATE)
    _s["logs"] = list(_s.get("logs") or [])
    if _s.get("running") and _s.get("pid") and not _pid_alive(_s["pid"]):
        _s["running"] = False
        _s["last_error"] = _s.get("last_error") or "五子棋进程已退出"
    _s.setdefault("quoted_note", "")
    return _s


def _local_ips():
    _ips = []
    try:
        _s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            _s.connect(("8.8.8.8", 80))
            _ip = _s.getsockname()[0]
            if _ip and not _ip.startswith("127."):
                _ips.append(_ip)
        finally:
            _s.close()
    except Exception:
        pass
    return _ips


def access_urls() -> dict:
    """当前访问链接：内网（网关端口 + token 路径）与 Quick Tunnel（若有）。"""
    with _LOCK:
        _gw = _STATE.get("gateway_port")
        _path = _STATE.get("path") or ""
        _running = bool(_STATE.get("running"))
        _tun = _STATE.get("tunnel_url") or ""
    _out = {"lan": "", "tunnel": "", "path": _path, "gateway_port": _gw, "running": _running}
    if not _running or not _path or not _gw:
        return _out
    for _ip in _local_ips():
        _out["lan"] = f"http://{_ip}:{_gw}{_path}"
        break
    if not _out["lan"]:
        _out["lan"] = f"http://127.0.0.1:{_gw}{_path}"
    if _tun:
        _out["tunnel"] = _tun.rstrip("/") + _path
    return _out


def current_path() -> str:
    with _LOCK:
        return _STATE.get("path") or ""


def token_valid(token: str) -> bool:
    if not token:
        return False
    with _LOCK:
        if not _STATE.get("running") or not _STATE.get("token"):
            return False
        return secrets.compare_digest(str(token), str(_STATE["token"]))


def service_target() -> int:
    with _LOCK:
        if not _STATE.get("running"):
            return 0
        return int(_STATE.get("port") or 0)


# ==================== 网关（aiohttp 反代，仅 /chess/<token>/） ====================

_GATEWAY = {"runner": None, "port": None}
_BG_LOOP = {"loop": None, "thread": None}


def _background_loop():
    """五子棋服务专用后台事件循环（网关必须长期存活，不能依附一次性的调用协程）。"""
    _loop = _BG_LOOP.get("loop")
    if _loop is not None and not _loop.is_closed():
        return _loop
    with _LOCK:
        if _BG_LOOP.get("loop") is not None and not _BG_LOOP["loop"].is_closed():
            return _BG_LOOP["loop"]
        _new = asyncio.new_event_loop()

        def _run():
            asyncio.set_event_loop(_new)
            _new.run_forever()

        _t = threading.Thread(target=_run, daemon=True, name="chess-service-loop")
        _t.start()
        _BG_LOOP["loop"] = _new
        _BG_LOOP["thread"] = _t
        return _new


def _submit(coro, timeout=120):
    """把协程提交到后台循环执行并等待结果。"""
    _loop = _background_loop()
    return asyncio.run_coroutine_threadsafe(coro, _loop).result(timeout=timeout)


async def start_service_async() -> dict:
    """供中控台调用的异步入口：启动在后台循环上执行，网关随之长期存活。"""
    return await asyncio.get_event_loop().run_in_executor(None, lambda: _submit(start_service(), 120))


async def stop_service_async() -> dict:
    return await asyncio.get_event_loop().run_in_executor(None, lambda: _submit(stop_service(), 120))


async def _gw_proxy(request):
    """HTTP 反代：/chess/<token>/<tail> → 127.0.0.1:<chess_port>/<tail>。"""
    _token = request.match_info.get("token", "")
    if not token_valid(_token):
        return _gw_404()
    if request.path.endswith("/socket.io/"):
        return _gw_ws(request)
    _port = service_target()
    if not _port:
        return _gw_404()
    _tail = request.match_info.get("tail", "") or ""
    _qs = request.query_string
    _url = f"http://127.0.0.1:{_port}/{_tail}" + (f"?{_qs}" if _qs else "")
    import aiohttp
    try:
        _body = await request.read()
        _headers = {k: v for k, v in request.headers.items() if k.lower() not in _HOP_HEADERS and k.lower() != "host"}
        async with aiohttp.ClientSession() as _sess:
            async with _sess.request(request.method, _url, data=_body, headers=_headers,
                                     allow_redirects=False,
                                     timeout=aiohttp.ClientTimeout(total=300, connect=20)) as _up:
                _rb = await _up.read()
                _resp = _gw_response(_up.status, _rb, dict(_up.headers))
                return _resp
    except Exception as _e:
        _log(f"⚠️ 网关转发失败: {type(_e).__name__}: {_e}")
        return _gw_response(502, b"chess gateway error", {"Content-Type": "text/plain; charset=utf-8"})


async def _gw_ws(request):
    """按完整前缀转发 Socket.IO 的握手和 WebSocket，不把长轮询扇出到外层网关。"""
    if not token_valid(request.match_info.get("token", "")):
        return _gw_404()
    _port = service_target()
    if not _port:
        return _gw_404()
    import aiohttp
    _qs = request.query_string
    _url = f"http://127.0.0.1:{_port}/socket.io/" + (f"?{_qs}" if _qs else "")
    _headers = {k: v for k, v in request.headers.items()
                if k.lower() not in _HOP_HEADERS and k.lower() not in ("host", "origin")}
    # 保留真实 HTTPS 来源供浏览器 cookies / origin 校验；禁止外层改写压缩提升。
    _headers["X-Forwarded-Proto"] = request.scheme
    _headers["Origin"] = f"{request.scheme}://{request.host}"
    _ws_proxy = request.headers.get("Upgrade", "").lower() == "websocket"
    _timeout = 35 if request.method == "GET" else 10
    _body = None if _ws_proxy else await request.read()
    try:
        # 先连上后端再接受浏览器升级；连不上时返回可诊断的 HTTP 502 而不是看似已连接的空 WS。
        async with aiohttp.ClientSession(trust_env=False) as _sess:
            if _ws_proxy:
                async with _sess.ws_connect(_url, headers=_headers,
                                           timeout=aiohttp.ClientWSTimeout(ws_receive=30)) as _up:
                    from aiohttp import web as _web
                    _ws_srv = _web.WebSocketResponse()
                    await _ws_srv.prepare(request)
                    async def _pump_up():
                        try:
                            async for _msg in _up:
                                if _msg.type == aiohttp.WSMsgType.TEXT:
                                    await _ws_srv.send_str(_msg.data)
                                elif _msg.type == aiohttp.WSMsgType.BINARY:
                                    await _ws_srv.send_bytes(_msg.data)
                                else:
                                    break
                        finally:
                            if not _ws_srv.closed:
                                await _ws_srv.close()
                    async def _pump_down():
                        try:
                            async for _msg in _ws_srv:
                                if _msg.type == aiohttp.WSMsgType.TEXT:
                                    await _up.send_str(_msg.data)
                                elif _msg.type == aiohttp.WSMsgType.BINARY:
                                    await _up.send_bytes(_msg.data)
                                else:
                                    break
                        finally:
                            if not _up.closed:
                                await _up.close()
                    await asyncio.gather(_pump_up(), _pump_down(), return_exceptions=True)
                    return _ws_srv
            else:
                async with _sess.request(request.method, _url, data=_body, headers=_headers,
                                         allow_redirects=False,
                                         timeout=aiohttp.ClientTimeout(total=_timeout, connect=5)) as _up:
                    _rb = await _up.read()
                    return _gw_response(_up.status, _rb, dict(_up.headers))
    except Exception as _e:
        _log(f"⚠️ 网关 WebSocket 失败: {type(_e).__name__}: {_e}")
        return _gw_response(502, b"chess gateway error", {"Content-Type": "text/plain; charset=utf-8"})


def _gw_404():
    from aiohttp import web as _web
    return _web.Response(status=404, text="404 Not Found（五子棋未开启或链接已失效）",
                         content_type="text/plain")


def _gw_response(status, body, headers):
    from aiohttp import web as _web
    _h = {k: v for k, v in (headers or {}).items() if k.lower() not in _HOP_HEADERS}
    return _web.Response(status=status, body=body, headers=_h)


def _build_gateway():
    from aiohttp import web as _web
    _app = _web.Application()
    _app.router.add_route("*", "/chess/{token}/socket.io/", _gw_ws)
    _app.router.add_route("*", "/chess/{token}/socket.io/{tail:.*}", _gw_ws)
    _app.router.add_route("*", "/chess/{token}/", _gw_proxy)
    _app.router.add_route("*", "/chess/{token}/{tail:.*}", _gw_proxy)
    return _app


async def _start_gateway(port: int):
    from aiohttp import web as _web
    _app = _build_gateway()
    _runner = _web.AppRunner(_app, access_log=None)
    await _runner.setup()
    _site = _web.TCPSite(_runner, "0.0.0.0", int(port))
    await _site.start()
    _GATEWAY["runner"] = _runner
    _GATEWAY["port"] = int(port)
    _log(f"🚪 五子棋网关已监听 0.0.0.0:{port}（仅路由 /chess/<token>/）")


async def _stop_gateway():
    _runner = _GATEWAY.get("runner")
    if _runner is not None:
        try:
            await _runner.cleanup()
        except Exception:
            pass
    _GATEWAY["runner"] = None
    _GATEWAY["port"] = None


# ==================== 启停（供主程序事件循环 await） ====================

async def start_service() -> dict:
    """启动五子棋 + 网关 + Quick Tunnel。成功返回 {ok, message, state, urls}。"""
    with _LOCK:
        if _STATE.get("running") and _pid_alive(_STATE.get("pid") or 0):
            _log("⏭️ 五子棋已在运行，返回当前链接")
            return {"ok": True, "message": "五子棋服务已在运行", "state": service_state(), "urls": access_urls()}
    if not os.path.exists(_LAUNCHER):
        return {"ok": False, "message": f"未找到五子棋启动器（{_LAUNCHER}）", "state": service_state()}
    _loop = asyncio.get_event_loop()
    _started = await _loop.run_in_executor(None, _spawn_chess)
    if not _started.get("ok"):
        return _started
    _gw_port = int(_started["gateway_port"])
    try:
        await _start_gateway(_gw_port)
    except Exception as _e:
        _log(f"❌ 网关启动失败: {type(_e).__name__}: {_e}")
        await _submit(stop_service(), 30)
        return {"ok": False, "message": f"五子棋网关启动失败: {_e}", "state": service_state()}
    _tun_ok, _tun_msg = await _loop.run_in_executor(None, _spawn_tunnel, _gw_port)
    if not _tun_ok:
        old_pid = service_state().get("tunnel_pid")
        if old_pid:
            await _loop.run_in_executor(None, _kill_tree, old_pid)
        all_public = await _loop.run_in_executor(None, _spawn_cloudflared, _gw_port)
        _tun_ok, _tun_msg = all_public
    _urls = access_urls()
    _msg = "五子棋服务已开启"
    if not _tun_ok:
        _msg += f"（Quick Tunnel 未就绪：{_tun_msg}）"
    _log(f"🔗 内网: {_urls.get('lan') or '-'} | Quick Tunnel: {_urls.get('tunnel') or '未获取到'}")
    return {"ok": True, "message": _msg, "state": service_state(), "urls": _urls}


def _spawn_chess() -> dict:
    _port = _free_port()
    _gw_port = _free_port()
    _token = _new_token(28)
    _path = f"/chess/{_token}/"
    _env = dict(os.environ)
    _env.update({"QAI_CHESS_PORT": str(_port), "QAI_CHESS_HOST": "127.0.0.1",
                 "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"})
    _log(f"🚀 启动五子棋: 127.0.0.1:{_port} | 网关:{_gw_port} | path={_path}")
    try:
        _proc = subprocess.Popen(
            [sys.executable, _LAUNCHER], cwd=_BASE, env=_env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0))
    except Exception as e:
        _log(f"❌ 启动失败: {type(e).__name__}: {e}")
        return {"ok": False, "message": f"启动失败: {type(e).__name__}: {e}", "state": service_state()}
    with _LOCK:
        _PROCS["chess"] = _proc
        _STATE.update({"running": True, "pid": _proc.pid, "port": _port, "gateway_port": _gw_port,
                       "token": _token, "path": _path,
                       "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                       "tunnel_pid": None, "tunnel_url": "", "tunnel_started_by_us": False,
                       "tunnel_error": "", "tunnel_kind": "", "last_error": ""})
    _PUBLIC_PROBE.update(reason="", retry_after=0)
    _save_state()
    for _ in range(40):   # 最多 20s
        if _proc.poll() is not None:
            break
        if _port_open(_port):
            _log(f"✅ 五子棋已就绪: pid={_proc.pid} port={_port}")
            return {"ok": True, "gateway_port": _gw_port}
        time.sleep(0.5)
    _pid = _proc.pid
    _log("❌ 五子棋端口未就绪，回滚")
    _kill_tree(_pid)
    with _LOCK:
        _STATE.update({"running": False, "pid": None, "port": None, "gateway_port": None,
                       "token": "", "path": "", "last_error": "五子棋启动超时或进程退出"})
    _save_state()
    return {"ok": False, "message": "五子棋启动超时或进程退出（端口未就绪）", "state": service_state()}


def _spawn_tunnel(gateway_port: int):
    """建立内网穿透，只指向五子棋网关端口（绝不指向中控台端口）。
    优先 localhost.run（ssh -R，免登录、更稳），失败再退回 Cloudflare Quick Tunnel。"""
    _ok, _msg = _spawn_localhost_run(gateway_port)
    if _ok:
        return True, _msg
    _lhr_err = _msg
    _ok2, _msg2 = _spawn_cloudflared(gateway_port)
    if _ok2:
        return True, _msg2
    return False, f"localhost.run: {_lhr_err}；cloudflared: {_msg2}"


def _require_tunnel_ready(gateway_port, url):
    """在创建隧道的后台线程中完成探测，避免阻塞主程序事件循环。"""
    with _LOCK:
        if _PROCS.get("tunnel") is None:
            return _PUBLIC_PROBE.get("kind") in ("cloudflared", "localhost.run"), _PUBLIC_PROBE.get("reason") or "隧道暂不可用"
        _PUBLIC_PROBE.update(kind=_STATE.get("tunnel_kind"), running=True, reason="", retry_after=0)
    ready, msg = _verify_public_access(gateway_port, url)
    with _LOCK:
        _PUBLIC_PROBE.update(running=False, reason=msg or _PUBLIC_PROBE.get("reason"))
    if msg:
        _log("⚠️ 公网入口尚未就绪: " + msg)
    return ready is not None, "" if ready is not None else msg or "隧道不健康"


def chess_panel_snapshot() -> dict:
    """Copied by the control UI; reads the current gateway's state, not a made-up address."""
    state=service_state(); urls=access_urls()
    if _GATEWAY.get("port") is None:
        urls["lan"]=""
    running=bool(state.get("running"))
    tunnel=_PROCS.get("tunnel")
    alive=bool(tunnel is not None and tunnel.poll() is None)
    url=urls.get("tunnel","") if alive and urls.get("tunnel") else ""
    reason=str(_PUBLIC_PROBE.get("reason") or _STATE.get("tunnel_error") or "")
    if _PUBLIC_PROBE.get("running"):
        reason="公网入口正在连接，请稍后再试"
    if not url:
        reason=reason or ("公网入口尚未连接" if running else "")
    return {"running":running,"pid":state.get("pid"),"port":state.get("port"),"gateway_port":state.get("gateway_port"),
            "path":state.get("path") or "", "started_at":state.get("started_at") or "", "lan_url":urls.get("lan") or "",
            "tunnel_url":url, "tunnel_kind":state.get("tunnel_kind") or "", "tunnel_error":reason,
            "logs":list(state.get("logs") or [])[-12:],"last_error":state.get("last_error") or "",
            "note":"公网链路可能需要数秒；若提示连接失败，请稍后重试或关闭后再开启。"}


def _spawn_localhost_run(gateway_port: int):
    """localhost.run：`ssh -R 80:127.0.0.1:<网关端口> nokey@localhost.run`。
    必须用 127.0.0.1（localhost 可能解析到 IPv6 导致 502）；只穿透五子棋网关。"""
    _ssh = shutil.which("ssh")
    if not _ssh:
        with _LOCK:
            _STATE.update(tunnel_error="未安装 ssh（localhost.run 需要 OpenSSH 客户端）", tunnel_kind="")
        return False, "未安装 ssh"
    _target = f"127.0.0.1:{int(gateway_port)}"
    _log(f"🌐 启动 localhost.run 穿透 → {_target}（仅五子棋网关）")
    _args = [_ssh,
             "-o", "StrictHostKeyChecking=no",
             "-o", "UserKnownHostsFile=" + os.devnull,
             "-o", "ServerAliveInterval=30",
             "-o", "ServerAliveCountMax=3",
             "-o", "ExitOnForwardFailure=no",
             "-T",
             "-R", f"80:{_target}",
             "nokey@localhost.run"]
    try:
        _proc = subprocess.Popen(
            _args, cwd=_BASE,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0))
    except Exception as e:
        with _LOCK:
            _STATE.update(tunnel_error=f"localhost.run {type(e).__name__}: {e}", tunnel_pid=None, tunnel_kind="")
        return False, f"{type(e).__name__}: {e}"
    with _LOCK:
        _PROCS["tunnel"] = _proc
        _STATE["tunnel_pid"] = _proc.pid
        _STATE["tunnel_started_by_us"] = True
        _STATE["tunnel_kind"] = "localhost.run"
        _STATE["tunnel_url"] = ""
    _save_state()
    threading.Thread(target=_read_tunnel_url, args=(_proc,), daemon=True).start()
    for _ in range(90):   # 最多 45s（SSH 握手 + 域名分配）
        with _LOCK:
            url = _STATE.get("tunnel_url")
        if url:
            if _PUBLIC_PROBE["running"]:
                return True, ""
            return _require_tunnel_ready(gateway_port, url)
        if _proc.poll() is not None:
            break
        time.sleep(0.5)
    if _proc.poll() is not None:
        _kill_tree(_proc.pid)
        with _LOCK:
            _PROCS["tunnel"] = None
            _STATE.update({"tunnel_pid": None, "tunnel_started_by_us": False, "tunnel_kind": "", "tunnel_url": ""})
        _save_state()
        with _LOCK:
            _STATE["tunnel_error"] = "localhost.run 连接退出（网络不通或被拒绝）"
        return False, "localhost.run 连接退出"
    with _LOCK:
        _PROCS["tunnel"] = None
        _STATE.update(tunnel_error="localhost.run 未在超时内返回地址", tunnel_pid=None,
                      tunnel_started_by_us=False, tunnel_kind="", tunnel_url="")
    return False, "localhost.run 未在超时内返回地址"


def _spawn_cloudflared(gateway_port: int):
    """Cloudflare Quick Tunnel 兜底，同样只指向五子棋网关端口。"""
    _cf = shutil.which("cloudflared")
    if not _cf:
        with _LOCK:
            _STATE["tunnel_error"] = "未安装 cloudflared"
        return False, "未安装 cloudflared"
    _target = f"http://localhost:{int(gateway_port)}"
    _log(f"🌐 启动 Cloudflare Quick Tunnel → {_target}（仅五子棋网关）")
    try:
        _proc = subprocess.Popen(
            [_cf, "tunnel", "--url", _target, "--no-autoupdate"], cwd=_BASE,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0))
    except Exception as e:
        with _LOCK:
            _STATE.update(tunnel_error=f"{type(e).__name__}: {e}", tunnel_pid=None, tunnel_kind="")
        return False, f"{type(e).__name__}: {e}"
    with _LOCK:
        _PROCS["tunnel"] = _proc
        _STATE["tunnel_pid"] = _proc.pid
        _STATE["tunnel_started_by_us"] = True
        _STATE["tunnel_kind"] = "cloudflared"
        _STATE["tunnel_url"] = ""
    _save_state()
    threading.Thread(target=_read_tunnel_url, args=(_proc,), daemon=True).start()
    for _ in range(44):   # 最多 22s
        with _LOCK:
            url = _STATE.get("tunnel_url")
        if url:
            if _PUBLIC_PROBE["running"]:
                return True, ""
            return _require_tunnel_ready(gateway_port, url)
        if _proc.poll() is not None:
            break
        time.sleep(0.5)
    with _LOCK:
        _STATE["tunnel_error"] = "未取得隧道地址（可能被限流或网络不通）"
    return False, "未取得隧道地址（可能被限流或网络不通）"


async def stop_service() -> dict:
    with _LOCK:
        _pid = _STATE.get("pid")
        _tun_pid = _STATE.get("tunnel_pid")
        _tun_by_us = bool(_STATE.get("tunnel_started_by_us"))
        _was = bool(_STATE.get("running")) or bool(_tun_pid)
    if not _was:
        await _stop_gateway()
        return {"ok": True, "message": "五子棋服务本就未运行", "state": service_state()}
    _log("🛑 关闭五子棋服务…")
    await _stop_gateway()
    _loop = asyncio.get_event_loop()
    if _pid:
        await _loop.run_in_executor(None, _kill_tree, _pid)
        _log(f"🧹 已结束五子棋进程树 pid={_pid}")
    if _tun_pid and _tun_by_us:
        await _loop.run_in_executor(None, _kill_tree, _tun_pid)
        _log(f"🧹 已结束 Quick Tunnel pid={_tun_pid}")
    elif _tun_pid:
        _log(f"ℹ️ Quick Tunnel pid={_tun_pid} 非本次拉起，保留")
    _PUBLIC_PROBE.update(running=False, reason="", retry_after=0)
    with _LOCK:
        _PROCS["chess"] = None
        _PROCS["tunnel"] = None
        _STATE.update({"running": False, "pid": None, "port": None, "gateway_port": None,
                       "token": "", "path": "", "tunnel_pid": None, "tunnel_url": "",
                       "tunnel_started_by_us": False, "started_at": "", "last_error": "",
                       "tunnel_error": ""})
    _PUBLIC_PROBE.update(running=False, reason="", retry_after=0)
    _save_state()
    _log("✅ 已关闭，旧 token 立即失效")
    return {"ok": True, "message": "五子棋服务已关闭，旧链接已失效", "state": service_state()}


def cleanup_on_startup() -> dict:
    """机器人启动清理：结束状态文件里记录的遗留进程 + 兜底扫描，避免孤儿进程。"""
    _st = _load_state()
    _killed = []
    for _key, _label in (("pid", "五子棋"), ("tunnel_pid", "Quick Tunnel")):
        _p = _st.get(_key)
        if _p and _pid_alive(_p):
            _kill_tree(_p)
            _killed.append(f"{_label}:{_p}")
    _extra = _kill_launcher_leftovers()
    with _LOCK:
        _STATE.update({"running": False, "pid": None, "port": None, "gateway_port": None,
                       "token": "", "path": "", "tunnel_pid": None, "tunnel_url": "",
                       "tunnel_started_by_us": False, "started_at": "", "last_error": "",
                       "tunnel_error": ""})
    _PUBLIC_PROBE.update(running=False, reason="", retry_after=0)
    _save_state()
    _log(f"🧹 启动清理：{('、'.join(_killed) if _killed else '无残留')}"
         f"{('，额外' + str(_extra) + '个') if _extra else ''}")
    return {"killed": _killed, "extra_killed": _extra}

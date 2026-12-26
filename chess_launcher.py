# -*- coding: utf-8 -*-
"""五子棋服务启动器（独立子进程，不改动 server无自主训练.py 自身逻辑）。

用 runpy 以非 __main__ 名称载入五子棋脚本，拿到其 app / socketio 后，
只把 host 限定为 127.0.0.1、端口由环境变量 QAI_CHESS_PORT 指定并运行。
这样：
  · 五子棋页面/逻辑完全不动；
  · 原始端口只监听本机回环，公网只能经中控台的 token 网关访问；
  · 端口可随机分配，不会和已有服务撞车。

另外修掉一个 Flask 3.1 + flask-socketio 的兼容性崩溃（只在启动器里打补丁，
不改五子棋代码）：
    AttributeError: property 'session' of 'RequestContext' object has no setter
flask-socketio 在 manage_session=True（默认）时会执行 `ctx.session = session_obj`，
而 Flask 3.1 的 RequestContext.session 只有 getter（无 setter），于是每次
Socket.IO 连接/断开都抛异常 → 页面连不上（"message handler error"）。

五子棋全程不使用 Flask session（房间/用户都是内存字典），因此只要关闭该扩展的
session 托管（manage_session=False）就完全绕开这行赋值，行为不变。
"""
import os
import runpy
import sys

_GOMOKU = os.path.join(os.path.dirname(os.path.abspath(__file__)), "server无自主训练.py")


def _disable_manage_session(_socketio) -> str:
    """关闭 flask-socketio 的 Flask session 托管（五子棋不依赖 session）。"""
    try:
        _socketio.manage_session = False
        return "manage_session=False"
    except Exception as _e:
        return f"设置 manage_session 失败: {_e}"


def main() -> int:
    _port = int(os.environ.get("QAI_CHESS_PORT") or "5000")
    _host = os.environ.get("QAI_CHESS_HOST") or "127.0.0.1"
    os.chdir(os.path.dirname(_GOMOKU))  # 保持相对数据文件路径与原脚本一致
    _mod = runpy.run_path(_GOMOKU, run_name="qai_chess_child")
    _app = _mod.get("app")
    _socketio = _mod.get("socketio")
    if _app is None or _socketio is None:
        print("[五子棋启动器] ❌ 未能从脚本中取到 app/socketio", file=sys.stderr)
        return 2
    print(f"[五子棋启动器] 🩹 Socket.IO 兼容补丁: {_disable_manage_session(_socketio)}"
          f"（规避 Flask 3.1 的 ctx.session 只读崩溃）", flush=True)
    print(f"[五子棋启动器] 🚀 监听 {_host}:{_port}", flush=True)
    _socketio.run(_app, host=_host, port=_port, debug=False, allow_unsafe_werkzeug=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

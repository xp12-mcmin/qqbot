# -*- coding: utf-8 -*-
"""五子棋服务启动器（独立子进程，不改动 server无自主训练.py 自身逻辑）。

用 runpy 以非 __main__ 名称载入五子棋脚本，拿到其 app / socketio 后，
只把 host 限定为 127.0.0.1、端口由环境变量 QAI_CHESS_PORT 指定并运行。
这样：
  · 五子棋页面/逻辑完全不动；
  · 原始端口只监听本机回环，公网只能经中控台的 token 网关访问；
  · 端口可随机分配，不会和已有服务撞车。
"""
import os
import runpy
import sys

_GOMOKU = os.path.join(os.path.dirname(os.path.abspath(__file__)), "server无自主训练.py")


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
    print(f"[五子棋启动器] 🚀 监听 {_host}:{_port}", flush=True)
    _socketio.run(_app, host=_host, port=_port, debug=False, allow_unsafe_werkzeug=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

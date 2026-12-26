# -*- coding: utf-8 -*-
"""离线回归：WebSocket 半开连接（静默掉线）检测。

背景：机器人掉线后程序毫无反应（进程在、心跳在发、日志没有断开/重连）。
根因是原代码：心跳只发 op=1 从不看 op=11 ACK；接收循环把 30s 超时当正常静默
继续等；半开连接下 ws.send() 仍会"成功"，所以永远不会走到重连分支。

本测试验证：
  1) HeartbeatGuard 的静默判定与 ACK 刷新语义。
  2) 适配器与主程序的 WS 循环都接入了看门狗（不再"continue 到天荒地老"）。
  3) 看门狗在持续静默时确实判定失效（可触发重连）。
"""
import ast
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ws_guard as wg

ADAPTER = ROOT / 'official_bot_adapter.py'
MAIN = ROOT / '云朵主程序彩色日志版.py'


def test_guard_basic():
    """心跳间隔 20s：静默超过 2.5 个周期才算失效；收到任何包都刷新。"""
    g = wg.HeartbeatGuard(20000)          # 20s 间隔 → 阈值 50s
    assert abs(g.interval - 20.0) < 0.01, g.interval
    assert abs(g.stale_after - 50.0) < 0.01, g.stale_after
    assert g.is_stale() is False, "刚创建不应判定失效"
    # 模拟很久没收到任何数据
    g.last_rx = time.time() - 60
    assert g.is_stale() is True, "静默 60s > 阈值 50s 应判定失效"
    # 收到任意数据 → 立刻恢复
    g.note_rx()
    assert g.is_stale() is False, "收到数据后应恢复活跃"
    # 心跳 ACK 也刷新，并计数
    g.last_rx = time.time() - 60
    g.note_rx(is_ack=True)
    assert g.is_stale() is False and g.acked == 1, (g.is_stale(), g.acked)
    g.note_sent(); g.note_sent()
    assert g.sent == 2, g.sent
    assert '静默' in g.summary() and 'ACK' in g.summary(), g.summary()
    print('PASS HeartbeatGuard：静默判定/任意包刷新/ACK 计数正确')


def test_guard_interval_sanity():
    """异常/极端心跳间隔要被夹到合理范围，避免误判频繁重连。"""
    assert wg.HeartbeatGuard(0).interval >= 3.0
    assert wg.HeartbeatGuard(None).interval >= 3.0
    assert wg.HeartbeatGuard(99999999).interval <= 120.0
    g = wg.HeartbeatGuard(1000)     # 1s → 夹到 3s
    assert g.interval == 3.0 and g.stale_after >= 7.0, (g.interval, g.stale_after)
    print('PASS HeartbeatGuard：异常心跳间隔被夹到安全范围（不会因过小频繁重连）')


def _find_ws_loops(path):
    """返回文件里所有含 ws.recv() 的 while True 循环体（字符串片段）。"""
    src = path.read_text(encoding='utf-8')
    tree = ast.parse(src)
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.While):
            continue
        frag = ast.dump(node)
        if 'recv' not in frag:
            continue
        out.append((node.lineno, node.end_lineno, src))
    return out


def test_both_loops_have_watchdog():
    """两个 WS 循环都必须：(a) 引入看门狗 (b) 超时后判静默 (c) 心跳发失败即重连。"""
    for path, label in ((ADAPTER, '适配器'), (MAIN, '主程序')):
        src = path.read_text(encoding='utf-8')
        assert 'ws_guard' in src, f"{label} 未引入 ws_guard 看门狗"
        assert 'HeartbeatGuard' in src, f"{label} 未创建 HeartbeatGuard"
        assert 'is_stale()' in src, f"{label} 未使用静默判定"
        assert 'note_rx' in src and 'note_rx(is_ack=True)' in src, \
            f"{label} 未在收到 op=11 时刷新活跃时间（半开连接无法识别）"
        # 心跳发送失败必须触发重连，而不是静默 break 后没人管
        assert '心跳发送失败' in src, f"{label} 心跳失败未明确处理"
        # 超时分支必须能跳出循环，而不是无条件 continue
        loops = [n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.While)]
        _found = False
        for _loop in loops:
            _frag = ast.dump(_loop)
            if 'recv' in _frag and 'is_stale' in _frag:
                _found = True
                break
        assert _found, f"{label} 的接收循环未接入静默判定（仍会 continue 到天荒地老）"
    print('PASS 适配器与主程序的 WS 接收循环都接入看门狗（静默判定 + ACK 刷新 + 失败重连）')


def test_stale_break_is_reachable():
    """模拟循环逻辑：持续超时且静默达阈值 → 循环必须 break（可触发外层重连）。"""
    g = wg.HeartbeatGuard(10000)    # 阈值 25s
    g.last_rx = time.time() - 30    # 已静默 30s
    _idle = 0
    broke = False
    while True:
        # 模拟 asyncio.TimeoutError 分支
        _idle += 1
        if g.is_stale():
            broke = True
            break
        if _idle > 100:
            break
    assert broke and _idle == 1, (_idle, broke)
    print('PASS 静默达阈值时接收循环会 break（不再无限 continue），外层得以重连')


def test_onebot_loop_has_guard():
    """OneBot/NapCat 那条连接同样要能识别半开（原来 1s 超时落到通用 except 死循环）。"""
    src = MAIN.read_text(encoding='utf-8')
    assert '_ob_guard' in src, "OneBot 连接未接入看门狗"
    assert 'ws_guard as _wsg_ob' in src, "OneBot 连接未引入 ws_guard"
    _tree = ast.parse(src)
    _hit = False
    for _n in ast.walk(_tree):
        if not isinstance(_n, ast.While) or 'recv' not in ast.dump(_n):
            continue
        for _h in _n.body:
            if not isinstance(_h, ast.Try):
                continue
            _handlers = ast.dump(ast.Module(body=_h.handlers, type_ignores=[]))
            if 'TimeoutError' in _handlers and '_ob_guard' in _handlers:
                _hit = True
    assert _hit, "OneBot 接收循环缺少 TimeoutError + 静默判定分支"
    print('PASS OneBot/NapCat 连接也接入看门狗（1s 空闲不再刷异常日志，静默才重连）')


def main():
    test_guard_basic()
    test_guard_interval_sanity()
    test_both_loops_have_watchdog()
    test_stale_break_is_reachable()
    test_onebot_loop_has_guard()
    print('WS SILENT-DISCONNECT CHECKS PASSED')


if __name__ == '__main__':
    main()

# -*- coding: utf-8 -*-
"""WebSocket 连接健康检查（识别"半开连接"/静默掉线）。

背景问题：机器人和 QQ 网关断开后**程序完全没识别到** —— 进程还在、心跳还在发、
日志也没有断开/重连，但消息再也收不到。

原因：应用层心跳（op=1）发出去之后，原代码从不检查服务端的 op=11 ACK；
而半开连接（NAT/防火墙静默丢包、对端已死但本端 TCP 未感知）下 `ws.send()`
往往仍能成功写进缓冲区，于是心跳任务永不退出；接收循环则把每次 30s 超时
当成"正常静默"继续等（`except asyncio.TimeoutError: continue`），
永远等不到断开事件。表现就是"莫名其妙断开，程序毫无反应"。

本模块用一个极小的"最后收包时间"看门狗解决：
  · 每收到任何一条消息（含 op=11 心跳 ACK）就刷新 last_rx；
  · 发送心跳前先检查是否已超过 N 个心跳周期没收到任何东西 → 判定半开连接，
    主动关闭 WebSocket 让接收循环抛错 → 触发外层重连。
纯标准库，可离线单测。
"""
import time


class HeartbeatGuard:
    """跟踪应用层心跳的收发与静默时长，用于识别半开连接。"""

    def __init__(self, interval_ms, stale_factor=2.5):
        try:
            _iv = float(interval_ms or 41250) / 1000.0
        except Exception:
            _iv = 41.25
        # 心跳间隔过快/过慢都不合理，做个保护，避免 stale 过小导致误判重连
        self.interval = min(max(_iv, 3.0), 120.0)
        self.stale_after = self.interval * float(stale_factor or 2.5)
        self.last_rx = time.time()
        self.sent = 0
        self.acked = 0
        self.started_at = self.last_rx

    # ---------- 事件记录 ----------
    def note_rx(self, is_ack=False):
        """收到任意消息（含心跳 ACK）时刷新活跃时间。"""
        self.last_rx = time.time()
        if is_ack:
            self.acked += 1
        return self.last_rx

    def note_sent(self):
        self.sent += 1
        return self.sent

    # ---------- 状态查询 ----------
    def silence(self) -> float:
        """距上次收到任何数据的秒数。"""
        return max(0.0, time.time() - self.last_rx)

    def is_stale(self) -> bool:
        """是否已超过 stale_after 秒没收到任何数据（疑似半开连接）。"""
        return self.silence() > self.stale_after

    def summary(self) -> str:
        return (f"静默{self.silence():.1f}s/阈值{self.stale_after:.1f}s "
                f"心跳发送{self.sent}次 收到ACK{self.acked}次")

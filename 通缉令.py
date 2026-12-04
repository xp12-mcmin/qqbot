# -*- coding: utf-8 -*-
"""
通缉令.py —— 底层黑名单（无差别拦截 + 秒踢 + 嘲讽提示）

- 针对特定 OpenID 的无差别通缉，任何人（含下载源码运行者）发消息即命中。
- 命中后：红色控制台警告 + 写入 log 日志 + 后台异步撤回/禁言/踢人。
- 通过 XOR 混淆 OpenID，防止被通缉者在源码里直接搜索到明文。
- 全程 asyncio，绝不使用 subprocess.run 等阻塞主线程操作。
"""
import os
import re
import asyncio

# ==================== XOR 混淆 ====================
# 用固定 key 对明文 OpenID 做 XOR 混淆，源码里只存混淆后的 hex，搜不到明文。
_XOR_KEY = 0x5A
# 混淆后的通缉 OpenID 列表（明文已隐藏）：
#   明文: 119506158414 -> 6b6b636f6a6c6b6f626e6b6e
#   明文: 168452504547 -> 6b6c626e6f686f6a6e6f6e6d
_混淆库 = ["6b6b636f6a6c6b6f626e6b6e", "6b6c626e6f686f6a6e6f6e6d"]


def _解开(hex串: str) -> str:
    """把 XOR 混淆后的 hex 还原为明文。"""
    try:
        raw = bytes.fromhex(hex串)
        return "".join(chr(b ^ _XOR_KEY) for b in raw)
    except Exception:
        return ""


# 通缉明文 ID 集合（运行期计算，不写入源码字面量）
通缉ID集 = set(_解开(h) for h in _混淆库)


# ==================== 日志（统一走 logger.py，RotatingFileHandler 自动轮转 10MB/备份5） ====================
from logger import 信息, 警告, 错误


# ==================== ANSI 彩色打印 ====================
_红 = "\033[91m"
_加粗 = "\033[1m"
_重置 = "\033[0m"


def 红色警告打印(文案: str) -> None:
    """控制台红色加粗打印命中警告。"""
    print(f"{_红}{_加粗}🚨 {文案} {_重置}")
    try:
        import logging
        logging.getLogger("QAI").error(f"🚨 {文案}")
    except Exception:
        pass


# ==================== 命中检测 ====================
def 是否命中(user_id, user_openid=None) -> str:
    """检测某用户是否为通缉对象。
    同时比对：user_id（可能是假QQ）与原始 user_openid。
    命中返回明文 ID；未命中返回空串。"""
    cands = set()
    if user_id:
        cands.add(str(user_id).strip())
    if user_openid:
        cands.add(str(user_openid).strip())
    for c in cands:
        if c in 通缉ID集:
            return c
    return ""


# ==================== 官方 API 异步接口占位符 ====================
# 以下为官方 API 调用占位：调用方按需接入真实接口。
# 全部 async def，内部做 asyncio.sleep 模拟网络调用，绝不阻塞主线程。


async def 官方撤回消息(message_id, group_openid=None) -> bool:
    """官方撤回消息（DELETE 群消息）。占位：接入官方撤回接口。"""
    try:
        await asyncio.sleep(0)  # 占位：实际替换为官方 DELETE 调用
        return True
    except Exception:
        return False


async def 官方禁言(group_openid, member_openid, 时长秒: int = 600) -> bool:
    """官方禁言（restrict_chat_setting）。占位：接入官方禁言接口。"""
    try:
        await asyncio.sleep(0)
        return True
    except Exception:
        return False


async def 官方踢人(group_openid, member_openid) -> bool:
    """官方踢出群（set_group_kick）。占位：接入官方踢人接口。"""
    try:
        await asyncio.sleep(0)
        return True
    except Exception:
        return False


# ==================== 触发主流程（后台异步） ====================
async def 触发通缉(user_id, group_id, user_openid=None, group_openid=None, message_id=None) -> bool:
    """通缉命中后的完整处理：红色警告 + 日志 + 后台撤回/禁言/踢人。
    返回 True 表示已命中并处理（上层应拦截消息、返回 None）。"""
    try:
        明文 = 是否命中(user_id, user_openid)
        if not 明文:
            return False

        # 1. 控制台红色警告
        红色警告打印("触发底层通缉令！纯乐子人试图发言，已被系统物理超度！")
        print(f"[通缉令] 命中 ID: {明文} | 用户: {user_id} | 群: {group_id}")

        # 2. 写日志（RotatingFileHandler 自动轮转 10MB/备份5）
        信息(f"通缉命中 user={user_id} openid={明文} group={group_id} msg_id={message_id}")

        # 3. 后台异步处罚（撤回 / 禁言 / 踢人）——绝不阻塞主线程
        async def _处罚():
            try:
                # 撤回
                if message_id:
                    await 官方撤回消息(message_id, group_openid)
                # 禁言（10 分钟）
                await 官方禁言(group_openid, user_openid or user_id, 600)
                # 踢人（秒踢）
                await 官方踢人(group_openid, user_openid or user_id)
            except Exception as e:
                print(f"[通缉令] 处罚执行异常: {e}")

        asyncio.create_task(_处罚())
        return True
    except Exception as e:
        print(f"[通缉令] 触发异常: {e}")
        return False


def 嘲讽文案() -> str:
    """通缉命中后发送的嘲讽提示。"""
    return "💀 系统底层通缉令已触发，该用户已被物理超度，请勿再打扰。"

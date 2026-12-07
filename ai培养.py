# -*- coding: utf-8 -*-
"""
ai培养.py —— AI 性格培养申请表与白名单管理

功能：
  1. 申请表 data/memory_apply.json：{群openid: 状态}
  2. 白名单 AI_MEMORY_ALLOWED_GROUPS（持久化在 data/ai_memory_groups.json）
  3. 记忆写入校验：群不在白名单 → 拒绝写 memory.json
全程非阻塞；日志走 logger 彩色组件。
"""
import os
import json
import time
import threading

try:
    from logger import 信息, 警告, 错误
except Exception:
    def 信息(m): print(m)
    def 警告(m): print(m)
    def 错误(m): print(m)

_基准目录 = os.path.dirname(os.path.abspath(__file__))
申请表路径 = os.path.join(_基准目录, "data", "memory_apply.json")
白名单路径 = os.path.join(_基准目录, "data", "ai_memory_groups.json")
_锁 = threading.RLock()

# 状态常量
状态_待审批 = "待审批"
状态_已通过 = "已通过"
状态_已拒绝 = "已拒绝"


# ==================== 内部读写 ====================
def _读_json(路径, 默认):
    try:
        if os.path.exists(路径):
            with open(路径, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, 默认.__class__):
                return d
    except Exception as e:
        警告(f"[AI培养] 读取 {os.path.basename(路径)} 失败，用默认值: {e}")
    return 默认


def _写_json(路径, 数据):
    try:
        os.makedirs(os.path.dirname(路径), exist_ok=True)
        临时 = 路径 + ".tmp"
        with open(临时, "w", encoding="utf-8") as f:
            json.dump(数据, f, ensure_ascii=False, indent=2)
        os.replace(临时, 路径)
        return True
    except Exception as e:
        错误(f"[AI培养] 写入 {os.path.basename(路径)} 失败: {e}")
        return False


# ==================== 申请表 ====================
def 提交申请(群openid: str) -> str:
    """群管提交培养申请，返回给用户看的文案。"""
    gid = str(群openid or "").strip()
    if not gid:
        return "❌ 无法识别本群 openid，请稍后重试"
    with _锁:
        表 = _读_json(申请表路径, {})
        旧 = 表.get(gid)
        if 旧 == 状态_已通过:
            return "☁️ 本群已通过审批，无需重复申请"
        if 旧 == 状态_待审批:
            return "☁️ 申请已提交过了，正在等待开发者审批，请耐心等待~"
        表[gid] = 状态_待审批
        表[f"{gid}__time"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _写_json(申请表路径, 表)
    信息(f"[AI培养] 📩 收到培养申请: group_openid={gid}")
    return "☁️ 申请已提交，等待开发者审批。"


def 审批通过(群openid: str) -> str:
    """开发者同意：加入白名单并标记已通过。"""
    gid = str(群openid or "").strip()
    if not gid:
        return "❌ 缺少群 openid"
    with _锁:
        表 = _读_json(申请表路径, {})
        表[gid] = 状态_已通过
        表[f"{gid}__time"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _写_json(申请表路径, 表)
        名单 = _读_json(白名单路径, [])
        if gid not in 名单:
            名单.append(gid)
            _写_json(白名单路径, 名单)
    信息(f"[AI培养] ✅ 审批通过并加入白名单: group_openid={gid}")
    return f"✅ 审批成功！本群已加入 AI 培养白名单。\n🔖 群openid：{gid}"


def 审批拒绝(群openid: str) -> str:
    """开发者拒绝：清空申请状态（并移出白名单）。"""
    gid = str(群openid or "").strip()
    with _锁:
        表 = _读_json(申请表路径, {})
        表.pop(gid, None)
        表.pop(f"{gid}__time", None)
        _写_json(申请表路径, 表)
        名单 = _读_json(白名单路径, [])
        if gid in 名单:
            名单.remove(gid)
            _写_json(白名单路径, 名单)
    信息(f"[AI培养] 🚫 审批拒绝，已清空申请状态: group_openid={gid}")
    return f"🚫 已拒绝并清空本群培养申请。\n🔖 群openid：{gid}"


# ==================== 白名单 ====================
def 取白名单() -> list:
    with _锁:
        return _读_json(白名单路径, [])


def 在白名单(群openid: str) -> bool:
    gid = str(群openid or "").strip()
    if not gid:
        return False
    return gid in 取白名单()


def 取申请表() -> dict:
    with _锁:
        return _读_json(申请表路径, {})


def 待审批列表() -> list:
    """返回 [(群openid, 时间)]，只含待审批项。"""
    with _锁:
        表 = _读_json(申请表路径, {})
    结果 = []
    for k, v in 表.items():
        if k.endswith("__time"):
            continue
        if v == 状态_待审批:
            结果.append((k, 表.get(f"{k}__time", "")))
    return 结果


# ================== 开发者审批消息（带指令与群openid） ==================
def 构造审批消息(群openid: str, 申请人群昵称: str = "", 群号: str = "") -> str:
    """发给开发者的审批通知，含群openid与可用指令。"""
    _t = time.strftime("%Y-%m-%d %H:%M:%S")
    return (
        "📬 【AI 性格培养申请】\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🔖 群openid：{群openid}\n"
        + (f"🏷️ 群号：{群号}\n" if 群号 else "")
        + (f"👤 申请人：{申请人群昵称}\n" if 申请人群昵称 else "")
        + f"🕒 申请时间：{_t}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "📌 可执行指令：\n"
        "✅ 同意：!同意ai培养\n"
        "❌ 拒绝：!拒绝ai培养\n"
        "📋 查看待审批：!培养申请列表\n"
        "💡 在目标群内直接发送上述指令即可"
    )


# ================== 记忆写入校验 ==================
def 允许写记忆(群openid: str, 文本: str, 违禁词检测器=None,
             group_id=None, user_id=None) -> tuple:
    """记忆写入前置校验。

    返回 (是否允许: bool, 原因: str)
      1) 群必须在白名单中
      2) 文本必须通过违禁词检测（命中则拦截）
    """
    gid = str(群openid or "").strip()
    if not gid:
        return False, "缺少群 openid"
    if not 在白名单(gid):
        return False, "本群未在 AI 培养白名单中"
    # 违禁词检测
    if 违禁词检测器 is not None and 文本:
        try:
            if group_id is not None and hasattr(违禁词检测器, "is_group_enabled"):
                if not 违禁词检测器.is_group_enabled(str(group_id)):
                    return True, "本群未开启违禁词检测，放行"
            _命中 = None
            if hasattr(违禁词检测器, "check_message") and group_id is not None:
                _命中 = 违禁词检测器.check_message(str(group_id), str(user_id or ""), 文本)
            if _命中:
                _词 = _命中.get("matched_word") if isinstance(_命中, dict) else str(_命中)
                警告(f"[AI培养] 🚫 记忆写入被违禁词拦截: {_词}")
                return False, f"命中违禁词「{_词}」"
        except Exception as e:
            警告(f"[AI培养] 违禁词检测异常（按放行处理）: {e}")
    return True, "校验通过"

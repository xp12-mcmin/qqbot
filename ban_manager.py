# -*- coding: utf-8 -*-
"""
ban_manager.py —— 动态作用域封禁体系（全局 / 本群 双层黑名单）

设计：
  · 全局黑名单 data/blacklist.json       keys: users[]  → 所有群生效
  · 本群黑名单 data/group_blacklist.json keys: {group_openid: [openid...]} → 仅该群生效

执行者身份优先级（高 → 低）：
  1. 超级管理员 DEFAULT_ADMINS / AI管理员  → 全局权限（可操作全局+本群黑名单）
  2. 本群群主 owner / 群管 admin          → 本群局部权限（只能操作本群黑名单）

防越权（核心）：
  · 群管对「全局封禁」用户执行 !unban → 强制拦截，仅开发者可解
  · 群管 !ban 只能写本群黑名单，绝不可触碰全局黑名单
  · 默认管理员（DEFAULT_ADMINS）永远不可被任何人封禁

全程异步 + asyncio.Lock()，防止并发写文件冲突。
"""
import os
import json
import time
import asyncio

try:
    from logger import 信息, 警告, 错误
except Exception:
    def 信息(m): print(m)
    def 警告(m): print(m)
    def 错误(m): print(m)

_基准目录 = os.path.dirname(os.path.abspath(__file__))
全局黑名单路径 = os.path.join(_基准目录, "data", "blacklist.json")
本群黑名单路径 = os.path.join(_基准目录, "data", "group_blacklist.json")

# ==================== 全局异步锁 ====================
blacklist_lock = asyncio.Lock()

# 硬编码超管（从主程序 permissions 模块读取，避免循环依赖用延迟导入）
def _取超管集合() -> set:
    try:
        import permissions as _p
        return set(_p.取超管集合())
    except Exception:
        return {"2839325731", "3280406098", "119506158414", "572609394913"}


# ==================== 内部 JSON 读写 ====================
def _读json(路径, 默认):
    try:
        if os.path.exists(路径):
            with open(路径, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                return d
    except Exception as e:
        警告(f"[封禁] 读取 {os.path.basename(路径)} 失败: {e}")
    return 默认


def _写json(路径, 数据):
    try:
        os.makedirs(os.path.dirname(路径), exist_ok=True)
        _tmp = 路径 + ".tmp"
        with open(_tmp, "w", encoding="utf-8") as f:
            json.dump(数据, f, ensure_ascii=False, indent=2)
        os.replace(_tmp, 路径)
        return True
    except Exception as e:
        错误(f"[封禁] 写入 {os.path.basename(路径)} 失败: {e}")
        return False


def _清理过期(d: dict) -> tuple:
    """返回 (有效集合, 是否有变化)"""
    _all = set(d.get("users", []) or [])
    _exp = d.get("expires", {}) or {}
    _now = time.time()
    有效 = set()
    变化 = False
    for _u in _all:
        _e = _exp.get(_u)
        if _e and _now >= float(_e):
            变化 = True
            continue
        有效.add(_u)
    if 变化:
        for _u in list(_exp.keys()):
            if _u not in 有效:
                _exp.pop(_u, None)
                d.get("reasons", {}).pop(_u, None)
                d.get("times", {}).pop(_u, None)
                d.get("durations", {}).pop(_u, None)
        d["users"] = list(有效)
        d["expires"] = _exp
    return 有效, 变化


# ==================== 查询 ====================
async def 查全局封禁(用户id: str) -> tuple:
    """返回 (是否被全局封禁, 封禁原因)"""
    async with blacklist_lock:
        _d = _读json(全局黑名单路径, {"users": []})
        _有效, _变 = _清理过期(_d)
        if _变:
            _写json(全局黑名单路径, _d)
    _s = str(用户id or "").strip().lower()
    for _u in _有效:
        if str(_u).strip().lower() == _s:
            return True, (_d.get("reasons", {}) or {}).get(_u, "")
    return False, ""


async def 查本群封禁(群openid: str, 用户id: str) -> tuple:
    """返回 (是否被本群封禁, 封禁原因)"""
    _g = str(群openid or "").strip()
    if not _g:
        return False, ""
    async with blacklist_lock:
        _d = _读json(本群黑名单路径, {})
        _单 = _d.get(_g) or {}
        if not isinstance(_单, dict):
            _单 = {"users": []}
        _有效, _变 = _清理过期(_单)
        if _变:
            _单["users"] = list(_有效)
            _d[_g] = _单
            _写json(本群黑名单路径, _d)
    _s = str(用户id or "").strip().lower()
    for _u in _有效:
        if str(_u).strip().lower() == _s:
            return True, (_单.get("reasons", {}) or {}).get(_u, "")
    return False, ""


async def 是否被禁止(群openid: str, 用户id: str) -> tuple:
    """综合判断：先查全局再查本群。返回 (是否禁止, 作用域, 原因)"""
    _全局, _原因 = await 查全局封禁(用户id)
    if _全局:
        return True, "全局", _原因
    _本群, _原因2 = await 查本群封禁(群openid, 用户id)
    if _本群:
        return True, "本群", _原因2
    return False, "", ""


# ==================== 封禁 ====================
async def 全局封禁(用户id: str, 原因: str = "管理员封禁", 时长: int = 0, 操作者: str = "") -> tuple:
    """写入全局黑名单。返回 (成功, 提示文本)"""
    _u = str(用户id or "").strip()
    if not _u:
        return False, "❌ 缺少用户 ID"
    # 默认管理员不可被封禁
    if _u in _取超管集合():
        警告(f"[封禁] 拒绝封禁默认管理员 {_u}")
        return False, "⚠️ 无法封禁默认管理员（这是机器人的作者）"

    async with blacklist_lock:
        _d = _读json(全局黑名单路径, {"users": []})
        _有效, _ = _清理过期(_d)
        if _u in _有效:
            return False, f"❌ 用户 {_u} 已在全局黑名单中"
        _d.setdefault("users", [])
        _d.setdefault("reasons", {})
        _d.setdefault("times", {})
        _d.setdefault("expires", {})
        _d.setdefault("durations", {})
        _d["users"] = list(set(_d["users"]) | {_u})
        _d["reasons"][_u] = 原因
        _d["times"][_u] = time.strftime("%Y-%m-%d %H:%M:%S")
        if 时长 and 时长 > 0:
            _d["expires"][_u] = time.time() + 时长
            _d["durations"][_u] = 时长
        else:
            _d["expires"].pop(_u, None)
            _d["durations"].pop(_u, None)
        _ok = _写json(全局黑名单路径, _d)

    if _ok:
        信息(f"[封禁操作] 用户{_u} 被 [全局] 封禁，操作者: {操作者}，原因: {原因}")
        return True, f"✅ 已全局封禁 {_u}\n📋 原因: {原因}\n🌐 作用域: 所有群"
    return False, "❌ 写入失败"


async def 本群封禁(群openid: str, 用户id: str, 原因: str = "群管封禁", 时长: int = 0, 操作者: str = "") -> tuple:
    """写入本群黑名单。返回 (成功, 提示文本)"""
    _g = str(群openid or "").strip()
    _u = str(用户id or "").strip()
    if not _g or not _u:
        return False, "❌ 缺少群 openid 或用户 ID"
    if _u in _取超管集合():
        警告(f"[封禁] 拒绝封禁默认管理员 {_u}")
        return False, "⚠️ 无法封禁默认管理员（这是机器人的作者）"

    async with blacklist_lock:
        _d = _读json(本群黑名单路径, {})
        _单 = _d.get(_g) or {}
        if not isinstance(_单, dict):
            _单 = {"users": []}
        _有效, _ = _清理过期(_单)
        if _u in _有效:
            return False, f"❌ 用户 {_u} 已在本群黑名单中"
        _单.setdefault("users", [])
        _单.setdefault("reasons", {})
        _单.setdefault("times", {})
        _单.setdefault("expires", {})
        _单.setdefault("durations", {})
        _单["users"] = list(set(_单["users"]) | {_u})
        _单["reasons"][_u] = 原因
        _单["times"][_u] = time.strftime("%Y-%m-%d %H:%M:%S")
        if 时长 and 时长 > 0:
            _单["expires"][_u] = time.time() + 时长
            _单["durations"][_u] = 时长
        else:
            _单["expires"].pop(_u, None)
            _单["durations"].pop(_u, None)
        _d[_g] = _单
        _ok = _写json(本群黑名单路径, _d)

    if _ok:
        信息(f"[封禁操作] 用户{_u} 被 [本群] 封禁，操作者: {操作者}，群={_g}，原因: {原因}")
        return True, f"✅ 已在本群封禁 {_u}\n📋 原因: {原因}\n🏠 作用域: 仅本群"
    return False, "❌ 写入失败"


# ==================== 解封 ====================
async def 全局解封(用户id: str, 操作者: str = "") -> tuple:
    _u = str(用户id or "").strip()
    if not _u:
        return False, "❌ 缺少用户 ID"
    async with blacklist_lock:
        _d = _读json(全局黑名单路径, {"users": []})
        _有效, _ = _清理过期(_d)
        if _u not in _有效:
            return False, f"❌ 用户 {_u} 不在全局黑名单中"
        _d["users"] = [x for x in _d.get("users", []) if x != _u]
        for _k in ("reasons", "times", "expires", "durations"):
            _d.get(_k, {}).pop(_u, None)
        _ok = _写json(全局黑名单路径, _d)
    if _ok:
        信息(f"[封禁操作] 用户{_u} 被 [全局] 解封，操作者: {操作者}")
        return True, f"✅ 已解除 {_u} 的全局封禁"
    return False, "❌ 写入失败"


async def 本群解封(群openid: str, 用户id: str, 操作者: str = "") -> tuple:
    _g = str(群openid or "").strip()
    _u = str(用户id or "").strip()
    if not _g or not _u:
        return False, "❌ 缺少群 openid 或用户 ID"
    async with blacklist_lock:
        _d = _读json(本群黑名单路径, {})
        _单 = _d.get(_g) or {}
        if not isinstance(_单, dict):
            return False, f"❌ 用户 {_u} 不在本群黑名单中"
        _有效, _ = _清理过期(_单)
        if _u not in _有效:
            return False, f"❌ 用户 {_u} 不在本群黑名单中"
        _单["users"] = [x for x in _单.get("users", []) if x != _u]
        for _k in ("reasons", "times", "expires", "durations"):
            _单.get(_k, {}).pop(_u, None)
        _d[_g] = _单
        _ok = _写json(本群黑名单路径, _d)
    if _ok:
        信息(f"[封禁操作] 用户{_u} 被 [本群] 解封，操作者: {操作者}，群={_g}")
        return True, f"✅ 已解除 {_u} 在本群的封禁"
    return False, "❌ 写入失败"


# ==================== 执行者身份判定 ====================
async def 判定执行者作用域(author_data, user_id, group_openid=None) -> str:
    """判定执行者的作用域。

    返回：
      "全局"  → 超级管理员(DEFAULT_ADMINS) 或 AI管理员，可操作全局+本群
      "本群"  → 本群群主(owner)/群管(admin)，仅可操作本群
      ""      → 无权限
    """
    try:
        _a = dict(author_data or {})
        if user_id is not None:
            _a.setdefault("user_id", user_id)
        _openid = str(_a.get("member_openid") or _a.get("id") or _a.get("user_id") or user_id or "").strip()

        # ① 超管 / AI管理员 → 全局权限（最高优先，覆盖群管身份）
        if _openid in _取超管集合() or str(user_id) in _取超管集合():
            return "全局"
        return "本群" if await _是群管(_a, user_id, group_openid) else ""
    except Exception as e:
        错误(f"[封禁] 判定执行者作用域异常: {e}")
        return ""


async def _是群管(author_data, user_id, group_openid) -> bool:
    """间接调用主程序的群管鉴权（通过 agent 端注入的判定器）"""
    try:
        _判定器 = _群管判定器
        if _判定器 is not None:
            return await _判定器(author_data, user_id, group_openid)
    except Exception:
        pass
    # 退化：只看 member_role
    try:
        import permissions as _p
        return await _p.check_permission(author_data, require_owner=False, group_openid=group_openid)
    except Exception:
        return False


# 由主程序注入：async def(作者, user_id, group_openid) -> bool
_群管判定器 = None


def 设置群管判定器(函数):
    global _群管判定器
    _群管判定器 = 函数


def 设置AI管理员判定器(函数):
    global _AI管理员判定器
    _AI管理员判定器 = 函数


_AI管理员判定器 = None


async def 是AI管理员(user_id) -> bool:
    try:
        if _AI管理员判定器 is not None:
            return bool(_AI管理员判定器(user_id))
    except Exception:
        pass
    return False

# -*- coding: utf-8 -*-
"""群级永久黑名单（ban-g）—— 主程序 / 中控台共用。

设计要点：
  · 持久化 data/banned_groups.json：{群标识: {reason, added_at, operator, protocol, raw_group_id}}
  · 写操作走 asyncio.Lock 串行 + 临时文件原子替换，进程内绝无半写状态
  · 热路径检查走内存缓存（零 IO）；文件被外部改动时按 mtime 自动热加载
  · 只看"群"这一个维度：不影响用户黑名单、不影响其他群
"""
import asyncio
import json
import os
import time
from datetime import datetime

_BASE = os.path.dirname(os.path.abspath(__file__))
STORE_PATH = os.path.join(_BASE, "data", "banned_groups.json")
AUDIT_LOG_PATH = os.path.join(_BASE, "data", "logs", "group_ban_audit.log")

_lock = None            # asyncio.Lock，惰性创建
_lock_loop = None       # 记录绑定的 event loop，避免跨 loop 复用报错
_cache = None           # {key: record}
_cache_mtime = -1.0
_cache_checked_at = 0.0
_CACHE_TTL = 1.0        # 秒：最多每秒 stat 一次，避免每条消息都读盘


def _get_lock():
    """每个 event loop 用独立锁（web 中控台线程与主程序 loop 不共用）。"""
    global _lock, _lock_loop
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if _lock is None or _lock_loop is not loop:
        _lock = asyncio.Lock()
        _lock_loop = loop
    return _lock


def run_sync(coro):
    """在没有运行中事件循环的线程里执行黑名单协程（中控台独立进程场景）。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    raise RuntimeError("当前线程已有运行中的事件循环，请走 _run_coro")


# ==================== 读 / 写（同步底层，调用方持锁）====================
def _read_file():
    """读取扁平映射 {群标识: {reason, added_at, operator, protocol, raw_group_id}}。"""
    try:
        with open(STORE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        print(f"[群黑名单] ⚠️ 读取 {os.path.basename(STORE_PATH)} 失败（按空表处理，保留原文件）: {type(e).__name__}: {e}")
        return {}
    if not isinstance(data, dict):
        print(f"[群黑名单] ⚠️ {os.path.basename(STORE_PATH)} 顶层不是对象，按空表处理")
        return {}
    # 兼容早期误写成 {"groups": {...}} 的形态；本规格要求扁平映射。
    if set(data.keys()) == {"groups"} and isinstance(data.get("groups"), dict):
        data = data["groups"]
    out = {}
    for key, value in data.items():
        if isinstance(value, dict):
            out[str(key)] = {
                "reason": str(value.get("reason") or ""),
                "added_at": str(value.get("added_at") or ""),
                "operator": str(value.get("operator") or ""),
                "protocol": str(value.get("protocol") or ""),
                "raw_group_id": str(value.get("raw_group_id") or ""),
            }
    return out


def _write_file(records):
    _dir = os.path.dirname(STORE_PATH)
    if _dir:
        os.makedirs(_dir, exist_ok=True)
    tmp = STORE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(records, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, STORE_PATH)
    global _cache, _cache_mtime, _cache_checked_at
    _cache = {k: dict(v) for k, v in records.items()}
    try:
        _cache_mtime = os.path.getmtime(STORE_PATH)
    except OSError:
        _cache_mtime = -1.0
    _cache_checked_at = time.time()


def _ensure_cache(force=False):
    """热路径读缓存；文件 mtime 变化（含外部手工编辑）自动重载。"""
    global _cache, _cache_mtime, _cache_checked_at
    now = time.time()
    if _cache is not None and not force and (now - _cache_checked_at) < _CACHE_TTL:
        return _cache
    _cache_checked_at = now
    try:
        mtime = os.path.getmtime(STORE_PATH)
    except OSError:
        mtime = -1.0
    if force or _cache is None or mtime != _cache_mtime:
        _cache = _read_file()
        _cache_mtime = mtime
    return _cache


def _append_audit_sync(line: str):
    try:
        _dir = os.path.dirname(AUDIT_LOG_PATH)
        if _dir:
            os.makedirs(_dir, exist_ok=True)
        with open(AUDIT_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError as e:
        print(f"[群黑名单] ⚠️ 审计日志写入失败: {type(e).__name__}: {e}")


async def _audit(action, key, operator, reason=""):
    line = (f"{datetime.now().astimezone().isoformat(timespec='seconds')} | {action} | "
            f"group={key} | operator={operator or '-'} | reason={reason or '-'}")
    await asyncio.to_thread(_append_audit_sync, line)


# ==================== 标识匹配 ====================
def _fake_id_of(openid):
    """group_openid → 主程序内部假群号（与 official_bot_adapter.openid_to_int 保持一致）。"""
    try:
        from official_bot_adapter import openid_to_int
        return str(openid_to_int(str(openid)))
    except Exception:
        import hashlib
        return str(abs(int(hashlib.md5(str(openid).encode()).hexdigest()[:10], 16)))


def _identity_set(group_openid=None, group_id=None):
    ids = set()
    for raw in (group_openid, group_id):
        value = str(raw or "").strip()
        if value:
            ids.add(value)
    if group_openid:
        try:
            ids.add(_fake_id_of(group_openid))
        except Exception:
            pass
    return ids


def is_group_banned(group_openid=None, group_id=None) -> bool:
    """同步热路径检查：命中返回 True。任一异常都打印原因并按"未命中"放行。"""
    try:
        ids = _identity_set(group_openid, group_id)
        if not ids:
            return False
        records = _ensure_cache()
        if not records:
            return False
        for key, record in records.items():
            if key in ids:
                return True
            raw = str(record.get("raw_group_id") or "").strip()
            if raw and raw in ids:
                return True
        return False
    except Exception as e:
        print(f"[群黑名单] ⚠️ 检查异常（本次放行）: {type(e).__name__}: {e}")
        return False


def _find_existing(records, target, resolved_openid=""):
    ids = {str(target).strip()} if target else set()
    resolved = str(resolved_openid or "").strip()
    if resolved:
        ids.add(resolved)
        try:
            ids.add(_fake_id_of(resolved))
        except Exception:
            pass
    for key, record in records.items():
        if key in ids:
            return key
        raw = str(record.get("raw_group_id") or "").strip()
        if raw and raw in ids:
            return key
    return ""


def list_banned_sync():
    """同步列出全部记录（供中控台 GET 使用）。"""
    try:
        records = _ensure_cache(force=True)
    except Exception as e:
        print(f"[群黑名单] ⚠️ 列出失败: {type(e).__name__}: {e}")
        return []
    return [dict(key=key, **record) for key, record in sorted(records.items())]


async def list_banned():
    async with _get_lock():
        return list_banned_sync()


async def ban_group(target, reason="", operator="", protocol="", resolved_openid="", raw_group_id=""):
    """加入群黑名单。返回 {ok, changed, key, record, message}。"""
    _target = str(target or "").strip()
    if not _target:
        return {"ok": False, "changed": False, "message": "❌ 缺少群号或 group_openid"}
    _operator = str(operator or "").strip() or "未知"
    _reason = str(reason or "").strip()
    _raw = str(raw_group_id or "").strip() or (_target if _target.isdigit() else "")
    _resolved = str(resolved_openid or "").strip()
    _key = _resolved or _target
    _protocol = str(protocol or "").strip() or ("official" if (_resolved or not _target.isdigit()) else "onebot")
    async with _get_lock():
        records = _ensure_cache(force=True)
        exist = _find_existing(records, _target, _resolved)
        if exist:
            return {"ok": True, "changed": False, "key": exist, "record": records.get(exist),
                    "message": f"⚠️ 群 {exist} 已在黑名单中（无需重复封禁）"}
        record = {
            "reason": _reason,
            "added_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "operator": _operator,
            "protocol": _protocol,
            "raw_group_id": _raw,
        }
        records[_key] = record
        try:
            _write_file(records)
        except OSError as e:
            return {"ok": False, "changed": False, "message": f"❌ 群黑名单保存失败（未写入）: {type(e).__name__}: {e}"}
        await _audit("ban", _key, _operator, _reason)
        return {"ok": True, "changed": True, "key": _key, "record": record,
                "message": f"✅ 已将群 {_key} 加入黑名单"}


async def unban_group(target, operator=""):
    """移出群黑名单。返回 {ok, changed, key, record, message}。"""
    _target = str(target or "").strip()
    if not _target:
        return {"ok": False, "changed": False, "message": "❌ 缺少群号或 group_openid"}
    _operator = str(operator or "").strip() or "未知"
    async with _get_lock():
        records = _ensure_cache(force=True)
        key = _find_existing(records, _target)
        if not key:
            return {"ok": True, "changed": False, "message": f"⚠️ 群 {_target} 不在群黑名单中"}
        record = records.pop(key)
        try:
            _write_file(records)
        except OSError as e:
            return {"ok": False, "changed": False, "message": f"❌ 群黑名单保存失败（未变更）: {type(e).__name__}: {e}"}
        await _audit("unban", key, _operator, record.get("reason") or "")
        return {"ok": True, "changed": True, "key": key, "record": record,
                "message": f"✅ 已将群 {key} 移出黑名单"}


async def log_event(action, group_openid="", operator="", note=""):
    """记录 GROUP_ADD_ROBOT / GROUP_DEL_ROBOT 等事件（不改黑名单）。"""
    await _audit(action, str(group_openid or "-"), operator, note)


def log_event_sync(action, group_openid="", operator="", note=""):
    """同步版审计（消息热路径内联调用，只做一次追加写，不阻塞事件循环太久）。"""
    try:
        _append_audit_sync(
            f"{datetime.now().astimezone().isoformat(timespec='seconds')} | {action} | "
            f"group={group_openid or '-'} | operator={operator or '-'} | reason={note or '-'}")
    except Exception as e:
        print(f"[群黑名单] ⚠️ 同步审计失败: {type(e).__name__}: {e}")


def remember_identity(group_openid, group_id):
    """已有黑名单记录缺 raw_group_id 时补齐（便于按群号解封），不改其他字段。"""
    _openid = str(group_openid or "").strip()
    _gid = str(group_id or "").strip()
    if not _openid or not _gid or _gid == _openid:
        return
    try:
        records = _ensure_cache(force=True)
        key = _find_existing(records, _gid, _openid)
        if not key:
            return
        record = records.get(key)
        if record is not None and not str(record.get("raw_group_id") or "").strip():
            record["raw_group_id"] = _gid
            _write_file(records)
    except Exception as e:
        print(f"[群黑名单] ⚠️ 补写 raw_group_id 失败: {type(e).__name__}: {e}")

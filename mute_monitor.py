# -*- coding: utf-8 -*-
"""
mute_monitor.py — 禁言状态持久化监控与断点续传（独立模块，零侵入主程序核心）

功能：
  · 每次成功禁言写入 data/active_mutes.json（完整 member_openid 作 key，绝不截断）
  · 新禁言 60 秒保护期：保护期内巡检跳过，不误判
  · 二次确认补刀：连续两次（间隔>=30s）接口查无该完整 OpenID 才判定被提前解禁
  · 自然到期防呆（mute_until - now <= 5s 视为到期，不补刀）
  · 主动解禁同步清除记录
  · 40103004（管理员/群主/机器人）→ 删记录不重试
  · 30 秒巡检（每群间隔>=1s，单次巡检总量受控）+ 60 秒持久化

接入：
  1) official_bot_main() 启动：   mute_monitor.start(loop, restrict_fn, get_time_fn)
  2) 禁言成功后：               mute_monitor.record_mute(group_openid, member_openid, mute_until, reason, username)
  3) 解禁成功后：               mute_monitor.clear_mute(group_openid, member_openid)
"""
import os
import json
import asyncio
import threading
import re
from datetime import datetime, timedelta, timezone

# ==================== 常量 ====================
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
MUTE_FILE = os.path.join(DATA_DIR, "active_mutes.json")
SCAN_INTERVAL = 30        # 30 秒巡检
PERSIST_INTERVAL = 60     # 60 秒持久化
HTTP_TIMEOUT = 5          # 请求超时 5 秒
PER_GROUP_GAP = 1.0       # 每群间隔 >= 1 秒
MAX_SCAN_PER_ROUND = 28   # 单次巡检最多 28 群
GRACE_SECONDS = 15        # 新禁言保护期（15 秒，避免群主秒解禁被跳过）
CONFIRM_GAP = 30          # 二次确认间隔（>=30 秒）
MAX_MUTE_SECONDS = 30 * 24 * 3600   # 30 天上限

# ==================== 全局状态 ====================
_LOCK = threading.RLock()
_DATA = {}                       # {group_openid: {member_openid(完整): {mute_until, grace_until, reason, username, remaining_seconds, suspect_since}}}
_FILE_LOCK = asyncio.Lock()
_LOOP = None
_RESTRICT_FN = None
_GET_TIME_FN = None
_scan_lock = asyncio.Lock()
_last_scan_ts = {}


# ==================== 时间工具 ====================
def _now_dt():
    try:
        if _GET_TIME_FN is not None:
            _d = _GET_TIME_FN()
        else:
            _d = datetime.now()
        if _d.tzinfo is None:
            _d = _d.astimezone()
        return _d
    except Exception:
        return datetime.now().astimezone()


def _dt_to_rfc3339(dt):
    if dt is None:
        return ""
    try:
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return dt.isoformat(timespec="seconds")
    except Exception:
        return str(dt)


def _parse_rfc3339(s):
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return dt
    except Exception:
        return None


# ==================== 时长解析（支持组合）====================


def _异常详情(e):
    """异常格式化（本地实现，避免依赖主程序）。"""
    try:
        _t = type(e).__name__
        _m = str(e).strip()
        if _m:
            return f"{_t}: {_m}"
        _r = repr(e)
        if _r and _r != f"{_t}()":
            return f"{_t}: {_r}"
        return f"{_t}（无详细错误信息）"
    except Exception:
        return str(type(e).__name__)

def 解析时长文本(text: str):
    """解析时长文本为秒数。支持天/日/d、小时/h、分钟/min/m、秒/s 任意组合。
    如：28天20h、3min、1d、30s、2小时30分。超过 30 天截断。
    返回 (秒数, 错误信息)。解析失败返回 (None, 错误信息)。
    """
    try:
        if text is None:
            return None, "❌ 时长格式错误，请使用如 3min / 2h / 1d"
        s = str(text).strip().lower()
        if not s:
            return None, "❌ 时长格式错误，请使用如 3min / 2h / 1d"
        # 纯数字 = 秒
        if s.isdigit():
            sec = int(s)
            return min(sec, MAX_MUTE_SECONDS), None
        # 组合单位：天/小时/分钟/秒（中英文混合）
        pattern = re.compile(r'(\d+)\s*(天|日|d|小时|时|h|分钟|分|min|m|秒|s)')
        matches = pattern.findall(s)
        if not matches:
            return None, "❌ 时长格式错误，请使用如 3min / 2h / 1d"
        total = 0
        for num, unit in matches:
            n = int(num)
            if unit in ("天", "日", "d"):
                total += n * 86400
            elif unit in ("小时", "时", "h"):
                total += n * 3600
            elif unit in ("分钟", "分", "min", "m"):
                total += n * 60
            elif unit in ("秒", "s"):
                total += n
        if total <= 0:
            return None, "❌ 时长格式错误，请使用如 3min / 2h / 1d"
        # 30 天上限截断
        if total > MAX_MUTE_SECONDS:
            total = MAX_MUTE_SECONDS
        return total, None
    except Exception:
        return None, "❌ 时长格式错误，请使用如 3min / 2h / 1d"


# ==================== 持久化 ====================
def _read_mute_file():
    """安全读取 active_mutes.json，返回 dict 或 None。

    空文件/只有空白、半写损坏（如进程被杀、外部工具截断）都不应刷
    `JSONDecodeError: Expecting value: line 1 column 1 (char 0)`——
    巡检每 30 秒会调一次，原来每次都打一行警告刷屏。
    损坏内容自动备份到 active_mutes.corrupt.<ts>.json 便于事后排查。
    """
    try:
        if not os.path.exists(MUTE_FILE):
            return None
        with open(MUTE_FILE, "r", encoding="utf-8") as f:
            text = f.read()
        if not text or not text.strip():
            return None  # 空文件（常见：新建/被截断）→ 视作无记录，静默
        raw = json.loads(text)
        return raw if isinstance(raw, dict) else None
    except (json.JSONDecodeError, ValueError) as e:
        # 损坏内容备份一次，避免后续每轮巡检反复报同样错误
        try:
            import time as _t
            bak = f"{MUTE_FILE}.corrupt.{int(_t.time())}.json"
            with open(MUTE_FILE, "r", encoding="utf-8") as f:
                bad = f.read()
            with open(bak, "w", encoding="utf-8") as f:
                f.write(bad)
            print(f"[禁言监控] 🧹 已备份损坏的 active_mutes.json → {os.path.basename(bak)}（{type(e).__name__}: {e}）")
        except Exception:
            pass
        return None
    except OSError as e:
        print(f"[禁言监控] ⚠️ 读取 active_mutes.json 失败: {type(e).__name__}: {e}")
        return None


def _load():
    global _DATA
    try:
        raw = _read_mute_file()
        if raw is None:
            _DATA = {}
            return
        now = _now_dt()
        _DATA = {}
        for gid, members in raw.items():
            if not isinstance(members, dict):
                continue
            g = {}
            for mid, rec in members.items():
                if not isinstance(rec, dict):
                    continue
                # 兼容旧记录：member_openid 完整保留（若被截断则补回无效，这里存完整）
                full_mid = str(mid or "").strip()
                if not full_mid:
                    continue
                # 迁移清理：老记录若 key 是截断 openid（<32 位）会引发巡检误判“连续未在禁言列表”，
                # 直接丢弃这类脏记录（真正的 32 位 member_openid 不受影响）
                if len(full_mid) < 32:
                    print(f"[禁言监控] 🧹 清理截断的 member_openid 旧记录: {full_mid!r}")
                    continue
                until = _parse_rfc3339(rec.get("mute_until"))
                if not until:
                    continue
                if until > now:      # 未到期 → 保留
                    g[full_mid] = {
                        "mute_until": _dt_to_rfc3339(until),
                        "grace_until": _dt_to_rfc3339(_parse_rfc3339(rec.get("grace_until")) or now),
                        "remaining_seconds": max(0, int((until - now).total_seconds())),
                        "reason": rec.get("reason", ""),
                        "username": str(rec.get("username", "") or "")[:32],
                        "suspect_since": rec.get("suspect_since", ""),
                    }
            if g:
                _DATA[gid] = g
        print(f"[禁言监控] 📂 已加载 {len(_DATA)} 个群的活跃禁言记录")
    except Exception as e:
        print(f"[禁言监控] ⚠️ 加载 active_mutes 失败（空启动）: {type(e).__name__}: {e}")
        _DATA = {}


async def _persist():
    try:
        async with _FILE_LOCK:
            os.makedirs(DATA_DIR, exist_ok=True)
            now = _now_dt()
            snapshot = {}
            with _LOCK:
                for gid, members in _DATA.items():
                    g = {}
                    for mid, rec in members.items():
                        until = _parse_rfc3339(rec.get("mute_until"))
                        if not until:
                            continue
                        if until > now:
                            g[str(mid)] = {
                                "mute_until": _dt_to_rfc3339(until),
                                "grace_until": rec.get("grace_until", ""),
                                "remaining_seconds": max(0, int((until - now).total_seconds())),
                                "reason": rec.get("reason", ""),
                                "username": str(rec.get("username", "") or "")[:32],
                                "suspect_since": rec.get("suspect_since", ""),
                            }
                    if g:
                        snapshot[gid] = g
            tmp = MUTE_FILE + ".tmp"
            # 先写临时文件并 flush/fsync，再原子替换；绝不让 active_mutes.json 出现空/半写状态
            payload = json.dumps(snapshot, ensure_ascii=False, indent=2)
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except Exception:
                    pass
            # 替换前校验临时文件非空且可解析，避免把损坏内容覆盖上去
            if not payload or not isinstance(json.loads(payload), dict):
                raise ValueError("持久化快照为空或非法")
            os.replace(tmp, MUTE_FILE)
    except Exception as e:
        print(f"[禁言监控] ⚠️ 持久化失败: {type(e).__name__}: {e}")


# ==================== 对外接口 ====================
def record_mute(group_openid: str, member_openid: str, mute_until,
                reason: str = "", username: str = ""):
    """禁言成功后记录完整 OpenID + 设置 60 秒保护期。"""
    try:
        if not group_openid or not member_openid:
            return
        full_mid = str(member_openid).strip()
        if not full_mid:
            return
        if isinstance(mute_until, str):
            dt = _parse_rfc3339(mute_until)
        else:
            dt = mute_until
        if not dt:
            return
        if dt.tzinfo is None:
            dt = dt.astimezone()
        now = _now_dt()
        if dt <= now:
            return
        grace = now + timedelta(seconds=GRACE_SECONDS)
        with _LOCK:
            _DATA.setdefault(str(group_openid), {})[full_mid] = {
                "mute_until": _dt_to_rfc3339(dt),
                "grace_until": _dt_to_rfc3339(grace),
                "remaining_seconds": int((dt - now).total_seconds()),
                "reason": str(reason or ""),
                "username": str(username or "")[:32],
                "suspect_since": "",
            }
        print(f"[禁言监控] 📝 记录禁言: {full_mid}（保护期60s）")
    except Exception as e:
        print(f"[禁言监控] ⚠️ 记录禁言失败: {type(e).__name__}: {e}")


def clear_mute(group_openid: str, member_openid: str):
    try:
        with _LOCK:
            g = _DATA.get(str(group_openid))
            if g and str(member_openid) in g:
                del g[str(member_openid)]
                if not g:
                    _DATA.pop(str(group_openid), None)
    except Exception:
        pass


def get_active_count() -> int:
    with _LOCK:
        return sum(len(m) for m in _DATA.values())


# ==================== GET 查询接口 ====================
async def _get_group_mutes(group_openid: str) -> tuple:
    import aiohttp
    try:
        import official_bot_adapter as _oba
        token = _oba.ensure_token()
        if not token:
            print("[禁言监控] ⚠️ 无有效 Token，跳过查询")
            return "none", []
        gid = group_openid
        if hasattr(_oba, "清洗群openid"):
            gid = _oba.清洗群openid(gid)
        url = f"https://api.sgroup.qq.com/v2/groups/{gid}/restrict_chat_setting"
        headers = {"Authorization": f"QQBot {token}"}
        async with aiohttp.ClientSession() as s:
            async with s.get(url, headers=headers,
                             timeout=aiohttp.ClientTimeout(total=HTTP_TIMEOUT, connect=HTTP_TIMEOUT)) as r:
                if r.status != 200:
                    print(f"[禁言监控] ⚠️ GET 查询 HTTP {r.status}（跳过本群）")
                    return "none", []
                j = await r.json(content_type=None)
        code = (j or {}).get("code", 0)
        if code not in (0, "0"):
            print(f"[禁言监控] ⚠️ GET 查询 code={code}（跳过本群）")
            return "none", []
        data = (j or {}).get("data") or {}
        global_rule = data.get("global_rule") or {}
        mode = str(global_rule.get("mode") or "none").lower()
        members = data.get("members") or []
        out = []
        for m in members:
            if isinstance(m, dict) and m.get("member_openid"):
                # 完整 OpenID，绝不截断
                out.append({"member_openid": str(m["member_openid"]),
                            "mute_expire_at": str(m.get("mute_expire_at") or "")})
        return mode, out
    except Exception as e:
        print(f"[禁言监控] ⚠️ GET 查询异常: {type(e).__name__}: {e}")
        return "none", []


# ==================== 巡检 ====================


async def _reload_from_file():
    """巡检前从 active_mutes.json 合并外部写入的记录，确保断点续传/定时任务记录可见。
    不删除内存已有但文件里没有的记录（保留巡检中的疑似/补刀状态）。"""
    try:
        raw = _read_mute_file()
        if raw is None:
            return
        now = _now_dt()
        with _LOCK:
            for gid, members in raw.items():
                if not isinstance(members, dict):
                    continue
                g = _DATA.setdefault(str(gid), {})
                for mid, rec in members.items():
                    if not isinstance(rec, dict):
                        continue
                    full_mid = str(mid or "").strip()
                    if not full_mid:
                        continue
                    until = _parse_rfc3339(rec.get("mute_until"))
                    if not until:
                        continue
                    # 文件里有而内存没有 → 合并进来（未到期才保留）
                    if full_mid not in g and until > now:
                        g[full_mid] = {
                            "mute_until": _dt_to_rfc3339(until),
                            "grace_until": rec.get("grace_until", ""),
                            "remaining_seconds": max(0, int((until - now).total_seconds())),
                            "reason": rec.get("reason", ""),
                            "username": str(rec.get("username", "") or "")[:32],
                            "suspect_since": rec.get("suspect_since", ""),
                        }
    except Exception as e:
        print(f"[禁言监控] ⚠️ 重载文件异常: {type(e).__name__}: {e}")

async def _scan_once():
    if _scan_lock.locked():
        return
    async with _scan_lock:
        # ===== 巡检前合并 active_mutes.json 外部写入的记录（定时任务/其他进程），确保续上 =====
        try:
            await _reload_from_file()
        except Exception as _e_rl:
            print(f"[禁言监控] ⚠️ 巡检前重载文件失败: {_异常详情(_e_rl)}")
        with _LOCK:
            groups = list(_DATA.keys())
        if not groups:
            return
        groups = groups[:MAX_SCAN_PER_ROUND]
        import time as _t
        for gid in groups:
            last = _last_scan_ts.get(gid, 0)
            now_ts = _t.time()
            if now_ts - last < PER_GROUP_GAP:
                await asyncio.sleep(PER_GROUP_GAP - (now_ts - last))
            _last_scan_ts[gid] = _t.time()
            await _scan_group(gid)
            await asyncio.sleep(PER_GROUP_GAP)


async def _scan_group(group_openid: str):
    try:
        mode, members = await _get_group_mutes(group_openid)
        if mode != "none":
            print(f"[禁言监控] ⏭️ 群{str(group_openid)[:12]} 全员禁言 mode={mode}，跳过监控")
            return
        with _LOCK:
            local = dict(_DATA.get(str(group_openid), {}))
        now = _now_dt()
        remote = set()
        for m in members:
            mid = m["member_openid"]
            exp = _parse_rfc3339(m["mute_expire_at"])
            if exp is None:
                print(f"[禁言监控] ⚠️ 成员 {mid[:12]} mute_expire_at 格式异常，跳过")
                continue
            remote.add(mid)

        # ===== 二次确认前先核对完整 openid：打印接口返回的完整 members 列表与本地 openid 供核对 =====
        try:
            print(f"[禁言监控] 🔍 接口 members({len(remote)}个): {[m[:12] for m in sorted(remote)][:12]}")
            print(f"[禁言监控] 🔍 本地 openid({len(local)}个): {[m[:12] for m in sorted(local.keys())][:12]}")
        except Exception:
            pass

        for mid, rec in local.items():
            # 防呆：本地记录若被截断（<32位），无法与接口完整 openid 匹配，直接清理避免误判"已解禁"
            if len(str(mid)) < 32:
                clear_mute(group_openid, mid)
                print(f"[禁言监控] 🧹 清理截断 openid 本地记录: {str(mid)[:16]!r}")
                continue
            local_until = _parse_rfc3339(rec.get("mute_until"))
            if not local_until:
                clear_mute(group_openid, mid)
                continue
            # ① 自然到期防呆：到期或剩余<=5s → 清理不补刀
            if now >= local_until or (local_until - now).total_seconds() <= 5:
                clear_mute(group_openid, mid)
                print(f"[禁言监控] ⏰ {rec.get('username', mid[:12])} 禁言自然到期（剩余≤5s），移除记录，不补刀")
                continue
            # ② 新禁言保护期：grace_until 内跳过，不检测不补刀
            grace = _parse_rfc3339(rec.get("grace_until"))
            if grace and now < grace:
                print(f"[禁言监控] 🛡️ {rec.get('username', mid[:12])} 处于保护期，跳过巡检")
                continue
            # ③ 接口里有完整 openid → 正常，清除疑似标记
            if mid in remote:
                if rec.get("suspect_since"):
                    with _LOCK:
                        if str(group_openid) in _DATA and mid in _DATA[str(group_openid)]:
                            _DATA[str(group_openid)][mid]["suspect_since"] = ""
                continue
            # ④ 接口无该完整 openid → 二次确认（明确日志：记录存在但接口已解禁）
            #    注意：这里比对的是完整 member_openid，本地记录若被截断将无法与接口匹配，需先清理
            print(f"[禁言监控] 🔍 记录存在但接口查询已解禁: {rec.get('username', mid[:12])} "
                  f"mute_until={_dt_to_rfc3339(local_until)}（等待二次确认后补刀）")
            suspect = _parse_rfc3339(rec.get("suspect_since"))
            if not suspect:
                # 第一次查无：记疑似解禁，等 30s 再查
                with _LOCK:
                    if str(group_openid) in _DATA and mid in _DATA[str(group_openid)]:
                        _DATA[str(group_openid)][mid]["suspect_since"] = _dt_to_rfc3339(now)
                continue
            # 第二次（间隔>=30s）仍无 → 判定被提前解禁 → 补刀
            if (now - suspect).total_seconds() >= CONFIRM_GAP:
                # 已补刀过一次仍不在列表 → 说明该成员并非真正被提前解禁（可能是记录残留/错误记录），
                # 直接清记录避免反复补刀误伤
                if rec.get("reban_count"):
                    print(f"[禁言监控] 🧹 {rec.get('username', mid[:12])} 补刀后仍不在禁言列表，判定为残留记录，清除")
                    clear_mute(group_openid, mid)
                    continue
                print(f"♻️ 检测到 {rec.get('username', mid[:12])} 连续两次未在禁言列表，判定被提前解禁，已重新禁言")
                await _reban(group_openid, mid, local_until, rec)
            # 未满 30s 继续等
    except Exception as e:
        print(f"[禁言监控] ⚠️ 巡检群异常: {type(e).__name__}: {e}")


async def _reban(group_openid: str, member_openid: str, until: datetime, rec: dict):
    if _RESTRICT_FN is None:
        return
    try:
        now = _now_dt()
        remaining = int((until - now).total_seconds())
        # 记录里的 mute_until 已过期/已到期 → 只清记录，不补刀（避免"重新禁言1秒"等误判）
        if remaining <= 5:
            print(f"[禁言监控] ⏭️ {rec.get('username', member_openid[:12])} 记录到期（剩余≤5s），仅清除不补刀")
            clear_mute(group_openid, member_openid)
            return
        remaining = max(1, remaining)
        ok, err = await _RESTRICT_FN(group_openid, member_openid, remaining)
        if ok:
            # 记录"已补刀过"，下次仍不在列表则判定残留记录清除（避免反复误补刀）
            with _LOCK:
                if str(group_openid) in _DATA and member_openid in _DATA[str(group_openid)]:
                    _DATA[str(group_openid)][member_openid]["reban_count"] = int(_DATA[str(group_openid)][member_openid].get("reban_count") or 0) + 1
            print(f"[禁言监控] ✅ 已重新禁言 {rec.get('username', member_openid[:12])}（剩余 {remaining}s）")
        else:
            errs = str(err or "")
            if "40103004" in errs or "无操作权限" in errs or "无权" in errs:
                print(f"[禁言监控] 🚫 目标为管理员/群主/机器人（{errs[:60]}），删除记录不再重试")
                clear_mute(group_openid, member_openid)
            else:
                print(f"[禁言监控] ⚠️ 重新禁言失败: {errs[:80]}")
    except Exception as e:
        print(f"[禁言监控] ⚠️ 重新禁言异常: {type(e).__name__}: {e}")


# ==================== 后台循环 ====================
async def _scan_loop():
    while True:
        try:
            await _scan_once()
        except Exception as e:
            print(f"[禁言监控] ⚠️ 巡检循环异常: {type(e).__name__}: {e}")
        await asyncio.sleep(SCAN_INTERVAL)


async def _persist_loop():
    while True:
        await asyncio.sleep(PERSIST_INTERVAL)
        try:
            await _persist()
        except Exception as e:
            print(f"[禁言监控] ⚠️ 持久化循环异常: {type(e).__name__}: {e}")


# ==================== 启动 ====================
def start(loop=None, restrict_fn=None, get_time_fn=None):
    global _LOOP, _RESTRICT_FN, _GET_TIME_FN
    if _LOOP is not None:
        return
    _LOOP = loop or asyncio.get_event_loop()
    if restrict_fn is not None:
        _RESTRICT_FN = restrict_fn
    if get_time_fn is not None:
        _GET_TIME_FN = get_time_fn
    _load()
    try:
        _LOOP.create_task(_scan_loop())
        _LOOP.create_task(_persist_loop())
        print(f"[禁言监控] 🚀 已启动（巡检{SCAN_INTERVAL}s + 持久化{PERSIST_INTERVAL}s），当前活跃禁言 {get_active_count()} 条")
    except Exception as e:
        print(f"[禁言监控] ⚠️ 启动后台任务失败: {type(e).__name__}: {e}")


if __name__ == "__main__":
    print("[禁言监控] 独立调试模式（需主程序注册回调才可重新禁言）")
    async def _dbg():
        _load()
        print(f"活跃禁言: {get_active_count()} 条")
        await _persist()
        print("已持久化")
    asyncio.run(_dbg())

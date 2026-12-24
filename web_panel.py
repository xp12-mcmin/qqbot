# -*- coding: utf-8 -*-
"""
web_panel.py — 本地群消息网页中控台（独立模块，零侵入主程序核心）

特性：
  · 只监听 127.0.0.1:3001（本地回环），绝不对外网开放
  · 密码登录（HMAC-SHA256 加盐哈希存储，绝不存明文；首次访问引导注册）
  · 内存环形缓存最近 500 条群消息
  · 撤回 / 发送操作走主程序现有官方 API 封装（由主程序注册回调）
  · 崩溃不影响主程序（daemon 线程 + 全程 try/except）

主程序接入（共 2 处，均不破坏核心逻辑）：
  1) official_bot_main() 内注册： web_panel.start(loop, recall_fn, send_fn, group_openid_resolver)
  2) 消息接收处钩子：          web_panel.push_message(onebot)
"""
import os
import json
import hmac
import hashlib
import time
import base64
import secrets
import threading
import queue
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

# ==================== 常量 ====================
HOST = "127.0.0.1"
# 端口：默认 8088，可用环境变量 WEB_PANEL_PORT 覆盖（便于测试/部署避开端口冲突）
PORT = int(os.environ.get("WEB_PANEL_PORT", "8088") or 8088)
MAX_MESSAGES = 2000         # 缓存上限（内存+日志历史，最多约 2000 条）
LOG_HISTORY_LINES = 500     # 启动时从 group_messages.log 恢复的历史条数
SALT_BYTES = 16
CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "logs", "group_messages.log")


def _get_bot_avatar():
    """读取 config.json 里的 BOT_AVATAR（机器人头像 URL），没有则空（前端用默认占位）。"""
    try:
        if os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            return str(cfg.get("BOT_AVATAR") or cfg.get("bot_avatar") or "") or ""
    except Exception:
        pass
    return ""

# ==================== 全局状态 ====================
_sessions = set()           # 已登录的 session token
_msgs = []                  # 环形消息缓存
_msg_seq = [0]              # 消息序号：为无 msg_id 的消息生成唯一合成 id（供增量刷新定位）
_lock = threading.Lock()
_queue = queue.Queue()      # 消息推送队列
_srv = None                 # HTTP server
_loop = None                # 主事件循环
_recall_fn = None           # 撤回回调
_mute_fn = None             # 禁言回调
_send_fn = None             # 发送回调
_group_openid_resolver = None  # 数字群号 -> group_openid


# ==================== 密码哈希（HMAC-SHA256 加盐，不存明文）====================
def _load_password_hash():
    """从 config.json 读取密码哈希，格式：salt_base64:hash_hex。未设置返回 ""。"""
    try:
        cfg = {}
        if os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        return str(cfg.get("web_panel_password_hash", "") or "")
    except Exception:
        return ""


def _save_password_hash(salt_b64: str, hash_hex: str):
    """把密码哈希写入 config.json（salt_base64:hash_hex）。"""
    try:
        cfg = {}
        if os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        cfg["web_panel_password_hash"] = f"{salt_b64}:{hash_hex}"
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        return True
    except Exception as e:
        print(f"[中控台] ⚠️ 保存密码哈希失败: {e}")
        return False


def _hash_password(password: str, salt_b64: str = None) -> tuple:
    """HMAC-SHA256 加盐哈希。返回 (salt_base64, hash_hex)。"""
    if salt_b64 is None:
        salt = os.urandom(SALT_BYTES)
        salt_b64 = base64.b64encode(salt).decode("ascii")
    else:
        salt = base64.b64decode(salt_b64.encode("ascii"))
    digest = hmac.new(salt, password.encode("utf-8"), hashlib.sha256).hexdigest()
    return salt_b64, digest


def is_registered() -> bool:
    """是否已设置密码。"""
    return bool(_load_password_hash())


def register_password(password: str) -> bool:
    """首次设置密码（无密码时才允许）。返回成功与否。"""
    if not password or len(password) < 4:
        return False
    if is_registered():
        return False
    salt_b64, h = _hash_password(password)
    return _save_password_hash(salt_b64, h)


def verify_password(password: str) -> bool:
    """校验密码。失败静默。"""
    stored = _load_password_hash()
    if not stored:
        return False
    try:
        salt_b64, expect = stored.split(":", 1)
        _, got = _hash_password(password, salt_b64)
        return hmac.compare_digest(got, expect)
    except Exception:
        return False


def _new_session() -> str:
    """生成一个新会话 token 并登记。"""
    sid = secrets.token_hex(24)
    _sessions.add(sid)
    return sid


def _valid_session(sid: str) -> bool:
    return bool(sid) and sid in _sessions


# ==================== 合并转发解析 ====================
def _parse_merged_forward(content: str):
    """识别并解析合并转发/群聊记录文本为内部消息列表。

    输入样例：
        [群聊的聊天记录]
        === 消息 1 ===
        [消息内容] ...
        [发送者] nick
        [附件1] 类型:图片 文件名:x.jpg 尺寸:1920x863 大小:141.5KB URL:https://...
    返回 [ {sender, text, type, attachments:[{type,file,size,dims,url}]}, ... ]，非合并转发返回 []。
    """
    import re as _re
    try:
        c = (content or "").replace("\\n", "\n").replace("\r", "")
        if "[群聊的聊天记录]" not in c and "=== 消息 " not in c:
            return []
        # 按 "=== 消息 N ===" 切段
        sections = _re.split(r"=== 消息 \d+ ===", c)
        result = []
        for _sec in sections:
            _sec = _sec.strip()
            if not _sec:
                continue
            sender = ""
            text_parts = []
            attachments = []
            for _line in _sec.split("\n"):
                _line = _line.strip()
                if not _line:
                    continue
                if _line.startswith("[发送者]"):
                    sender = _line[len("[发送者]"):].strip()
                elif _line.startswith("[消息内容]"):
                    text_parts.append(_line[len("[消息内容]"):].strip())
                elif _line.startswith("[附件") and "类型:" in _line:
                    # 附件行：类型:图片 文件名:x 尺寸:.. 大小:.. URL:..
                    _att = {"type": "", "file": "", "size": "", "dims": "", "url": ""}
                    _body = _line[_line.find("类型:"):]
                    _mt = _re.search(r"类型:([^\s]+)", _body)
                    _mf = _re.search(r"文件名:([^\s]+)", _body)
                    _md = _re.search(r"尺寸:([^\s]+)", _body)
                    _ms = _re.search(r"大小:([^\s]+)", _body)
                    _mu = _re.search(r"URL:(\S+)", _body)
                    if _mt: _att["type"] = _mt.group(1)
                    if _mf: _att["file"] = _mf.group(1)
                    if _md: _att["dims"] = _md.group(1)
                    if _ms: _att["size"] = _ms.group(1)
                    if _mu: _att["url"] = _mu.group(1)
                    attachments.append(_att)
                elif _line.startswith("[关联消息]"):
                    pass  # 关联引用消息略过
                elif _line.startswith("--- 第") or _line.startswith("[消息类型]"):
                    pass
                else:
                    text_parts.append(_line)
            # 跳过标题段（无发送者，且内容只是 [群聊的聊天记录] 头部或为空）
            _txt = " ".join(text_parts).strip()
            if not sender and (not _txt or _txt == "[群聊的聊天记录]" or "[群聊的聊天记录]" in _txt and not attachments):
                continue
            result.append({
                "sender": sender,
                "text": _txt,
                "attachments": attachments,
            })
        return result
    except Exception:
        return []


# ==================== 日志历史恢复 ====================
def _load_history_from_log(limit=LOG_HISTORY_LINES):
    """启动时从 data/logs/group_messages.log 恢复最近 N 条群消息到内存缓存。
    日志行格式：时间 | 群=xxx | 发送者=nick(uid) | 内容=...
    媒体以 [图片]/[视频]/[语音] <url或本地路径> 形式内嵌，解析后交给前端按类型渲染。"""
    try:
        if not os.path.exists(LOG_FILE):
            return 0
        with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        if not lines:
            return 0
        tail = lines[-limit:]
        loaded = 0
        with _lock:
            for raw in tail:
                ent = _parse_log_line(raw)
                if ent:
                    # 日志恢复无官方 msg_id → 生成合成唯一id供前端增量定位
                    if not ent.get("msg_id"):
                        _msg_seq[0] += 1
                        ent["msg_id"] = f"hist_{_msg_seq[0]}"
                    _msgs.append(ent)
                    loaded += 1
            if len(_msgs) > MAX_MESSAGES:
                del _msgs[:len(_msgs) - MAX_MESSAGES]
        if loaded:
            print(f"[中控台] 📂 从日志恢复历史消息 {loaded} 条（group_messages.log）")
        return loaded
    except Exception as e:
        print(f"[中控台] ⚠️ 读取日志历史失败: {e}")
        return 0


def _parse_log_line(raw):
    """解析一行日志为消息 entry（与 _store_message 同构，供前端渲染）。
    日志结构字段：群=假群号 | 群openid=真实 | 发送者=nick(uid) | 成员openid=真实 | 消息id=... | 内容=...
    旧日志可能缺 openid/id 字段 → 能反查则反查，否则留空（前端禁用撤回/禁言并提示）。"""
    import re as _re
    try:
        raw = (raw or "").strip()
        if not raw or "|" not in raw:
            return None
        parts = [p.strip() for p in raw.split("|")]
        if len(parts) < 4:
            return None
        t = parts[0]
        grp = ""
        group_openid = ""
        member_openid = ""
        msg_id = ""
        sender = ""
        # 用 key= 前缀识别各字段（兼容旧日志缺字段）
        _content_parts = []
        for _p in parts[1:]:
            if _p.startswith("群="):
                grp = _p[2:].strip()
            elif _p.startswith("群openid="):
                group_openid = _p[len("群openid="):].strip()
            elif _p.startswith("成员openid="):
                member_openid = _p[len("成员openid="):].strip()
            elif _p.startswith("消息id="):
                msg_id = _p[len("消息id="):].strip()
            elif _p.startswith("发送者="):
                sender = _p[len("发送者="):].strip()
            else:
                _content_parts.append(_p)
        content = "|".join(_content_parts)
        if content.startswith("内容="):
            content = content[len("内容="):]
        # 发送者 nick(uid)
        uid = ""
        m_uid = _re.search(r"\((\d+)\)\s*$", sender)
        if m_uid:
            uid = m_uid.group(1)
            sender = sender[:m_uid.start()].rstrip()
        # 提取媒体： [图片] url / [视频] fname url / [语音] url
        images, videos, voices, local_paths = [], [], [], []
        def _url_token(seg):
            seg = seg.strip()
            if not seg:
                return ""
            for tok in seg.split():
                if tok.startswith(("http://", "https://")) or ".qq-images" in tok or "/" in tok:
                    return tok
            return seg.split()[0]
        def _push(kind, seg):
            u = _url_token(seg)
            if not u:
                return
            if kind == "图片":
                if u.startswith(("http://", "https://")):
                    images.append(u)
                else:
                    local_paths.append(u)
            elif kind == "视频":
                videos.append({"url": u, "duration": 0, "size": 0, "file": ""})
            elif kind == "语音":
                voices.append({"url": u, "duration": 0})
        for mm in _re.finditer(r"\[(图片|视频|语音|文件)\]\s*([^\[]+)", content):
            _push(mm.group(1), mm.group(2))
        text = _re.sub(r"\[(图片|视频|语音|文件)\]\s*[^\[]+", "", content).strip()
        mtype = "text"
        if voices:
            mtype = "voice"
        elif videos:
            mtype = "video"
        elif images or local_paths:
            mtype = "image"
        # 旧日志缺 group_openid → 从适配器群映射反查
        if not group_openid and grp:
            try:
                import official_bot_adapter as _oba
                group_openid = (_oba.group_id_map or {}).get(str(grp), "")
            except Exception:
                pass
        # 合并转发/群聊记录结构化解析
        forwards = _parse_merged_forward(content)
        if forwards:
            mtype = "forward"
            text = f"[群聊的聊天记录] {len(forwards)} 条消息"[:2000]
        return {
            "time": t,
            "group_id": grp,
            "group_openid": group_openid,
            "user_id": uid,
            "member_openid": member_openid,
            "nickname": sender or uid,
            "type": mtype,
            "text": text[:2000],
            "images": images[:6],
            "local_paths": local_paths[:6],
            "voices": voices[:3],
            "videos": videos[:3],
            "msg_id": msg_id,
            "recalled": False,
            "forwards": forwards,
        }
    except Exception:
        return None


# ==================== 消息缓存 ====================
def push_message(onebot: dict):
    """主程序消息钩子：把一条 OneBot 格式的群消息推入缓存队列。失败静默。"""
    try:
        _queue.put(onebot)
        try:
            _t = str((onebot.get("message") or "")[:20])
            print(f"[中控台] 📥 收到推送: group={onebot.get('group_id')} text={_t!r}")
        except Exception:
            pass
    except Exception:
        pass


def push_bot_message(text: str, group_id: str, group_openid: str = "", nickname: str = "云朵",
                     media_url: str = "", media_type: str = "", media_file: str = "", msg_id: str = ""):
    """机器人发送成功回调：把机器人自己发出的消息写入网页消息缓存。
    供主程序统一发送函数发送成功后调用，标记 sender 为机器人/云朵，前端显示 Bot 标签。
    media_url/media_type/media_file：若有媒体(图片/视频/语音)，传 URL 或本地文件路径及类型。
    msg_id：官方返回的机器人消息真实 id（供自己消息撤回用），非空则覆盖合成 id。"""
    try:
        import re as _re
        _txt = str(text or "")
        _media_url = str(media_url or "")
        _media_type = str(media_type or "").lower()
        _media_file = str(media_file or "")
        # 从 CQ 码里自动提取媒体（调用方未显式传 media_* 时兜底）
        _m_img = _re.search(r'\[CQ:image,file=([^\]]+)\]', _txt)
        _m_video = _re.search(r'\[CQ:video,file=([^\]]+)\]', _txt)
        _m_record = _re.search(r'\[CQ:record,file=([^\]]+)\]', _txt)
        if not _media_url:
            if _m_img:
                _media_type, _media_url = "image", _m_img.group(1).strip()
            elif _m_video:
                _media_type, _media_url = "video", _m_video.group(1).strip()
            elif _m_record:
                _media_type, _media_url = "voice", _m_record.group(1).strip()
        # 去掉 CQ 码，保留纯文本（媒体单独存字段）
        _clean = _re.sub(r'\[CQ:[^\]]+\]', '', _txt).strip()
        onebot = {
            "post_type": "message",
            "message_type": "group",
            "group_id": str(group_id),
            "user_id": "",
            "message": _txt,
            "raw_message": _txt,
            "sender": {"nickname": nickname or "云朵"},
            "_official_group_openid": str(group_openid or ""),
            "_official_user_openid": "",
            "_official_msg_id": str(msg_id or ""),
            "_avatar": _get_bot_avatar(),
            "_is_bot": True,
            # 显式传媒体信息：类型、URL/路径，供 _store_message 正确分派
            "_bot_media_url": _media_url,
            "_bot_media_type": _media_type,
            "_bot_media_file": _media_file,
            "_bot_text": _clean or _txt,
        }
        _queue.put(onebot)
        print(f"[中控台] 🤖 机器人发送已记录: group={group_id} type={_media_type or 'text'} text={_clean[:20]!r} media={_media_url[:40]!r} msgid={str(msg_id)[:24]!r}")
    except Exception:
        pass


def _consume_queue():
    while True:
        try:
            onebot = _queue.get(timeout=1)
            _store_message(onebot)
        except queue.Empty:
            continue
        except Exception:
            continue


def _store_message(onebot: dict):
    try:
        sender = onebot.get("sender") or {}
        msg = onebot.get("message")
        try:
            print(f"[中控台] 💾 缓存消息: {str(msg)[:20]!r} 当前{len(_msgs)}条")
        except Exception:
            pass
        images, voices, videos, text_parts, local_paths = [], [], [], [], []
        msg_type = "text"
        if isinstance(msg, list):
            for seg in msg:
                seg = seg or {}
                if not isinstance(seg, dict):
                    continue
                _type = seg.get("type")
                _data = seg.get("data") or {}
                if _type == "text":
                    if _data.get("text"):
                        text_parts.append(str(_data.get("text")))
                elif _type == "image":
                    u = _data.get("url") or _data.get("file")
                    if u:
                        images.append(u)
                    msg_type = "image"
                elif _type == "record":
                    u = _data.get("url") or _data.get("file")
                    dur = _data.get("duration") or 0
                    voices.append({"url": str(u or ""), "duration": int(dur or 0)})
                    msg_type = "voice"
                elif _type in ("video", "file"):
                    u = _data.get("url") or _data.get("file")
                    dur = _data.get("duration") or 0
                    size = _data.get("size") or _data.get("file_size") or 0
                    videos.append({"url": str(u or ""), "duration": int(dur or 0), "size": int(size or 0), "file": str(_data.get("file") or "")})
                    if msg_type == "text":
                        msg_type = "video"
        elif isinstance(msg, str):
            text_parts.append(msg)
        # 机器人发送的媒体：统一发送出口显式传 _bot_media_type/_bot_media_url/_bot_media_file → 正确分派
        _bmt = str(onebot.get("_bot_media_type") or "").lower()
        _bmu = str(onebot.get("_bot_media_url") or "")
        _bmf = str(onebot.get("_bot_media_file") or "")
        if _bmt:
            if _bmt == "image":
                if _bmu:
                    images.append(_bmu)
                if _bmf:
                    local_paths.append(_bmf)
                msg_type = "image"
            elif _bmt == "voice":
                voices.append({"url": _bmu, "duration": 0})
                msg_type = "voice"
            elif _bmt in ("video", "file"):
                videos.append({"url": _bmu or _bmf, "duration": 0, "size": 0, "file": _bmf})
                msg_type = "video"
        text = str(onebot.get("raw_message") or " ".join(text_parts) or "")
        # 图片附件：_attachment_image_urls 是明确的图片 url；语音消息不把附件当图片渲染
        _att_only_img = onebot.get("_attachment_image_urls") or []
        if msg_type != "voice" and not _att_only_img:
            _att_only_img = onebot.get("attachments") or []
        if isinstance(_att_only_img, list):
            for a in _att_only_img:
                if isinstance(a, dict):
                    u = a.get("url")
                    if u:
                        images.append(u)
                elif isinstance(a, str):
                    images.append(a)
        # ===== 本地化图片：官方附件已被适配器同步下载到本地（.qq-images），
        # url 带时效签名会过期裂图，前端优先用本地路径经 /api/image 展示 =====
        _lp = onebot.get("_local_image_paths") or []
        if isinstance(_lp, list):
            for _p in _lp:
                if isinstance(_p, str) and _p.strip():
                    local_paths.append(_p)
        # 消息唯一ID：优先官方真实 msg_id（ROBOT1.0_...）；机器人发送无官方id → 生成合成唯一id供前端增量定位
        _seq_id = str(onebot.get("_official_msg_id") or onebot.get("message_id") or "")
        if not _seq_id:
            _msg_seq[0] += 1
            _seq_id = f"local_{_msg_seq[0]}"
        entry = {
            "time": time.strftime("%H:%M:%S"),
            "group_id": str(onebot.get("group_id", "")),
            "group_openid": onebot.get("_official_group_openid", ""),
            "user_id": str(onebot.get("user_id", "")),
            "member_openid": str(onebot.get("_official_user_openid") or ""),
            "avatar": str(onebot.get("_avatar") or ""),
            "nickname": str(sender.get("nickname") or sender.get("card") or onebot.get("user_id", "")),
            # 是否机器人自己发的消息（self_id 命中 或 显式 _is_bot 标记）
            "is_bot": bool(onebot.get("_is_bot") or (onebot.get("self_id") and onebot.get("user_id") and str(onebot.get("self_id")) == str(onebot.get("user_id")))),
            "type": msg_type,
            "text": text[:2000],
            "images": images[:6],
            "local_paths": local_paths[:6],
            "voices": voices[:3],
            "videos": videos[:3],
            "msg_id": _seq_id,
            "recalled": False,
            "forwards": [],
        }
        with _lock:
            _msgs.append(entry)
            if len(_msgs) > MAX_MESSAGES:
                del _msgs[:len(_msgs) - MAX_MESSAGES]
    except Exception:
        pass


def get_messages(limit=200, group_filter="", search=""):
    with _lock:
        data = list(_msgs)
    if group_filter:
        data = [m for m in data if m["group_id"] == group_filter]
    if search:
        data = [m for m in data if search.lower() in m["text"].lower()]
    return data[-limit:]


def get_mute_status():
    """返回当前禁言中的成员状态（供网页显示剩余时间 / 禁言管理面板同步）。
    数据源 = mute_monitor._DATA（禁言监控持久化记录，key=完整 member_openid）。"""
    import time as _t
    out = []
    try:
        import mute_monitor
        with mute_monitor._LOCK:
            _data = {k: dict(v) for k, v in (mute_monitor._DATA or {}).items()}
        now = _t.time()
        for g_openid, members in _data.items():
            for mid, rec in members.items():
                # remaining 从 mute_until 计算
                _until = rec.get("mute_until") or ""
                _remaining = int(rec.get("remaining_seconds") or 0)
                try:
                    _dt = mute_monitor._parse_rfc3339(_until)
                    if _dt:
                        from datetime import datetime as _dt2
                        _now = _dt2.now(_dt.tzinfo)
                        _remaining = int((_dt - _now).total_seconds())
                except Exception:
                    pass
                out.append({
                    "group_openid": g_openid,
                    "member_openid": mid,
                    "remaining_seconds": max(_remaining, 0),
                    "reason": rec.get("reason") or "",
                    "username": rec.get("username") or "",
                    # 反查假QQ号，便于展示
                    "user_id": "",
                })
        # 反查 user_id
        try:
            import official_bot_adapter as _oba
            _rmap = {}
            for _k, _v in (_oba.user_id_map or {}).items():
                _rmap[str(_v)] = str(_k)
            for _m in out:
                _m["user_id"] = _rmap.get(_m["member_openid"], "")
        except Exception:
            pass
    except Exception as e:
        print(f"[中控台] ⚠️ 读取禁言状态失败: {e}")
    return out


# ==================== 操作回调 ====================
def register_handlers(loop, recall_fn, send_fn, group_openid_resolver=None):
    global _loop, _recall_fn, _send_fn, _group_openid_resolver
    _loop = loop
    _recall_fn = recall_fn
    _send_fn = send_fn
    _group_openid_resolver = group_openid_resolver


def _run_coro(coro, timeout=15):
    if _loop is None or _loop.is_closed():
        return False, "主事件循环不可用"
    try:
        fut = asyncio.run_coroutine_threadsafe(coro, _loop)
        return fut.result(timeout=timeout)
    except Exception as e:
        return False, f"调度异常: {type(e).__name__}: {e}"


def _resolve_group_openid(group_id: str):
    _g = str(group_id or "")
    if not _g:
        return ""
    # 非纯数字 → 本身已是 group_openid，直接返回
    if not _g.isdigit():
        return _g
    if _group_openid_resolver:
        try:
            v = _group_openid_resolver(_g)
            if v:
                return v
        except Exception:
            pass
    # 兜底1：直接查适配器群映射表
    try:
        import official_bot_adapter as _oba
        _gid = _oba.group_id_map.get(_g) or _oba.group_id_map.get(str(int(_g)))
        if _gid:
            return _gid
    except Exception:
        pass
    with _lock:
        for m in reversed(_msgs):
            if m["group_id"] == _g and m["group_openid"]:
                return m["group_openid"]
    return ""


def _resolve_member_openid(user_or_openid: str) -> str:
    """把数字 user_id（假QQ）反查成官方 member_openid；传入的已是 openid 则原样返回。"""
    _v = str(user_or_openid or "")
    if not _v:
        return ""
    # 已是 openid（长串含大写/ROBOT），直接返回
    if _v.isdigit():
        try:
            import official_bot_adapter as _oba
            _u = (_oba.user_id_map or {}).get(_v, "")
            if _u:
                return _u
        except Exception:
            pass
        # 兜底：从缓存里反查
        with _lock:
            for _m in reversed(_msgs):
                if _m["user_id"] == _v and _m.get("member_openid"):
                    return _m["member_openid"]
        return ""
    return _v


def do_recall(group_id: str, msg_id: str, admin: str = ""):
    if not msg_id:
        return False, "缺少消息 ID"
    goid = _resolve_group_openid(group_id)
    if not goid:
        return False, "无法解析群 OpenID"
    if _recall_fn is None:
        return False, "撤回回调未注册"
    _ok, _err = _run_coro(_recall_fn(goid, msg_id, admin))
    # 撤回成功 → 同步把缓存里该条消息标记为“已撤回”，刷新后仍保持灰显
    if _ok and msg_id:
        with _lock:
            for _m in _msgs:
                if _m.get("msg_id") == msg_id:
                    _m["recalled"] = True
    return _ok, _err


def _is_bot_openid(member_openid: str) -> bool:
    """判断目标 member_openid 是否为机器人自身。"""
    try:
        import official_bot_adapter as _oba
        _bot = _oba.get_bot_openid_sync()
        return bool(_bot and member_openid and str(member_openid) == str(_bot))
    except Exception:
        return False


def do_mute(group_id: str, member_id: str, duration_text: str = "", admin: str = ""):
    """网页禁言：member_id 可为数字假QQ或官方 member_openid；时长用多单位文本（s/m/h/d）。
    复用主程序 mute_monitor.解析时长文本 解析，时长不得写死。"""
    if not member_id:
        return False, "缺少成员 ID"
    mid = _resolve_member_openid(member_id)
    if not mid:
        return False, "无法解析成员 OpenID，禁言失败"
    # 禁止禁言机器人自己：目标为机器人自身 openid 直接拒绝，不调腾讯接口
    if _is_bot_openid(mid):
        return False, "不能禁言机器人自己"
    # ===== 解析时长（支持 30s / 5m / 2h / 1d / 30min / 1天 等组合） =====
    _txt = str(duration_text or "").strip()
    if not _txt:
        return False, "请输入禁言时长，如 30s / 5m / 2h / 1d"
    try:
        import mute_monitor
        seconds, _err = mute_monitor.解析时长文本(_txt)
    except Exception:
        return False, "时长解析模块不可用"
    if seconds is None:
        return False, _err or "时长格式错误"
    goid = _resolve_group_openid(group_id)
    if not goid:
        return False, "无法解析群 OpenID"
    if _mute_fn is None:
        return False, "禁言回调未注册"
    _r = _run_coro(_mute_fn(goid, mid, seconds, admin))
    # 回调可能返回 (ok, err) 元组或裸布尔，统一规整成 (ok, err)
    if isinstance(_r, tuple):
        if len(_r) >= 2:
            _ok, _err = bool(_r[0]), _r[1]
        else:
            _ok, _err = bool(_r[0]), ""
    else:
        _ok, _err = bool(_r), ""
    # 40103004 = 目标为管理员/群主/机器人，直接提示不能禁言，不重试
    if not _ok and _err and "40103004" in str(_err):
        return False, "不能禁言该成员（目标为管理员/群主/机器人）"
    return _ok, (_err or ("禁言成功" if _ok else "禁言失败"))


def do_send(group_id_or_openid: str, text: str, at_openids=None):
    if not text or not text.strip():
        return False, "发送内容为空"
    # group_id_or_openid 可为数字假群号 或 真实 group_openid
    _g = str(group_id_or_openid or "")
    if not _g:
        return False, "缺少群 ID/OpenID"
    if _g.isdigit():
        goid = _resolve_group_openid(_g)
    else:
        goid = _g  # 已是 group_openid
    if not goid:
        return False, "无法解析群 OpenID"
    if _send_fn is None:
        return False, "发送回调未注册"
    # at_openids：额外 @ 的成员 openid 列表（配合文本中的 @昵称）
    _ats = []
    if isinstance(at_openids, (list, tuple)):
        for _a in at_openids:
            _ao = str(_a or "").strip()
            if _ao:
                _ats.append(_ao)
    try:
        _r = _run_coro(_send_fn(text, group_openid=goid, at_openids=_ats))
    except TypeError:
        # 旧回调签名不支持 at_openids → 降级只发文本
        _r = _run_coro(_send_fn(text, group_openid=goid))
    # 规整 (ok, err)
    if isinstance(_r, tuple):
        _ok, _err = (bool(_r[0]), _r[1]) if len(_r) >= 2 else (bool(_r[0]), "")
    else:
        _ok, _err = bool(_r), ""
    # 40034105 = 群未开启机器人主动发言权限
    if not _ok and _err and "40034105" in str(_err):
        return False, "该群未开启机器人主动发言权限"
    return _ok, (_err or ("发送成功" if _ok else "发送失败"))


# ==================== HTTP Handler ====================
def _extract_sid(query) -> str:
    if "sid" in query:
        v = query["sid"][0] if query["sid"] else ""
        if v:
            return v
    return ""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self, size=1 << 20):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > size:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8")) or {}
        except Exception:
            return {}

    def _serve_local_image(self, rel: str):
        """把本地图片文件安全地返回给前端（防目录穿越）。
        rel 可为绝对路径或相对项目根路径；仅允许项目目录内的文件。"""
        try:
            if not rel:
                self._send_json({"ok": False, "error": "bad path"}, 400)
                return
            root = os.path.dirname(os.path.abspath(__file__))
            root_abs = os.path.abspath(root)
            _norm = rel.replace("\\", "/")
            if _norm.startswith(("http://", "https://")):
                self._send_json({"ok": False, "error": "bad path"}, 400)
                return
            # 绝对路径直接用；相对路径按项目根解析
            if os.path.isabs(rel):
                target = os.path.abspath(rel)
            else:
                target = os.path.abspath(os.path.join(root_abs, _norm))
            # 防目录穿越：目标必须落在项目根内
            if os.path.commonpath([root_abs, target]) != root_abs:
                self._send_json({"ok": False, "error": "bad path"}, 400)
                return
            if not os.path.isfile(target):
                self._send_json({"ok": False, "error": "not found"}, 404)
                return
            ext = os.path.splitext(target)[1].lower()
            _ct = {
                ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
            }.get(ext, "application/octet-stream")
            with open(target, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", _ct)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)
        except Exception:
            try:
                self._send_json({"ok": False, "error": "read error"}, 500)
            except Exception:
                pass

    # ---------- GET ----------
    def do_GET(self):
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        path = parsed.path

        if path in ("/", "/index.html"):
            # 返回登录/注册页（前端按已注册状态切换）
            body = INDEX_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        # ===== 认证接口（GET，不要求登录）=====
        if path == "/api/auth/status":
            self._send_json({"ok": True, "registered": is_registered()})
            return

        if not _valid_session(_extract_sid(query)):
            self._send_json({"ok": False, "error": "未登录"}, 401)
            return

        if path == "/api/messages":
            limit = int(query.get("limit", ["200"])[0]) if query.get("limit") else 200
            group_filter = query.get("group", [""])[0] if query.get("group") else ""
            search = query.get("q", [""])[0] if query.get("q") else ""
            self._send_json({"ok": True, "messages": get_messages(limit, group_filter, search)})
        elif path == "/api/groups":
            with _lock:
                groups = sorted({m["group_id"] for m in _msgs if m["group_id"]})
            self._send_json({"ok": True, "groups": groups})
        elif path == "/api/groups/detail":
            # 列出已映射群（含真实 group_openid），供"指定群发消息"面板选择
            _list = []
            _seen = set()
            try:
                import official_bot_adapter as _oba
                for _fk, _fo in (_oba.group_id_map or {}).items():
                    _list.append({"group_id": str(_fk), "group_openid": str(_fo)})
                    _seen.add(str(_fk))
            except Exception:
                pass
            with _lock:
                for _m in _msgs:
                    if _m.get("group_id") and _m["group_id"] not in _seen:
                        _list.append({"group_id": _m["group_id"], "group_openid": _m.get("group_openid") or ""})
                        _seen.add(_m["group_id"])
            self._send_json({"ok": True, "groups": _list})
        elif path == "/api/image":
            # 本地化图片展示：把 .qq-images/本机图片路径安全地返回给前端（防目录穿越）
            _p = query.get("p", [""])[0] if query.get("p") else ""
            self._serve_local_image(_p)
        elif path == "/api/mute/status":
            # 禁言状态：当前禁言中的成员及剩余时间（供消息列表/禁言管理面板同步）
            self._send_json({"ok": True, "mutes": get_mute_status()})
        else:
            self._send_json({"ok": False, "error": "not found"}, 404)

    # ---------- POST ----------
    def do_POST(self):
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        path = parsed.path
        body = self._read_body()

        # ===== 认证接口（不要求登录）=====
        if path == "/api/auth/status":
            self._send_json({"ok": True, "registered": is_registered()})
            return
        if path == "/api/auth/register":
            if is_registered():
                self._send_json({"ok": False, "error": "已设置密码，请直接登录"}, 409)
                return
            pwd = str(body.get("password", ""))
            if len(pwd) < 4:
                self._send_json({"ok": False, "error": "密码至少 4 位"}, 400)
                return
            if register_password(pwd):
                sid = _new_session()
                self._send_json({"ok": True, "sid": sid})
            else:
                self._send_json({"ok": False, "error": "设置失败"}, 500)
            return
        if path == "/api/auth/login":
            pwd = str(body.get("password", ""))
            if verify_password(pwd):
                sid = _new_session()
                self._send_json({"ok": True, "sid": sid})
            else:
                self._send_json({"ok": False, "error": "密码错误"}, 401)
            return
        if path == "/api/auth/logout":
            sid = _extract_sid(query)
            if sid in _sessions:
                _sessions.discard(sid)
            self._send_json({"ok": True})
            return

        # ===== 业务接口（需登录）=====
        if not _valid_session(_extract_sid(query)):
            self._send_json({"ok": False, "error": "未登录"}, 401)
            return
        if path == "/api/recall":
            _admin = str(body.get("admin", "") or "")
            ok, err = do_recall(str(body.get("group_id", "")), str(body.get("msg_id", "")), _admin)
            self._send_json({"ok": ok, "error": err})
        elif path == "/api/mute":
            _admin = str(body.get("admin", "") or "")
            _dur = str(body.get("duration", "") or body.get("duration_text", "") or "")
            ok, err = do_mute(str(body.get("group_id", "")), str(body.get("member_id", "")), _dur, _admin)
            self._send_json({"ok": ok, "error": err})
        elif path == "/api/send":
            _gt = str(body.get("group_openid", "") or body.get("group_id", "") or "")
            _at = body.get("at_openids") or body.get("mentions") or []
            ok, err = do_send(_gt, str(body.get("text", "")), at_openids=_at)
            self._send_json({"ok": ok, "error": err})
        else:
            self._send_json({"ok": False, "error": "not found"}, 404)


# ==================== 启动 ====================
def start(loop=None, recall_fn=None, send_fn=None, group_openid_resolver=None, mute_fn=None):
    """启动中控台（幂等）。主程序在 official_bot_main() 里调用本函数。"""
    global _srv
    if _srv is not None:
        print("[中控台] ✅ 已运行，跳过重复启动")
        return
    if loop:
        register_handlers(loop, recall_fn, send_fn, group_openid_resolver)
        # register_handlers 未接收 mute_fn，这里补设禁言回调
        global _mute_fn
        _mute_fn = mute_fn

    def _run_server():
        try:
            global _srv
            _srv = ThreadingHTTPServer((HOST, PORT), Handler)
            state = "已注册，直接登录" if is_registered() else "未注册，首次访问将引导设置密码"
            print(f"[中控台] ✅ 本地网页监控服务已连接: http://{HOST}:{PORT}  （{state}）")
            _srv.serve_forever()
        except Exception as e:
            print(f"[中控台] ❌ 启动失败（不影响主程序）: {e}")

    # 启动时从 group_messages.log 恢复历史消息到内存缓存（重启后网页历史不丢）
    try:
        if not _msgs:
            _load_history_from_log()
    except Exception:
        pass

    threading.Thread(target=_consume_queue, daemon=True).start()
    threading.Thread(target=_run_server, daemon=True).start()


# ==================== 前端 HTML（深色 + 登录/注册页）====================
INDEX_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>云朵 · 群消息中控台</title>
<style>
:root{--bg:#0d1117;--card:#161b22;--border:#30363d;--fg:#e6edf3;--muted:#8b949e;--accent:#58a6ff;--red:#f85149;--green:#3fb950}
*{margin:0;padding:0;box-sizing:border-box}
body{background:var(--bg);color:var(--fg);font:14px/1.6 -apple-system,Segoe UI,Microsoft YaHei,sans-serif}
#auth{position:fixed;inset:0;display:flex;align-items:center;justify-content:center;background:var(--bg)}
.auth-card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:32px;width:320px}
.auth-card h1{font-size:18px;color:var(--accent);margin-bottom:20px;text-align:center}
.auth-card h2{font-size:14px;color:var(--muted);margin-bottom:12px;text-align:center;font-weight:normal}
.auth-card input{width:100%;background:var(--bg);border:1px solid var(--border);color:var(--fg);padding:10px;border-radius:8px;margin-bottom:12px;font-size:14px}
.auth-card input:focus{outline:none;border-color:var(--accent)}
.auth-card button{width:100%;background:var(--accent);color:#fff;border:none;padding:11px;border-radius:8px;cursor:pointer;font-size:14px;font-weight:600}
.auth-card button:hover{opacity:.9}
.auth-hint{font-size:12px;color:var(--muted);margin-bottom:12px;text-align:center}.auth-msg{font-size:13px;margin-top:10px;text-align:center;min-height:20px}
.auth-msg.err{color:var(--red)}
.auth-msg.ok{color:var(--green)}
#app{display:none;height:100vh;padding:16px;flex-direction:column}
h1{font-size:18px;margin-bottom:12px;color:var(--accent)}
h1 small{font-size:12px;color:var(--muted);font-weight:normal}
.toolbar{display:flex;gap:10px;align-items:center;margin-bottom:12px;flex-wrap:wrap}
.sendbar{display:flex;gap:10px;align-items:center;margin-bottom:12px;flex-wrap:wrap;padding:10px;border:1px solid var(--border);border-radius:8px;background:var(--card)}
.sendbar select{max-width:260px}
.sendbar input[type=text]{flex:1;min-width:160px}
input,select{background:var(--card);border:1px solid var(--border);color:var(--fg);padding:6px 10px;border-radius:6px;font-size:13px}
input[type=text]{width:200px}
button{background:var(--card);border:1px solid var(--border);color:var(--fg);padding:6px 12px;border-radius:6px;cursor:pointer;font-size:13px}
button:hover{border-color:var(--accent);color:var(--accent)}
.btn-red{color:var(--red);border-color:var(--red)}
.btn-red:hover{background:var(--red);color:#fff}
.btn-green{color:var(--green);border-color:var(--green)}
.stats{font-size:12px;color:var(--muted);margin-bottom:8px}
#msgs{flex:1;overflow-y:auto;display:flex;flex-direction:column;gap:8px;padding-right:4px}
#msgs::-webkit-scrollbar{width:8px}#msgs::-webkit-scrollbar-thumb{background:var(--border);border-radius:4px}
.msg{background:var(--card);border:1px solid var(--border);border-radius:8px;padding:10px 12px}
.msg .head{display:flex;justify-content:space-between;font-size:12px;color:var(--muted);margin-bottom:4px}
.msg .nick{color:var(--accent);font-weight:600;margin-right:8px}
.msg .t{white-space:pre-wrap;word-break:break-word}
.msg .imgs{display:flex;gap:6px;margin-top:6px;flex-wrap:wrap}
.msg .imgs img{max-width:120px;max-height:120px;border-radius:6px;border:1px solid var(--border)}
.msg .meta{margin-top:6px;font-size:11px;color:var(--muted);display:flex;gap:10px;align-items:center}
.dur-select{width:74px;padding:2px 4px;font-size:11px;background:var(--bg);border:1px solid var(--border);color:var(--fg);border-radius:4px}
.dur-custom{width:54px;padding:2px 6px;font-size:11px;background:var(--bg);border:1px solid var(--border);color:var(--fg);border-radius:4px}
.mute-badge{display:inline-block;color:var(--green);font-size:11px;padding:1px 6px;background:var(--card);border:1px solid var(--green);border-radius:6px;margin-right:4px}
.bot-tag{display:inline-block;color:var(--green);font-size:11px;padding:0 6px;border:1px solid var(--green);border-radius:6px;margin-right:6px}
.avatar-wrap{display:inline-flex;align-items:center;margin-right:8px;vertical-align:middle}
.avatar{width:28px;height:28px;border-radius:50%;object-fit:cover;border:1px solid var(--border);background:var(--card)}
.forward-block{border-left:3px solid var(--accent);background:var(--bg);border-radius:8px;padding:8px 10px;margin-top:4px}
.forward-title{font-size:12px;color:var(--accent);margin-bottom:6px;font-weight:600}
.fwd-msg{padding:6px 8px;border-top:1px solid var(--border)}
.fwd-msg:first-of-type{border-top:none}
.fwd-head{display:flex;justify-content:space-between;font-size:11px;color:var(--muted);margin-bottom:2px}
.fwd-sender{color:var(--accent);font-weight:600}
.fwd-idx{color:var(--muted)}
.fwd-text{font-size:13px;white-space:pre-wrap;word-break:break-word}
.fwd-atts{margin-top:4px;display:flex;flex-direction:column;gap:4px;font-size:11px}
.fwd-att{color:var(--muted)}
.fwd-img{max-width:180px;max-height:180px;border-radius:6px;border:1px solid var(--border);display:block;margin-top:4px}
.vid-link{color:var(--accent)}
.voice{display:inline-block;color:var(--accent);font-size:12px;padding:4px 10px;background:var(--card);border:1px solid var(--border);border-radius:8px}
.msg.recalled{opacity:.5}
.empty{color:var(--muted);text-align:center;padding:40px 0}
</style>
</head>
<body>
<div id="auth">
  <div class="auth-card" id="loginPanel" style="display:none">
    <h1>☁️ 云朵中控台</h1>
    <h2>登录</h2>
    <p class="auth-hint">请输入管理员密码</p>
    <input type="password" id="pwdLogin" placeholder="密码" autocomplete="current-password" onkeydown="if(event.key==='Enter')doLogin()">
    <button onclick="doLogin()">登录</button>
    <div class="auth-msg" id="loginMsg"></div>
  </div>
  <div class="auth-card" id="regPanel" style="display:none">
    <h1>☁️ 云朵中控台</h1>
    <h2>首次设置管理员密码</h2>
    <p class="auth-hint">当前系统尚未设置密码，请创建管理员密码（至少 4 位）</p>
    <input type="password" id="pwdReg" placeholder="设置密码" onkeydown="if(event.key==='Enter')doRegister()">
    <button onclick="doRegister()">创建密码并进入</button>
    <div class="auth-msg" id="regMsg"></div>
  </div>
  <div class="auth-card" id="authLoading" style="display:block">
    <h1>☁️ 云朵中控台</h1>
    <h2>正在检查认证状态...</h2>
    <p class="auth-hint">请稍候</p>
  </div>
</div>
<div id="app">
  <h1>云朵 · 群消息中控台 <small>密码登录 · 本地回环</small> <button class="btn-red" style="float:right" onclick="logout()">退出</button></h1>
  <div class="toolbar">
    <input type="text" id="q" placeholder="搜索关键词..." oninput="debouncedLoad()">
    <select id="gid" onchange="load()"><option value="">全部群</option></select>
    <button onclick="load()">刷新</button>
    <span style="flex:1"></span>
    <button class="btn-green" onclick="autoScroll=!autoScroll;this.textContent=autoScroll?'自动滚动：开':'自动滚动：关'">自动滚动：开</button>
  </div>
  <div class="sendbar" id="sendbar">
    <select id="sendGid"><option value="">指定群发消息 → 选择群</option></select>
    <input type="text" id="sendText" placeholder="输入要发送的内容..." onkeydown="if(event.key==='Enter')doSend()">
    <button class="btn-green" onclick="doSend()">发送</button>
    <span id="sendMsg" class="stats"></span>
  </div>
  <div class="stats" id="stats"></div>
  <div id="msgs"><div class="empty">暂无消息</div></div>
</div>
<script>
let autoScroll=true, sid=localStorage.getItem('wp_sid')||'', timer=null;
function debouncedLoad(){ clearTimeout(timer); timer=setTimeout(load,300); }
function api(url,opt={}){
  const sep=url.includes('?')?'&':'?';
  opt.headers=Object.assign({'Content-Type':'application/json'},opt.headers||{});
  return fetch(url+sep+'sid='+encodeURIComponent(sid),opt).then(r=>r.json()).catch(()=>({ok:false,error:'网络错误'}));
}
function showLogin(){ document.getElementById('authLoading').style.display='none'; document.getElementById('loginPanel').style.display='block'; document.getElementById('regPanel').style.display='none'; }
function showRegister(){ document.getElementById('authLoading').style.display='none'; document.getElementById('loginPanel').style.display='none'; document.getElementById('regPanel').style.display='block'; }
async function checkAuth(){
  // 有 sid 先尝试直接进入
  if(sid){ const chk=await api('/api/groups'); if(chk.ok){ showApp(); return; } }
  const r=await api('/api/auth/status');
  if(r.ok && r.registered){ showLogin(); }
  else if(r.ok){ showRegister(); }   // 未注册 → 显示首次设置界面
  else{ showLogin(); }                // status 失败 → 保守显示登录
}
async function doLogin(){
  const pwd=document.getElementById('pwdLogin').value, msg=document.getElementById('loginMsg');
  if(!pwd){ msg.textContent='请输入密码'; msg.className='auth-msg err'; return; }
  const r=await api('/api/auth/login',{method:'POST',body:JSON.stringify({password:pwd})});
  if(r.ok && r.sid){ sid=r.sid; localStorage.setItem('wp_sid',sid); showApp(); }
  else{ msg.textContent=r.error||'登录失败'; msg.className='auth-msg err'; }
}
async function doRegister(){
  const pwd=document.getElementById('pwdReg').value, msg=document.getElementById('regMsg');
  if(pwd.length<4){ msg.textContent='密码至少 4 位'; msg.className='auth-msg err'; return; }
  const r=await api('/api/auth/register',{method:'POST',body:JSON.stringify({password:pwd})});
  if(r.ok && r.sid){ sid=r.sid; localStorage.setItem('wp_sid',sid); showApp(); }
  else{ msg.textContent=r.error||'设置失败'; msg.className='auth-msg err'; }
}
function logout(){ sid=''; localStorage.removeItem('wp_sid'); location.reload(); }
async function showApp(){
  document.getElementById('auth').style.display='none';
  const app=document.getElementById('app'); app.style.display='flex';
  document.getElementById('stats').textContent='加载中...';
  await load(); setInterval(load,300);  // 0.3 秒局部增量刷新，不整页重绘
  loadSendGroups();
  startMuteTicker();  // 禁言倒计时：每秒递减并自动移除到期徽标
}
var lastFilter='', lastSearch=null, renderedIds={};  // 已渲染的 msg_id 集合
// 默认占位头像（1x1 透明 GIF，本地不裂图）
var DEFAULT_AVATAR='data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7';
var muteInfo={};   // 禁言状态：member_openid -> {remaining(秒), until(时间戳ms)}
var muteTicker=null;
// 每 1 秒递减剩余秒数，到 0 自动移除"禁言中"标签
function startMuteTicker(){
  if(muteTicker) return;
  muteTicker=setInterval(function(){
    var now=Date.now();
    for(var mid in muteInfo){
      var rec=muteInfo[mid];
      if(!rec){ delete muteInfo[mid]; continue; }
      rec.remaining=Math.max(0, Math.round((rec.until-now)/1000));
      if(rec.remaining<=0){ delete muteInfo[mid]; }
    }
    updateMuteBadges();
  },1000);
}
// 解析时长文本(1m/2h/1d 等)为秒数
function parseDurSec(s){
  if(!s) return 0;
  s=String(s).trim().toLowerCase();
  var m=/^([0-9]+)\\s*(s|m|h|d|sec|min)?$/.exec(s);
  if(!m) return 0;
  var n=parseInt(m[1]);
  var u=(m[2]||'s');
  if(u==='m'||u==='min') return n*60;
  if(u==='h') return n*3600;
  if(u==='d') return n*86400;
  return n;
}
// 根据 muteInfo 更新所有消息节点上的"禁言中"徽标
function updateMuteBadges(){
  var box=document.getElementById('msgs');
  if(!box) return;
  var nodes=box.querySelectorAll('.msg[data-member]');
  for(var i=0;i<nodes.length;i++){
    var el=nodes[i];
    var mid=el.dataset.member||'';
    var rec=mid?muteInfo[mid]:null;
    var badge=el.querySelector('.mute-badge');
    if(rec && rec.remaining>0){
      if(!badge){
        badge=document.createElement('span');
        badge.className='mute-badge';
        var meta=el.querySelector('.meta');
        if(meta) meta.insertBefore(badge, meta.firstChild);
      }
      badge.textContent='🔇 禁言中 '+rec.remaining+'s';
    } else if(badge){
      badge.remove();
    }
  }
}
// 从后端同步禁言状态（权威），更新 muteInfo 并重绘徽标
async function syncMuteStatus(){
  try{
    var r=await api('/api/mute/status');
    if(!r.ok || !r.mutes) return;
    var next={};
    var now=Date.now();
    for(var i=0;i<r.mutes.length;i++){
      var m=r.mutes[i];
      if(m.remaining_seconds>0 && m.member_openid){
        next[m.member_openid]={remaining:m.remaining_seconds, until:now+m.remaining_seconds*1000};
      }
    }
    muteInfo=next;
    updateMuteBadges();
  }catch(e){}
}
async function load(){
  const q=document.getElementById('q').value.trim(), gid=document.getElementById('gid').value;
  const r=await api('/api/messages?limit=200&group='+encodeURIComponent(gid)+'&q='+encodeURIComponent(q));
  if(!r.ok){ if(r.error==='未登录'){ location.reload(); return; } document.getElementById('msgs').innerHTML='<div class="empty">加载失败</div>'; return; }
  const msgs=r.messages||[], box=document.getElementById('msgs');
  // 倒序：最新消息在最上面
  const rev=msgs.slice().reverse();
  let newMsgs=[];
  // 过滤/搜索变化 或 首次加载 → 全量渲染；否则只做局部增量
  const needFull=(q!==lastSearch || gid!==lastFilter || Object.keys(renderedIds).length===0);
  if(needFull){
    renderedIds={};
    if(!rev.length) box.innerHTML='<div class="empty">暂无消息</div>';
    else box.innerHTML=rev.map(renderMsg).join('');
    for(let i=0;i<rev.length;i++){ if(rev[i].msg_id) renderedIds[rev[i].msg_id]=true; }
    lastSearch=q; lastFilter=gid;
  } else {
    // 只追加最新未渲染的消息，不重绘已有节点（输入框焦点/内容不丢）
    for(let i=0;i<rev.length;i++){ if(!renderedIds[rev[i].msg_id]) newMsgs.push(rev[i]); }
    if(newMsgs.length){
      if(box.querySelector('.empty')) box.innerHTML='';
      box.insertAdjacentHTML('afterbegin', newMsgs.map(renderMsg).join(''));
      for(let i=0;i<newMsgs.length;i++){ if(newMsgs[i].msg_id) renderedIds[newMsgs[i].msg_id]=true; }
    }
    // 局部更新撤回状态：只改对应消息节点，不整页重绘
    for(let i=0;i<rev.length;i++){
      const m=rev[i];
      if(!renderedIds[m.msg_id]) continue;
      const el=box.querySelector('.msg[data-msgid="'+m.msg_id+'"]');
      if(!el) continue;
      if(m.recalled && !el.classList.contains('recalled')){
        el.classList.add('recalled');
        const mt=el.querySelector('.meta');
        if(mt && !el.querySelector('.rec-tag')) mt.insertAdjacentHTML('afterbegin','<span class="rec-tag">已撤回</span>');
      }
    }
  }
  document.getElementById('stats').textContent='显示 '+msgs.length+' 条（最新在上）';
  if(autoScroll && newMsgs.length) box.scrollTop=0;
  if(gid==='') loadGroups();
  loadSendGroups();  // 刷新一次已映射群，供"指定群发消息"面板使用
  syncMuteStatus(); // 0.3 秒局部刷新时同步禁言状态，到期自动移除"禁言中"徽标
}
function esc(s){return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');}
function imgSrc(u,localPath){
  // 本地化图片优先走 /api/image（url 带时效签名会裂图）；否则用远端 url
  if(localPath) return '/api/image?sid='+encodeURIComponent(sid)+'&p='+encodeURIComponent(localPath);
  return u;
}
// 图片加载失败回退远端 url（防无限重试）；data-fb 存回退地址，onerror 无内联引号，规避 JS 转义问题
function imgFail(el){
  if(el.dataset.f) return;
  el.dataset.f='1';
  el.onerror=null;
  el.src=el.dataset.fb;
}
// 头像加载失败 → 回退默认占位头像（data-fb 存默认图），防重复
function avatarFail(el){
  if(el.dataset.f) return;
  el.dataset.f='1';
  el.onerror=null;
  el.src=el.dataset.fb||DEFAULT_AVATAR;
}
function renderMsg(m){
  const local=(m.local_paths||[]);
  const imgs=(m.images||[]).map((u,i)=>'<img src="'+esc(imgSrc(u,local[i]))+'" data-fb="'+esc(u)+'" loading="lazy" onerror="imgFail(this)">').join('');
  const recTag=m.recalled?'<span class="rec-tag">[已撤回]</span>':'';
  const botTag=m.is_bot?'<span class="bot-tag">🤖 Bot</span>':'';
  const mid=esc(m.member_openid||m.user_id||'');
  // 按消息类型渲染内容：转发→内部消息列表，语音→[语音]，视频→[视频]，图片→图片，文本→文本
  let body='';
  if(m.type==='forward' || (m.forwards&&m.forwards.length)){
    body=renderForward(m.forwards);
  } else if(m.type==='voice' || (m.voices&&m.voices.length)){
    const vs=(m.voices||[]).map(function(v){
      var sec=v.duration;
      if(sec>=1000) sec=Math.round(sec/1000); // 兼容毫秒/秒两种单位
      return '<span class="voice">🔊 [语音]'+(sec?(' '+sec+'秒'):'')+'</span>';
    }).join('');
    body=vs||'<span class="voice">🔊 [语音]</span>';
  } else if(m.type==='video' || (m.videos&&m.videos.length)){
    body=videoPlaceholder(m.videos);
  } else if(imgs){
    body='<div class="imgs">'+imgs+'</div>';
  } else {
    body='<div class="t">'+esc(m.text||'')+'</div>';
  }
  // 历史缺字段：缺 group_openid/message_id → 撤回/禁言不可用，提示"历史记录缺少 OpenID"
  const noOpenid=!m.group_openid;
  const noRecMsgId=!m.msg_id;
  // 禁止禁言机器人自己：机器人消息不显示禁言按钮；缺 member_openid 或群 OpenID 也禁用
  const canMute=!m.is_bot && mid && !noOpenid;
  const muteBtn=canMute
    ? '<button class="btn-red" data-gid="'+esc(m.group_id)+'" data-mid="'+mid+'" data-msgid="'+esc(m.msg_id)+'" onclick="mute(this)">禁言</button>'
    : '<button class="btn-red" disabled title="'+(m.is_bot?'不能禁言机器人自己':'历史记录缺少 OpenID')+'">禁言</button>';
  // 撤回：需真实官方 msg_id（ROBOT1.0...）；机器人自己的消息若带官方 id 也可撤回，否则禁用
  const canRecall=!noOpenid && !noRecMsgId && !/^(local_|hist_)/.test(m.msg_id||'');
  const recallBtn=canRecall
    ? '<button class="btn-red" data-gid="'+esc(m.group_id)+'" data-mid="'+esc(m.msg_id)+'" onclick="recall(this)">撤回</button>'
    : '<button class="btn-red" disabled title="历史记录缺少 OpenID">撤回</button>';
  // @人按钮：把该发送者插入到"指定群发消息"输入框
  const atBtn=(m.is_bot||!mid)
    ? '<button class="btn" disabled title="'+(m.is_bot?'不能@机器人自己':'缺少 OpenID，无法@')+'">@</button>'
    : '<button class="btn" data-nick="'+esc(m.nickname)+'" data-oid="'+esc(mid)+'" onclick="atMember(this)">@</button>';
  // 初始禁言徽标（若该发送者当前在禁言中）
  const mRec=mid?muteInfo[mid]:null;
  const initMuteBadge=(mRec && mRec.remaining>0)?'<span class="mute-badge">🔇 禁言中 '+mRec.remaining+'s</span>':'';
  // 头像：有 URL 用 URL，无则默认占位；加载失败 onerror 回退默认占位
  const avt=m.avatar||'';
  const avatarHtml='<span class="avatar-wrap"><img class="avatar" src="'+(avt?esc(avt):DEFAULT_AVATAR)+'" data-fb="'+DEFAULT_AVATAR+'" loading="lazy" onerror="avatarFail(this)"></span>';
  return '<div class="msg'+(m.recalled?' recalled':'')+'" data-msgid="'+esc(m.msg_id)+'" data-member="'+esc(mid)+'"><div class="head">'+avatarHtml+'<span><span class="nick">'+botTag+esc(m.nickname)+'</span>('+esc(m.user_id)+')</span><span>群 '+esc(m.group_id)+' · '+esc(m.time)+'</span></div>'+
    body+
    '<div class="meta">'+recTag+initMuteBadge+'<span>ID: '+esc(m.msg_id)+'</span>'+
    atBtn+
    recallBtn+
    muteDurControl(m)+
    muteBtn+'</div></div>';
}
// 视频/文件占位块：显示时长/大小，有URL则提供点击预览或下载，绝不当图片裂图
function fmtSize(n){
  if(!n) return '';
  n=parseInt(n);
  if(n>=1024*1024) return (n/1024/1024).toFixed(1)+'MB';
  if(n>=1024) return Math.round(n/1024)+'KB';
  return n+'B';
}
function videoPlaceholder(vs){
  var items=(vs||[]).map(function(v){
    var label='🎬 [视频]';
    if(v && v.duration){ var d=v.duration; if(d>=1000) d=Math.round(d/1000); label+=' '+d+'秒'; }
    var sz=fmtSize(v&&v.size);
    if(sz) label+=' '+sz;
    if(v && v.url) return '<span class="voice">'+label+' <a class="vid-link" href="'+esc(v.url)+'" target="_blank" rel="noopener">点击预览/下载</a></span>';
    return '<span class="voice">'+label+'</span>';
  }).join('');
  return items||'<span class="voice">🎬 [视频]</span>';
}
// 合并转发/群聊记录：渲染内部消息列表（文本 + 附件按类型渲染，图片缩略图/链接）
function renderForward(fwds){
  var items=(fwds||[]).map(function(f,i){
    var txt=f&&f.text?f.text:'';
    var sender=f&&f.sender?f.sender:'';
    var atts=(f&&f.attachments||[]).map(function(a){
      var label=a.type||'附件';
      var meta=[a.file,a.dims,a.size].filter(Boolean).join(' ');
      if(meta) label+=' '+meta;
      if(a.url){
        if(a.type==='图片') return '<span class="fwd-att">🖼️ '+esc(label)+' <img class="fwd-img" src="'+esc(a.url)+'" loading="lazy" onerror="imgFail(this)" data-fb="'+esc(a.url)+'"></span>';
        if(a.type==='视频') return '<span class="fwd-att">🎬 '+esc(label)+' <a class="vid-link" href="'+esc(a.url)+'" target="_blank" rel="noopener">点击预览/下载</a></span>';
        if(a.type==='语音') return '<span class="fwd-att">🔊 '+esc(label)+' <a class="vid-link" href="'+esc(a.url)+'" target="_blank" rel="noopener">点击试听/下载</a></span>';
        return '<span class="fwd-att">📎 '+esc(label)+' <a class="vid-link" href="'+esc(a.url)+'" target="_blank" rel="noopener">下载</a></span>';
      }
      return '<span class="fwd-att">📎 '+esc(label)+'</span>';
    }).join(' ');
    return '<div class="fwd-msg"><div class="fwd-head">'+(sender?'<span class="fwd-sender">'+esc(sender)+'</span>':'')+'<span class="fwd-idx">#'+(i+1)+'</span></div>'+
      (txt?'<div class="fwd-text">'+esc(txt)+'</div>':'')+
      (atts?'<div class="fwd-atts">'+atts+'</div>':'')+
      '</div>';
  }).join('');
  return '<div class="forward-block"><div class="forward-title">📑 群聊的聊天记录 ('+fwds.length+' 条)</div>'+items+'</div>';
}
// 禁言时长下拉 + 自定义输入（常用档位 1m/5m/10m/30m/1h/12h/1d/7d/30d）
// 每个下拉框按各自消息 msg_id 独立维护选中值（存 sessionStorage 的独立 key），不共用全局状态
var MUTE_PRESETS=['1m','5m','10m','30m','1h','12h','1d','7d','30d'];
function muteDurControl(m){
  var cur=sessionStorage.getItem('wp_mute_dur_'+m.msg_id)||'';  // 只读本条消息自己的时长
  var isCustom=cur && MUTE_PRESETS.indexOf(cur)<0;
  var opts=MUTE_PRESETS.map(function(p){return '<option value="'+p+'"'+(cur===p?' selected':'')+'>'+p+'</option>';}).join('');
  var sel='<select class="dur-select" data-msgid="'+esc(m.msg_id)+'" onchange="durChange(this)">'+
    '<option value="">档位</option>'+opts+'<option value="custom">自定义</option></select>';
  var cust=isCustom
    ? '<input class="dur-custom" data-msgid="'+esc(m.msg_id)+'" value="'+esc(cur)+'" title="禁言时长，支持 s/m/h/d 如 30s 5m 2h 1d">'
    : '<input class="dur-custom" data-msgid="'+esc(m.msg_id)+'" style="display:none" title="禁言时长，支持 s/m/h/d 如 30s 5m 2h 1d">';
  return sel+cust;
}
function durChange(sel){
  // 只更新/显示【本条消息】自己的下拉框，绝不写全局
  var msgid=sel.dataset.msgid;
  var cust=document.querySelector('.dur-custom[data-msgid="'+msgid+'"]');
  if(sel.value==='custom'){ if(cust) cust.style.display='inline-block'; }
  else {
    if(cust){ cust.style.display='none'; cust.value=''; }
    if(sel.value) sessionStorage.setItem('wp_mute_dur_'+msgid, sel.value);  // 存本条消息独立 key
    else sessionStorage.removeItem('wp_mute_dur_'+msgid);
  }
}
async function recall(btn){
  const gid=btn.dataset.gid, mid=btn.dataset.mid;
  if(!mid){alert('该消息无ID');return;}
  if(!confirm('确认撤回？'))return;
  btn.disabled=true;btn.textContent='撤回中...';
  const r=await api('/api/recall',{method:'POST',body:JSON.stringify({group_id:gid,msg_id:mid,admin:adminLabel()})});
  btn.disabled=false;btn.textContent='撤回';
  if(r.ok){
    // 立刻给本条消息打“已撤回”灰显标记（后端缓存也会同步，刷新后仍保持）
    const msgEl=btn.closest('.msg');
    if(msgEl) msgEl.classList.add('recalled');
    btn.parentElement.innerHTML='<span class="rec-tag">已撤回</span>';
  }
  else alert('撤回失败：'+(r.error||'未知'));
}
function adminLabel(){
  // 透传管理员身份：当前登录会话即管理员，可取会话标识
  return localStorage.getItem('wp_admin')||('web-admin#'+String(sid).slice(0,6));
}
async function mute(btn){
  const gid=btn.dataset.gid, mid=btn.dataset.mid, msgId=btn.dataset.msgid;
  if(!mid){alert('无法确定成员 OpenID（可能是私聊或历史消息），禁言失败');return;}
  // 从下拉/自定义输入读取时长（不靠手动填 openid，member_openid 已绑定在 data-mid）
  const sel=document.querySelector('.dur-select[data-msgid="'+msgId+'"]');
  const cust=document.querySelector('.dur-custom[data-msgid="'+msgId+'"]');
  let dur='';
  if(sel && sel.value==='custom'){ dur=(cust?cust.value:'').trim(); }
  else if(sel && sel.value){ dur=sel.value; }
  if(!dur){ alert('请选择或输入禁言时长'); return; }
  if(!confirm('确认禁言该成员 '+dur+' ？'))return;
  btn.disabled=true;btn.textContent='禁言中...';
  const r=await api('/api/mute',{method:'POST',body:JSON.stringify({group_id:gid,member_id:mid,duration:dur,admin:adminLabel()})});
  btn.disabled=false;btn.textContent='禁言';
  if(r.ok){
    // 禁言成功：只清空【本条消息】的时长与输入状态，不影响其他消息
    sessionStorage.removeItem('wp_mute_dur_'+msgId);
    if(sel){ sel.value=''; }
    if(cust){ cust.style.display='none'; cust.value=''; }
    // 记录禁言状态并启动倒计时（到 0 自动移除"禁言中"徽标）
    var secs=parseDurSec(dur);
    if(secs>0){
      muteInfo[mid]={remaining:secs, until:Date.now()+secs*1000};
      startMuteTicker();
      updateMuteBadges();
    }
    alert('已禁言 '+dur);
  } else {
    // 40103004（目标为管理员/群主）直接提示不能禁言，不重试
    alert(r.error||'禁言失败');
  }
}
async function loadGroups(){
  const r=await api('/api/groups');
  if(r.ok&&r.groups){const sel=document.getElementById('gid'),cur=sel.value;sel.innerHTML='<option value="">全部群</option>'+r.groups.map(g=>'<option value="'+esc(g)+'">'+esc(g)+'</option>').join('');sel.value=cur;}
}
// ===== 指定群发消息面板：加载已映射群（含真实 group_openid）=====
var atList=[];  // 已@的成员 {oid, nick}，发送时随文本一起送后端
function atMember(btn){
  const oid=btn.dataset.oid||'', nick=btn.dataset.nick||'';
  if(!oid){ alert('缺少 OpenID，无法@'); return; }
  // 避免重复@同一人
  const exists=atList.some(function(a){return a.oid===oid;});
  if(!exists){ atList.push({oid:oid, nick:nick}); }
  const input=document.getElementById('sendText');
  // 输入框显示 @昵称，openid 单独存 atList 随发送送后端
  const label=atList.map(function(a){return '@'+a.nick;}).join(' ');
  const raw=input.value;
  // 去掉已有@昵称前缀再重新拼，避免重复堆叠
  input.value=label+(raw?(' '+raw.replace(/(^|\\s)@[^\\s@]+/g,'').trim()):'');
  input.focus();
}
async function loadSendGroups(){
  try{
    const r=await api('/api/groups/detail');
    const sel=document.getElementById('sendGid');
    if(r.ok&&r.groups){
      const cur=sel.value;
      sel.innerHTML='<option value="">指定群发消息 → 选择群</option>'+
        r.groups.map(function(g){return '<option value="'+esc(g.group_openid||g.group_id)+'">'+(g.group_openid?'[真实]':'[映射] ')+esc(g.group_id)+(g.group_openid?' ('+esc(g.group_openid.slice(0,10))+'...)':'')+'</option>';}).join('');
      sel.value=cur;
    }
  }catch(e){}
}
async function doSend(){
  const goid=document.getElementById('sendGid').value;
  let text=document.getElementById('sendText').value;
  const msg=document.getElementById('sendMsg');
  if(!goid){ msg.textContent='请选择目标群'; msg.style.color='var(--red)'; return; }
  // 把 @昵称 从文本里剥掉（@ 由 at_openids 送后端构建 mentions），保留真实输入
  const atOids=atList.map(function(a){return a.oid;});
  const labels=atList.map(function(a){return '@'+a.nick;});
  let clean=text;
  for(let i=0;i<labels.length;i++){ clean=clean.split(labels[i]).join(''); }
  clean=clean.replace(/^\\s+|\\s+$/g,'');
  if(!clean){ msg.textContent='请输入发送内容（可先@人再输入文字）'; msg.style.color='var(--red)'; return; }
  const r=await api('/api/send',{method:'POST',body:JSON.stringify({group_openid:goid,text:clean,at_openids:atOids})});
  if(r.ok){
    msg.textContent='已发送到群 '+(goid.slice(0,12))+(atOids.length?'（@'+atOids.length+'人）':'');
    msg.style.color='var(--green)';
    document.getElementById('sendText').value='';
    atList=[];
  }
  else{ msg.textContent=r.error||'发送失败'; msg.style.color='var(--red)'; }
}
(async function init(){ checkAuth(); })();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    print(f"[中控台] 独立调试模式（未连接主程序，撤回/发送需主程序注册回调）")
    print(f"[中控台] 访问 http://{HOST}:{PORT}/")
    start()
    threading.Event().wait()

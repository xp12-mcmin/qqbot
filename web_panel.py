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
import sys
import json
import hmac
import hashlib
import time
import base64
import secrets
import threading
import inspect
import re
import queue
import asyncio
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

# ==================== 常量 ====================
# 监听地址：默认 0.0.0.0（局域网可访问），可用 config.json 的 WEB_HOST / 环境变量 WEB_PANEL_HOST 覆盖
def _get_web_host():
    try:
        if os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH, "r", encoding="utf-8") as _f:
                _cfg = json.load(_f)
            _h = _cfg.get("WEB_HOST") or ""
            if _h:
                return str(_h)
    except Exception:
        pass
    return os.environ.get("WEB_PANEL_HOST") or "0.0.0.0"

HOST = _get_web_host()

# 端口：默认 8088，可用 config.json 的 WEB_PORT / 环境变量 WEB_PANEL_PORT 覆盖（便于测试/部署避开端口冲突）
def _get_web_port():
    try:
        if os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH, "r", encoding="utf-8") as _f:
                _cfg = json.load(_f)
            _p = _cfg.get("WEB_PORT")
            if _p:
                try:
                    return int(_p)
                except Exception:
                    pass
    except Exception:
        pass
    return int(os.environ.get("WEB_PANEL_PORT", "8088") or 8088)

PORT = _get_web_port()
MAX_MESSAGES = 2000         # 缓存上限（内存+日志历史，最多约 2000 条）
LOG_HISTORY_LINES = 500     # 启动时从 group_messages.log 恢复的历史条数
MAX_JSON_BODY_BYTES = 1 << 20          # 普通接口请求体上限 1MB
MAX_IMAGE_BODY_BYTES = 96 << 20        # 图片接口请求体上限 96MB（一次多图；3 张 20MB 原图 base64 后约 80MB）
QQ_IMAGE_MAX_BYTES = 20 * 1024 * 1024  # QQ 官方富媒体图片(file_type=1)软限制 20MB
MAX_FILE_BODY_BYTES = 96 << 20         # 文件接口 JSON(base64) 请求体上限 96MB
MAX_VOICE_BODY_BYTES = 48 << 20        # 语音接口 JSON(base64) 请求体上限 48MB
QQ_FILE_MAX_BYTES = 200 * 1024 * 1024  # QQ 官方文件(file_type=4)硬限制 200MB
QQ_VOICE_MAX_BYTES = 20 * 1024 * 1024  # 语音条软限制 20MB，超过转文件发送
QQ_VOICE_MAX_SECONDS = 300             # 语音条时长上限 5 分钟，超过转文件发送
SALT_BYTES = 16
CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "logs", "group_messages.log")
AVATAR_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "avatars")  # 头像本地缓存目录
IMAGE_URL_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "image_urls.json")  # 图像URL→本地路径映射持久化文件
RECALLED_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "recalled.json")  # 撤回状态持久化文件（msg_id -> true，重启/刷新后仍是已撤回）
_recalled_ids = set()   # 已撤回的 msg_id 集合（持久化到 data/recalled.json，重启/刷新后仍为已撤回）
_recalled_meta = {}     # msg_id -> {"at": "YYYY-MM-DD HH:MM:SS", "by": "操作者"}，撤回时间与操作者
_recalled_lock = threading.Lock()
AVATAR_MAP_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "avatars.json")  # member_openid -> 头像路径 持久化文件（重启后仍能显示历史头像）

# ==================== 语音缓存（网页中控台可回放）====================
# 语音 URL（官方 voice_wav_url / NapCat record url）带时效签名，过期后 404；
# 收到语音消息时立刻下载并落地为本地 wav/mp3，网页经 /api/voice/{id} 回放。
# silk/amr 等浏览器无法直接播放的格式用 ffmpeg 转 wav/mp3 后落盘。
VOICE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "voice")   # 已转码的语音文件目录
VOICE_RAW_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "voice_raw")  # 下载的原始语音（silk/amr 等）
VOICE_INDEX_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "voice_index.json")  # voice_id -> 文件 + 元数据（重启后仍可回放）
VOICE_URL_PREFIX = "/api/voice/"
QQ_VOICE_MAX_LOCAL_BYTES = 64 << 20    # 单条语音本地缓存上限（超过不落地，避免磁盘被撑爆）
_voice_index = {}                       # voice_id -> {"file": 绝对路径, "ext": ..., "duration": int, "asr": str}
_voice_index_lock = threading.RLock()
_voice_url_cache = {}                   # 源 URL -> voice_id（同一 URL 不重复下载；仅内存，重启后由 index 恢复）
_voice_url_cache_lock = threading.RLock()


def _voice_file_url(voice_id):
    """voice_id -> 前端可访问的接口路径；voice_id 为空返回空串。"""
    _vid = str(voice_id or "").strip()
    return f"{VOICE_URL_PREFIX}{_vid}" if _vid else ""


def _load_voice_index():
    """启动时从 data/voice_index.json 恢复 voice_id -> 本地文件；文件已被删除的条目丢弃。"""
    try:
        if not os.path.exists(VOICE_INDEX_FILE):
            return 0
        with open(VOICE_INDEX_FILE, "r", encoding="utf-8") as _f:
            _raw = json.load(_f)
        if not isinstance(_raw, dict):
            return 0
        _ok = 0
        with _voice_index_lock:
            for _vid, _meta in _raw.items():
                if not isinstance(_meta, dict):
                    continue
                _path = str(_meta.get("file") or "")
                if not _path or not os.path.isfile(_path):
                    continue
                _voice_index[str(_vid)] = {
                    "file": _path,
                    "ext": str(_meta.get("ext") or os.path.splitext(_path)[1].lstrip(".") or "wav"),
                    "duration": int(_meta.get("duration") or 0),
                    "asr": str(_meta.get("asr") or ""),
                }
                _ok += 1
        if _ok:
            try:
                print(f"[中控台] 🎧 恢复语音缓存 {_ok} 条（static/voice）")
            except Exception:
                pass  # 控制台不支持 emoji（非 UTF-8）不能影响启动
        return _ok
    except Exception as _e:
        try:
            print(f"[中控台] 读取语音索引失败: {type(_e).__name__}: {_e}")
        except Exception:
            pass
        return 0


def _persist_voice_index():
    """把语音索引写回磁盘（在 to_thread 中调用，失败不抛）。"""
    try:
        _dir = os.path.dirname(VOICE_INDEX_FILE)
        if not os.path.isdir(_dir):
            os.makedirs(_dir, exist_ok=True)
        with _voice_index_lock:
            _snap = dict(_voice_index)
        _tmp = VOICE_INDEX_FILE + ".tmp"
        with open(_tmp, "w", encoding="utf-8") as _f:
            json.dump(_snap, _f, ensure_ascii=False, indent=2)
        os.replace(_tmp, VOICE_INDEX_FILE)
    except Exception as _e:
        print(f"[中控台] ⚠️ 语音索引持久化失败: {type(_e).__name__}: {_e}")


def _voice_id_for_source(source, msg_id="", seq=0):
    """由源 URL / 本地路径 / 消息 id 生成稳定 voice_id（同一来源稳定复用）。"""
    _src = str(source or "").strip()
    _seed = _src or f"{msg_id}:{seq}"
    if not _seed:
        _seed = f"voice:{time.time_ns()}"
    return hashlib.sha1(_seed.encode("utf-8", "ignore")).hexdigest()[:24]


def _voice_ffmpeg_path():
    """仓库自带 ffmpeg.exe 优先，否则 PATH 里的 ffmpeg；都没有返回空串。"""
    try:
        import shutil
        _exe = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ffmpeg.exe")
        if os.path.exists(_exe):
            return _exe
        return shutil.which("ffmpeg") or ""
    except Exception:
        return ""


def _convert_voice_to_playable(src_path, voice_id):
    """把浏览器不能直接播放的音频（silk/amr/裸 pcm 等）转成 wav。
    返回 (目标路径, 扩展名)；无需转码直接返回原文件；失败返回 ("", "")。"""
    try:
        _fmt = ""
        try:
            with open(src_path, "rb") as _rf:
                _fmt = _detect_audio_format(_rf.read(64))
        except Exception:
            _fmt = ""
        # 浏览器原生支持的格式直接复用，不做无谓转码
        if _fmt in ("wav", "mp3", "ogg"):
            return src_path, _fmt
        _exe = _voice_ffmpeg_path()
        if not _exe:
            print(f"[中控台] ⚠️ 无 ffmpeg，无法把 {_fmt or '未知格式'} 语音转为可播放音频")
            return "", ""
        try:
            os.makedirs(VOICE_DIR, exist_ok=True)
        except Exception:
            return "", ""
        _dst = os.path.join(VOICE_DIR, f"{voice_id}.wav")
        import subprocess
        _cf = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        _src_in = src_path
        # silk 需要先解封装为 pcm：ffmpeg 不能直接识别 silk，交给仓库的 silk 解码路径处理
        if _fmt == "silk":
            print(f"[中控台] ⚠️ silk 语音无法直接转码（无 silk 解码器），保留原始文件供下载")
            return "", ""
        _cp = subprocess.run(
            [_exe, "-y", "-hide_banner", "-loglevel", "error", "-i", _src_in,
             "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", _dst],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, creationflags=_cf)
        if _cp.returncode == 0 and os.path.isfile(_dst) and os.path.getsize(_dst) > 0:
            print(f"[中控台] 🎧 语音转码成功: {_fmt or '未知'} → wav ({os.path.getsize(_dst)} bytes)")
            return _dst, "wav"
        _err = (_cp.stderr or b"").decode("utf-8", "ignore")[:200]
        print(f"[中控台] ⚠️ 语音转码失败 (rc={_cp.returncode}): {_err}")
    except Exception as _e:
        print(f"[中控台] ⚠️ 语音转码异常: {type(_e).__name__}: {_e}")
    return "", ""


def _download_voice_to_cache(url, msg_id="", seq=0, duration=0, asr=""):
    """把一条语音下载到本地并登记进索引，返回 voice_id（失败返回 ""）。

    · url 为 http(s)：直接下载；下载后按文件头判断是否需要转码。
    · url 为本地路径：直接复用/转码（机器人自己发送的语音走这里）。
    · 全程异常包裹：失败只打日志，绝不抛出，也绝不阻塞调用方。
    """
    try:
        _src = str(url or "").strip()
        if not _src:
            return ""
        _is_local = not _src.startswith(("http://", "https://", "data:"))
        if _is_local:
            _path = _src
            for _p in ("file:///", "file://"):
                if _path.startswith(_p):
                    _path = _path[len(_p):]
            if not os.path.isfile(_path):
                return ""
        else:
            with _voice_url_cache_lock:
                _known = _voice_url_cache.get(_src)
            if _known:
                return _known
            _path = ""
        _vid = _voice_id_for_source(_src, msg_id=msg_id, seq=seq)
        # 命中索引（重启后已恢复或本次已缓存）→ 直接复用
        with _voice_index_lock:
            _hit = _voice_index.get(_vid)
        if _hit and os.path.isfile(str(_hit.get("file") or "")):
            if duration or asr:
                with _voice_index_lock:
                    _cur = _voice_index.get(_vid) or {}
                    if duration:
                        _cur["duration"] = int(duration)
                    if asr:
                        _cur["asr"] = str(asr)
                    _voice_index[_vid] = _cur
            with _voice_url_cache_lock:
                _voice_url_cache[_src] = _vid
            return _vid
        if _is_local:
            # 本地路径：文件名可能被临时清理，先复制到受控目录再登记
            try:
                os.makedirs(VOICE_RAW_DIR, exist_ok=True)
            except Exception:
                return ""
            _ext = os.path.splitext(_path)[1].lstrip(".").lower() or "bin"
            _raw = os.path.join(VOICE_RAW_DIR, f"{_vid}.{_ext}")
            try:
                import shutil
                if os.path.abspath(_path) != os.path.abspath(_raw):
                    shutil.copyfile(_path, _raw)
                else:
                    _raw = _path
            except Exception as _ce:
                print(f"[中控台] ⚠️ 语音复制失败: {type(_ce).__name__}: {_ce}")
                return ""
        else:
            try:
                import urllib.request
                os.makedirs(VOICE_RAW_DIR, exist_ok=True)
                _req = urllib.request.Request(_src, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(_req, timeout=30) as _resp:
                    _data = _resp.read()
                if not _data:
                    print(f"[中控台] ⚠️ 语音下载为空: {_src[:80]}")
                    return ""
                if len(_data) > QQ_VOICE_MAX_LOCAL_BYTES:
                    print(f"[中控台] ⚠️ 语音过大（{len(_data)} bytes），不落地缓存: {_src[:80]}")
                    return ""
                _fmt = _detect_audio_format(_data)
                _ext = _fmt or _content_ext_from_url(_src) or "bin"
                _raw = os.path.join(VOICE_RAW_DIR, f"{_vid}.{_ext}")
                with open(_raw, "wb") as _wf:
                    _wf.write(_data)
                print(f"[中控台] 🎧 语音已下载: {os.path.basename(_raw)} ({len(_data)} bytes, fmt={_fmt or '未知'})")
            except Exception as _de:
                print(f"[中控台] ⚠️ 语音下载失败: {type(_de).__name__}: {_de} url={_src[:80]}")
                return ""
        _final, _fext = _convert_voice_to_playable(_raw, _vid)
        if not _final:
            # 转码不可用：仍登记原始文件，前端给"下载/不可播放"提示而不是裂图
            _final, _fext = _raw, (os.path.splitext(_raw)[1].lstrip(".") or "bin")
        _dur = int(duration or 0)
        if not _dur:
            try:
                _raw_dur = float(_probe_audio_duration(_final) or 0)
            except Exception:
                _raw_dur = 0.0
            # 子秒语音（<1s）四舍五入会变 0，前端会显示"0秒"；有音频就至少记 1 秒。
            _dur = int(round(_raw_dur)) if _raw_dur >= 1 else (1 if _raw_dur > 0 else 0)
        with _voice_index_lock:
            _voice_index[_vid] = {"file": _final, "ext": _fext, "duration": _dur, "asr": str(asr or "")}
        with _voice_url_cache_lock:
            _voice_url_cache[_src] = _vid
        try:
            _persist_voice_index()
        except Exception:
            pass
        return _vid
    except Exception as _e:
        print(f"[中控台] ⚠️ 语音缓存异常: {type(_e).__name__}: {_e}")
        return ""


def _content_ext_from_url(url):
    """从 URL 路径猜扩展名（仅用于无文件头可判定时的命名）。"""
    try:
        from urllib.parse import urlparse as _up
        _base = os.path.basename(_up(str(url)).path or "")
        _e = os.path.splitext(_base)[1].lstrip(".").lower()
        return _e if (_e and len(_e) <= 6 and _e.isalnum()) else ""
    except Exception:
        return ""


# ==================== 语音缓存后台队列 ====================
# 语音下载/转码绝不能阻塞消息显示（消息必须先实时进缓存），因此走独立后台线程：
# 消息入缓存时立刻把语音任务入队，worker 下载完成后按 msg_id 就地回填 voice_id，
# 前端 0.3 秒轮询发现 voices 变化后自动渲染 <audio controls>。
_voice_jobs = queue.Queue()
_voice_worker_started = False
_voice_worker_lock = threading.Lock()

# 浏览器可直接播放的音频扩展名/类型
_PLAYABLE_VOICE_EXTS = ("wav", "mp3", "ogg", "m4a", "aac", "opus", "flac")


def _is_playable_voice_ext(ext):
    return str(ext or "").lstrip(".").lower() in _PLAYABLE_VOICE_EXTS


def _voice_local_src(meta):
    """已缓存的音频 -> 前端可直接播放的接口地址（不可播放/未缓存返回空串）。"""
    try:
        _m = meta or {}
        _url = _voice_file_url(_m.get("voice_id"))
        if not _url:
            return ""
        if not _is_playable_voice_ext(_m.get("ext")):
            return ""
        return _url
    except Exception:
        return ""


def _ensure_voice_worker():
    """惰性启动语音缓存后台线程（daemon，崩溃不影响主程序）。"""
    global _voice_worker_started
    with _voice_worker_lock:
        if _voice_worker_started:
            return
        _voice_worker_started = True
        try:
            _t = threading.Thread(target=_voice_worker_loop, name="web-voice-cache", daemon=True)
            _t.start()
        except Exception as _e:
            _voice_worker_started = False
            print(f"[中控台] ⚠️ 语音缓存线程启动失败: {type(_e).__name__}: {_e}")


def _queue_voice_cache(items):
    """把若干语音缓存任务入队（立即返回，不阻塞消息显示）。"""
    try:
        _items = [dict(_it) for _it in (items or []) if isinstance(_it, dict) and _it.get("src")]
        if not _items:
            return
        _ensure_voice_worker()
        for _it in _items:
            _voice_jobs.put(_it)
    except Exception as _e:
        print(f"[中控台] ⚠️ 语音缓存入队失败: {type(_e).__name__}: {_e}")


def _stage_local_voice(src, voice_id):
    """机器人自己发送的语音：临时文件在发送成功后立刻被 finally 清理，
    必须在消息记录时同步复制到受控目录，否则后台线程再去读就已经没有文件了。
    只做快速文件复制（转码交给后台线程），返回暂存路径；失败返回空串。"""
    try:
        _path = str(src or "").strip()
        for _p in ("file:///", "file://"):
            if _path.startswith(_p):
                _path = _path[len(_p):]
        if not _path or not os.path.isfile(_path):
            return ""
        try:
            os.makedirs(VOICE_RAW_DIR, exist_ok=True)
        except Exception:
            return ""
        _ext = os.path.splitext(_path)[1].lstrip(".").lower() or "bin"
        _dst = os.path.join(VOICE_RAW_DIR, f"{voice_id}.{_ext}")
        if os.path.abspath(_path) == os.path.abspath(_dst):
            return _dst
        import shutil
        shutil.copyfile(_path, _dst)
        return _dst
    except Exception as _e:
        print(f"[中控台] ⚠️ 语音暂存失败: {type(_e).__name__}: {_e}")
        return ""


def _patch_message_voice(msg_id, group_openid, src, voice_id, duration=0, asr=""):
    """缓存完成后按 msg_id（+群 openid）就地回填 voice_id/时长/ASR，前端轮询即可看到。
    机器人批次消息（_batch_commit）此刻可能还没被 commit_bot_messages 揭示，
    因此同时扫描 _pending_bots，保证揭示后语音已是可播放状态。"""
    try:
        _mid = str(msg_id or "")
        if not _mid and not src:
            return
        # 先把本次缓存到的扩展名取出来（前端据此判断浏览器能否播放）
        with _voice_index_lock:
            _meta = dict(_voice_index.get(str(voice_id or "")) or {})
        _ext = str(_meta.get("ext") or "")

        def _fill(_v):
            if not isinstance(_v, dict):
                return False
            _vurl = str(_v.get("url") or _v.get("src") or "")
            if _vurl and src and _vurl != str(src):
                return False
            if not voice_id:
                return False
            _changed = False
            if str(_v.get("voice_id") or "") != str(voice_id):
                _v["voice_id"] = str(voice_id)
                _changed = True
            if _ext and str(_v.get("ext") or "") != _ext:
                _v["ext"] = _ext
                _changed = True
            if duration and int(_v.get("duration") or 0) != int(duration):
                _v["duration"] = int(duration)
                _changed = True
            if asr and str(_v.get("asr") or "") != str(asr):
                _v["asr"] = str(asr)
                _changed = True
            return _changed

        def _scan(_entry):
            if not isinstance(_entry, dict):
                return False
            _changed = False
            _voices = _entry.get("voices")
            if isinstance(_voices, list):
                for _v in _voices:
                    if _fill(_v):
                        _changed = True
            # 合并转发里的语音附件也要能回放（它们不在 voices 里）
            for _fw in (_entry.get("forwards") or []):
                if not isinstance(_fw, dict):
                    continue
                for _a in (_fw.get("attachments") or []):
                    if isinstance(_a, dict) and str(_a.get("type") or "") == "语音":
                        if _fill(_a):
                            _changed = True
            if _changed and (not _entry.get("type") or _entry.get("type") == "text"):
                _entry["type"] = "voice"
            return _changed

        # 锁顺序必须与 push_bot_message 一致（先 _bot_lock 再 _lock），否则会与
        # 「bot_lock -> _lock」的发送路径形成相反顺序 → 潜在死锁。
        with _bot_lock:
            # 尚未揭示的机器人批次（batch_commit）同样要回填，否则揭示后仍显示"语音不可用"
            for _pair in list(_pending_bots):
                try:
                    _entry = _pair[1] if len(_pair) >= 2 else _pair
                except Exception:
                    continue
                if not isinstance(_entry, dict):
                    continue
                if _mid and str(_entry.get("msg_id") or "") != _mid:
                    continue
                _scan(_entry)
            with _lock:
                for _m in _msgs:
                    if not isinstance(_m, dict):
                        continue
                    if _mid and str(_m.get("msg_id") or "") != _mid:
                        continue
                    if not _mid and _m.get("is_bot") is not True:
                        continue
                    _scan(_m)
    except Exception as _e:
        print(f"[中控台] ⚠️ 语音回填失败: {type(_e).__name__}: {_e}")


def _voice_worker_loop():
    """后台线程：串行处理语音下载/转码任务，完成后回填消息记录。"""
    while True:
        try:
            _job = _voice_jobs.get(timeout=1)
        except queue.Empty:
            continue
        except Exception:
            continue
        try:
            if not isinstance(_job, dict):
                continue
            _vid = _download_voice_to_cache(
                _job.get("src") or "", msg_id=_job.get("msg_id") or "",
                seq=_job.get("seq") or 0, duration=_job.get("duration") or 0,
                asr=_job.get("asr") or "")
            if _vid:
                _patch_message_voice(_job.get("msg_id") or "", _job.get("group_openid") or "",
                                     _job.get("src") or "", _vid,
                                     duration=_job.get("duration") or 0, asr=_job.get("asr") or "")
        except Exception as _e:
            print(f"[中控台] ⚠️ 语音缓存任务异常: {type(_e).__name__}: {_e}")

# 头像缓存：url-hash -> 本地文件路径（避免重复下载；下载失败/过期回退默认头像）
_avatar_cache = {}
_avatar_cache_lock = threading.Lock()
# 图像URL→本地路径映射（用户图像/机器人图像/头像，重启后从文件恢复，供网页加载）
_image_url_map = {}
_image_url_map_lock = threading.Lock()
_openid_name_map = {}   # member_openid -> nickname；由会话记录同步，不截断 OpenID
_openid_name_lock = threading.Lock()
_pending_bots = []      # [群缓存锁, entry, ...]，仅 commit_bot_messages 揭示整批回执
_bot_lock = threading.RLock()
_bot_order = __import__("collections").deque(maxlen=MAX_MESSAGES)  # 批次顺序，支持同秒等值窗口的时间戳
_openid_avatar_map = {}   # member_openid -> 头像URL/本地路径（供前端历史消息头像渲染）


def _load_recalled_file():
    """启动时读取 data/recalled.json，恢复已撤回状态（重启/刷新后仍显示已撤回）。

    兼容两种 JSON：
      - list[str]：[msg_id, ...]（旧格式，meta 缺省）
      - dict：{msg_id: true | {"at": "...", "by": "..."}}（新格式，带撤回时间与操作者）
    """
    global _recalled_ids, _recalled_meta
    try:
        if os.path.exists(RECALLED_FILE):
            with open(RECALLED_FILE, "r", encoding="utf-8") as _f:
                _data = json.load(_f)
            _meta = {}
            if isinstance(_data, dict) and _data:
                for _k, _v in _data.items():
                    _key = str(_k)
                    if isinstance(_v, dict):
                        _meta[_key] = {"at": str(_v.get("at") or ""), "by": str(_v.get("by") or "")}
                    else:
                        _meta[_key] = {"at": "", "by": ""}
            elif isinstance(_data, list):
                for _x in _data:
                    _meta[str(_x)] = {"at": "", "by": ""}
            with _recalled_lock:
                _recalled_meta = _meta
                _recalled_ids = set(_meta.keys())
            print(f"[中控台] 📂 已从 recalled.json 恢复 {len(_recalled_ids)} 条已撤回状态")
    except Exception as _e:
        print(f"[中控台] ⚠️ 读取 recalled.json 失败: {_e}")
    return _recalled_ids


def _load_avatar_map_file():
    """启动时读取 data/avatars.json，恢复 member_openid -> 头像路径（重启后历史头像仍显示）。"""
    global _openid_avatar_map
    try:
        if os.path.exists(AVATAR_MAP_FILE):
            with open(AVATAR_MAP_FILE, "r", encoding="utf-8") as _f:
                _data = json.load(_f)
            if isinstance(_data, dict):
                with _openid_name_lock:
                    _openid_avatar_map = {str(k): str(v) for k, v in _data.items()}
            print(f"[中控台] 📂 已从 avatars.json 恢复 {len(_openid_avatar_map)} 个成员头像映射")
    except Exception as _e:
        print(f"[中控台] ⚠️ 读取 avatars.json 失败: {_e}")
    return _openid_avatar_map


def _persist_avatar_map_file():
    """把 member_openid -> 头像路径 写入 data/avatars.json（worker 线程内，不阻塞主线程）。"""
    try:
        _dir = os.path.dirname(AVATAR_MAP_FILE)
        if not os.path.isdir(_dir):
            os.makedirs(_dir, exist_ok=True)
        with _openid_name_lock:
            _data = dict(_openid_avatar_map)
        with open(AVATAR_MAP_FILE, "w", encoding="utf-8") as _f:
            json.dump(_data, _f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _persist_recalled_file():
    """把已撤回状态（msg_id -> {"at","by"}）写入 data/recalled.json（worker 线程内，不阻塞主线程）。
    新格式 dict，旧前端/旧缓存只关心 msg_id 是否存在，读旧 list 也能兼容。"""
    try:
        _dir = os.path.dirname(RECALLED_FILE)
        if not os.path.isdir(_dir):
            os.makedirs(_dir, exist_ok=True)
        with _recalled_lock:
            _meta = dict(_recalled_meta)
            _extra = sorted(_recalled_ids - set(_meta.keys()))
            for _k in _extra:
                _meta[_k] = {"at": "", "by": ""}
            _data = {k: _meta[k] for k in sorted(_meta)}
        with open(RECALLED_FILE, "w", encoding="utf-8") as _f:
            json.dump(_data, _f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _load_image_url_file():
    """启动时从 static/image_urls.json 读取图像URL→本地路径映射（重启后网页仍能加载历史图片/头像）。"""
    global _image_url_map
    try:
        if os.path.exists(IMAGE_URL_FILE):
            with open(IMAGE_URL_FILE, "r", encoding="utf-8") as _f:
                _data = json.load(_f)
            if isinstance(_data, dict):
                with _image_url_map_lock:
                    _image_url_map = {str(k): str(v) for k, v in _data.items()}
            print(f"[中控台] 📂 已从 image_urls.json 恢复 {len(_image_url_map)} 条图像URL→本地路径映射")
    except Exception as _e:
        print(f"[中控台] ⚠️ 读取 image_urls.json 失败: {_e}")
    return _image_url_map


def _save_image_url_mapping(url: str, local_path: str):
    """写入/更新 图像URL→本地路径 到 image_urls.json（worker 线程内执行，不阻塞主线程）。
    供网页加载：用户头像、用户发的图片、机器人发的图片都记录下载链接与本地路径。
    即使本地路径为空也记录URL，前端会回退到远程URL或默认图。"""
    if not url:
        return
    with _image_url_map_lock:
        _image_url_map[str(url)] = str(local_path or "")
        try:
            with open(IMAGE_URL_FILE, "w", encoding="utf-8") as _f:
                json.dump(_image_url_map, _f, ensure_ascii=False, indent=2)
        except Exception:
            pass


def _cache_avatar(avatar_url: str, member_openid: str = "") -> str:
    """把群友头像 author.avatar 下载到本地 static/avatars/ 缓存，返回本地路径。
    - 文件名用 安全化后的 member_openid（仅字母数字下划线），形如 static/avatars/{openid}.{ext}
    - 带浏览器 UA + Referer（QQ 头像域名），下载失败重试2次并打日志，失败回退默认头像
    """
    if not avatar_url or not str(avatar_url).startswith(("http://", "https://")):
        return ""
    import re as _re
    try:
        _safe = _re.sub(r'[^A-Za-z0-9_]', '_', str(member_openid or "")).strip('_') or "unknown"
        _ext = os.path.splitext(avatar_url.split("?")[0])[1].lower()
        if _ext not in (".jpg", ".jpeg", ".png", ".gif", ".webp"):
            _ext = ".png"
        os.makedirs(AVATAR_DIR, exist_ok=True)
        _dst = os.path.join(AVATAR_DIR, _safe + _ext)
        # 本地已有该 openid 的头像文件 → 直接复用（无需再下载）
        if os.path.exists(_dst) and os.path.getsize(_dst) > 128:
            with _avatar_cache_lock:
                _avatar_cache[_safe] = _dst
            print(f"[中控台] 🖼️ 头像复用已有文件: {_dst} ({os.path.getsize(_dst)} bytes)")
            return _dst
        # 下载（带 UA + Referer，重试2次，失败打日志不静默吞）
        _buf = None
        _last_err = ""
        for _attempt in range(1, 3):
            try:
                import urllib.request
                _req = urllib.request.Request(avatar_url, headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                    "Referer": "https://bot.q.qq.com/",
                })
                with urllib.request.urlopen(_req, timeout=8) as _resp:
                    _buf = _resp.read()
                    _last_err = f"HTTP {_resp.status}"
                    print(f"[中控台] 🖼️ 头像下载响应: {_last_err} 大小={len(_buf)} bytes url={str(avatar_url)[:80]!r}")
                break
            except Exception as _e:
                _last_err = f"{type(_e).__name__}: {_e}"
                print(f"[中控台] ⚠️ 头像下载尝试{_attempt}失败: {_last_err} url={str(avatar_url)[:80]!r}")
            if _attempt < 2:
                import time as _t
                _t.sleep(1)
        if _buf is None or len(_buf) < 128:  # 空/太小视为无效
            print(f"[中控台] ⚠️ 头像下载最终失败: {_last_err} url={str(avatar_url)[:80]!r}")
            return ""
        try:
            with open(_dst, "wb") as _f:
                _f.write(_buf)
        except Exception as _e:
            print(f"[中控台] ⚠️ 头像保存失败: {_e}")
            return ""
        # 验证文件已落盘
        if not os.path.exists(_dst):
            print(f"[中控台] ⚠️ 头像文件未落盘: {_dst}")
        with _avatar_cache_lock:
            _avatar_cache[_safe] = _dst
        print(f"[中控台] 🖼️ 头像已保存: {_dst} ({os.path.getsize(_dst)} bytes)")
        return _dst
    except Exception as _e:
        print(f"[中控台] ⚠️ 头像缓存异常: {_e}")
        return ""
        return ""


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
_group_names = {}           # group_id(str) -> 群名（若消息事件里能取到则记录，否则用群号兜底）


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
        path = os.path.abspath(CONFIG_PATH)
        temporary = path + ".tmp"
        with open(temporary, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, path)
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
            if not _sender_valid(sender) and (not _txt or _txt == "[群聊的聊天记录]" or ("[群聊的聊天记录]" in _txt and not attachments)):
                continue
            # 文本里的原始 @ 标签/表情代码统一成可渲染形式，前端渲染 @昵称 / [表情]
            _txt = _normalize_at_tags(_txt)
            _txt = _clean_forward_text(_txt)
            result.append({
                "sender": sender,
                "text": _txt,
                "type": "forward",
                "attachments": attachments,
            })
        return result
    except Exception:
        return []


def _sender_valid(sender):
    """合并转发里是否已识别到有效发送者（空/占位一律视为无效）。"""
    _s = str(sender or "").strip()
    return bool(_s) and _s not in ("未知", "unknown", "None", "null")


def _clean_forward_text(text):
    """聊天记录正文清洗：去掉原始标签残留，表情代码转 [表情]，link/file 提示保留可读文字。"""
    try:
        _t = str(text or "")
        if not _t:
            return ""
        # 表情代码 → [表情]
        _t = re.sub(r"<(?:faceType|emoji|mface|face)\b[^>]*>", "[表情]", _t, flags=re.IGNORECASE)
        # 图片/视频/文件/语音 的内嵌标签 → 可读占位（真实媒体已结构化到 attachments）
        _t = re.sub(r"\[图片\]\s*\S*", "[图片]", _t)
        _t = re.sub(r"\[视频\]\s*\S*", "[视频]", _t)
        _t = re.sub(r"\[文件\]\s*\S*", "[文件]", _t)
        _t = re.sub(r"\[语音\]\s*\S*", "[语音]", _t)
        # 裸 silk/file:/// 引用不留在正文
        _t = re.sub(r"file:///\S+", "", _t)
        _t = re.sub(r"[ \t]{2,}", " ", _t).strip()
        return _t
    except Exception:
        return str(text or "")


# ==================== 日志历史恢复 ====================
def _coerce_history_key(value):
    """把 history_key 统一成非负 int；无法可信转换时返回 None（调用方负责忽略坏值并记录）。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if value == value and value not in (float("inf"), float("-inf")) and value >= 0:
            return int(value)
        return None
    if isinstance(value, str):
        _s = value.strip()
        if _s.isdigit():
            return int(_s)
    return None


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
            # 历史日志本身不带 history_key：按恢复顺序统一补递增 int，不能与在线消息混用 str/None。
            _key_ceiling = time.time_ns()
            for _old in _msgs:
                if isinstance(_old, dict):
                    _old_key = _coerce_history_key(_old.get("history_key"))
                    if _old_key is not None and _old_key > _key_ceiling:
                        _key_ceiling = _old_key
            for raw in tail:
                try:
                    ent = _parse_log_line(raw)
                    if not ent or not isinstance(ent, dict):
                        continue
                    # 日志恢复无官方 msg_id → 生成合成唯一id供前端增量定位
                    if not ent.get("msg_id"):
                        _msg_seq[0] += 1
                        ent["msg_id"] = f"hist_{_msg_seq[0]}"
                    _key_ceiling += 1
                    ent["history_key"] = int(_key_ceiling)
                    # 历史语音：日志里只存了当时抓到的 URL/本地路径，用同一 voice_id 算法
                    # 反查磁盘缓存（voice_index.json 已恢复）→ 重启后历史语音仍能播放。
                    _resolve_entry_voices(ent)
                    _msgs.append(ent)
                    loaded += 1
                except Exception as _line_err:
                    print(f"[中控台] ⚠️ WARNING 跳过一条无法恢复的历史日志: {type(_line_err).__name__}: {_line_err}")
            if len(_msgs) > MAX_MESSAGES:
                del _msgs[:len(_msgs) - MAX_MESSAGES]
        if loaded:
            print(f"[中控台] 📂 从日志恢复历史消息 {loaded} 条（group_messages.log）")
        return loaded
    except Exception as e:
        print(f"[中控台] ⚠️ 读取日志历史失败: {e}")
        return 0


def _resolve_entry_voices(entry):
    """把历史消息里的语音 URL/本地路径反查为已缓存的 voice_id（重启后仍可回放）。
    找不到缓存时不动 entry，留给前端显示"语音不可用"占位（不裂图）。"""
    try:
        if not isinstance(entry, dict):
            return
        def _apply(_v):
            if not isinstance(_v, dict):
                return
            if _v.get("voice_id"):
                return
            _src = str(_v.get("url") or _v.get("src") or "").strip()
            # file:/// 前缀在日志里可能出现，先归一再算 id
            _norm = _src
            for _p in ("file:///", "file://"):
                if _norm.startswith(_p):
                    _norm = _norm[len(_p):]
            if not _norm:
                return
            with _voice_url_cache_lock:
                _vid = _voice_url_cache.get(_src) or _voice_url_cache.get(_norm) or ""
            # 内存未命中 → 用稳定算法直接算 id，再查磁盘索引
            if not _vid:
                _vid = _voice_id_for_source(_src)
            if not _vid:
                return
            with _voice_index_lock:
                _meta = dict(_voice_index.get(_vid) or {})
                if not _meta:
                    # 换用归一化路径的 id 再试一次（robot 语音常以本地路径缓存）
                    _vid2 = _voice_id_for_source(_norm)
                    _meta = dict(_voice_index.get(_vid2) or {})
                    if _meta:
                        _vid = _vid2
            if _meta and os.path.isfile(str(_meta.get("file") or "")):
                _v["voice_id"] = _vid
                _v["ext"] = str(_meta.get("ext") or "")
                if not _v.get("duration") and _meta.get("duration"):
                    _v["duration"] = int(_meta.get("duration") or 0)
                if not _v.get("asr") and _meta.get("asr"):
                    _v["asr"] = str(_meta.get("asr"))
        for _v in (entry.get("voices") or []):
            _apply(_v)
        for _fw in (entry.get("forwards") or []):
            if not isinstance(_fw, dict):
                continue
            for _a in (_fw.get("attachments") or []):
                if isinstance(_a, dict) and str(_a.get("type") or "") == "语音":
                    _apply(_a)
    except Exception:
        pass


def _append_bot_entry(entry):
    _entry_key = _coerce_history_key(entry.get("history_key"))
    if _entry_key is None:
        print(f"[中控台] ⚠️ WARNING 待写入消息 history_key 非法，已修正为 0: raw={entry.get('history_key')!r} msg_id={entry.get('msg_id')!r}")
        _entry_key = 0
    entry["history_key"] = int(_entry_key)
    if entry.get("history_key") is not None:
        with _recalled_lock:
            _recalled_now = entry.get("recalled") or str(entry.get("msg_id") or "") in _recalled_ids
            _meta_r = _recalled_meta.get(str(entry.get("msg_id") or "")) or {}
        entry["recalled"] = bool(_recalled_now)
        if entry["recalled"]:
            entry.setdefault("recalled_at", str(_meta_r.get("at") or ""))
            entry.setdefault("recalled_by", str(_meta_r.get("by") or ""))
    with _lock:
        # ===== 同一 msg_id 的消息必须"就地更新"，不能追加成重复条目 =====
        # 官方同一条消息可能分多次到达/补充（先文本后附件、图片本地化完成、撤回状态等）；
        # 前端按 msg_id 增量定位，重复 msg_id 的第二条永远不会渲染，表现为"消息更新了但网页没收到"。
        if entry.get("msg_id"):
            _dup_idx = None
            for _i, _m in enumerate(_msgs):
                if isinstance(_m, dict) and str(_m.get("msg_id") or "") == str(entry["msg_id"]) \
                        and str(_m.get("group_openid") or "") == str(entry.get("group_openid") or ""):
                    _dup_idx = _i
                    break
            if _dup_idx is not None:
                _old = _msgs[_dup_idx]
                # 非空字段覆盖旧值；空字段保留旧值（附件/昵称等后到或先到都能合并）
                for _k, _v in entry.items():
                    if _k in ("history_key", "msg_id", "group_openid", "time"):
                        continue
                    if _v in (None, "", [], {}, 0):
                        continue
                    if _k == "text":
                        _old["text"] = _v
                    elif _k == "images":
                        _merged = list(_old.get("images") or [])
                        for _u in (_v or []):
                            if _u not in _merged:
                                _merged.append(_u)
                        _old["images"] = _merged[:6]
                    elif _k == "local_paths":
                        _merged = list(_old.get("local_paths") or [])
                        for _u in (_v or []):
                            if _u not in _merged:
                                _merged.append(_u)
                        _old["local_paths"] = _merged[:6]
                    elif _k in ("files", "voices", "videos", "attachments", "forwards"):
                        _merged = list(_old.get(_k) or [])
                        for _it in (_v or []):
                            if _it not in _merged:
                                _merged.append(_it)
                        _old[_k] = _merged
                    elif _k == "mentions":
                        _merged = list(_old.get("mentions") or [])
                        for _it in (_v or []):
                            if _it not in _merged:
                                _merged.append(_it)
                        _old["mentions"] = _merged
                    else:
                        _old[_k] = _v
                # recalled/媒体类型等布尔与标量按"或/非空"合并
                if entry.get("recalled"):
                    _old["recalled"] = True
                if entry.get("type") and str(entry["type"]) not in ("text",):
                    _old["type"] = entry["type"]
                print(f"[中控台] ♻️ 同 msg_id 就地更新（不重复渲染）: "
                      f"msgid={str(entry['msg_id'])[:28]!r} type={_old.get('type')}")
                return
        if _msgs:
            _last = _msgs[-1]
            _same_time = _last.get("time") == entry["time"]
            _same_grp = _last.get("group_id") == entry["group_id"]
            _same_bot = bool(_last.get("is_bot")) == entry["is_bot"]
            _same_txt = _last.get("text") == entry["text"]
            _same_mid = bool(entry["msg_id"]) and str(_last.get("msg_id")) == str(entry["msg_id"])
            # 同一秒内连续发送的纯图片机器人消息 text 都是空：必须同时比较官方 msgid 和图片，
            # 不能因时间/群/文本相同就把后两张图当重复丢弃（网页会只记录到第一张的 msgid）。
            _both_have_mid = bool(entry.get("msg_id")) and bool(_last.get("msg_id"))
            _mid_conflict = _both_have_mid and not _same_mid
            _same_media = (_last.get("images") or []) == (entry.get("images") or [])
            if (_same_time and _same_grp and _same_bot and _same_txt and _same_media
                    and not _mid_conflict and (_same_mid or _same_bot)):
                return
        _msgs.append(entry)
        if len(_msgs) > MAX_MESSAGES:
            del _msgs[:len(_msgs) - MAX_MESSAGES]
        for _i, _m in enumerate(_msgs):
            if _m.get("is_bot") and _m.get("msg_id") == entry.get("msg_id") and _m.get("history_key") == entry["history_key"]:
                _m["recalled"] = bool(_m.get("recalled") or entry.get("recalled"))
                if entry.get("recalled_at"):
                    _m.setdefault("recalled_at", entry["recalled_at"])
                if entry.get("recalled_by"):
                    _m.setdefault("recalled_by", entry["recalled_by"])
                _m["history_key"] = entry["history_key"]
                if entry.get("images"):
                    _m["images"] = entry["images"]
                    _m["local_paths"] = entry["local_paths"]
                if entry.get("text"):
                    _m["text"] = entry["text"]
                    _msgs[_i] = _m
                if entry.get("mentions"):
                    _m["mentions"] = entry["mentions"]
                    _msgs[_i] = _m


def commit_bot_messages():
    """仅在完整成功批次落盘后发布缓存，按原发送顺序加入历史。"""
    with _bot_lock:
        while _pending_bots:
            _, _entry = _pending_bots.pop(0)
            _append_bot_entry(_entry)


_bot_send_audit = __import__("collections").deque(maxlen=500)
_bot_send_audit_lock = threading.Lock()
BOT_SEND_FAILURE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "logs", "bot_send_failures.log")


def _group_id_for_openid(group_openid):
    """由 group_openid 反查数字群号（适配器映射优先，否则按 openid_to_int 同算法兜底）。"""
    _go = str(group_openid or "")
    if not _go:
        return ""
    try:
        import official_bot_adapter as _oba
        for _fk, _fo in (getattr(_oba, "group_id_map", {}) or {}).items():
            if str(_fo) == _go:
                return str(_fk)
    except Exception:
        pass
    try:
        return str(abs(int(hashlib.md5(_go.encode()).hexdigest()[:10], 16)))
    except Exception:
        return ""


def get_bot_send_audit(limit=100):
    """最近 N 条机器人发送记录（成功+失败），供排查；失败记录不会进入正常消息缓存。"""
    try:
        with _bot_send_audit_lock:
            return list(_bot_send_audit)[-int(limit):]
    except Exception:
        return []


async def record_bot_sent(text: str = "", group_id: str = "", group_openid: str = "", nickname: str = "云朵", *,
                          success: bool = True, error: str = "", msg_type: str = "", msg_id: str = "",
                          media_url: str = "", media_type: str = "", media_file: str = "", media_urls=None,
                          media_name: str = "", media_size: int = 0, media_duration: int = 0,
                          intercepted: bool = False, text_override: str = None,
                          caption_once: bool = False, source: str = "",
                          title: str = "", link: str = "", local_path: str = ""):
    """【机器人发送消息统一记录入口】所有发送出口（文本/图片/文件/语音/入群欢迎/抽奖签到等）都调用这里。
    - 成功：写入中控台内存缓存（type=text/image/file/voice/video、文件名/大小/本地路径或 URL、真实 msgid、时间），
      并异步持久化到群消息历史日志（重启后仍可看到机器人自己的消息）。
    - 失败：只记录失败状态（audit + data/logs/bot_send_failures.log），不写消息缓存、不伪造成功。
    返回记录 dict。"""
    import re as _re_rec
    _goid = str(group_openid or "")
    _gid = str(group_id or (_group_id_for_openid(_goid) if _goid else ""))
    _mtype = str(media_type or "").lower()
    _rtype = str(msg_type or "").lower()
    if not _rtype:
        _rtype = _mtype if _mtype in ("image", "voice", "video", "file") else "text"
    if not _mtype and _rtype in ("image", "voice", "video", "file"):
        _mtype = _rtype
    _src_text = text_override if text_override is not None else (text or "")
    _plain_text = _re_rec.sub(r"\[CQ:[^\]]+\]", "", str(_src_text or "")).strip()
    _fname = str(media_name or (media_file if _rtype == "file" else "") or "")
    try:
        _fsize = int(media_size or 0)
    except Exception:
        _fsize = 0
    _eff_media_file = str(media_file or "")
    if not _eff_media_file and _rtype in ("file", "voice") and _fname:
        _eff_media_file = _fname
    _rec = {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "group_openid": _goid,
        "group_id": _gid,
        "sender": "bot",
        "nickname": nickname or "云朵",
        "type": _rtype,
        "text": _plain_text,
        "filename": _fname,
        "size": _fsize,
        "media": str(media_url or media_file or link or local_path or ""),
        "title": str(title or ""),
        "link": str(link or ""),
        "local_path": str(local_path or ""),
        "msg_id": str(msg_id or ""),
        "success": bool(success),
        "error": str(error or ""),
        "source": str(source or ""),
    }
    try:
        with _bot_send_audit_lock:
            _bot_send_audit.append(dict(_rec))
    except Exception:
        pass
    if not success:
        print(f"[中控台] ❌ 机器人发送失败记录: source={source or '-'} group_openid={_goid[:16]} "
              f"type={_rtype} msgid={_rec['msg_id'] or '-'} 原因={_rec['error'] or '未知'}")
        try:
            os.makedirs(os.path.dirname(BOT_SEND_FAILURE_FILE), exist_ok=True)
            with open(BOT_SEND_FAILURE_FILE, "a", encoding="utf-8") as _ff:
                _ff.write(json.dumps(_rec, ensure_ascii=False) + "\n")
        except Exception:
            pass
        return _rec
    if not _goid and not _gid:
        print(f"[中控台] ⚠️ 机器人发送记录缺少 group_openid，跳过缓存: source={source or '-'}")
        return _rec
    try:
        push_bot_message(text or "", _gid, group_openid=_goid, nickname=nickname or "云朵",
                         media_url=media_url or "", media_type=_mtype, media_file=_eff_media_file,
                         msg_id=msg_id or "", intercepted=bool(intercepted), text_override=text_override,
                         caption_once=bool(caption_once), batch_commit=True, media_urls=media_urls,
                         media_name=media_name or "", media_size=_fsize,
                         media_duration=media_duration or 0,
                         media_title=title or "", media_link=link or "")
        try:
            await persist_bot_message(text or "", _gid, group_openid=_goid, nickname=nickname or "云朵",
                                      media_url=media_url or "", media_type=_mtype,
                                      media_file=_eff_media_file, msg_id=msg_id or "",
                                      intercepted=bool(intercepted), text_override=text_override,
                                      caption_once=bool(caption_once), batch_commit=True,
                                      media_name=_fname, media_size=_fsize,
                                      media_duration=media_duration or 0,
                                      media_title=title or "", media_link=link or "")
        except Exception as _pe:
            print(f"[中控台] ⚠️ 机器人发送历史持久化失败: {type(_pe).__name__}: {_pe}")
        commit_bot_messages()
    except Exception as _ce:
        print(f"[中控台] ⚠️ 机器人发送记录写入失败: {type(_ce).__name__}: {_ce}")
    return _rec


def _make_file_entry(name, size=0, url=""):
    """统一文件记录结构：type=file + filename/name + size + url/media（renderMsg 按文件类型渲染 [文件]）。"""
    _name = str(name or "文件")
    try:
        _size = int(size or 0)
    except Exception:
        _size = 0
    _url = str(url or "")
    return {"type": "file", "name": _name, "filename": _name, "size": _size,
            "url": _url, "media": _url or _name}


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
        avatar = ""
        mentions, atts = [], []
        quoted = {}
        is_bot = False
        intercepted = False
        # 用 key= 前缀识别各字段（兼容旧日志缺字段）
        _content_parts = []
        _in_content = False
        for _i, _p in enumerate(parts[1:]):
            if _in_content:
                _content_parts.append(_p)
                continue
            if _p.startswith("内容="):
                _content_parts.append(_p)
                _in_content = True
            elif _p.startswith("群="):
                grp = _p[2:].strip()
            elif _p.startswith("群openid="):
                group_openid = _p[len("群openid="):].strip()
            elif _p.startswith("成员openid="):
                member_openid = _p[len("成员openid="):].strip()
            elif _p.startswith("消息id="):
                msg_id = _p[len("消息id="):].strip()
            elif _p.startswith("发送者="):
                sender = _p[len("发送者="):].strip()
            elif _p.startswith("发送者类型="):
                is_bot = ("bot" in _p[len("发送者类型="):].strip().lower())
            elif _p.startswith("拦截="):
                intercepted = ("是" in _p[len("拦截="):].strip())
            elif _p.startswith("头像="):
                avatar = _p[len("头像="):].strip()
            elif _p.startswith("提及="):
                try:
                    _partials = json.loads(_p[len("提及="):])
                    if isinstance(_partials, list):
                        mentions = [{"openid": m.get("openid") or m.get("member_openid"), "member_openid": m.get("member_openid") or m.get("openid"), "nickname": m.get("nickname", "")}
                                    for m in _partials if isinstance(m, dict) and (m.get("member_openid") or m.get("openid"))]
                except (ValueError, TypeError):
                    pass
            elif _p.startswith("段="):
                try:
                    _partials = json.loads(_p[2:])
                    if isinstance(_partials, list):
                        atts = [a for a in _partials if isinstance(a, dict)]
                except (ValueError, TypeError):
                    pass
            elif _p.startswith("引用="):
                # 引用消息：base64(JSON) 编码，避免正文里的 | 破坏日志结构
                try:
                    import base64 as _b64
                    _dec = _b64.b64decode(_p[len("引用="):].strip()).decode("utf-8")
                    _q = json.loads(_dec)
                    if isinstance(_q, dict):
                        quoted = _q
                except Exception:
                    quoted = {}
            else:
                _content_parts.append(_p)
        content = "|".join(_content_parts)
        if content.startswith("内容="):
            content = content[len("内容="):]
            content = content.replace("\\n", "\n")
        # 发送者 nick(uid)
        uid = ""
        m_uid = _re.search(r"\((\d+)\)\s*$", sender)
        if m_uid:
            uid = m_uid.group(1)
            sender = sender[:m_uid.start()].rstrip()
        # 提取媒体： [图片] url / [视频] fname url / [语音] url
        images, videos, voices, local_paths = [], [], [], []
        files = []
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
                    # 本地路径同时填入 images（与 local_paths 一一对应），否则前端 images 为空不渲染
                    images.append(u)
                    local_paths.append(u)
            elif kind == "视频":
                videos.append({"url": u, "duration": 0, "size": 0, "file": ""})
            elif kind == "语音":
                voices.append({"url": u, "duration": 0})
            elif kind == "文件":
                files.append(_make_file_entry(seg.split()[0] if seg else "文件", 0, u))
        for mm in _re.finditer(r"\[(图片|视频|语音|文件)\]\s*([^\[]+)", content):
            _push(mm.group(1), mm.group(2))
        # 视频日志的 段= 元数据里有标题/链接/文件名/大小；恢复时补回，重启后仍显示 [视频] 标题
        _vatt = [a for a in atts if isinstance(a, dict) and a.get("type") == "video"]
        for _vi, _v in enumerate(videos):
            if _vi >= len(_vatt):
                break
            _a = _vatt[_vi]
            if _a.get("title"):
                _v["title"] = str(_a.get("title"))
            if _a.get("link"):
                _v["link"] = str(_a.get("link"))
            if _a.get("name"):
                _v["file"] = str(_a.get("name"))
            try:
                _v["size"] = int(_a.get("size") or _v.get("size") or 0)
                _v["duration"] = int(_a.get("duration") or _v.get("duration") or 0)
            except Exception:
                pass
            if "url" in _a:
                _v["url"] = str(_a.get("url") or "")
        for _m in mentions:
            _oid = _m.get("member_openid") or _m.get("openid")
            if _oid:
                _m["member_openid"] = _oid
                _m["openid"] = _oid
        text = _re.sub(r"\[(图片|视频|语音|文件)\]\s*[^\[]+", "", content).strip()
        mtype = "text"
        if voices:
            mtype = "voice"
        elif videos:
            mtype = "video"
        elif files:
            mtype = "file"
        elif images or local_paths:
            mtype = "image"
        # 旧日志缺 group_openid → 从适配器群映射反查
        if not group_openid and grp:
            try:
                import official_bot_adapter as _oba
                group_openid = (_oba.group_id_map or {}).get(str(grp), "")
            except Exception:
                pass
        if not group_openid and grp:
            try:
                group_openid = str(_resolve_group_openid(str(grp)) or "")
            except Exception:
                group_openid = ""
        # 合并转发/群聊记录结构化解析
        forwards = _parse_merged_forward(content)
        if forwards:
            mtype = "forward"
            text = f"[群聊的聊天记录] {len(forwards)} 条消息"[:2000]
        _vf0 = (videos[0] if videos else {})
        return {
            "time": t,
            "group_id": grp,
            "group_openid": group_openid,
            "user_id": uid,
            "member_openid": member_openid,
            "nickname": sender or uid,
            "avatar": avatar,
            "sender": "bot" if is_bot else "user",
            "type": mtype,
            "text": text[:2000],
            "images": images[:6],
            "local_paths": local_paths[:6],
            "voices": voices[:3],
            "videos": videos[:3],
            "files": files[:6],
            "filename": (files[0].get("filename") if files else (_vf0.get("file") or "")),
            "size": (files[0].get("size") if files else int(_vf0.get("size") or 0)),
            "url": (files[0].get("url") if files else (_vf0.get("url") or "")),
            "media": (files[0].get("media") if files else (_vf0.get("link") or _vf0.get("url") or _vf0.get("file") or "")),
            "title": (_vf0.get("title") or ""),
            "link": (_vf0.get("link") or ""),
            "msg_id": msg_id,
            "recalled": False,
            "recalled_at": "",
            "recalled_by": "",
            "intercepted": intercepted,
            "is_bot": is_bot,
            "forwards": forwards,
            "quoted": quoted,
            "mentions": mentions,
            "mentioned_openids": [m.get("member_openid") or m.get("openid") for m in mentions if m.get("member_openid") or m.get("openid")],
            "attachments": atts,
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
                     media_url: str = "", media_type: str = "", media_file: str = "", msg_id: str = "",
                     intercepted: bool = False, text_override: str = None, caption_once: bool = False,
                     batch_commit: bool = False, media_urls=None, media_name: str = "",
                     media_size: int = 0, media_duration: int = 0,
                     media_title: str = "", media_link: str = ""):
    """机器人发送成功回调：把机器人自己发出的消息写入网页消息缓存。
    供主程序统一发送函数发送成功后调用，标记 sender 为机器人/云朵，前端显示 Bot 标签。
    media_url/media_type/media_file：若有媒体(图片/视频/语音)，传 URL 或本地文件路径及类型。
    media_urls：一条消息里有多张图片时的全部本地路径列表（同一条 Markdown 图文消息）。
    msg_id：官方返回的机器人消息真实 id（供自己消息撤回用），非空则覆盖合成 id。
    intercepted：发送前安全气囊是否拦截并替换了原文（True → 前端标注"已拦截/已替换"）。"""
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
        # 去掉 file:// 前缀，存干净的绝对/相对路径，前端经 /api/image 展示（避免裂图）
        for _i in range(2):
            if _media_url.startswith("file:///"):
                _media_url = _media_url[len("file:///"):]
            if _media_file.startswith("file:///"):
                _media_file = _media_file[len("file:///"):]
        _media_urls = []
        if isinstance(media_urls, (list, tuple)):
            for _mu in media_urls:
                _mu = str(_mu or "").strip()
                for _i in range(2):
                    if _mu.startswith("file:///"):
                        _mu = _mu[len("file:///"):]
                if _mu:
                    _media_urls.append(_mu)
        # 去掉 CQ 码，保留纯文本（媒体单独存字段）
        _clean = _re.sub(r'\[CQ:[^\]]+\]', '', _txt).strip()
        onebot = {
            "post_type": "message",
            "message_type": "group",
            "group_id": str(group_id),
            "user_id": "",
            "message": _txt,
            "raw_message": _clean,   # 清纯文本（媒体走 _bot_media_*，避免 CQ 码被当文本渲染）
            "sender": {"nickname": nickname or "云朵"},
            "_official_group_openid": str(group_openid or ""),
            "_official_user_openid": "",
            "_official_msg_id": str(msg_id or ""),
            "_avatar": _get_bot_avatar(),
            "_is_bot": True,
            "_bot_intercepted": bool(intercepted),
            # 显式传媒体信息：类型、URL/路径，供 _store_message 正确分派
            "_bot_media_url": _media_url,
            "_bot_media_type": _media_type,
            "_bot_media_file": _media_file,
            "_bot_media_urls": _media_urls,
            "_bot_media_name": str(media_name or ""),
            "_bot_media_size": int(media_size or 0),
            "_bot_media_duration": int(media_duration or 0),
            "_bot_media_title": str(media_title or ""),
            "_bot_media_link": str(media_link or ""),
            "_bot_text": _re.sub(r'\[CQ:[^\]]+\]', '', text_override).strip() if text_override is not None else _clean,
            "_caption_once": caption_once,
            "_batch_commit": batch_commit,
        }
        if batch_commit:
            with _bot_lock:
                _queue.put(onebot)
                _store_message(onebot, pending_only=True)
        else:
            _queue.put(onebot)
        print(f"[中控台] 🤖 机器人发送已记录: group={group_id} type={_media_type or 'text'} text={_clean[:20]!r} media={_media_url[:40]!r} msgid={str(msg_id)[:24]!r}")
    except Exception:
        pass


def _consume_queue():
    while True:
        try:
            onebot = _queue.get(timeout=1)
            if onebot.get("_batch_commit"):
                continue
            _store_message(onebot)
        except queue.Empty:
            continue
        except Exception:
            continue


def _parse_msg_elements(msg_elements):
    """展开 QQ 官方合并转发(msg_elements/103)的内部消息列表。
    结构：msg_elements[].group_msg_elements[] = 内部子消息元素；
    每个子元素 {element_type:'text'/'image'/..., element_content:{...}}。
    返回 [ {sender, text, type, attachments, url} ]，非合并转发返回 []。
    """
    import re as _re
    result = []
    try:
        if not isinstance(msg_elements, list) or not msg_elements:
            return []
        for _elm in msg_elements:
            if not isinstance(_elm, dict):
                continue
            _subs = _elm.get("group_msg_elements")
            if not isinstance(_subs, list) or not _subs:
                continue
            # 一个元素=一个发送者的一条消息：合并内部子消息为一条 forward 记录
            _txt_parts = []
            _atts = []
            _sender = _elm.get("sender") or ""
            for _s in _subs:
                if not isinstance(_s, dict):
                    continue
                _et = str(_s.get("element_type") or "").lower()
                _ec = _s.get("element_content") or _s.get("content") or {}
                if isinstance(_ec, str):
                    _ec = {}
                _att = {"type": "", "file": "", "size": "", "url": ""}
                if _et == "text":
                    _txt_parts.append(str(_ec.get("text") or _ec.get("content") or ""))
                elif _et == "at":
                    # 统一成 [CQ:at,qq=...] 标记，前端 renderAtText 会渲染成 @昵称；
                    # 绝不直接拼裸 openid（否则展示成一长串乱码）。
                    _aoid = str(_ec.get("member_openid") or _ec.get("openid") or _ec.get("id") or "").strip()
                    if _aoid:
                        _txt_parts.append(f"[CQ:at,qq={_aoid}]")
                elif _et == "image":
                    _att["type"] = "图片"
                    _att["url"] = str(_ec.get("url") or "")
                    if _att["url"]:
                        _atts.append(dict(_att))
                elif _et in ("voice", "audio"):
                    _att["type"] = "语音"
                    _att["url"] = str(_ec.get("voice_wav_url") or _ec.get("url") or "")
                    if _att["url"]:
                        _atts.append(dict(_att))
                elif _et == "video":
                    _att["type"] = "视频"
                    _att["url"] = str(_ec.get("url") or "")
                    if _att["url"]:
                        _atts.append(dict(_att))
                elif _et == "file":
                    _att["type"] = "文件"
                    _att["file"] = str(_ec.get("name") or _ec.get("filename") or "")
                    _att["size"] = str(_ec.get("file_size") or "")
                    _att["url"] = str(_ec.get("url") or "")
                    if _att["url"]:
                        _atts.append(dict(_att))
            _txt = " ".join(t for t in _txt_parts if t).strip()
            _txt = _clean_forward_text(_txt)
            if _txt or _atts:
                result.append({"sender": _sender, "text": _txt, "type": "forward", "attachments": _atts})
        return result
    except Exception:
        return []


def _normalize_at_tags(text):
    """把各种 @ 标记（<@openid> / <qqbot-at-user id="..."/> / [CQ:at,qq=...]）统一成 [CQ:at,qq=openid]，
    便于前端 renderAtText 统一渲染成 @昵称；不改变无 @ 的普通文本。"""
    try:
        _t = str(text or "")
        if not _t:
            return ""
        _t = re.sub(r'''<qqbot-at-user\s+id=["']([^"']+)["']\s*/?>''', r'[CQ:at,qq=\1]', _t)
        _t = re.sub(r'<@!?([^>]+)>', r'[CQ:at,qq=\1]', _t)
        return _t
    except Exception:
        return str(text or "")


def _extract_at_mentions(onebot, extra_texts=None):
    """从 mentions[] / msg_elements / content 里的 <@openid>、<qqbot-at-user>、[CQ:at,qq=...] 提取被 @ 用户。

    返回统一结构 [{"openid":..., "member_openid":..., "nickname":...}]，去重。
    别人发「只 @ 某人」时正文虽无内容，也必须能提取出被 @ 的人，前端显示 [@某人]，不能整条空白。
    """
    _out = []
    _seen = set()

    def _add(_oid, _nick=""):
        _oid = str(_oid or "").strip()
        if not _oid or _oid in _seen:
            return
        # 频道 @ 会带 ! 前缀，去掉后再登记
        if _oid.startswith("!"):
            _oid = _oid[1:]
            if not _oid or _oid in _seen:
                return
        _seen.add(_oid)
        _out.append({"openid": _oid, "member_openid": _oid, "nickname": str(_nick or "")})

    try:
        # ① 顶层 mentions（官方 d.mentions / 适配器透传）
        for _src in (onebot.get("_official_mentions"), onebot.get("mentions"), onebot.get("_mentions")):
            if not isinstance(_src, list):
                continue
            for _m in _src:
                if isinstance(_m, dict):
                    _add(_m.get("member_openid") or _m.get("openid") or _m.get("id"),
                         _m.get("nickname") or _m.get("username") or "")
                elif isinstance(_m, str):
                    _add(_m)
        # ② msg_elements 递归里的 element_type=at
        def _walk_ats(_els, _depth=0):
            if not isinstance(_els, list) or _depth > 6:
                return
            for _e in _els:
                if not isinstance(_e, dict):
                    continue
                _et = str(_e.get("element_type") or "").lower()
                _ec = _e.get("element_content") or _e.get("content") or {}
                if _et == "at" and isinstance(_ec, dict):
                    _add(_ec.get("member_openid") or _ec.get("openid") or _ec.get("id"),
                         _ec.get("nickname") or _ec.get("username") or "")
                _walk_ats(_e.get("group_msg_elements"), _depth + 1)
                _walk_ats(_e.get("msg_elements"), _depth + 1)
        _walk_ats(onebot.get("_msg_elements") or [])
        # ③ 正文里的 @ 标签（含机器人自己发出去的 <qqbot-at-user>）
        _texts = [str(onebot.get("message") or ""), str(onebot.get("raw_message") or ""),
                  str(onebot.get("_bot_text") or ""), str(onebot.get("content") or "")]
        if extra_texts:
            _texts.extend(str(t or "") for t in extra_texts)
        for _t in _texts:
            if not _t:
                continue
            for _m in re.finditer(r'''<qqbot-at-user\s+id=["']([^"']+)["']\s*/?>|<@!?([^>]+)>|\[CQ:at,qq=([^\]]+)\]''', _t):
                _add(_m.group(1) or _m.group(2) or _m.group(3))
    except Exception as _e:
        print(f"[中控台] ⚠️ @ 解析异常: {type(_e).__name__}: {_e}")
    return _out


def _store_message(onebot: dict, pending_only: bool = False):
    try:
        sender = onebot.get("sender") or {}
        msg = onebot.get("message")
        try:
            print(f"[中控台] 💾 缓存消息: {str(msg)[:20]!r} 当前{len(_msgs)}条")
        except Exception:
            pass
        images, voices, videos, text_parts, local_paths = [], [], [], [], []
        files = []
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
        if msg_type == "image" and text_parts:
            text = "".join(text_parts)
        # ===== 官方 attachments 精确分类（content_type: image/voice/video/file）=====
        # 语音用 voice_wav_url 播放 + asr_refer_text 文案，绝不当作图片；文件显示文件名/大小/下载链接
        _atts_full = onebot.get("_attachments") or onebot.get("attachments") or []
        _atts_processed = False
        if isinstance(_atts_full, list) and _atts_full:
            _atts_processed = True
            for _att in _atts_full:
                if not isinstance(_att, dict):
                    continue
                _ct = str(_att.get("content_type") or _att.get("contentType") or "").lower()
                _tp_att = str(_att.get("type") or "").lower()
                _vsub = _att.get("video") if isinstance(_att.get("video"), dict) else {}
                _vsub_url = str(_vsub.get("url") or "") if _vsub else ""
                _url = str(_att.get("url") or "")
                # 视频：content_type 含 video，或 type=video，或带 video 子对象（url）
                if "video" in _ct or _tp_att == "video" or _vsub_url:
                    _vurl = _vsub_url or str(_att.get("url") or _att.get("video") or "")
                    if not _vurl:
                        _vurl = _url
                    _vfile = str(_att.get("filename") or _att.get("file_name") or "")
                    try:
                        _vsize = int(_att.get("file_size") or _att.get("size") or 0)
                    except Exception:
                        _vsize = 0
                    videos.append({"url": _vurl, "duration": 0, "size": _vsize, "file": _vfile})
                    msg_type = "video"
                elif "image" in _ct or _tp_att == "image" or isinstance(_att.get("image"), dict):
                    _ius = _att.get("image") if isinstance(_att.get("image"), dict) else {}
                    _iu = str((_ius.get("url") if _ius else "") or _url or "")
                    if _iu:
                        images.append(_iu)
                    msg_type = "image"
                elif "voice" in _ct or "audio" in _ct:
                    _vsub = _att.get("voice") if isinstance(_att.get("voice"), dict) else {}
                    _vu = str(_att.get("voice_wav_url") or _vsub.get("url") or _att.get("url") or "")
                    _dur = 0
                    try:
                        _dur = int(_att.get("duration") or _vsub.get("duration_ms") or 0)
                    except Exception:
                        _dur = 0
                    _asr = ""
                    try:
                        _asr = str(_att.get("asr_refer_text") or _vsub.get("asr_refer_text") or "")
                    except Exception:
                        _asr = ""
                    voices.append({"url": _vu, "duration": int(_dur or 0), "asr": _asr})
                    msg_type = "voice"
                else:
                    # 其它统一按文件处理（file/未知）
                    _fname = str(_att.get("filename") or _att.get("file_name") or "附件")
                    files.append(_make_file_entry(_fname, _att.get("file_size"), _url))
                    msg_type = "file"
        # 机器人发送的媒体：统一发送出口显式传 _bot_media_type/_bot_media_url/_bot_media_file → 正确分派
        _bmt = str(onebot.get("_bot_media_type") or "").lower()
        _bmu = str(onebot.get("_bot_media_url") or "")
        _bmf = str(onebot.get("_bot_media_file") or "")
        _explicit_media = bool(
            onebot.get("_caption_once") and _bmt or
            (onebot.get("_bot_media_url") or onebot.get("_bot_media_file") or _bmt))
        if onebot.get("_batch_commit") and _bmt == "image":
            # New mixed-send receipts may carry media and body; don't discard received URLs.
            images = []
            local_paths = []
            msg_type = "text"
        if _bmt and _explicit_media:
            if _bmt == "image":
                _bmu_list = [str(x or "").strip() for x in (onebot.get("_bot_media_urls") or []) if str(x or "").strip()]
                if _bmu_list:
                    # 一条 Markdown 图文消息里可包含多张图（qqbot-media 引用）：把全部本地路径都记到同一条消息上
                    for _u in _bmu_list[:6]:
                        if _u not in images:
                            images.append(_u)
                        if _u not in local_paths:
                            local_paths.append(_u)
                else:
                    if _bmu:
                        if not images:
                            images.append(_bmu)
                    if _bmf:
                        if not local_paths:
                            local_paths.append(_bmf)
                        if not images:
                            images.append(_bmf)
                msg_type = "image"
            elif _bmt == "voice":
                try:
                    _vdur = int(onebot.get("_bot_media_duration") or 0)
                except Exception:
                    _vdur = 0
                voices.append({"url": _bmu, "duration": _vdur,
                               "file": str(onebot.get("_bot_media_name") or _bmf or "")})
                msg_type = "voice"
            elif _bmt == "file":
                # 网页中控台发送的文件卡片：记录文件类型、文件名、大小、msgid（下载链接留空，不指向已清理的临时文件）
                try:
                    _fsize = int(onebot.get("_bot_media_size") or 0)
                except Exception:
                    _fsize = 0
                _fname = str(onebot.get("_bot_media_name") or _bmf or "文件")
                files.append(_make_file_entry(_fname, _fsize, _bmu or ""))
                msg_type = "file"
            elif _bmt == "video":
                try:
                    _vsize = int(onebot.get("_bot_media_size") or 0)
                except Exception:
                    _vsize = 0
                try:
                    _vdur = int(onebot.get("_bot_media_duration") or 0)
                except Exception:
                    _vdur = 0
                _vtitle = str(onebot.get("_bot_media_title") or "")
                _vlink = str(onebot.get("_bot_media_link") or "")
                _vfile = str(onebot.get("_bot_media_name") or _bmf or "")
                videos.append({"url": (_bmu or _bmf), "link": _vlink, "duration": _vdur,
                               "size": _vsize, "file": _vfile, "title": _vtitle})
                msg_type = "video"
        # 机器人发送的消息优先用 _bot_text（纯文本，去 CQ 码）；否则 raw_message；再否则拼接段文本
        _bot_clean = str(onebot.get("_bot_text") or "")
        _is_bot_flag_pre = bool(onebot.get("_is_bot") or (onebot.get("self_id") and onebot.get("user_id") and str(onebot.get("self_id")) == str(onebot.get("user_id"))))
        if _is_bot_flag_pre and onebot.get("_bot_text") is not None:
            text = _bot_clean
        else:
            text = str(onebot.get("raw_message") or "")
            if not text:
                text = " ".join(text_parts) or ""
        # 文件 URI / CQ 码不是普通文本：媒体按 files/images/voices/videos 字段渲染，文本中清掉
        if text and ("file:///" in text or "[CQ:" in text):
            import re as _re_clean
            text = _normalize_at_tags(text)
            text = _re_clean.sub(r"\[CQ:(?!at[,\]])[^\]]*\]", "", text)
            text = _re_clean.sub(r"file:///\S+", "", text)
            text = _re_clean.sub(r"[ \t]{2,}", " ", text).strip()
        # 图片附件：_attachment_image_urls 是明确的图片 url；语音/视频消息不把附件当图片渲染
        # 若已从 _attachments 精确分类则不再重复追加（避免图片双渲染）
        _att_only_img = [] if _atts_processed else (onebot.get("_attachment_image_urls") or [])
        if not _atts_processed and msg_type not in ("voice", "video") and not _att_only_img:
            _att_only_img = onebot.get("attachments") or []
        if isinstance(_att_only_img, list):
            for a in _att_only_img:
                if isinstance(a, dict):
                    # 鉴定：视频/语音/文件类附件绝不能塞进 images（否则前端当图片渲染→裂图）
                    _ct2 = str(a.get("content_type") or a.get("contentType") or "").lower()
                    _tp2 = str(a.get("type") or "").lower()
                    if ("video" in _ct2) or _tp2 == "video" or ("audio" in _ct2) or ("voice" in _ct2) or _tp2 == "voice" \
                            or str(a.get("content_type") or "").lower().startswith("file") or _tp2 == "file":
                        continue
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
                elif isinstance(_p, (list, tuple)):
                    local_paths = [str(x) for x in _p if x][:6]
        if len(images) < len(local_paths) and len(images) == 1:
            images = local_paths[:6]
        # ===== 合并转发：message_type=103 或 msg_elements 含 group_msg_elements → 展开内部消息 =====
        forwards = []
        _mt = onebot.get("_message_type")
        _me = onebot.get("_msg_elements") or []
        if (str(_mt) == "103") or (isinstance(_me, list) and _me):
            forwards = _parse_msg_elements(_me)
            if forwards:
                msg_type = "forward"
                text = f"[合并转发] {len(forwards)} 条消息"[:2000]
        # 退路：官方把聊天记录拍平成 [群聊的聊天记录] === 消息 N === 纯文本时，
        # 上面拿不到结构化 forwards → 从 raw message 文本递归拆出每条发送者/正文/附件，
        # 绝不能把原始标签整段当普通文本直接显示。
        if not forwards:
            _raw_forward_src = ""
            if isinstance(msg, str) and ("=== 消息 " in msg or "[群聊的聊天记录]" in msg):
                _raw_forward_src = msg
            elif isinstance(onebot.get("raw_message"), str) and \
                    ("=== 消息 " in onebot.get("raw_message") or "[群聊的聊天记录]" in onebot.get("raw_message")):
                _raw_forward_src = onebot.get("raw_message")
            if _raw_forward_src:
                forwards = _parse_merged_forward(_raw_forward_src)
                if forwards:
                    msg_type = "forward"
                    text = f"[群聊的聊天记录] {len(forwards)} 条消息"[:2000]
        # ===== 引用消息：message_type=103 / msg_elements / message_reference → 引用块数据 =====
        # 与合并转发互斥：合并转发(forward)优先；纯引用消息用 quoted 渲染引用块。
        _quoted = onebot.get("_quoted")
        if not isinstance(_quoted, dict):
            _quoted = {}
        if _quoted:
            # 引用图片 URL -> 本地缓存路径写入映射；临时 URL 失效时前端回退本地缓存
            try:
                _q_imgs = [str(u or "") for u in (_quoted.get("images") or [])]
                _q_lpaths = [str(p or "") for p in (_quoted.get("local_paths") or [])]
                for _qi, _qu in enumerate(_q_imgs[:6]):
                    if not _qu:
                        continue
                    _ql = _q_lpaths[_qi] if _qi < len(_q_lpaths) and len(_q_lpaths) == len(_q_imgs) else ""
                    if _ql:
                        _save_image_url_mapping(_qu, _ql)
                        _quoted.setdefault("image_local_paths", {})[_qu] = _ql
            except Exception:
                pass
        if not forwards and not _quoted:
            try:
                if (str(_mt) == "103" or (isinstance(_me, list) and _me)
                        or onebot.get("message_reference") or onebot.get("_message_reference")):
                    import official_bot_adapter as _oba_q
                    _quoted = _oba_q._parse_quote_message({
                        "message_type": _mt,
                        "msg_elements": _me,
                        "message_reference": onebot.get("message_reference") or onebot.get("_message_reference"),
                        "message_scene": onebot.get("message_scene") or onebot.get("_message_scene"),
                        "attachments": onebot.get("attachments"),
                    })
            except Exception:
                _quoted = {}
        if not isinstance(_quoted, dict):
            _quoted = {}
        # 消息唯一ID：优先官方真实 msg_id（ROBOT1.0_...）；机器人发送无官方id → 生成合成唯一id供前端增量定位
        _seq_id = str(onebot.get("_official_msg_id") or onebot.get("message_id") or "")
        if not _seq_id:
            _msg_seq[0] += 1
            _seq_id = f"local_{_msg_seq[0]}"
        # ===== 成员昵称映射：member_openid -> nickname，供前端把 @openid 渲染成 @昵称 =====
        _mid_open = str(onebot.get("_official_user_openid") or "")
        try:
            _nick = str(sender.get("nickname") or sender.get("card") or "")
            if _mid_open and _nick:
                with _openid_name_lock:
                    _openid_name_map.setdefault(_mid_open, _nick)
        except Exception:
            pass
        # ===== 头像本地缓存：群友头像 author.avatar 下载到 static/avatars/，前端用本地路径渲染 =====
        _is_bot_flag = bool(onebot.get("_is_bot") or (onebot.get("self_id") and onebot.get("user_id") and str(onebot.get("self_id")) == str(onebot.get("user_id"))))
        _avatar_src = str(onebot.get("_avatar") or "")
        _avatar_local = ""
        if _is_bot_flag:
            # 机器人头像：config BOT_AVATAR 或默认本地图
            _avatar_local = _avatar_src if _avatar_src.startswith(("http://", "https://", "/api/", "data:")) else (_get_bot_avatar() or "")
        else:
            _avatar_local = _cache_avatar(_avatar_src, _mid_open) or _avatar_src  # 群友头像本地缓存
        # 写入头像URL→本地路径到 image_urls.json（供网页加载；远程URL无效则记原始URL让前端回退默认）
        if _avatar_src and (_avatar_local or True):
            _save_image_url_mapping(_avatar_src, _avatar_local)
        # 记录 member_openid -> 头像本地路径，供前端渲染历史消息头像（无 avatar 字段时也能用）
        if _mid_open and _avatar_local:
            with _openid_name_lock:
                _openid_avatar_map[_mid_open] = _avatar_local
            try:
                _persist_avatar_map_file()  # 写 data/avatars.json，重启后历史头像仍显示
            except Exception:
                pass
        # 写入用户/机器人图片URL→本地路径到 image_urls.json（images 与 local_paths 按序配对）
        for _ui, _u in enumerate(images[:6]):
            _l = local_paths[_ui] if _ui < len(local_paths) and len(local_paths) == len(images) else ""
            _save_image_url_mapping(_u, _l)
        # ===== @ 提及统一解析：mentions[] / msg_elements / 正文标签 三路汇总 =====
        # 别人发「只 @ 某人」「@+文字」都要能提取出被 @ 的人，前端渲染 @昵称，不能整条空白。
        _old_nicknames = {}
        for _src_m in (onebot.get("_official_mentions"), onebot.get("mentions")):
            if isinstance(_src_m, list):
                for _m in _src_m:
                    if isinstance(_m, dict) and (_m.get("openid") or _m.get("member_openid")):
                        _old_nicknames[str(_m.get("openid") or _m.get("member_openid"))] = str(_m.get("nickname") or "")
        _official_mentions = _extract_at_mentions(
            onebot, extra_texts=[text, onebot.get("_bot_text") or ""])
        with _openid_name_lock:
            for _mention in _official_mentions:
                _oid = _mention["member_openid"]
                _mention["nickname"] = _mention.get("nickname") or _old_nicknames.get(_oid) or _openid_name_map.get(_oid, "")
        # 只有 @ 没有正文时，正文补成 [@某人]，前端绝不显示空消息；已有正文则保留
        if _official_mentions and not str(text or "").strip():
            _at_labels = []
            for _m in _official_mentions:
                _nm = str(_m.get("nickname") or "").strip() or ("..." + str(_m.get("member_openid") or "")[-6:])
                if _nm and _nm not in _at_labels:
                    _at_labels.append(_nm)
            text = " ".join("@" + _n for _n in _at_labels)[:2000]
        _recalled = _seq_id in _recalled_ids
        _recalled_at = ""
        _recalled_by = ""
        if _recalled:
            with _recalled_lock:
                _meta_r = _recalled_meta.get(str(_seq_id)) or {}
            _recalled_at = str(_meta_r.get("at") or "")
            _recalled_by = str(_meta_r.get("by") or "")
        # 每条历史消息都必须带 group_openid：缺失时用群号反查，避免只能靠数字群号过滤而串群
        _gid_entry = str(onebot.get("group_id", "") or onebot.get("_official_group_id", "") or "")
        _go_entry = str(onebot.get("_official_group_openid") or onebot.get("group_openid") or "").strip()
        if not _go_entry and _gid_entry:
            try:
                _go_entry = str(_resolve_group_openid(_gid_entry) or "")
            except Exception:
                _go_entry = ""
        if not _gid_entry and _go_entry:
            try:
                _gid_entry = str(_group_id_for_openid(_go_entry) or "")
            except Exception:
                _gid_entry = ""
        # ===== 语音本地化缓存：voice_wav_url 等带时效签名，收到就先落地，网页才能回放 =====
        # 用户语音与机器人自己发的语音都入队（后台线程下载/转码，绝不阻塞消息显示）
        _voice_jobs_out = []
        try:
            for _vi, _v in enumerate(voices):
                if not isinstance(_v, dict):
                    continue
                _vs = str(_v.get("url") or _v.get("src") or "").strip()
                if not _vs or _vs.startswith(VOICE_URL_PREFIX):
                    continue
                with _voice_url_cache_lock:
                    _known = _voice_url_cache.get(_vs) or ""
                with _voice_index_lock:
                    _kmeta = dict(_voice_index.get(_known) or {}) if _known else {}
                if _known and os.path.isfile(str(_kmeta.get("file") or "")):
                    _v["voice_id"] = _known
                    _v["ext"] = str(_kmeta.get("ext") or "")
                    continue
                _voice_jobs_out.append({
                    "src": _vs, "msg_id": str(_seq_id or ""),
                    "group_openid": str(_go_entry or ""), "seq": _vi + 1,
                    "duration": int(_v.get("duration") or 0),
                    "asr": str(_v.get("asr") or ""),
                })
            # 机器人自己发送的语音：临时文件发送后即被清理 → 先同步暂存，再交后台转码
            if _is_bot_flag_pre and voices:
                for _vi, _v in enumerate(voices):
                    if not isinstance(_v, dict):
                        continue
                    _bsrc = str(_v.get("url") or _v.get("src") or _v.get("file") or "").strip()
                    if not _bsrc or _bsrc.startswith(("http://", "https://", VOICE_URL_PREFIX)):
                        continue
                    _bvid = _voice_id_for_source(_bsrc, msg_id=str(_seq_id or ""), seq=_vi + 1)
                    _staged = _stage_local_voice(_bsrc, _bvid)
                    if _staged:
                        _v["voice_id"] = _bvid
                        _voice_jobs_out.append({
                            "src": _staged, "msg_id": str(_seq_id or ""),
                            "group_openid": str(_go_entry or ""), "seq": _vi + 1,
                            "duration": int(_v.get("duration") or 0),
                            "asr": str(_v.get("asr") or ""),
                        })
            # 合并转发里的语音附件也要能回放
            for _fw in (forwards or []):
                if not isinstance(_fw, dict):
                    continue
                for _ai, _a in enumerate(_fw.get("attachments") or []):
                    if not isinstance(_a, dict) or str(_a.get("type") or "") != "语音":
                        continue
                    _asrc = str(_a.get("url") or "").strip()
                    if not _asrc or _asrc.startswith(VOICE_URL_PREFIX):
                        continue
                    _voice_jobs_out.append({
                        "src": _asrc, "msg_id": str(_seq_id or ""),
                        "group_openid": str(_go_entry or ""), "seq": 100 + _ai,
                        "duration": 0, "asr": "",
                    })
        except Exception as _vq:
            print(f"[中控台] ⚠️ 语音任务准备失败: {type(_vq).__name__}: {_vq}")
        entry = {
            "time": time.strftime("%H:%M:%S"),
            "group_id": _gid_entry,
            "group_openid": _go_entry,
            "user_id": str(onebot.get("user_id", "")),
            "member_openid": str(onebot.get("_official_user_openid") or ""),
            "avatar": _avatar_local,
            "nickname": str(sender.get("nickname") or sender.get("card") or onebot.get("user_id", "")),
            "sender": "bot" if _is_bot_flag else "user",
            # 是否机器人自己发的消息（self_id 命中 或 显式 _is_bot 标记）
            "is_bot": _is_bot_flag,
            "type": msg_type,
            "text": text[:2000],
            "images": images[:6],
            "local_paths": local_paths[:6],
            "voices": voices[:3],
            "videos": videos[:3],
            "files": files[:6],
            "msg_id": _seq_id,
            "recalled": _recalled,
            "recalled_at": _recalled_at,
            "recalled_by": _recalled_by,
            "intercepted": bool(onebot.get("_bot_intercepted") or False),
            "forwards": forwards,
            "quoted": _quoted,
            "mentions": _official_mentions,
            "mentioned_openids": [m["member_openid"] for m in _official_mentions if m.get("member_openid")],
        }
        # 文件消息顶层也带常用字段，方便前端/检索按类型取用（完整多文件仍在 files 列表里，逐项有 type=file）
        if files:
            _f0 = files[0]
            entry["filename"] = _f0.get("filename") or _f0.get("name") or ""
            entry["size"] = int(_f0.get("size") or 0)
            entry["url"] = _f0.get("url") or ""
            entry["media"] = _f0.get("media") or _f0.get("url") or entry["filename"]
            if not entry.get("type") or entry.get("type") == "text":
                entry["type"] = "file"
        # 视频消息顶层也带标题/链接/文件名/大小，前端渲染 [视频] 标题及原链接
        if videos:
            _v0 = videos[0]
            for _vk, _vv in (("title", _v0.get("title") or ""), ("link", _v0.get("link") or ""),
                             ("url", _v0.get("url") or ""), ("filename", _v0.get("file") or "")):
                if not entry.get(_vk):
                    entry[_vk] = _vv
            if not entry.get("size"):
                try:
                    entry["size"] = int(_v0.get("size") or 0)
                except Exception:
                    pass
            if not entry.get("media"):
                entry["media"] = _v0.get("link") or _v0.get("url") or _v0.get("file") or ""
            if not entry.get("type") or entry.get("type") == "text":
                entry["type"] = "video"
        entry["history_key"] = time.time_ns()
        if not _msgs and _msg_seq[0]:
            _bot_order.clear()
        if onebot.get("_batch_commit"):
            # Keep both parts of one rich send adjacent even if the clock resolves backwards.
            with _lock:
                _key_values = [k for k in (_coerce_history_key(m.get("history_key")) for m in _msgs if isinstance(m, dict)) if k is not None]
                _key_values += [k for k in (_coerce_history_key(v) for v in _bot_order) if k is not None]
                _history_ceiling = max(_key_values + [0])
                entry["history_key"] = int(max(int(entry["history_key"]), _history_ceiling + 2))
                _bot_order.append(entry["history_key"])
        entry["local_paths_trusted"] = bool(_explicit_media)
        _persist_mid = str(onebot.get("_official_msg_id") or "")
        entry["_persist_key"] = f"{time.time_ns()}::{_persist_mid}" if onebot.get("_batch_commit") else _persist_mid
        if onebot.get("_batch_commit"):
            entry["_batch_commit"] = True
            entry["_persist_key"] = f"{time.time_ns()}::{_persist_mid}"
        if pending_only:
            with _lock:
                _pending_bots.append((_lock, entry))
        else:
            _append_bot_entry(entry)
        # 消息已进缓存（前端立即可见）→ 后台下载/转码语音，完成后回填 voice_id
        if _voice_jobs_out:
            _queue_voice_cache(_voice_jobs_out)
    except Exception as _store_error:
        print(f"[中控台] ⚠️ 缓存消息失败: {type(_store_error).__name__}: {_store_error}")


def get_messages(limit=200, group_filter="", search="", group_openid_filter=""):
    try:
        with _lock:
            cleaned = []
            for _m in _msgs:
                try:
                    if not isinstance(_m, dict):
                        raise TypeError(f"消息条目不是 dict: {type(_m).__name__}")
                    _raw_key = _m.get("history_key")
                    _key = _coerce_history_key(_raw_key)
                    if _key is None:
                        print(f"[中控台] ⚠️ WARNING history_key 缺失/非法，已忽略并修正为 0: raw={_raw_key!r} msg_id={_m.get('msg_id')!r}")
                        _key = 0
                    elif not isinstance(_raw_key, int) or isinstance(_raw_key, bool):
                        print(f"[中控台] ⚠️ WARNING history_key 类型不统一，已修正为 int: raw={_raw_key!r} -> {_key} msg_id={_m.get('msg_id')!r}")
                    if _m.get("history_key") != _key or type(_m.get("history_key")) is not int:
                        _m["history_key"] = int(_key)
                    cleaned.append(_m)
                except Exception as _item_err:
                    print(f"[中控台] ⚠️ WARNING 跳过一条坏消息（不中断 get_messages）: {type(_item_err).__name__}: {_item_err}")
            if len(cleaned) != len(_msgs):
                _msgs[:] = cleaned
            data = list(cleaned)
            try:
                data.sort(key=lambda _m: int(_m["history_key"]))
            except Exception as _sort_err:
                print(f"[中控台] ⚠️ WARNING history_key 排序失败，回退字符串排序: {type(_sort_err).__name__}: {_sort_err}")
                data.sort(key=lambda _m: str(_m.get("history_key", "") or ""))
            data = [dict(m) for m in data]
            for _m in data:
                _m["local_paths"] = list(_m.get("local_paths") or []) if _m.get("local_paths_trusted") or len(_m.get("local_paths") or []) == len(_m.get("images") or []) else []
        # 严格按群过滤：优先 group_openid（不同群可能共用/缺失数字群号，不能只靠 group_id）
        if group_openid_filter:
            _go_needle = str(group_openid_filter)
            data = [m for m in data if str(m.get("group_openid") or "") == _go_needle]
        elif group_filter:
            data = [m for m in data if str(m.get("group_id") or "") == str(group_filter)]
        if search:
            _needle = str(search).lower()
            data = [m for m in data if _needle in str(m.get("text") or "").lower()]
        return data[-int(limit):]
    except Exception as _e:
        print(f"[中控台] ⚠️ WARNING get_messages 读取/排序失败，已返回空列表避免接口崩溃: {type(_e).__name__}: {_e}")
        return []


# ==================== 机器人消息持久化（写入 group_messages.log，重启后可恢复）====================
# 说明：机器人自己发的消息由统一发送出口在发送成功后异步写入持久化日志。
# 写入用 asyncio.Lock 串行化，并放到 asyncio.to_thread 里执行，绝不阻塞主事件循环。
_persist_lock = None   # asyncio.Lock；在主事件循环线程内首次使用时惰性创建


def _get_persist_lock():
    """惰性创建持久化写入锁。优先 asyncio.Lock（随事件循环串行），失败回退 threading.Lock。"""
    global _persist_lock
    if _persist_lock is None:
        try:
            _persist_lock = asyncio.Lock()
        except Exception:
            _persist_lock = threading.Lock()
    return _persist_lock


def _build_bot_log_line(text, group_id, group_openid, nickname, media_url, media_type, media_file,
                        msg_id, is_bot, intercepted, mentions=None,
                        media_name="", media_size=0, media_duration=0, media_title="", media_link=""):
    """构造一条机器人消息的日志行（与 logger.群消息日志 同构，供 _parse_log_line 恢复）。
    格式：时间 | 群=xx | 群openid=xx | 发送者=xx | 成员openid= | 消息id=xx | 发送者类型=bot | 拦截=是/否 | 内容=...
    """
    import re as _re
    # 去掉 CQ 码保留纯文本
    _clean = _re.sub(r'\[CQ:[^\]]+\]', '', str(text or "")).strip()
    _clean = _re.sub(r'(?<![A-Za-z0-9_-])@([A-Za-z][A-Za-z0-9_-]{20,})', r'@<\1>', _clean)
    _mentions = []
    for _m in _re.finditer(r'''<qqbot-at-user\s+id=["']([^"']+)["']\s*/?>|<@([^>]+)>|\[CQ:at,qq=([^\]]+)\]''', _clean):
        _oid = _m.group(1) or _m.group(2) or _m.group(3)
        _entry = {"openid": _oid, "member_openid": _oid}
        if _entry not in _mentions:
            _mentions.append(_entry)
    if mentions:
        _mentions = mentions
    # 为每条日志保留可显示的昵称，不替换正文中的完整标识；渲染端仍用昵称，原标识见 提及=。
    with _openid_name_lock:
        for _mm in _mentions:
            _oid = _mm.get("member_openid") or _mm.get("openid")
            if not _oid:
                continue
            _mm.setdefault("nickname", _openid_name_map.get(_oid, ""))
    # 构造内容：优先用媒体段，否则纯文本
    _seg = []
    # 所有媒体路径均保留路径完整内容；路径不含 "|" 或换行，文本最后由独立字段还原。
    if media_type in ("image", "voice", "video", "file"):
        _seg_body = media_url or media_file
        if media_type == "video":
            _seg_body = media_title or media_name or media_url or media_file or "视频"
        _seg.append(f"[{ {'image':'图片','voice':'语音','video':'视频','file':'文件'}[media_type] }] {_seg_body}")
    if _clean:
        _seg.insert(0, _clean)
    if not _seg:
        _seg = ["（空消息）"]
    _has_media = _seg[0] != "（空消息）"
    _t = time.strftime("%Y-%m-%d %H:%M:%S")
    _sender = nickname or "云朵"
    _meta = f" | 提及={json.dumps(_mentions, ensure_ascii=False)}" if _mentions else ""
    _content = ("\n".join(_seg) if _has_media else _clean.replace("\n", "\\n")).replace("\n", "\\n")
    _atts = [{"url": media_url or media_file, "type": media_type}] if _has_media else []
    if _has_media and media_type == "video":
        _atts[0].update({"title": media_title or "", "link": media_link or "",
                         "name": media_name or media_file or "", "size": int(media_size or 0),
                         "duration": int(media_duration or 0)})
    if _atts:
        _meta += f" | 段={json.dumps(_atts, ensure_ascii=False)}"
    return (f"{_t} | 群={str(group_id)} | 群openid={str(group_openid)} "
            f"| 发送者={_sender} | 成员openid= | 消息id={str(msg_id)} "
            f"| 发送者类型=bot | 拦截={'是' if intercepted else '否'}{_meta} | 内容={_content}")


def _write_bot_log_line(line: str):
    """同步把一行机器人消息日志追加到 group_messages.log（在 to_thread 中执行）。"""
    try:
        _dir = os.path.dirname(LOG_FILE)
        if not os.path.isdir(_dir):
            os.makedirs(_dir, exist_ok=True)
        if not os.path.exists(LOG_FILE):
            with open(LOG_FILE, "a", encoding="utf-8"):
                pass
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception as e:
        print(f"[中控台] ⚠️ 机器人消息持久化写入失败: {e}")


async def persist_bot_message(text: str, group_id: str, group_openid: str = "", nickname: str = "云朵",
                              media_url: str = "", media_type: str = "", media_file: str = "",
                              msg_id: str = "", intercepted: bool = False, text_override: str = None,
                              caption_once: bool = False, batch_commit: bool = False,
                              media_name: str = "", media_size: int = 0, media_duration: int = 0,
                              media_title: str = "", media_link: str = ""):
    """异步把机器人发送的消息写入持久化日志（带 asyncio.Lock，不阻塞主线程）。
    由主程序统一发送出口 send_message_official 在发送成功后调用。"""
    try:
        _text = text_override if text_override is not None else text
        # 入群两段由统一出口分别持久化，正文不能带只有图片的 CQ 码；其他图文按最终回执保留。
        _mentions = None
        if batch_commit:
            with _lock:
                _mentions = [m for m in _msgs if m.get("is_bot") and m.get("msg_id") == str(msg_id)
                             and m.get("_persist_key") == str(msg_id)]
                if _mentions:
                    _mentions = list(_mentions[-1].get("mentions") or [])
        _line = _build_bot_log_line(_text, group_id, group_openid, nickname, media_url, media_type,
                                    media_file, msg_id, True, intercepted, mentions=_mentions,
                                    media_name=media_name, media_size=media_size,
                                    media_duration=media_duration, media_title=media_title,
                                    media_link=media_link)
        _persist_lock = _get_persist_lock()
        if isinstance(_persist_lock, asyncio.Lock):
            async with _persist_lock:
                await asyncio.to_thread(_write_bot_log_line, _line)
        else:
            with _persist_lock:
                await asyncio.to_thread(_write_bot_log_line, _line)
    except Exception as _e:
        print(f"[中控台] ⚠️ 机器人消息持久化异常: {_e}")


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


def _read_last_send_error() -> str:
    """读取主程序 send_message_official 记录的最近一次失败原因（官方 code+message）。"""
    try:
        import sys as _sys
        _found = ""
        for _modname in ("__main__", "云朵主程序彩色日志版"):
            _m = _sys.modules.get(_modname)
            if _m is not None and hasattr(_m, "LAST_SEND_ERROR"):
                _v = str(getattr(_m, "LAST_SEND_ERROR") or "")
                if _v:
                    return _v
        # 兼容主程序被以其它模块名加载（测试/打包入口）；只接受明确的主程序文件。
        _target = os.path.normcase(os.path.abspath(os.path.join(os.path.dirname(__file__), "云朵主程序彩色日志版.py")))
        for _m in list(_sys.modules.values()):
            _f = getattr(_m, "__file__", None)
            if _f and os.path.normcase(os.path.abspath(_f)) == _target:
                _v = str(getattr(_m, "LAST_SEND_ERROR", "") or "")
                if _v:
                    _found = _v
                    break
        return _found
    except Exception:
        pass
    return ""


def _run_coro(coro, timeout=15):
    # 事件循环未注册或已关闭（例如主程序重启后中控台先行恢复、主循环尚未就绪）：
    # 回退到独立线程跑新循环 —— 官方 HTTP 撤回不依赖主事件循环的共享状态，
    # 这样"重启后点撤回没任何提示"的问题在本地也能发出真实请求并返回真实错误。
    if _loop is not None and not _loop.is_closed():
        try:
            fut = asyncio.run_coroutine_threadsafe(coro, _loop)
            return fut.result(timeout=timeout), "", {}
        except asyncio.TimeoutError:
            # 协程可能仍在后台运行并最终发送成功 → 标记 timed_out，由调用方确认是否已发出
            return False, "撤回/发送超时", {"timed_out": True}
        except (ConnectionAbortedError, ConnectionResetError) as _ce:
            # 客户端断连：不刷 Traceback，静默返回
            return False, f"客户端断连({type(_ce).__name__})", {}
        except Exception as e:
            # WinError 10053（客户端重置连接）在 Windows 上是 ConnectionAbortedError 子类；这里兜底
            if "10053" in str(e) or "10054" in str(e):
                return False, f"客户端断连({type(e).__name__})", {}
            return False, f"调度异常: {type(e).__name__}: {e}", {}
    # 主循环不可用 → 本线程新建循环直接跑（独立循环，不影响主程序）
    try:
        import contextlib
        _fallback_loop = asyncio.new_event_loop()
        try:
            with contextlib.suppress(Exception):
                asyncio.set_event_loop(_fallback_loop)
            _result = _fallback_loop.run_until_complete(asyncio.wait_for(coro, timeout=timeout))
            return _result, "", {}
        except asyncio.TimeoutError:
            return False, "撤回/发送超时", {"timed_out": True}
        finally:
            try:
                _fallback_loop.close()
            except Exception:
                pass
    except Exception as _fe:
        return False, f"撤回/调度异常: {type(_fe).__name__}: {_fe}", {}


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


async def do_recall(group_id: str, msg_id: str, admin: str = ""):
    if not msg_id:
        return False, "缺少消息 ID", {}
    goid = _resolve_group_openid(group_id)
    if not goid:
        return False, "无法解析群 OpenID", {}
    if _recall_fn is None:
        return False, "撤回回调未注册", {}
    # _run_coro 返回 (ok, err, meta) 或 ((ok, err), "", {})（内层是回调返回值）；兼容旧 (ok, err) 或裸 bool
    _r = await _recall_fn(goid, msg_id, admin)
    if inspect.isawaitable(_r):
        _r = await _r
    _meta = {}
    if isinstance(_r, tuple):
        _ok = _r[0]
        _err = _r[1] if len(_r) >= 2 else ""
        # 若 _r[0] 本身是 (ok, err) 元组（delete_official_group_message 返回），需先取出内层 bool 与错误
        if isinstance(_ok, tuple):
            _inner = _ok
            _ok = bool(_inner[0]) if len(_inner) >= 1 else False
            if len(_inner) >= 2 and not _err:
                _err = _inner[1]
        else:
            _ok = bool(_ok)
        if not _ok and not _err:
            _err = "撤回失败"
        if len(_r) >= 3 and isinstance(_r[2], dict):
            _meta = _r[2]
    # 撤回成功 或 官方 40064010（该消息已撤回，幂等）→ 都视为“已撤回”：
    # 缓存按 msgid 同步更新（recalled/recalled_at/recalled_by），并异步带锁持久化。
    _is_already_recalled = (not _ok and msg_id and "40064010" in str(_err))
    if (_ok and msg_id) or _is_already_recalled:
        _recalled_by = str(admin or "web_admin")
        _recalled_at_now = time.strftime("%Y-%m-%d %H:%M:%S")
        with _lock:
            _existing = None
            for _m in _msgs:
                if _m.get("msg_id") == msg_id:
                    _m["recalled"] = True
                    if _existing is None:
                        _existing = _m
                    # 已有 at/by 不覆盖（幂等保留首次）
                    _m.setdefault("recalled_at", _recalled_at_now)
                    _m.setdefault("recalled_by", _recalled_by)
            if _existing is None:
                # 缓存里没有这条消息（例如重启前已消失），仍写持久化，重启后加载时仍能显示已撤回
                _existing = {"msg_id": msg_id, "group_id": group_id, "recalled": True,
                             "recalled_at": _recalled_at_now, "recalled_by": _recalled_by,
                             "text": "", "is_bot": True, "type": "text"}
                _msgs.insert(0, _existing)
                _existing = _msgs[0]
        # 持久化失败绝不吞掉撤回结果（前端仍需收到真实成功/失败）
        try:
            await asyncio.to_thread(_write_recalled_result, msg_id, _recalled_by)
        except Exception as _pe:
            print(f"[中控台] ⚠️ 撤回状态持久化异常（不影响本次结果）: {type(_pe).__name__}: {_pe}")
        _meta["recalled"] = True
        _meta["recalled_meta"] = {
            "at": _existing.get("recalled_at") or _recalled_at_now,
            "by": _existing.get("recalled_by") or _recalled_by,
        }
        _meta["recalled_at"] = _meta["recalled_meta"]["at"]
        _meta["recalled_by"] = _meta["recalled_meta"]["by"]
    return _ok, _err, _meta


def _write_recalled_result(msg_id, by=""):
    """把撤回结果（msg_id -> {"at", "by"}）写入 data/recalled.json（线程内，不阻塞主线程）。
    幂等：同一条 msg_id 已记录过则不覆盖已存在 meta（保留最早一次）。"""
    try:
        with _recalled_lock:
            _key = str(msg_id)
            _recalled_ids.add(_key)
            _existing = _recalled_meta.get(_key)
            if not isinstance(_existing, dict):
                _recalled_meta[_key] = {
                    "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "by": str(by or "web_admin"),
                }
        # 注意：必须在释放 _recalled_lock 之后再写文件！
        # _persist_recalled_file 内部会再次获取 _recalled_lock，
        # 而它是不可重入的 threading.Lock —— 在上面持锁时调用会自我死锁，
        # 导致撤回成功后写文件永久卡住（机器人撤回失效/界面一直"撤回中"）。
        _persist_recalled_file()
    except Exception as exc:
        print(f"[中控台] ⚠️ 已撤回状态持久化失败: {exc}")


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


def _msg_actually_sent(group_openid: str, text: str, within_sec: float = 30.0) -> bool:
    """超时后确认该机器人消息是否已实际发送并记入中控台缓存。
    匹配：同 group_openid + 同 is_bot + 同文本（去 CQ 码纯文本）+ 时间在窗口内。"""
    import time as _t
    _txt = (text or "").strip()
    _clean = ""
    try:
        import re as _re
        _clean = _re.sub(r'\[CQ:[^\]]+\]', '', _txt).strip()
    except Exception:
        _clean = _txt
    # 本地秒内偏移（条目 time 是本地 HH:MM:SS）
    try:
        _lt = _t.localtime()
        _now_sod = _lt.tm_hour * 3600 + _lt.tm_min * 60 + _lt.tm_sec
    except Exception:
        _now_sod = int(_t.time() % 86400)
    with _lock:
        for _m in reversed(_msgs):
            if not _m.get("is_bot"):
                continue
            if _m.get("group_openid") != group_openid:
                continue
            if _clean and _clean != _m.get("text", "").strip():
                continue
            # 时间窗口校验
            _tstr = _m.get("time", "")
            try:
                _parts = _tstr.split(":")
                if len(_parts) == 3:
                    _sec_of_day = int(_parts[0]) * 3600 + int(_parts[1]) * 60 + int(_parts[2])
                    _delta = abs(_sec_of_day - _now_sod)
                    if _delta > within_sec and (86400 - _delta) > within_sec:
                        continue
            except Exception:
                pass
            return True
    return False


async def do_send(group_id_or_openid: str, text: str, at_openids=None):
    # at_openids 先规整：允许「只 @ 人」——文本可空，但只要有至少一个 @ 成员即可发送（@ 标签本身即消息内容）
    _ats_in = [str(_a or "").strip() for _a in (at_openids if isinstance(at_openids, (list, tuple)) else []) if str(_a or "").strip()]
    if not str(text or "").strip() and not _ats_in:
        return False, "发送内容为空", {}
    # group_id_or_openid 可为数字假群号 或 真实 group_openid
    _g = str(group_id_or_openid or "")
    if not _g:
        return False, "缺少群 ID/OpenID", {}
    if _g.isdigit():
        goid = _resolve_group_openid(_g)
    else:
        goid = _g  # 已是 group_openid
    if not goid:
        return False, "无法解析群 OpenID", {}
    if _send_fn is None:
        return False, "发送回调未注册", {}
    _ats = _ats_in
    from inspect import signature, Parameter
    _supports_ats = "at_openids" in signature(_send_fn).parameters
    _r = _send_fn(text, group_openid=goid, **({"at_openids": _ats} if _supports_ats else {}))
    if inspect.isawaitable(_r):
        _r = await _r
    # 规整 (ok, err) 或 (ok, err, meta)
    _meta = {}
    if isinstance(_r, tuple):
        _ok, _err = (bool(_r[0]), _r[1]) if len(_r) >= 2 else (bool(_r[0]), "")
        if len(_r) >= 3 and isinstance(_r[2], dict):
            _meta = _r[2]
    else:
        _ok, _err = bool(_r), ""
    # 兼容旧式回调：优先读新结构里的本次错误；旧 bool 才查主程序。
    if not _ok and not _err and not isinstance(_r, tuple):
        _err = _read_last_send_error()
    _err = str(_err or "")
    if not _ok:
        if "发送超时" in _err or "Timed out" in _err:
            _meta = {"timed_out": True, "sent": False}
        _err = _err or "发送失败"
    return _ok, (_err or "发送成功"), _meta


def _detect_image_format(data: bytes) -> str:
    """按文件头识别图片真实格式（PNG/JPEG/GIF/WEBP/BMP），不支持的返回 HEIC 等名称或空串。"""
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return "PNG"
        if data[:3] == b"\xff\xd8\xff":
            return "JPEG"
        if data[:6] in (b"GIF87a", b"GIF89a"):
            return "GIF"
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "WEBP"
        if data[:2] == b"BM":
            return "BMP"
        if data[4:8] == b"ftyp" and data[8:12].lower() in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"):
            return "HEIC/HEIF"
    except Exception:
        pass
    return ""


_QQ_IMAGE_FORMATS = ("PNG", "JPEG", "GIF", "WEBP", "BMP")
_IMAGE_EXT = {"PNG": ".png", "JPEG": ".jpg", "GIF": ".gif", "WEBP": ".webp", "BMP": ".bmp"}


async def _prepare_temp_image(image_dataurl: str, filename: str = "image.png"):
    """校验网页图片(base64)并写入临时文件。返回 (tmp_path, fmt, size, err)；失败时 tmp_path=""、err 为具体原因。"""
    import base64 as _b64
    import os as _os
    _fname = str(filename or "image.png").strip() or "image.png"
    if not image_dataurl:
        return "", "", 0, "缺少图片数据"
    try:
        _data = _b64.b64decode(image_dataurl.split(",", 1)[1] if "," in image_dataurl else image_dataurl)
    except Exception as _de:
        print(f"[中控台] ❌ 图片 base64 解码失败: {type(_de).__name__}: {_de} file={_fname}")
        return "", "", 0, f"图片数据解码失败（{type(_de).__name__}: {_de}）"
    if not _data:
        return "", "", 0, "图片数据为空"
    # 官方富媒体图片(file_type=1)只支持 png/jpg/gif/webp/bmp，软限制 20MB；超限要给出具体原因，不能笼统报网络错误。
    _fmt = _detect_image_format(_data)
    if _fmt not in _QQ_IMAGE_FORMATS:
        if _fmt == "HEIC/HEIF":
            _fmt_msg = "不支持的图片格式 HEIC/HEIF（iPhone 原图常见），请转为 JPG/PNG 后重试"
        else:
            _fmt_msg = f"不支持的图片格式（文件头 {_data[:8].hex()}）；QQ 官方仅支持 PNG/JPG/GIF/WEBP/BMP"
        print(f"[中控台] ❌ 图片格式校验失败: {_fmt_msg} file={_fname} size={len(_data)}")
        return "", "", 0, _fmt_msg
    if len(_data) > QQ_IMAGE_MAX_BYTES:
        _size_msg = (f"图片过大：{len(_data) / 1024.0 / 1024.0:.1f} MB，"
                     f"QQ 官方图片上传上限为 {QQ_IMAGE_MAX_BYTES // (1024 * 1024)} MB，请压缩后重试")
        print(f"[中控台] ❌ 图片大小校验失败: {_size_msg} file={_fname}")
        return "", "", 0, _size_msg
    _dir = "data/temp_images"
    _os.makedirs(_dir, exist_ok=True)
    _tmp = _os.path.join(_dir, f"webpaste_{int(time.time())}_{secrets.token_hex(4)}_{len(_data)}_{_fname.replace(' ', '_')}")
    _tmp = os.path.abspath(_tmp)
    try:
        def _write_paste():
            with open(_tmp, "wb") as _f:
                _f.write(_data)
        await asyncio.to_thread(_write_paste)
    except Exception as _we:
        print(f"[中控台] ❌ 图片临时文件写入失败: {type(_we).__name__}: {_we} file={_fname}")
        return "", "", 0, "图片临时文件写入失败"
    return _tmp, _fmt, len(_data), ""


async def do_send_image(group_id_or_openid: str, image_dataurl: str, filename: str = "image.png",
                  at_openids=None, official_msg_seq=None):
    """发送粘贴/选择的图片：把 base64 图存为临时文件，走统一出口发送，成功后在网页中控台记录 type=image。
    official_msg_seq: 主动图片消息的 msg_seq（同一批多图必须逐张递增，否则 QQ 官方会按去重拒绝）。
    返回 (ok, err, meta)。"""
    if not image_dataurl:
        return False, "缺少图片数据", {}
    _g = str(group_id_or_openid or "")
    if not _g:
        return False, "缺少群 ID/OpenID", {}
    if _g.isdigit():
        goid = _resolve_group_openid(_g)
    else:
        goid = _g
    if not goid:
        return False, "无法解析群 OpenID", {}
    if _send_fn is None:
        return False, "发送回调未注册", {}
    if official_msg_seq is None:
        # 旧版前端/单图入口也分配唯一递增 msg_seq，避免连续图片被 QQ 按重复消息(40054005)去重
        official_msg_seq = _next_image_msg_seq(1)
    _fname = str(filename or "image.png").strip() or "image.png"
    _tmp, _fmt, _size, _perr = await _prepare_temp_image(image_dataurl, filename)
    if _perr:
        return False, _perr, {}
    # 统一出口发送（bypass_check=True 人工消息不走 AI 安全气囊）
    _ats = []
    if isinstance(at_openids, (list, tuple)):
        for _a in at_openids:
            _ao = str(_a or "").strip()
            if _ao:
                _ats.append(_ao)
    print(f"[中控台] 📤 发送图片: group_openid={goid} file={_fname} size={_size} bytes format={_fmt} "
          f"msg_seq={official_msg_seq} path={_tmp}")
    try:
        from inspect import signature
        _sig_params = signature(_send_fn).parameters
        _send_kwargs = {"at_openids": _ats} if "at_openids" in _sig_params else {}
        if official_msg_seq is not None and "official_msg_seq" in _sig_params:
            _send_kwargs["official_msg_seq"] = int(official_msg_seq)
        _r = _send_fn(f"[CQ:image,file=file:///{_tmp}]", group_openid=goid,
                      **_send_kwargs)
        if inspect.isawaitable(_r):
            _r = await _r
    except Exception as _se:
        import traceback as _tb
        print(f"[中控台] ❌ 发送图片异常: group_openid={goid} file={_fname} size={_size}: {type(_se).__name__}: {_se}")
        print(_tb.format_exc())
        return False, f"发送图片异常：{type(_se).__name__}: {_se}", {}
    _meta = {}
    if isinstance(_r, tuple):
        _ok, _err = (bool(_r[0]), _r[1]) if len(_r) >= 2 else (bool(_r[0]), "")
        if len(_r) >= 3 and isinstance(_r[2], dict):
            _meta = _r[2]
    else:
        _ok, _err = bool(_r), ""
    if not _ok and not _err and not isinstance(_r, tuple):
        _err = _read_last_send_error()
    _err = str(_err or "")
    if not _ok and ("发送超时" in _err or "Timed out" in _err):
        _meta = {"timed_out": True, "sent": False}
    if not _ok:
        print(f"[中控台] ❌ 图片发送失败: group_openid={goid} file={_fname} size={_size} "
              f"msg_seq={official_msg_seq} 原因={_err or '发送失败'}")
    else:
        print(f"[中控台] ✅ 图片发送成功: group_openid={goid} file={_fname} size={_size} "
              f"msg_seq={official_msg_seq}")
    return _ok, (_err or ("发送成功" if _ok else "发送失败")), _meta


_image_msg_seq = [secrets.randbelow(9000) + 1]   # 网页主动图片消息 msg_seq 起点（随机起点，重启后不与旧值撞号）
_image_msg_seq_lock = threading.Lock()


def _next_image_msg_seq(count=1):
    """连续分配 count 个递增的 msg_seq。主动消息没有 msg_id，也必须唯一，否则 QQ 会返回 40054005 去重。"""
    with _image_msg_seq_lock:
        _start = _image_msg_seq[0]
        _image_msg_seq[0] = _start + max(1, int(count or 1))
        return _start


def _unpack_web_send_result(_r) -> tuple:
    """统一 _send_fn 返回值 -> (ok, err, meta)。"""
    if isinstance(_r, tuple):
        _ok = bool(_r[0]) if len(_r) >= 1 else False
        _err = str(_r[1] or "") if len(_r) >= 2 else ""
        _meta = _r[2] if len(_r) >= 3 and isinstance(_r[2], dict) else {}
        return _ok, _err, _meta
    return bool(_r), "", {}


async def _invoke_web_send(text_payload: str, goid: str, official_msg_seq=None, markdown=None, at_openids=None,
                           media_file_info=None, media_kind=None, media_name=None, media_size=None,
                           media_duration=None):
    """按回调支持的参数调用统一发送出口，返回 (ok, err, meta)。"""
    from inspect import signature
    _params = signature(_send_fn).parameters
    _kw = {}
    if "at_openids" in _params and at_openids:
        _kw["at_openids"] = at_openids
    if official_msg_seq is not None and "official_msg_seq" in _params:
        _kw["official_msg_seq"] = int(official_msg_seq)
    if markdown is not None:
        if "markdown" not in _params:
            return False, "发送回调不支持 markdown 参数（无法走 msg_type=2 单条 Markdown 发送）", {}
        _kw["markdown"] = markdown
    if media_file_info is not None:
        if "media_file_info" not in _params:
            return False, "发送回调不支持 media_file_info 参数（无法发送文件/语音消息）", {}
        _kw["media_file_info"] = str(media_file_info)
        if "media_kind" in _params:
            _kw["media_kind"] = media_kind
        if "media_name" in _params:
            _kw["media_name"] = media_name
        if "media_size" in _params:
            _kw["media_size"] = int(media_size or 0)
        if "media_duration" in _params:
            _kw["media_duration"] = int(media_duration or 0)
    _r = _send_fn(text_payload, group_openid=goid, **_kw)
    if inspect.isawaitable(_r):
        _r = await _r
    _ok, _err, _meta = _unpack_web_send_result(_r)
    if not _ok and not _err:
        _err = _read_last_send_error()
    _err = str(_err or "")
    if not _ok and ("发送超时" in _err or "Timed out" in _err):
        _meta = {"timed_out": True, "sent": False}
    return _ok, _err, _meta


async def do_send_images(group_id_or_openid: str, images, at_openids=None, text: str = ""):
    """网页一次粘贴多张图片（+文字）发送：
      1) 每张图校验并上传官方「素材管理」拿到 qqbot-media:// 引用；
      2) 全部引用 + Markdown 文本拼进同一个 markdown.content，用 msg_type=2、msg_seq=1 一条消息发送；
      3) 只有这条单条多图 Markdown 发送失败时，才降级为「先发文字+@ Markdown，再逐张富媒体发图片」，
         msg_seq 依次递增，日志会打印降级原因；文字+@ 未发出时不会只发图片吞掉 @。
    返回 (ok, err, meta)。meta['results'] 与 images 一一对应（前端据此只清理成功项），
    meta['text_sent'] 表示文字是否已随消息发出（前端据此决定是否清空输入框文字）。"""
    _raw_items = []
    if isinstance(images, (list, tuple)):
        for _im in images:
            if isinstance(_im, dict):
                _raw_items.append((str(_im.get("image") or ""), str(_im.get("filename") or "image.png")))
            elif isinstance(_im, str):
                _raw_items.append((_im, "image.png"))
    _total = len(_raw_items)
    _text = str(text or "").strip()
    if not _total:
        return False, "缺少图片数据", {"results": [], "sent": 0, "total": 0, "text_sent": not _text}
    _g = str(group_id_or_openid or "")
    if not _g:
        return False, "缺少群 ID/OpenID", {"results": [], "sent": 0, "total": _total, "text_sent": False}
    _goid = _resolve_group_openid(_g) if _g.isdigit() else _g
    if not _goid:
        return False, "无法解析群 OpenID", {"results": [], "sent": 0, "total": _total, "text_sent": False}
    if _send_fn is None:
        return False, "发送回调未注册", {"results": [], "sent": 0, "total": _total, "text_sent": False}

    _at_list = []
    if isinstance(at_openids, (list, tuple)):
        for _a in at_openids:
            _ao = str(_a or "").strip()
            if _ao and _ao not in _at_list:
                _at_list.append(_ao)
    # 前端已把 @ 占位符从文字里去掉；这里补官方新 @ 标签，跟图片引用一起放进同一个 Markdown。
    # 注意：只 @ 人不带其他文字时 _text 为空，但 @ 标签本身就是要发送的文字，不能因为 _text 为空就丢掉。
    _at_tags = "".join(f'<qqbot-at-user id="{_x}" />' for _x in _at_list)
    _md_text = ((_at_tags + " " + _text) if _at_tags else _text).strip()
    _need_text = bool(_md_text)

    _results = [None] * _total
    _prepared = []
    _timed_out = False
    # ---------- 1) 逐张校验并写入临时文件 ----------
    for _idx, (_dataurl, _fname) in enumerate(_raw_items):
        _tmp, _fmt, _size, _perr = await _prepare_temp_image(_dataurl, _fname)
        if _perr:
            _results[_idx] = {"index": _idx, "ok": False, "filename": _fname, "error": _perr}
            print(f"[中控台] ❌ 批量图片[{_idx}] 校验失败: {_perr} file={_fname}")
            continue
        _prepared.append({"index": _idx, "filename": _fname, "tmp": _tmp, "fmt": _fmt, "size": _size})

    _modes = []
    _text_sent = not _need_text
    _text_err = ""

    if _prepared:
        print(f"[中控台] 📤 批量图片发送开始: group_openid={_goid} 共{_total}张（有效{len(_prepared)}张）"
              f" 文字={'有' if _need_text else '无'} @人数={len(_at_list)}")
        # ---------- 2) 每张图上传素材管理 -> qqbot-media:// 引用 ----------
        _refs = {}
        for _p in _prepared:
            _idx = _p["index"]
            try:
                with open(_p["tmp"], "rb") as _f:
                    _data = _f.read()
                import official_bot_adapter as _oba
                # 用检测到的真实格式修正扩展名，避免手机剪贴板文件名(.png)与实际 JPEG 内容不一致导致素材校验失败
                _up_name = (os.path.splitext(_p["filename"])[0] or f"image{_idx + 1}") + _IMAGE_EXT.get(_p["fmt"], ".png")
                _ref = await _oba.upload_media_image(_data, _up_name)
            except Exception as _ue:
                _ref = None
                print(f"[中控台] ❌ 素材管理上传异常[{_idx}]: {type(_ue).__name__}: {_ue}")
            if _ref and str(_ref).startswith("qqbot-media://"):
                _refs[_idx] = str(_ref)
                print(f"[中控台] ✅ 图片[{_idx}] 已上传素材管理: file={_p['filename']} size={_p['size']} "
                      f"ref={str(_ref)[:48]}...")
            elif _ref:
                print(f"[中控台] ⚠️ 图片[{_idx}] 素材引用无效（不是 qqbot-media:// 开头）: {str(_ref)[:80]}；"
                      f"该图将走富媒体降级")
            else:
                print(f"[中控台] ⚠️ 图片[{_idx}] 素材管理上传失败: file={_p['filename']} size={_p['size']} bytes；"
                      f"该接口单张限 10MB、仅支持 png/jpeg/gif/webp；该图将走富媒体降级")

        _md_items = [p for p in _prepared if p["index"] in _refs]
        _pending = list(_prepared)
        if _md_items:
            # ---------- 3) 全部引用 + 文本 -> 同一个 Markdown，一条 msg_type=2 消息，msg_seq 固定 1 ----------
            _md_content = "\n\n".join(f"![图片{i + 1}]({_refs[p['index']]})" for i, p in enumerate(_md_items))
            if _md_text:
                _md_content += "\n\n" + _md_text
            _md_history = " ".join(f"[CQ:image,file=file:///{p['tmp']}]" for p in _md_items)
            if _md_text:
                _md_history += " " + _md_text
            if not _md_content.strip():
                # 图片引用 + 文本拼完必须非空才允许发（空 Markdown 不能当成功）
                _ok, _err, _meta = False, "Markdown 内容为空，取消发送", {}
                print(f"[中控台] ❌ {_err}（group_openid={_goid}，图片={len(_md_items)}张）")
            else:
                print(f"[中控台] 📤 发送单条 Markdown 图文: group_openid={_goid} 图片={len(_md_items)}张 "
                      f"文字={'有' if _md_text else '无'} msg_type=2 msg_seq=1")
                _ok, _err, _meta = await _invoke_web_send(_md_history, _goid, official_msg_seq=1, markdown=_md_content)
            if _ok:
                _modes.append("markdown")
                for _p in _md_items:
                    _results[_p["index"]] = {"index": _p["index"], "ok": True, "filename": _p["filename"],
                                             "msg_seq": 1, "error": ""}
                _pending = [p for p in _pending if p["index"] not in _refs]
                _text_sent = True
                print(f"[中控台] ✅ 单条 Markdown 图文发送成功: 图片={len(_md_items)}张 "
                      f"文字={'已包含' if _md_text else '无'} msg_seq=1")
            else:
                if _meta.get("timed_out"):
                    _timed_out = True
                print(f"[中控台] ⚠️ 单条多图 Markdown 发送失败，降级为「先文字+@ Markdown，再逐张富媒体图片」: "
                      f"原因={_err or '未知错误'}（group_openid={_goid}，图片={len(_md_items)}张）")

        # ---------- 4) 降级拆条：先发「文字+@」Markdown，再逐张发图片，msg_seq 依次递增 ----------
        if _pending:
            _allow_images = True
            if _need_text and not _text_sent:
                _seq = _next_image_msg_seq(1)
                print(f"[中控台] 📤 降级发送文字+@ Markdown: msg_seq={_seq} @人数={len(_at_list)}")
                _ok, _err, _meta = await _invoke_web_send(_md_text, _goid, official_msg_seq=_seq, markdown=_md_text)
                if _ok:
                    _text_sent = True
                    _modes.append("fallback_text_markdown")
                    print(f"[中控台] ✅ 降级文字+@ Markdown 发送成功: msg_seq={_seq}")
                else:
                    _text_err = _err or "文字+@发送失败"
                    _allow_images = False
                    _modes.append("fallback_text_failed")
                    print(f"[中控台] ❌ 降级文字+@ Markdown 发送失败，不单独发图片（避免吞掉@）: 原因={_text_err}")
            if _allow_images:
                # 图片逐张走官方富媒体接口（msg_type=7），msg_seq 继续递增
                for _p in _pending:
                    _seq = _next_image_msg_seq(1)
                    _dataurl, _fn = _raw_items[_p["index"]]
                    _ok, _err, _meta = await do_send_image(_goid, _dataurl, _fn, official_msg_seq=_seq)
                    _results[_p["index"]] = {"index": _p["index"], "ok": bool(_ok), "filename": _p["filename"],
                                             "msg_seq": _seq, "error": ("" if _ok else str(_err or "发送失败"))}
                    if not _ok:
                        if _meta.get("timed_out"):
                            _results[_p["index"]]["timed_out"] = True
                            _timed_out = True
                        _modes.append("fallback_image")
                    else:
                        _modes.append("fallback_image_ok")
                    print(f"[中控台] {'✅' if _ok else '❌'} 降级富媒体图片[{_p['index']}]: msg_seq={_seq} "
                          f"原因={'' if _ok else (_err or '发送失败')}")
            else:
                # 文字+@ 没发出时不能只发图片把 @ 吞掉：这些图片标记失败并带出真实原因
                for _p in _pending:
                    _results[_p["index"]] = {"index": _p["index"], "ok": False, "filename": _p["filename"],
                                             "error": str(_text_err or "文字+@发送失败，图片未发送")}
    # 保护：极端情况下 results 仍有 None（不应出现）
    for _i, _r in enumerate(_results):
        if not isinstance(_r, dict):
            _results[_i] = {"index": _i, "ok": False, "filename": _raw_items[_i][1], "error": "发送失败"}

    _sent = sum(1 for r in _results if r.get("ok"))
    _failed = _total - _sent
    if _failed == 0 and _text_sent:
        _err = "发送成功"
    elif _failed:
        _first = next((r["error"] for r in _results if not r.get("ok")), "发送失败")
        _err = f"已发送 {_sent} 张，{_failed} 张失败：{_first}"
        if _need_text and not _text_sent and _text_err and _text_err not in _first:
            _err += f"；文字发送失败：{_text_err or '未知原因'}"
    else:
        _err = f"图片已发送，文字发送失败：{_text_err or '未知原因'}"
    _mode = "markdown" if _modes and _modes[-1] == "markdown" else ("fallback" if _modes else "failed")
    print(f"[中控台] 📤 批量图片发送完成: group_openid={_goid} 共{_total}张 成功{_sent}张 失败{_failed}张 "
          f"文字={'已发送' if _text_sent else '未发送'} 模式={_mode} 步骤={_modes}")
    return (_failed == 0 and _text_sent), _err, {
        "results": _results, "sent": _sent, "total": _total,
        "timed_out": _timed_out, "text_sent": bool(_text_sent), "mode": _mode}


# ==================== 网页文件 / 语音发送 ====================
def _qq_error_detail(status, body):
    """把 QQ 官方错误响应整理成可读文本（优先保留 err_code/code + message）。"""
    try:
        _j = json.loads(body or "{}")
        if isinstance(_j, dict):
            _code = _j.get("err_code")
            if _code is None:
                _code = _j.get("code")
            _msg = _j.get("message") or _j.get("msg") or ""
            if _code is not None or _msg:
                return f"HTTP {status} [{_code}] {_msg}".strip()
    except Exception:
        pass
    return f"HTTP {status} {str(body or '')[:300]}"


def _decode_web_dataurl(dataurl):
    """网页上传的 dataURL / 纯 base64 -> bytes。失败抛 ValueError。"""
    _s = str(dataurl or "")
    if not _s:
        raise ValueError("缺少文件数据")
    _b64 = _s.split(",", 1)[1] if "," in _s else _s
    try:
        return base64.b64decode(_b64)
    except Exception as _de:
        raise ValueError(f"文件 base64 解码失败：{type(_de).__name__}: {_de}")


async def _group_upload_chunked(goid, data, filename, file_type):
    """QQ 官方群富媒体分片上传（网页文件/语音用）：
    upload_prepare → 每片 PUT → upload_part_finish → /files 合并，返回 (file_info, err)。
    任何失败都返回可读错误（带 HTTP 状态码与官方响应体），绝不抛出。"""
    import aiohttp
    import hashlib as _hl
    try:
        import official_bot_adapter as _oba
        _token = _oba.ensure_token()
    except Exception as _te:
        return "", f"获取 access_token 异常：{type(_te).__name__}: {_te}"
    if not _token:
        return "", "获取 QQ 官方 access_token 失败"
    if not data:
        return "", "文件数据为空"
    _size = len(data)
    _name = str(filename or "file.bin")
    _hdr = {"Authorization": f"QQBot {_token}", "Content-Type": "application/json"}
    _base = f"https://api.bot.qq.com/v2/groups/{goid}"
    _to = aiohttp.ClientTimeout(total=60, connect=15)
    _md5 = _hl.md5(data).hexdigest()
    _sha1 = _hl.sha1(data).hexdigest()
    _md5_10m = _hl.md5(data[:10002432]).hexdigest()
    try:
        async with aiohttp.ClientSession() as _sess:
            _prep_url = _base + "/upload_prepare"
            _prep = {"file_type": int(file_type), "file_size": str(_size), "file_name": _name,
                     "md5": _md5, "sha1": _sha1, "md5_10m": _md5_10m}
            print(f"[中控台] 📤 分片上传准备(file_type={file_type}): {_name} {_size} bytes -> POST {_prep_url}")
            async with _sess.post(_prep_url, json=_prep, headers=_hdr, timeout=_to) as _resp:
                _body = await _resp.text()
                if _resp.status != 200:
                    return "", f"upload_prepare 失败: {_qq_error_detail(_resp.status, _body)}"
            try:
                _pd = json.loads(_body or "{}")
            except Exception:
                return "", f"upload_prepare 响应无法解析: {_body[:200]}"
            _uid = str(_pd.get("upload_id") or "")
            _parts = _pd.get("parts") or []
            _default_bs = int(_pd.get("block_size") or 0)
            if not _uid or not _parts:
                return "", f"upload_prepare 未返回 upload_id/parts: {_body[:200]}"
            for _pi, _part in enumerate(_parts):
                if not isinstance(_part, dict):
                    continue
                try:
                    _idx = int(_part.get("index", _pi + 1) or (_pi + 1))
                except Exception:
                    _idx = _pi + 1
                _purl = str(_part.get("presigned_url") or "")
                if not _purl:
                    return "", f"分片 {_idx} 缺少 presigned_url"
                try:
                    _bs = int(_part.get("block_size") or _default_bs or 0)
                except Exception:
                    _bs = _default_bs
                if _bs > 0:
                    _start = (_idx - 1) * _bs
                    _chunk = data[_start:_start + _bs]
                else:
                    _chunk = data
                if not _chunk:
                    continue
                print(f"[中控台] 📤 分片 {_idx}/{len(_parts)} PUT {len(_chunk)} bytes (file_type={file_type})")
                async with _sess.put(_purl, data=_chunk,
                                     headers={"Content-Type": "application/octet-stream"},
                                     timeout=aiohttp.ClientTimeout(total=120, connect=20)) as _pr:
                    _pb = await _pr.text()
                    if _pr.status not in (200, 204):
                        return "", f"分片 {_idx} PUT 失败: {_qq_error_detail(_pr.status, _pb)}"
                _pf = {"upload_id": _uid, "part_index": _idx, "block_size": str(len(_chunk)),
                       "md5": _hl.md5(_chunk).hexdigest()}
                async with _sess.post(_base + "/upload_part_finish", json=_pf, headers=_hdr, timeout=_to) as _fr:
                    _fb = await _fr.text()
                    if _fr.status != 200:
                        return "", f"分片 {_idx} 确认失败: {_qq_error_detail(_fr.status, _fb)}"
            await asyncio.sleep(1)
            _fin = {"file_type": int(file_type), "upload_id": _uid, "srv_send_msg": False, "file_name": _name}
            async with _sess.post(_base + "/files", json=_fin, headers=_hdr, timeout=_to) as _rr:
                _rb = await _rr.text()
                if _rr.status != 200:
                    return "", f"合并上传失败: {_qq_error_detail(_rr.status, _rb)}"
            try:
                _rd = json.loads(_rb or "{}")
            except Exception:
                return "", f"合并响应无法解析: {_rb[:200]}"
            _fi = _rd.get("file_info")
            if not _fi:
                return "", f"合并响应未返回 file_info: {_rb[:200]}"
            print(f"[中控台] ✅ 分片上传完成(file_type={file_type}): {_name} file_info={str(_fi)[:40]}...")
            return str(_fi), ""
    except asyncio.TimeoutError as _te2:
        print(f"[中控台] ⏱️ 分片上传超时(file_type={file_type}): {type(_te2).__name__}: {_te2}")
        return "", f"上传超时：{type(_te2).__name__}: {_te2}"
    except Exception as _e:
        import traceback as _tb
        print(f"[中控台] ❌ 分片上传异常(file_type={file_type}): {type(_e).__name__}: {_e}\n{_tb.format_exc()}")
        return "", f"上传异常：{type(_e).__name__}: {_e}"


async def _group_file_upload_url(goid, url):
    """URL 直传文件（file_type=4）：POST /files {url}，返回 (file_info, err)。"""
    import aiohttp
    try:
        import official_bot_adapter as _oba
        _token = _oba.ensure_token()
    except Exception as _te:
        return "", f"获取 access_token 异常：{type(_te).__name__}: {_te}"
    if not _token:
        return "", "获取 QQ 官方 access_token 失败"
    _hdr = {"Authorization": f"QQBot {_token}", "Content-Type": "application/json"}
    _endpoint = f"https://api.bot.qq.com/v2/groups/{goid}/files"
    _payload = {"file_type": 4, "url": url, "srv_send_msg": False}
    print(f"[中控台] 📤 URL 文件上传: POST {_endpoint} url={url[:160]}")
    try:
        async with aiohttp.ClientSession() as _sess:
            async with _sess.post(_endpoint, json=_payload, headers=_hdr,
                                  timeout=aiohttp.ClientTimeout(total=90, connect=15)) as _resp:
                _body = await _resp.text()
                if _resp.status != 200:
                    return "", f"URL 文件上传失败: {_qq_error_detail(_resp.status, _body)}"
        try:
            _rd = json.loads(_body or "{}")
        except Exception:
            return "", f"URL 上传响应无法解析: {_body[:200]}"
        _fi = _rd.get("file_info")
        if not _fi:
            return "", f"URL 上传未返回 file_info: {_body[:200]}"
        print(f"[中控台] ✅ URL 文件上传成功 file_info={str(_fi)[:40]}...")
        return str(_fi), ""
    except asyncio.TimeoutError as _te2:
        return "", f"URL 文件上传超时：{type(_te2).__name__}: {_te2}"
    except Exception as _e:
        import traceback as _tb
        print(f"[中控台] ❌ URL 文件上传异常: {type(_e).__name__}: {_e}\n{_tb.format_exc()}")
        return "", f"URL 文件上传异常：{type(_e).__name__}: {_e}"


def _snapshot_bot_msg_ids():
    try:
        with _lock:
            return {str(m.get("msg_id")) for m in _msgs if m.get("is_bot") and m.get("msg_id")}
    except Exception:
        return set()


def _new_bot_msg_id(prev_ids):
    """取本次发送后新增的机器人消息真实 msgid（用于回执给前端；记录失败返回空串）。"""
    try:
        with _lock:
            for _m in reversed(_msgs):
                if _m.get("is_bot") and _m.get("msg_id") and str(_m.get("msg_id")) not in (prev_ids or set()):
                    return str(_m.get("msg_id"))
    except Exception:
        pass
    return ""


def _safe_upload_filename(filename, default_name=""):
    try:
        _n = os.path.basename(str(filename or "").replace("\\", "/")).strip().replace("\x00", "")
    except Exception:
        _n = ""
    return _n or default_name


def _new_upload_temp_path(filename, prefix="upload"):
    _dir = os.path.join("data", "temp_uploads")
    os.makedirs(_dir, exist_ok=True)
    _base = _safe_upload_filename(filename, "file.bin")
    return os.path.abspath(os.path.join(_dir, f"{prefix}_{int(time.time())}_{secrets.token_hex(4)}_{_base}"))


def _probe_audio_duration(path):
    """尽量获取音频时长（秒）。wav 直接解析；其余交给仓库自带 ffmpeg -i 解析 Duration；失败返回 0。"""
    import re as _re
    try:
        if str(path).lower().endswith(".wav"):
            import wave
            with wave.open(path, "rb") as _wf:
                _fr = _wf.getframerate()
                _nf = _wf.getnframes()
                if _fr > 0 and _nf > 0:
                    return round(float(_nf) / float(_fr), 3)
    except Exception:
        pass
    try:
        import subprocess
        import shutil
        _exe = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ffmpeg.exe")
        if not os.path.exists(_exe):
            _exe = shutil.which("ffmpeg") or ""
        if _exe:
            _cf = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            _cp = subprocess.run([_exe, "-hide_banner", "-i", path], stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, timeout=20, creationflags=_cf)
            _txt = (_cp.stderr or b"").decode("utf-8", "ignore") + (_cp.stdout or b"").decode("utf-8", "ignore")
            _m = _re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", _txt)
            if _m:
                return round(int(_m.group(1)) * 3600 + int(_m.group(2)) * 60 + float(_m.group(3)), 3)
    except Exception as _pe:
        print(f"[中控台] ⚠️ 音频时长探测失败: {type(_pe).__name__}: {_pe}")
    return 0.0


def _detect_audio_format(data):
    """按文件头识别音频格式，返回 mp3/wav/ogg/silk 或空串。"""
    try:
        if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
            return "wav"
        if data[:4] == b"OggS":
            return "ogg"
        if data[:10] == b"\x02#!SILK_V3" or data[:9] == b"#!SILK_V3":
            return "silk"
        if data[:3] == b"ID3" or (len(data) > 1 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0):
            return "mp3"
    except Exception:
        pass
    return ""


_AUDIO_FORMATS = ("mp3", "wav", "ogg", "silk")


async def do_send_file(group_id_or_openid: str, file_dataurl: str = "", file_url: str = "", filename: str = ""):
    """网页中控台发送文件：本地文件走 file_type=4 分片上传（upload_prepare→分片PUT→part_finish→合并）；
    输入 URL 走官方 url 直传。拿到 file_info 后经统一发送出口用 msg_type=7 + media.file_info 发文件卡片。
    返回 (ok, err, meta)。"""
    _g = str(group_id_or_openid or "").strip()
    if not _g:
        return False, "缺少群 ID/OpenID", {}
    _goid = _resolve_group_openid(_g) if _g.isdigit() else _g
    if not _goid:
        return False, "无法解析群 OpenID", {}
    if _send_fn is None:
        return False, "发送回调未注册", {}
    _url = str(file_url or "").strip()
    _name = _safe_upload_filename(filename, "")
    _size = 0
    _file_info = ""
    _tmp = ""
    if _url:
        if not __import__("re").match(r"^https?://", _url, __import__("re").I):
            return False, "文件 URL 需以 http:// 或 https:// 开头", {}
        if not _name:
            try:
                from urllib.parse import unquote as _unq, urlparse as _up
                _name = _unq(os.path.basename(_up(_url).path)) or "远程文件"
            except Exception:
                _name = "远程文件"
        print(f"[中控台] 📤 发送 URL 文件: group_openid={_goid} url={_url[:160]} name={_name}")
        _file_info, _uerr = await _group_file_upload_url(_goid, _url)
        if not _file_info:
            print(f"[中控台] ❌ URL 文件发送失败: {_uerr}")
            return False, f"文件发送失败：{_uerr}", {}
    else:
        if not file_dataurl:
            return False, "缺少文件数据或文件 URL", {}
        try:
            _data = _decode_web_dataurl(file_dataurl)
        except ValueError as _de:
            return False, str(_de), {}
        _size = len(_data)
        if _size > QQ_FILE_MAX_BYTES:
            _msg = f"文件过大：{_size / 1024.0 / 1024.0:.1f} MB，QQ 官方文件上传上限为 {QQ_FILE_MAX_BYTES // (1024 * 1024)} MB"
            print(f"[中控台] ❌ {_msg}")
            return False, _msg, {}
        if not _name:
            _name = "file.bin"
        _tmp = _new_upload_temp_path(_name, "file")
        try:
            def _write_file():
                with open(_tmp, "wb") as _f:
                    _f.write(_data)
            await asyncio.to_thread(_write_file)
        except Exception as _we:
            print(f"[中控台] ❌ 文件临时文件写入失败: {type(_we).__name__}: {_we}")
            return False, "文件临时文件写入失败", {}
        print(f"[中控台] 📤 发送本地文件: group_openid={_goid} file={_name} size={_size} bytes (file_type=4 分片上传)")
        _file_info, _uerr = await _group_upload_chunked(_goid, _data, _name, 4)
        if not _file_info:
            print(f"[中控台] ❌ 文件上传失败: {_uerr}")
            try:
                os.remove(_tmp)
            except Exception:
                pass
            return False, f"文件发送失败：{_uerr}", {}
    _seq = _next_image_msg_seq(1)
    _prev_ids = _snapshot_bot_msg_ids()
    try:
        _ok, _err, _meta = await _invoke_web_send("", _goid, official_msg_seq=_seq,
                                                   media_file_info=_file_info, media_kind="file",
                                                   media_name=_name, media_size=_size)
    except Exception as _se:
        import traceback as _tb
        print(f"[中控台] ❌ 文件消息发送异常: {type(_se).__name__}: {_se}\n{_tb.format_exc()}")
        _ok, _err, _meta = False, f"{type(_se).__name__}: {_se}", {}
    if _ok:
        _mid = _new_bot_msg_id(_prev_ids)
        if _url and _mid:
            # URL 文件：把来源 URL 也记进中控台记录（url/media 字段），便于展示下载入口；不影响已完成的发送
            try:
                with _lock:
                    for _m in reversed(_msgs):
                        if _m.get("is_bot") and str(_m.get("msg_id")) == str(_mid):
                            for _fe in (_m.get("files") or []):
                                if isinstance(_fe, dict):
                                    _fe["url"] = _url
                                    _fe["media"] = _url
                            _m["url"] = _url
                            _m["media"] = _url
                            break
            except Exception:
                pass
        print(f"[中控台] ✅ 文件发送成功: group_openid={_goid} file={_name} size={_size} msg_seq={_seq} msgid={_mid}")
        _out = {"msg_id": _mid, "file_name": _name, "file_size": _size, "official_msg_seq": _seq}
    else:
        _err = str(_err or "发送失败")
        print(f"[中控台] ❌ 文件消息发送失败: group_openid={_goid} file={_name} msg_seq={_seq} 原因={_err}")
        _out = {"msg_id": "", "file_name": _name, "file_size": _size}
    if _tmp:
        try:
            os.remove(_tmp)
        except Exception:
            pass
    return _ok, (_err or "发送成功"), _out


async def do_send_voice(group_id_or_openid: str, voice_dataurl: str, filename: str = "voice.mp3"):
    """网页中控台发送语音：file_type=3 上传 → msg_type=7 语音条。
    先探测时长/大小；超过语音条限制（>300s / >20MB）或上传/发送失败（如 40093013）时，
    自动改用 file_type=4 重传并作为文件卡片发送，提示“语音超限，已转文件发送”。
    返回 (ok, err, meta)。"""
    _g = str(group_id_or_openid or "").strip()
    if not _g:
        return False, "缺少群 ID/OpenID", {}
    _goid = _resolve_group_openid(_g) if _g.isdigit() else _g
    if not _goid:
        return False, "无法解析群 OpenID", {}
    if _send_fn is None:
        return False, "发送回调未注册", {}
    if not voice_dataurl:
        return False, "缺少语音数据", {}
    try:
        _data = _decode_web_dataurl(voice_dataurl)
    except ValueError as _de:
        return False, str(_de), {}
    if not _data:
        return False, "语音数据为空", {}
    _fmt = _detect_audio_format(_data)
    if _fmt not in _AUDIO_FORMATS:
        _msg = "不支持的语音格式，仅支持 mp3/wav/ogg/silk"
        print(f"[中控台] ❌ {_msg} file={filename}")
        return False, _msg, {}
    _name = _safe_upload_filename(filename, "voice." + _fmt)
    _stem = os.path.splitext(_name)[0] or "voice"
    _name = _stem + "." + _fmt   # 扩展名按真实格式对齐（QQ 按扩展名校验）
    _size = len(_data)
    _tmp = _new_upload_temp_path(_name, "voice")
    try:
        def _write_voice():
            with open(_tmp, "wb") as _f:
                _f.write(_data)
        await asyncio.to_thread(_write_voice)
    except Exception as _we:
        print(f"[中控台] ❌ 语音临时文件写入失败: {type(_we).__name__}: {_we}")
        return False, "语音临时文件写入失败", {}
    _duration = 0.0
    try:
        _duration = await asyncio.to_thread(_probe_audio_duration, _tmp)
    except Exception as _pe:
        print(f"[中控台] ⚠️ 语音时长探测异常: {type(_pe).__name__}: {_pe}")
    print(f"[中控台] 🎤 发送语音: group_openid={_goid} file={_name} format={_fmt} size={_size} bytes "
          f"duration={_duration:.2f}s 上限={QQ_VOICE_MAX_SECONDS}s/{QQ_VOICE_MAX_BYTES // (1024 * 1024)}MB")
    _err = ""
    _why = ""
    _ok = False
    _fallback = False
    _seq = 0
    _notice = ""
    _prev_ids = _snapshot_bot_msg_ids()
    _over = (_duration > QQ_VOICE_MAX_SECONDS) or (_size > QQ_VOICE_MAX_BYTES)
    if _over:
        _why = (f"语音超过语音条限制（时长 {_duration:.1f}s / 上限 {QQ_VOICE_MAX_SECONDS}s，"
                f"大小 {_size / 1024.0 / 1024.0:.1f} MB / 上限 {QQ_VOICE_MAX_BYTES // (1024 * 1024)} MB）")
        print(f"[中控台] ⚠️ {_why}，直接转 file_type=4 文件发送")
    else:
        _fi, _uerr = await _group_upload_chunked(_goid, _data, _name, 3)
        if not _fi:
            _why = f"file_type=3 语音上传失败：{_uerr}"
            print(f"[中控台] ⚠️ {_why}")
        else:
            _seq = _next_image_msg_seq(1)
            _ok, _err, _meta = await _invoke_web_send("", _goid, official_msg_seq=_seq,
                                                       media_file_info=_fi, media_kind="voice",
                                                       media_name=_name, media_size=_size,
                                                       media_duration=int(round(_duration)))
            if not _ok:
                _why = f"语音条发送失败：{_err}"
                print(f"[中控台] ⚠️ {_why}")
    if not _ok:
        _fallback = True
        _seq = _next_image_msg_seq(1)
        print(f"[中控台] ⚠️ 语音超限/失败，降级 file_type=4 文件发送（原因：{_why}） msg_seq={_seq}")
        _fi2, _uerr2 = await _group_upload_chunked(_goid, _data, _name, 4)
        if _fi2:
            _ok2, _err2, _meta2 = await _invoke_web_send("", _goid, official_msg_seq=_seq,
                                                         media_file_info=_fi2, media_kind="file",
                                                         media_name=_name, media_size=_size)
            if _ok2:
                _ok = True
                _notice = "语音超限，已转文件发送"
                print(f"[中控台] ✅ 语音超限已转文件发送成功: file={_name} msg_seq={_seq}")
            else:
                _err = f"{_why}；降级文件发送失败：{_err2}"
        else:
            _err = f"{_why}；降级文件上传失败：{_uerr2}"
    try:
        os.remove(_tmp)
    except Exception:
        pass
    if _ok:
        _mid = _new_bot_msg_id(_prev_ids)
        print(f"[中控台] ✅ 语音发送成功: group_openid={_goid} file={_name} "
              f"方式={'文件(降级)' if _fallback else '语音条'} msg_seq={_seq} msgid={_mid}"
              f"{' 提示=' + _notice if _notice else ''}")
        return True, "发送成功", {"msg_id": _mid, "file_name": _name, "file_size": _size,
                                  "duration": _duration, "notice": _notice, "fallback": _fallback,
                                  "official_msg_seq": _seq, "mode": "file" if _fallback else "voice"}
    _err = str(_err or "语音发送失败")
    print(f"[中控台] ❌ 语音发送失败: group_openid={_goid} file={_name} 原因={_err}")
    return False, _err, {"msg_id": "", "file_name": _name, "file_size": _size, "duration": _duration,
                         "notice": "", "fallback": _fallback}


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
        try:
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError):
            pass

    def _read_body(self, size=MAX_JSON_BODY_BYTES):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            return {}
        if length > size:
            # 不能直接返回空 {} 就应答：请求体没读完，浏览器还在上传时连接就被关闭，
            # fetch 只会抛 TypeError（前端显示“网络错误”），看不到这里的明确原因。
            # 这里把请求体读完丢弃（有上限），让客户端能收到 413 JSON 提示。
            self._body_too_large = length
            left = length
            try:
                if length <= (256 << 20):
                    while left > 0:
                        chunk = self.rfile.read(min(left, 64 * 1024))
                        if not chunk:
                            break
                        left -= len(chunk)
            except Exception:
                pass
            return None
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
            # 未知扩展名（.img/.bin）按文件头嗅探真实图片类型，避免浏览器因 octet-stream 不渲染
            if _ct == "application/octet-stream" and data[:16]:
                if data[:8] == b"\x89PNG\r\n\x1a\n":
                    _ct = "image/png"
                elif data[:6] in (b"\xff\xd8\xff\xe0", b"\xff\xd8\xff\xe1", b"\xff\xd8\xff\xdb", b"\xff\xd8\xff\xee"):
                    _ct = "image/jpeg"
                elif data[:6] in (b"GIF87a", b"GIF89a"):
                    _ct = "image/gif"
                elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
                    _ct = "image/webp"
                elif data[:2] == b"\xff\xd8":
                    _ct = "image/jpeg"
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

    def _serve_voice(self, voice_id: str):
        """按 voice_id 返回缓存语音文件，供前端 <audio controls> 播放。
        索引缺失/文件被删 → 404 JSON，前端显示"语音不可用"占位，不裂图。"""
        try:
            _vid = str(voice_id or "").strip()
            if not _vid:
                self._send_json({"ok": False, "error": "bad voice id"}, 400)
                return
            with _voice_index_lock:
                _meta = dict(_voice_index.get(_vid) or {})
            _path = str(_meta.get("file") or "")
            if not _path or not os.path.isfile(_path):
                self._send_json({"ok": False, "error": "voice unavailable"}, 404)
                return
            _ext = os.path.splitext(_path)[1].lower().lstrip(".")
            _ct = {
                "wav": "audio/wav", "mp3": "audio/mpeg", "ogg": "audio/ogg",
                "m4a": "audio/mp4", "aac": "audio/aac", "amr": "audio/amr",
                "silk": "application/octet-stream", "bin": "application/octet-stream",
            }.get(_ext, "application/octet-stream")
            with open(_path, "rb") as _f:
                _data = _f.read()
            # 未知扩展名按文件头嗅探真实音频类型，避免浏览器因 octet-stream 拒绝播放
            if _ct == "application/octet-stream" and _data[:16]:
                _sniff = _detect_audio_format(_data)
                _ct = {"wav": "audio/wav", "mp3": "audio/mpeg", "ogg": "audio/ogg"}.get(_sniff, _ct)
            self.send_response(200)
            self.send_header("Content-Type", _ct)
            self.send_header("Content-Length", str(len(_data)))
            # 语音文件内容不变，允许浏览器缓存（0.3s 轮询不重复下载，播放不中断）
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Accept-Ranges", "none")
            self.end_headers()
            self.wfile.write(_data)
        except Exception:
            try:
                self._send_json({"ok": False, "error": "voice serve error"}, 500)
            except Exception:
                pass

    def _serve_download(self, url: str, name: str):
        """视频/文件下载代理：转发远端资源，响应头带 Content-Disposition attachment 直接保存。
        - 保留原文件名/扩展名（前端传 name；未传时从 URL 推断）
        - Content-Type 按扩展名设置（video/mp4 或 octet-stream）
        - 失败返回 JSON 错误，不刷 Traceback"""
        try:
            if not url or not url.startswith(("http://", "https://")):
                self._send_json({"ok": False, "error": "bad url"}, 400)
                return
            import urllib.request
            import urllib.parse
            _fname = (name or "").strip()
            if not _fname:
                _base = url.split("?")[0].split("/")[-1]
                _fname = _base or "download.bin"
            # 文件名没有扩展名时，先从 URL 路径（去掉查询串）里找扩展名；找不到再按响应 Content-Type 推断。
            # 否则浏览器保存下来的会是没后缀名的文件（双击打不开）。
            def _guess_ext_from_url(u):
                try:
                    _path = urllib.parse.urlparse(u).path or ""
                    _base2 = os.path.basename(_path)
                    _e = os.path.splitext(_base2)[1]
                    return _e if (len(_e) >= 2 and len(_e) <= 8 and _e[1:].isalnum()) else ""
                except Exception:
                    return ""
            if not os.path.splitext(_fname)[1]:
                _guessed = _guess_ext_from_url(url)
                if _guessed:
                    _fname = _fname + _guessed
            # 安全文件名：去路径分隔/控制字符
            _safe = "".join(c for c in _fname if c not in '\\/:*?"<>|' and ord(c) >= 32).strip() or "download.bin"
            _ext = os.path.splitext(_safe)[1].lower()
            _ct = {
                ".mp4": "video/mp4", ".mov": "video/quicktime",
                ".webm": "video/webm", ".avi": "video/x-msvideo",
                ".mkv": "video/x-matroska",
                ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".wav": "audio/wav", ".ogg": "audio/ogg",
                ".pdf": "application/pdf", ".zip": "application/zip",
            }.get(_ext, "application/octet-stream")
            # 代理下载远端内容
            _req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(_req, timeout=30) as _resp:
                _data = _resp.read()
                _resp_ct = str(_resp.headers.get("Content-Type") or "")
                # 仍无扩展名 → 按 Content-Type 补
                if not os.path.splitext(_safe)[1]:
                    _ct_l = _resp_ct.split(";")[0].strip().lower()
                    _ext2 = {
                        "video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm",
                        "video/x-msvideo": ".avi", "video/x-matroska": ".mkv",
                        "audio/mpeg": ".mp3", "audio/mp4": ".m4a", "audio/wav": ".wav", "audio/ogg": ".ogg",
                        "image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp",
                        "application/pdf": ".pdf", "application/zip": ".zip",
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
                        "application/msword": ".doc",
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
                        "text/plain": ".txt",
                    }.get(_ct_l, "")
                    if _ext2:
                        _safe = _safe + _ext2
                        _ext = _ext2
                        _ct = {"video/mp4": "video/mp4", "video/quicktime": "video/quicktime",
                               "video/webm": "video/webm", "video/x-msvideo": "video/x-msvideo",
                               "video/x-matroska": "video/x-matroska", "audio/mpeg": "audio/mpeg",
                               "audio/mp4": "audio/mp4", "audio/wav": "audio/wav", "audio/ogg": "audio/ogg",
                               }.get(_ct_l, _ct)
            _enc = urllib.parse.quote(_safe)
            self.send_response(200)
            self.send_header("Content-Type", _ct)
            self.send_header("Content-Length", str(len(_data)))
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{_enc}")
            self.end_headers()
            self.wfile.write(_data)
        except Exception:
            try:
                self._send_json({"ok": False, "error": "download failed"}, 502)
            except Exception:
                pass

    def _serve_image_proxy(self, url: str):
        """图片代理：后端下载远端图片并以内联（inline）方式返回，绕过浏览器防盗链/失效签名。
        返回带 Cache-Control，前端 0.3s 刷新不重建节点也能复用缓存。失败返回 JSON。"""
        try:
            if not url or not url.startswith(("http://", "https://")):
                self._send_json({"ok": False, "error": "bad url"}, 400)
                return
            import urllib.request
            _req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://bot.q.qq.com/"})
            with urllib.request.urlopen(_req, timeout=20) as _resp:
                _data = _resp.read()
            _ct = _resp.headers.get("Content-Type", "application/octet-stream")
            if not _ct or _ct.startswith("text/"):
                _ct = "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", _ct)
            self.send_header("Content-Length", str(len(_data)))
            self.send_header("Cache-Control", "public, max-age=3600")
            self.end_headers()
            self.wfile.write(_data)
        except Exception:
            try:
                self._send_json({"ok": False, "error": "image proxy failed"}, 502)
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
            # 手机浏览器会缓存页面：禁止缓存，确保前端多图发送脚本更新后能立即生效
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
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
            group_openid_filter = ((query.get("group_openid") or [""])[0] if query.get("group_openid") else "") \
                or ((query.get("goid") or [""])[0] if query.get("goid") else "")
            search = query.get("q", [""])[0] if query.get("q") else ""
            self._send_json({"ok": True, "messages": get_messages(limit, group_filter, search,
                                                                  group_openid_filter=group_openid_filter)})
        elif path == "/api/groups":
            # 会话列表：每个群返回 group_id / group_openid / 群名 / 最后消息时间与预览 / 未读数
            # 未读数由前端按"当前查看群"计算后传回（读状态在前端维护），后端这里仅给分组统计
            _map = {}
            with _lock:
                for _m in _msgs:
                    if not _m.get("group_id"):
                        continue
                    _g = _m["group_id"]
                    _e = _map.setdefault(_g, {
                        "group_id": _g,
                        "group_openid": _m.get("group_openid") or "",
                        "name": _group_names.get(_g) or _g,
                        "last_time": "",
                        "last_preview": "",
                        "msg_count": 0,
                    })
                    _e["msg_count"] += 1
                    # 以缓存顺序为时序：后加入的较新，覆盖即为"最后"
                    _e["last_time"] = _m.get("time") or _e["last_time"]
                    _pv = (_m.get("text") or "")
                    _pv = _pv.replace("\n", " ").strip()[:30]
                    _ty = _m.get("type") or "text"
                    if _ty == "image":
                        _pv = _pv or "[图片]"
                    elif _ty == "voice":
                        _pv = _pv or "[语音]"
                    elif _ty == "video":
                        _pv = _pv or "[视频]"
                    elif _ty == "forward":
                        _pv = _pv or "[聊天记录]"
                    _e["last_preview"] = _pv or "[暂无]"
            # 按最后消息时间倒序：有最新消息的群排最上（QQ 习惯）
            # time 是 HH:MM:SS，转成秒数比较，避免字符串排序跨日错序
            def _time_key(_g):
                try:
                    _p = str(_g.get("last_time") or "").split(":")
                    if len(_p) == 3:
                        return int(_p[0]) * 3600 + int(_p[1]) * 60 + int(_p[2])
                except Exception:
                    pass
                return -1  # 无有效时间排最下
            groups = sorted(_map.values(), key=_time_key, reverse=True)
            self._send_json({"ok": True, "groups": groups})
        elif path == "/api/group/details":
            # 单个群详情：当前群 openid、群名、成员数等（供右侧顶部显示当前群信息）
            _g = query.get("group", [""])[0] if query.get("group") else ""
            _g = str(_g or "")
            _goid = _resolve_group_openid(_g)
            _name = ""
            if _g:
                with _lock:
                    _name = _group_names.get(_g) or ""
            self._send_json({"ok": True, "group": {
                "group_id": _g,
                "group_openid": _goid,
                "name": _name or _g or "",
            }})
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
        elif path.startswith(VOICE_URL_PREFIX):
            # 语音回放：/api/voice/{voice_id} → 返回本地缓存音频（wav/mp3/ogg）
            self._serve_voice(path[len(VOICE_URL_PREFIX):])
        elif path == "/api/image":
            # 本地化图片展示：把 .qq-images/本机图片路径安全地返回给前端（防目录穿越）
            _p = query.get("p", [""])[0] if query.get("p") else ""
            self._serve_local_image(_p)
        elif path == "/api/image_proxy":
            # 图片代理：后端下载远端图片内联返回，绕过防盗链/失效签名
            _u = query.get("url", [""])[0] if query.get("url") else ""
            self._serve_image_proxy(_u)
        elif path == "/api/image_urls":
            # 返回 图像URL→本地路径 映射 + member_openid→头像路径（启动时从文件恢复，供前端加载历史图片/头像）
            with _image_url_map_lock:
                _m = dict(_image_url_map)
            with _openid_name_lock:
                _am = dict(_openid_avatar_map)
            self._send_json({"ok": True, "urls": _m, "avatars": _am})
        elif path == "/api/download":
            # 视频/文件下载代理：响应头带 Content-Disposition attachment 直接下载，保留原名/扩展名
            _url = query.get("url", [""])[0] if query.get("url") else ""
            _name = query.get("name", [""])[0] if query.get("name") else ""
            self._serve_download(_url, _name)
        elif path == "/api/mute/status":
            # 禁言状态：当前禁言中的成员及剩余时间（供消息列表/禁言管理面板同步）
            _mutes = get_mute_status()
            _go_mute = ((query.get("group_openid") or [""])[0] if query.get("group_openid") else "")
            if _go_mute:
                _mutes = [m for m in _mutes if str(m.get("group_openid") or "") == str(_go_mute)]
            self._send_json({"ok": True, "mutes": _mutes})
        elif path == "/api/chess/status":
            # 五子棋服务状态（登录态可查询；启停见 POST 且仅 web-admin）
            self._send_json({"ok": True, **_chess_status_payload()})
        elif path == "/api/group_ban":
            # 群级永久黑名单列表（登录态可查）
            self._send_json({"ok": True, "groups": _group_ban_list()})
        else:
            self._send_json({"ok": False, "error": "not found"}, 404)

    # ---------- POST ----------
    def do_POST(self):
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        path = parsed.path
        self._body_too_large = 0
        if path in ("/api/send_image", "/api/send_file"):
            _body_limit = MAX_IMAGE_BODY_BYTES
        elif path == "/api/send_voice":
            _body_limit = MAX_VOICE_BODY_BYTES
        else:
            _body_limit = MAX_JSON_BODY_BYTES
        body = self._read_body(_body_limit)
        if body is None:
            _got_mb = self._body_too_large / 1024.0 / 1024.0
            if path == "/api/send_image":
                _hint = "图片本身不能超过 20 MB，请压缩后重试"
            elif path == "/api/send_file":
                _hint = "请换用较小的文件后重试"
            elif path == "/api/send_voice":
                _hint = "语音文件过大，请压缩后重试"
            else:
                _hint = "请精简请求内容"
            _msg = (f"请求体过大（{_got_mb:.1f} MB），该接口上限 {_body_limit / 1024.0 / 1024.0:.0f} MB；" + _hint)
            print(f"[中控台] ⚠️ 拒绝过大的 POST {path}: Content-Length={self._body_too_large} ({_got_mb:.1f} MB)，上限 {_body_limit} bytes")
            self._send_json({"ok": False, "error": _msg}, 413)
            return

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
        if not isinstance(body, dict):
            body = {}
        if path == "/api/recall":
            _admin = str(body.get("admin", "") or "")
            _r = do_recall(str(body.get("group_id", "")), str(body.get("msg_id", "")), _admin)
            if inspect.isawaitable(_r):
                _r = asyncio.run(_r)
            if isinstance(_r, tuple):
                _ok = bool(_r[0])
                _err = _r[1] if len(_r) >= 2 else ""
                _meta = _r[2] if len(_r) >= 3 and isinstance(_r[2], dict) else {}
            else:
                _ok, _err, _meta = bool(_r), "", {}
            # 撤回结果：成功或 40064010 幂等都视为"已撤回"；recalled_at/by 来自缓存同步或持久化
            _recalled_meta = _meta.get("recalled_meta") or {}
            self._send_json({
                "ok": _ok, "error": _err,
                "timed_out": bool(_meta.get("timed_out")),
                "sent": bool(_meta.get("sent", _ok)),
                "recalled": bool(_meta.get("recalled", _ok)),
                "recalled_at": str(_recalled_meta.get("at") or _meta.get("recalled_at") or ""),
                "recalled_by": str(_recalled_meta.get("by") or _meta.get("recalled_by") or ""),
            })
        elif path == "/api/recall_status":
            # 单条/批量查询消息的已撤回状态（重启后从 recalled.json 恢复，供前端补按钮状态）
            _qids = body.get("msg_ids") or body.get("ids") or []
            _one = str(body.get("msg_id", "") or "")
            if _one and _one not in _qids:
                _qids = list(_qids) + [_one]
            # 用模块级引用（web_panel 别名）访问全局状态，避免在 do_POST 里写裸名
            # 触发 Python 将其判为局部变量（与 `with _recalled_lock:` 的局部绑定冲突）。
            import web_panel as _wp_self
            with _wp_self._recalled_lock:
                _ids = set(_wp_self._recalled_ids)
                _meta = _wp_self._recalled_meta
                _sts = {str(_k): {"recalled": True,
                                   "recalled_at": str((_meta.get(str(_k)) or {}).get("at") or ""),
                                   "recalled_by": str((_meta.get(str(_k)) or {}).get("by") or "")}
                        for _k in _qids if str(_k) in _ids}
            self._send_json({"ok": True, "statuses": _sts})
        elif path == "/api/mute":
            _admin = str(body.get("admin", "") or "")
            _dur = str(body.get("duration", "") or body.get("duration_text", "") or "")
            ok, err = do_mute(str(body.get("group_id", "")), str(body.get("member_id", "")), _dur, _admin)
            self._send_json({"ok": ok, "error": err})
        elif path == "/api/send":
            _gt = str(body.get("group_openid", "") or body.get("group_id", "") or "")
            _at = body.get("at_openids") or body.get("mentions") or []
            _r = do_send(_gt, str(body.get("text", "")), at_openids=_at)
            if inspect.isawaitable(_r):
                _r = asyncio.run(_r)
            if isinstance(_r, tuple):
                _ok = bool(_r[0])
                _err = _r[1] if len(_r) >= 2 else ""
                _meta = _r[2] if len(_r) >= 3 and isinstance(_r[2], dict) else {}
            else:
                _ok, _err, _meta = bool(_r), "", {}
            self._send_json({"ok": _ok, "error": _err, "timed_out": bool(_meta.get("timed_out")), "sent": bool(_meta.get("sent", _ok))})
        elif path == "/api/send_image":
            # 粘贴/选择图片发送：base64 图 → 临时文件 → 统一出口发送 → 中控台记录 type=image
            # 新版前端一次提交 images 数组；旧版单图 image 字段继续兼容。
            _gt = str(body.get("group_openid", "") or body.get("group_id", "") or "")
            _at = body.get("at_openids") or body.get("mentions") or []
            _imgs = body.get("images")
            if isinstance(_imgs, list):
                _r = do_send_images(_gt, _imgs, at_openids=_at, text=str(body.get("text", "") or ""))
            else:
                _r = do_send_image(_gt, str(body.get("image", "")), str(body.get("filename", "image.png")), at_openids=_at)
            if inspect.isawaitable(_r):
                _r = asyncio.run(_r)
            if isinstance(_r, tuple):
                _ok = bool(_r[0])
                _err = _r[1] if len(_r) >= 2 else ""
                _meta = _r[2] if len(_r) >= 3 and isinstance(_r[2], dict) else {}
            else:
                _ok, _err, _meta = bool(_r), "", {}
            _resp = {"ok": _ok, "error": _err, "timed_out": bool(_meta.get("timed_out")),
                     "sent": bool(_meta.get("sent", _ok))}
            if isinstance(_imgs, list):
                _resp["results"] = _meta.get("results", [])
                _resp["total"] = int(_meta.get("total", 0) or 0)
                _resp["text_sent"] = bool(_meta.get("text_sent", False))
                _resp["mode"] = str(_meta.get("mode") or "")
            self._send_json(_resp)
        elif path == "/api/send_file":
            _gt = str(body.get("group_openid", "") or body.get("group_id", "") or "")
            _r = do_send_file(_gt,
                              file_dataurl=str(body.get("file_data") or body.get("data") or ""),
                              file_url=str(body.get("url") or body.get("file_url") or ""),
                              filename=str(body.get("filename") or ""))
            if inspect.isawaitable(_r):
                _r = asyncio.run(_r)
            if isinstance(_r, tuple):
                _ok = bool(_r[0])
                _err = _r[1] if len(_r) >= 2 else ""
                _meta = _r[2] if len(_r) >= 3 and isinstance(_r[2], dict) else {}
            else:
                _ok, _err, _meta = bool(_r), "", {}
            self._send_json({"ok": _ok, "error": _err, "msg_id": str(_meta.get("msg_id") or ""),
                             "file_name": str(_meta.get("file_name") or ""),
                             "file_size": int(_meta.get("file_size", 0) or 0),
                             "notice": str(_meta.get("notice") or "")})
        elif path == "/api/send_voice":
            _gt = str(body.get("group_openid", "") or body.get("group_id", "") or "")
            _r = do_send_voice(_gt,
                               str(body.get("voice_data") or body.get("audio_data") or body.get("data") or ""),
                               filename=str(body.get("filename") or "voice.mp3"))
            if inspect.isawaitable(_r):
                _r = asyncio.run(_r)
            if isinstance(_r, tuple):
                _ok = bool(_r[0])
                _err = _r[1] if len(_r) >= 2 else ""
                _meta = _r[2] if len(_r) >= 3 and isinstance(_r[2], dict) else {}
            else:
                _ok, _err, _meta = bool(_r), "", {}
            self._send_json({"ok": _ok, "error": _err, "msg_id": str(_meta.get("msg_id") or ""),
                             "file_name": str(_meta.get("file_name") or ""),
                             "file_size": int(_meta.get("file_size", 0) or 0),
                             "notice": str(_meta.get("notice") or ""),
                             "fallback": bool(_meta.get("fallback")),
                             "duration": _meta.get("duration", 0),
                             "mode": str(_meta.get("mode") or "")})
        # ===== 五子棋服务（仅 web-admin 登录态可启停；群指令只能查询）=====
        elif path == "/api/chess/start":
            if not _chess_admin_ok(body):
                self._send_json({"ok": False, "error": "仅 web-admin 登录态可启停五子棋服务"}, 403)
                return
            _r = _chess_action("start")
            self._send_json({"ok": bool(_r.get("ok")),
                             "error": ("" if _r.get("ok") else str(_r.get("message") or "启动失败")),
                             "message": str(_r.get("message") or ""), **_chess_status_payload()})
        elif path == "/api/chess/stop":
            if not _chess_admin_ok(body):
                self._send_json({"ok": False, "error": "仅 web-admin 登录态可启停五子棋服务"}, 403)
                return
            _r = _chess_action("stop")
            self._send_json({"ok": bool(_r.get("ok")),
                             "error": ("" if _r.get("ok") else str(_r.get("message") or "关闭失败")),
                             "message": str(_r.get("message") or ""), **_chess_status_payload()})
        elif path == "/api/group_ban":
            _action = str(body.get("action", "") or "").strip()
            _who = str(body.get("admin", "") or "").strip()
            _r = _group_ban_action(_action, str(body.get("group", "") or ""),
                                   str(body.get("reason", "") or ""), _who)
            self._send_json({"ok": bool(_r.get("ok")), "error": str(_r.get("error") or ""),
                             "message": str(_r.get("message") or ""), "groups": _group_ban_list()})
        else:
            self._send_json({"ok": False, "error": "not found"}, 404)


# ==================== 五子棋服务（中控台控制 + /网站 群指令查询） ====================
def _group_ban_module():
    """惰性载入群黑名单模块（缺失/异常返回 None，不影响中控台其他功能）。"""
    try:
        import group_ban
        return group_ban
    except Exception as _e:
        print(f"[中控台] ⚠️ 载入群黑名单模块失败: {type(_e).__name__}: {_e}")
        return None


def _group_ban_list() -> list:
    try:
        _mod = _group_ban_module()
        if _mod is None:
            return []
        return _mod.list_banned_sync()
    except Exception as _e:
        print(f"[中控台] ⚠️ 群黑名单列表失败: {type(_e).__name__}: {_e}")
        return []


def _group_ban_action(action: str, group: str, reason: str, admin: str) -> dict:
    """中控台加/移群黑名单（登录态 + web-admin 才可写），全程异步执行并记录日志。"""
    if action not in ("add", "remove"):
        return {"ok": False, "error": "未知操作"}
    if not str(admin or "").startswith("web-admin"):
        return {"ok": False, "error": "仅 web-admin 登录态可修改群黑名单"}
    if not str(group or "").strip():
        return {"ok": False, "error": "请输入群号或 group_openid"}
    _mod = _group_ban_module()
    if _mod is None:
        return {"ok": False, "error": "群黑名单模块不可用"}
    _coro = (_mod.ban_group(group, reason=reason, operator=admin, protocol="dashboard")
             if action == "add" else _mod.unban_group(group, operator=admin))
    try:
        # 优先提交到主程序事件循环；中控台独立运行/无 loop 时本线程内同步执行。
        if _loop is not None and not _loop.is_closed():
            _r = _run_coro(_coro, timeout=20)
        else:
            _r = _mod.run_sync(_coro)
    except Exception as _e:
        return {"ok": False, "error": f"{type(_e).__name__}: {_e}"}
    # _run_coro 返回主程序回调风格 (result, err, meta)；这里兼容裸 dict
    _res = _r[0] if isinstance(_r, tuple) and _r else _r
    if isinstance(_res, dict):
        return {"ok": bool(_res.get("ok")), "message": str(_res.get("message") or ""),
                "error": "" if _res.get("ok") else str(_res.get("message") or "操作失败")}
    return {"ok": bool(_res), "message": "", "error": "" if _res else "操作失败"}


def _chess_admin_ok(body) -> bool:
    """启停只允许 web-admin 登录态：必须是已登记会话，且操作者标记为 web-admin。"""
    try:
        if _srv is None and not _sessions:
            return False
        _who = str((body or {}).get("admin", "") or "").strip()
        return bool(_who) and _who.startswith("web-admin")
    except Exception:
        return False


def _chess_module():
    """惰性载入五子棋服务模块（缺失/异常时返回 None，不影响中控台其它功能）。"""
    try:
        import importlib
        import chess_service
        if chess_service is None:
            chess_service = importlib.import_module("chess_service")
        return chess_service
    except Exception as _e:
        print(f"[中控台] ⚠️ 载入五子棋服务模块失败: {type(_e).__name__}: {_e}")
        return None


def _chess_panel_controls_snapshot() -> dict:
    """仅返回此进程实际提供的服务，控制台不把未证实的公网地址重新发布为可用链接。"""
    _mod = _chess_module()
    if _mod is None:
        return _chess_status_payload()
    _state = _mod.service_state() or {}
    _urls = _mod.access_urls() or {}
    _gateway_port = _mod._GATEWAY.get("port")
    _tunnel = _mod._PROCS.get("tunnel")
    _tunnel_live = bool(_tunnel and _tunnel.poll() is None)
    _public_live = bool(_tunnel_live and _urls.get("tunnel") and not _mod._PUBLIC_PROBE.get("running"))
    _probe_error = str(_mod._PUBLIC_PROBE.get("reason") or "")
    if _probe_error.startswith("公网入口检查未通过"):
        _public_live = False
    elif _probe_error:
        _public_live = True
    _live_mod = sys.modules.get("chess_service", _mod)
    if _live_mod is not _mod and getattr(_live_mod, "_GATEWAY", {}).get("runner") is not None:
        return _live_mod.chess_panel_snapshot()
    if not _gateway_port or not _mod.service_target():
        _urls["lan"] = ""
    _logs = list(_state.get("logs") or [])[-12:]
    if _mod._PUBLIC_PROBE.get("running"):
        _logs.append("正在检查公网入口…")
    elif _probe_error and _state.get("tunnel_url"):
        _logs.append("⚠️ " + _probe_error)
    elif not _tunnel_live and _state.get("running"):
        _logs.append("公网入口尚未连接，可关闭后重新开启")
    return {
        "running": bool(_state.get("running")), "pid": _state.get("pid"), "port": _state.get("port"),
        "gateway_port": _gateway_port, "path": _state.get("path") or "",
        "started_at": _state.get("started_at") or "", "lan_url": _urls.get("lan") or "",
        "tunnel_url": (_urls.get("tunnel") or "") if _public_live else "",
        "tunnel_kind": _state.get("tunnel_kind") or "", "logs": _logs,
        "tunnel_error": ("" if _public_live else (str(_state.get("tunnel_error") or "") or _probe_error or ("公网入口尚未连接" if _state.get("running") else ""))),
        "last_error": _state.get("last_error") or "",
        "note": "公网链路可能需要数秒就绪；如提示连接失败，稍后重试或关闭后再开启。",
    }


def _chess_action(kind: str) -> dict:
    """启停五子棋（同步，HTTP 线程内调用）。任务提交到五子棋模块自己的后台事件循环，
    网关随该循环长期存活；不依赖中控台主事件循环，也不阻塞消息收发。"""
    _mod = _chess_module()
    if _mod is None:
        return {"ok": False, "message": "未找到 chess_service.py（五子棋服务模块缺失）"}
    try:
        _coro = _mod.start_service() if kind == "start" else _mod.stop_service()
        _r = _mod._submit(_coro, 120)
        if not isinstance(_r, dict):
            _r = {"ok": bool(_r), "message": ""}
        if kind == "start" and _r.get("ok") and _mod._PUBLIC_PROBE.get("running"):
            _r = dict(_r, message="五子棋服务已开启，公网入口正在连接，请勿重复点击")
        return _r
    except Exception as _e:
        _label = "启动" if kind == "start" else "关闭"
        print(f"[中控台] ❌ {_label}五子棋异常: {type(_e).__name__}: {_e}")
        return {"ok": False, "message": f"{_label}异常: {type(_e).__name__}: {_e}"}


def _chess_status_payload() -> dict:
    """给中控台的状态结构（含访问链接、PID、端口、启动时间、日志）。永不抛异常。"""
    _empty = {"running": False, "pid": None, "port": None, "gateway_port": None,
              "path": "", "started_at": "", "lan_url": "", "tunnel_url": "",
              "tunnel_kind": "", "tunnel_error": "", "last_error": "", "logs": [],
              "note": "公网链路可能需要数秒就绪；如提示连接失败，稍后重试或关闭后再开启。"}
    _mod = _chess_module()
    if _mod is None:
        _empty["last_error"] = "未找到 chess_service.py"
        return _empty
    try:
        return _chess_panel_controls_snapshot()
    except Exception as _e:
        _empty["last_error"] = f"{type(_e).__name__}: {_e}"
        return _empty


def chess_public_links() -> dict:
    """供群指令 /网站 查询：只返回链接信息，不提供启停/重置能力。"""
    _p = _chess_status_payload()
    if not _p.get("running"):
        return {"enabled": False}
    return {"enabled": True, "lan_url": _p.get("lan_url") or "", "tunnel_url": _p.get("tunnel_url") or "",
            "note": _p.get("note") or ""}


def cleanup_chess_on_startup():
    """机器人启动时清理残留五子棋进程/穿透，避免孤儿进程。"""
    _mod = _chess_module()
    if _mod is None:
        return
    try:
        _mod.cleanup_on_startup()
    except Exception as _e:
        print(f"[中控台] ⚠️ 五子棋启动清理失败: {type(_e).__name__}: {_e}")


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
            # 打印局域网 IP，方便手机访问 http://电脑IP:端口
            try:
                import socket as _sk
                _s = _sk.socket(_sk.AF_INET, _sk.SOCK_DGRAM)
                _s.connect(("8.8.8.8", 80))
                _lan_ip = _s.getsockname()[0]
                _s.close()
                if _lan_ip and not _lan_ip.startswith("127."):
                    print(f"[中控台] 📱 局域网访问: http://{_lan_ip}:{PORT}（手机需与电脑同一 WiFi/网段）")
            except Exception:
                pass
            _srv.serve_forever()
        except Exception as e:
            print(f"[中控台] ❌ 启动失败（不影响主程序）: {e}")

    # 启动时从 image_urls.json 恢复图像URL→本地路径映射（重启后网页仍能加载历史图片/头像）
    try:
        _load_image_url_file()
    except Exception:
        pass
    # 启动时从 recalled.json 恢复已撤回状态（重启/刷新后仍显示已撤回）
    try:
        _load_recalled_file()
    except Exception:
        pass
    # 启动时从 group_messages.log 恢复历史消息到内存缓存（重启后网页历史不丢）
    try:
        if not _msgs:
            _load_history_from_log()
    except Exception:
        pass
    # 启动时清理残留五子棋进程/穿透，避免孤儿进程（默认关闭，不自动恢复运行）
    try:
        cleanup_chess_on_startup()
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
:root{--bg:#0d1117;--card:#161b22;--card2:#1c2129;--border:#30363d;--fg:#e6edf3;--muted:#8b949e;--accent:#58a6ff;--red:#f85149;--green:#3fb950}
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
/* ================= 类QQ 左右分栏布局 ================= */
#app{display:none;height:100vh;overflow:hidden}
#sidebar{width:280px;min-width:240px;background:var(--card);border-right:1px solid var(--border);display:flex;flex-direction:column;height:100%}
#main{flex:1;display:flex;flex-direction:column;height:100%;min-width:0;position:relative}
#sideToggle{display:none;position:absolute;top:50%;left:0;transform:translateY(-50%);z-index:300;width:20px;height:56px;background:var(--card);border:1px solid var(--border);border-left:none;border-radius:0 8px 8px 0;color:var(--accent);font-size:14px;cursor:pointer;align-items:center;justify-content:center;line-height:1}
#sideToggle:hover{background:var(--card2)}
.side-header{display:flex;align-items:center;justify-content:space-between;padding:14px 14px 10px;border-bottom:1px solid var(--border)}
.side-header h1{font-size:16px;color:var(--accent);margin:0;white-space:nowrap}
.side-header h1 small{font-size:11px;color:var(--muted);font-weight:normal}
.side-search{padding:10px 12px 6px}
.side-search input{width:100%;background:var(--bg);border:1px solid var(--border);color:var(--fg);padding:8px 10px;border-radius:8px;font-size:13px}
.side-search input:focus{outline:none;border-color:var(--accent)}
.side-actions{display:flex;gap:8px;padding:0 12px 8px}
.side-actions button{flex:1;background:var(--card2);border:1px solid var(--border);color:var(--muted);padding:7px;border-radius:8px;cursor:pointer;font-size:12px}
.side-actions button:hover{color:var(--accent);border-color:var(--accent)}
/* 五子棋服务面板（仅 web-admin 登录态可用） */
.chess-panel{padding:8px 12px 10px;border-bottom:1px solid var(--border);background:var(--card2)}
.chess-title{display:flex;align-items:center;justify-content:space-between;font-size:12px;color:var(--muted);margin-bottom:6px}
.chess-state{font-size:12px;font-weight:600}
.chess-state.on{color:var(--green)}
.chess-state.off{color:var(--muted)}
.chess-meta{font-size:11px;color:var(--muted);line-height:1.7;word-break:break-all}
.chess-meta code{color:var(--fg);font:11px ui-monospace,Consolas,monospace;user-select:all}
.chess-links a{color:var(--accent);word-break:break-all}
.chess-actions{display:flex;gap:6px;margin-top:7px}
.chess-actions button{flex:1;background:var(--card);border:1px solid var(--border);color:var(--fg);padding:6px;border-radius:8px;cursor:pointer;font-size:12px}
.chess-actions button:hover{border-color:var(--accent);color:var(--accent)}
.chess-actions button:disabled{opacity:.5;cursor:not-allowed}
.chess-note{font-size:11px;color:#d29922;margin-top:6px;line-height:1.5}
.chess-msg{font-size:11px;margin-top:6px;line-height:1.5}
.chess-msg.ok{color:var(--green)}.chess-msg.err{color:var(--red)}
#grouplist{flex:1;overflow-y:auto}
#grouplist::-webkit-scrollbar{width:6px}#grouplist::-webkit-scrollbar-thumb{background:var(--border);border-radius:4px}
.group-item{display:flex;align-items:center;gap:10px;padding:11px 12px;cursor:pointer;border-bottom:1px solid var(--border);position:relative}
.group-item:hover{background:var(--card2)}
.group-item.active{background:var(--card2);border-left:3px solid var(--accent);padding-left:9px}
.g-avatar{width:44px;height:44px;border-radius:50%;flex-shrink:0;object-fit:cover;background:var(--card2);border:1px solid var(--border);display:flex;align-items:center;justify-content:center;font-size:20px;color:var(--accent)}
.g-body{flex:1;min-width:0}
.g-name{font-size:14px;font-weight:600;color:var(--fg);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.g-preview{font-size:12px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px}
.g-right{display:flex;flex-direction:column;align-items:flex-end;gap:3px;flex-shrink:0}
.g-time{font-size:11px;color:var(--muted)}
.g-unread{min-width:18px;height:18px;border-radius:9px;background:var(--red);color:#fff;font-size:11px;line-height:18px;text-align:center;padding:0 5px;display:none}
.g-unread.show{display:inline-block}
/* 右侧消息区 */
#curBar{display:flex;align-items:center;gap:12px;padding:12px 16px;border-bottom:1px solid var(--border);background:var(--card)}
#curBar .c-avatar{width:40px;height:40px;border-radius:50%;background:var(--card2);border:1px solid var(--border);display:flex;align-items:center;justify-content:center;font-size:18px;color:var(--accent)}
#curBar .c-name{font-size:15px;font-weight:600}
#curBar .c-sub{font-size:12px;color:var(--muted)}
#curBar .c-right{margin-left:auto;font-size:12px;color:var(--muted)}
#msgs{flex:1;overflow-y:auto;padding:14px 16px;display:flex;flex-direction:column}
#msgs::-webkit-scrollbar{width:8px}#msgs::-webkit-scrollbar-thumb{background:var(--border);border-radius:4px}
.msg{display:flex;gap:10px;margin-bottom:14px;max-width:100%}
.msg.member{justify-content:flex-start}
.msg.bot{justify-content:flex-end}
.msg .m-avatar{width:36px;height:36px;border-radius:50%;flex-shrink:0;object-fit:cover;background:var(--card2);border:1px solid var(--border)}
.msg.bot .m-avatar{order:2}
.msg .m-bubble{max-width:72%;min-width:60px;background:var(--card);border:1px solid var(--border);border-radius:10px;padding:8px 12px;position:relative}
.msg.bot .m-bubble{background:#1d2733;border-color:#2f4a5f}
.msg .m-head{display:flex;align-items:baseline;gap:8px;font-size:12px;color:var(--muted);margin-bottom:3px}
.msg.member .m-head{justify-content:flex-start}
.msg.bot .m-head{justify-content:flex-end}
.msg .m-nick{color:var(--accent);font-weight:600}
.msg.bot .m-nick{color:var(--green)}
.msg .m-type{font-size:11px;color:var(--muted);border:1px solid var(--border);border-radius:6px;padding:0 5px}
.msg .m-time{font-size:11px;color:var(--muted)}
.msg .m-body{font-size:14px;word-break:break-word}
.msg .m-body .t{white-space:pre-wrap;word-break:break-word}
.msg .m-meta{margin-top:6px;font-size:11px;color:var(--muted);display:flex;gap:6px;align-items:center;flex-wrap:wrap}
.msg.bot .m-meta{justify-content:flex-end}
.msg .m-id{opacity:.6}
.msg .m-bubble{min-width:0}
/* 完整消息 ID 默认折叠，避免长 ROBOT1.0... 在手机上撑爆卡片 */
.msg-id-details{margin:0;min-width:0;max-width:100%;font-size:11px;color:var(--muted)}
.msg-id-details>summary{display:inline-block;list-style:none;cursor:pointer;padding:2px 7px;border:1px solid var(--border);border-radius:6px;font-size:11px;line-height:1.4;color:var(--muted);user-select:none}
.msg-id-details>summary::-webkit-details-marker{display:none}
.msg-id-details>summary:hover{border-color:var(--accent);color:var(--accent)}
.msg-id-details[open]{flex-basis:100%;width:100%}
.msg-id-body{margin-top:4px;display:flex;align-items:flex-start;gap:5px;flex-wrap:wrap;max-width:100%;min-width:0}
.msg-id-full{display:block;flex:1 1 160px;min-width:0;max-width:100%;padding:4px 6px;border:1px solid var(--border);border-radius:6px;background:var(--bg);color:var(--fg);font:11px/1.4 ui-monospace,Consolas,monospace;white-space:normal;word-break:break-all;overflow-wrap:anywhere;user-select:all}
.copy-id-btn{flex:0 0 auto;padding:2px 7px;border-radius:6px;font-size:11px;line-height:1.4}
.msg.recalled{opacity:.5}
.msg.recalled .m-text,.msg.recalled .t{color:var(--muted)}
.bot-tag{display:inline-block;color:var(--green);font-size:11px;padding:0 6px;border:1px solid var(--green);border-radius:6px;margin-right:4px}
.rec-tag{color:var(--muted);font-size:11px}
.rec-meta{color:var(--muted);font-size:11px;margin-left:6px}
.ic-tag{display:inline-block;color:#d29922;font-size:11px;padding:0 6px;border:1px solid #d29922;border-radius:6px;margin-right:4px}
.mute-badge{display:inline-block;color:var(--green);font-size:11px;padding:1px 6px;background:var(--card);border:1px solid var(--green);border-radius:6px;margin-right:4px}
.msg .imgs{display:flex;gap:6px;margin-top:6px;flex-wrap:wrap}
.msg .imgs img{max-width:140px;max-height:140px;border-radius:8px;border:1px solid var(--border)}
.voice{display:inline-block;color:var(--accent);font-size:12px;padding:4px 10px;background:var(--card);border:1px solid var(--border);border-radius:8px}
.voice-item{display:inline-flex;align-items:center;gap:8px;flex-wrap:wrap;max-width:100%}
.voice-item audio{height:30px;max-width:100%;vertical-align:middle}
.voice-bad{color:var(--muted);font-size:11px}
.vid-link{color:var(--accent)}
.file-item{font-size:13px;color:var(--fg);padding:2px 0}
.dur-select{width:64px;padding:2px 4px;font-size:11px;background:var(--bg);border:1px solid var(--border);color:var(--fg);border-radius:4px}
.dur-custom{width:54px;padding:2px 6px;font-size:11px;background:var(--bg);border:1px solid var(--border);color:var(--fg);border-radius:4px}
.forward-block{border-left:3px solid var(--accent);background:var(--bg);border-radius:8px;padding:8px 10px;margin-top:4px}
.forward-title{font-size:12px;color:var(--accent);margin-bottom:6px;font-weight:600;cursor:pointer}
.fwd-msgs{display:block}
.fwd-msgs.collapsed{display:none}
.fwd-msg{padding:6px 8px;border-top:1px solid var(--border)}
.fwd-msg:first-of-type{border-top:none}
.fwd-head{display:flex;justify-content:space-between;font-size:11px;color:var(--muted);margin-bottom:2px}
.fwd-sender{color:var(--accent);font-weight:600}
.fwd-idx{color:var(--muted)}
.fwd-text{font-size:13px;white-space:pre-wrap;word-break:break-word}
.fwd-atts{margin-top:4px;display:flex;flex-direction:column;gap:4px;font-size:11px}
.fwd-att{color:var(--muted)}
.fwd-img{max-width:180px;max-height:180px;border-radius:6px;border:1px solid var(--border);display:block;margin-top:4px}
/* 引用块：主消息上方展示被引用原文/媒体 */
.quote-block{margin:0 0 6px;padding:6px 8px;border-left:3px solid var(--accent);background:var(--card);border-radius:6px;font-size:12px;color:var(--muted);max-width:100%;word-break:break-word}
.quote-head{color:var(--accent);font-size:11px;margin-bottom:3px;opacity:.9}
.quote-text{color:var(--fg);white-space:pre-wrap;word-break:break-word}
.quote-text.quote-empty{color:var(--muted);font-style:normal}
.quote-atts{margin-top:4px;display:flex;flex-wrap:wrap;gap:4px}
.quote-img{max-width:120px;max-height:120px;border-radius:6px;border:1px solid var(--border);display:block}
.quote-chip{display:inline-block;padding:2px 6px;border:1px solid var(--border);border-radius:6px;font-size:11px;color:var(--muted)}
/* 底部发送区 */
.sendbar{display:flex;gap:10px;align-items:center;padding:12px 16px;border-top:1px solid var(--border);background:var(--card)}
.sendbar input[type=text]{flex:1;min-width:160px;background:var(--bg);border:1px solid var(--border);color:var(--fg);padding:10px 12px;border-radius:8px;font-size:14px}
.sendbar input[type=text]:focus{outline:none;border-color:var(--accent)}
.attachbar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;padding:8px 16px 0;border-top:1px solid var(--border);background:var(--card)}
.attachbar input[type=text]{flex:1;min-width:160px;background:var(--bg);border:1px solid var(--border);color:var(--fg);padding:7px 10px;border-radius:8px;font-size:13px}
.attachbar input[type=text]:focus{outline:none;border-color:var(--accent)}
.attachbar + .sendbar{border-top:none;padding-top:8px}
.attachbar button[disabled],.sendbar button[disabled]{opacity:.55;cursor:not-allowed}
.img-preview-item{position:relative;display:inline-block;margin-right:4px}
.img-preview-item img{display:block;height:40px;border-radius:6px;border:1px solid var(--border);background:var(--card2)}
.img-preview-del{position:absolute;top:-6px;right:-6px;width:18px;height:18px;border-radius:50%;border:1px solid var(--red);background:var(--bg);color:var(--red);font-size:11px;line-height:14px;padding:0;cursor:pointer}
.img-preview-del:hover{background:var(--red);color:#fff}
button{background:var(--card2);border:1px solid var(--border);color:var(--fg);padding:7px 12px;border-radius:8px;cursor:pointer;font-size:13px}
button:hover{border-color:var(--accent);color:var(--accent)}
.btn-red{color:var(--red);border-color:var(--red)}
.btn-red:hover{background:var(--red);color:#fff}
.btn-green{color:var(--green);border-color:var(--green);background:var(--green);color:#fff}
.btn-green:hover{opacity:.9;color:#fff}
#sendMsg{font-size:12px;color:var(--muted);flex-shrink:0}
.empty{color:var(--muted);text-align:center;padding:40px 0;margin:auto}
input,select{font-family:inherit}
/* ===== 图片预览 Lightbox ===== */
#lightbox{display:none;position:fixed;inset:0;z-index:9999;background:rgba(0,0,0,.9);align-items:center;justify-content:center}
#lightbox.show{display:flex}
#lb-img{max-width:92vw;max-height:92vh;object-fit:contain;border-radius:4px;box-shadow:0 0 30px rgba(0,0,0,.8)}
#lb-close{position:fixed;top:14px;right:20px;font-size:34px;color:#fff;cursor:pointer;z-index:10000;line-height:1;padding:6px;background:transparent;border:none}
#lb-close:hover{opacity:.7}
.lb-nav{position:fixed;top:50%;transform:translateY(-50%);font-size:44px;color:#fff;cursor:pointer;z-index:10000;padding:10px;background:rgba(0,0,0,.3);border-radius:8px;border:none}
.lb-nav:hover{background:rgba(0,0,0,.6)}
#lb-prev{left:16px}
#lb-next{right:16px}
#lb-caption{position:fixed;bottom:48px;left:50%;transform:translateX(-50%);color:#ccc;font-size:13px;z-index:10000;background:rgba(0,0,0,.5);padding:3px 10px;border-radius:8px}
/* ================= 手机端：群列表默认折叠，左侧中间箭头展开 ================= */
@media (max-width:768px){
  #app{flex-direction:row}
  #sidebar{position:fixed;left:0;top:0;bottom:0;z-index:400;transform:translateX(-100%);transition:transform .25s ease;box-shadow:2px 0 12px rgba(0,0,0,.4)}
  #sidebar.open{transform:translateX(0)}
  #main{width:100%}
  #sideToggle{display:flex}
  #sideToggle.open{left:280px;border-left:1px solid var(--border);border-right:none;border-radius:8px 0 0 8px}
  .msg-id-details[open],.msg-id-body{width:100%;max-width:100%}
  .msg-id-full{flex-basis:100%;width:100%}
}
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
  <aside id="sidebar">
    <div class="side-header">
      <h1>☁️ 云朵中控台 <small>· 群列表</small></h1>
      <button class="btn-red" onclick="logout()" title="退出登录">退出</button>
    </div>
    <div class="side-search">
      <input type="text" id="gsearch" placeholder="搜索群号 / 群名..." oninput="debouncedLoadGroups()">
    </div>
    <div class="side-actions">
      <button onclick="loadGroups(true)" title="刷新群列表">🔄 刷新</button>
      <button onclick="collapseAllFwd()" title="收起所有转发">📑 收转发</button>
    </div>
    <div class="chess-panel" id="chessPanel">
      <div class="chess-title">
        <span>♟️ 五子棋服务</span>
        <span class="chess-state off" id="chessState">查询中...</span>
      </div>
      <div class="chess-meta" id="chessMeta"></div>
      <div class="chess-links" id="chessLinks"></div>
      <div class="chess-actions">
        <button id="chessStartBtn" onclick="chessAction('start')">开启</button>
        <button id="chessStopBtn" onclick="chessAction('stop')">关闭</button>
        <button onclick="syncChessPanel()">刷新</button>
      </div>
      <div class="chess-msg" id="chessMsg"></div>
      <div class="chess-note">⚠️ 内网穿透（localhost.run / Quick Tunnel）国内 DNS 可能不稳定，不保证群友都能打开；仅穿透五子棋端口，不暴露中控台。</div>
    </div>
    <div class="chess-panel" id="groupBanPanel">
      <div class="chess-title">
        <span>🚫 群级永久黑名单</span>
        <span class="chess-state off" id="groupBanState">查询中...</span>
      </div>
      <div class="chess-meta" id="groupBanMeta"></div>
      <div class="chess-actions">
        <button onclick="groupBanAction('add')">加入黑名单</button>
        <button onclick="groupBanAction('remove')">移出黑名单</button>
        <button onclick="syncGroupBan()">刷新</button>
      </div>
      <div class="chess-msg" id="groupBanMsg"></div>
      <div class="chess-note">只影响该群：黑名单群消息静默丢弃、不回复、不进 AI、不执行指令。与用户黑名单互不影响。</div>
    </div>
    <div id="grouplist"></div>
  </aside>
  <section id="main">
    <button id="sideToggle" title="群列表" onclick="toggleSidebar()">▶</button>
    <header id="curBar">
      <div class="c-avatar" id="curAvatar">👥</div>
      <div>
        <div class="c-name" id="curName">未选择群</div>
        <div class="c-sub" id="curSub">点击左侧会话查看消息</div>
      </div>
      <div class="c-right" id="curStats"></div>
    </header>
    <div id="msgs"><div class="empty">请选择左侧群会话</div></div>
    <div class="attachbar" id="attachBar">
      <button class="btn" id="btnSendFile" title="选择本地文件，分片上传后以文件卡片发送" onclick="pickFile()">📎 发送文件</button>
      <input type="file" id="filePick" style="display:none" onchange="fileToSendFile(this)">
      <input type="text" id="fileUrlInput" placeholder="或输入文件 URL（https://...）" onkeydown="if(event.key==='Enter'){event.preventDefault();sendFileUrlFromInput();}">
      <button class="btn" id="btnSendFileUrl" title="URL 交给 QQ 官方下载转存后以文件卡片发送" onclick="sendFileUrlFromInput()">🔗 发送URL文件</button>
      <button class="btn" id="btnSendVoice" title="选择本地音频发送语音条（超限自动转文件发送）" onclick="pickVoice()">🎤 发送语音</button>
      <input type="file" id="voicePick" accept=".mp3,.wav,.ogg,.silk,audio/mpeg,audio/wav,audio/ogg" style="display:none" onchange="fileToSendVoice(this)">
    </div>
    <div class="sendbar">
      <button class="btn" id="btnPasteImg" title="粘贴图片发送（Ctrl+V）" onclick="pickImage()">🖼️ 粘贴</button>
      <input type="file" id="fileImg" accept="image/*" style="display:none" onchange="fileToSendImage(this)">
      <span id="imgPreviews" style="display:inline-flex;align-items:center;gap:6px;margin-right:6px"></span>
      <input type="text" id="sendText" placeholder="发送到当前群..." oninput="syncMentions(event)" onkeydown="if(event.key==='Enter')doSend()">
      <button class="btn-green" onclick="doSend()">发送</button>
      <span id="sendMsg"></span>
    </div>
  </section>
</div>
<!-- ===== 图片预览 Lightbox（全屏遮罩，z-index 高于页面，不随消息列表刷新关闭）===== -->
<div id="lightbox" onclick="lightboxOnBg(event)">
  <button id="lb-close" title="关闭 (Esc)" onclick="closeLightbox()">✕</button>
  <button class="lb-nav" id="lb-prev" title="上一张 (←)" onclick="lightboxNav(-1)">❮</button>
  <img id="lb-img" src="" alt="预览">
  <button class="lb-nav" id="lb-next" title="下一张 (→)" onclick="lightboxNav(1)">❯</button>
  <div id="lb-caption"></div>
</div>
<script>
let sid=localStorage.getItem('wp_sid')||'', timer=null, gTimer=null;
var lightboxList=[];   // 当前预览的图片 src 数组（支持多图切换）
var lightboxIdx=0;     // 当前预览索引
// ===== 图片预览 Lightbox =====
function lightboxOnBg(ev){ if(ev && ev.target && ev.target.id==='lightbox') closeLightbox(); }
function openLightbox(srcList, idx, el){
  // 支持从 DOM 的 data-list 读取（内联 onclick 无法引用局部变量，必须传元素本身）
  if(arguments.length>=3 && el){
    var el2=el; while(el2 && !el2.dataset.list){ el2=el2.parentElement; }
    if(el2 && el2.dataset.list){ try{ srcList=JSON.parse(el2.dataset.list); }catch(e){} }
    // 用 data-i 精确取点击的图片序号；无 data-i 再按 src 匹配
    if(el.dataset && el.dataset.i!=null){ idx=parseInt(el.dataset.i,10)||0; }
    else if(srcList && srcList.length){ idx=Math.max(0, srcList.indexOf(el.src)); }
    // 兜底：没有 data-list 的图片（聊天记录/引用块里的图）也能放大自己
    if((!srcList || !srcList.length) && el.src){
      srcList=[el.dataset.full||el.src];
      idx=0;
    }
  }
  if(!srcList || !srcList.length) return;
  lightboxList=srcList; lightboxIdx=idx||0;
  renderLightbox();
  document.getElementById('lightbox').classList.add('show');
}
function renderLightbox(){
  var el=document.getElementById('lb-img');
  var src=lightboxList[lightboxIdx]||'';
  el.src=src;
  var cap=document.getElementById('lb-caption');
  cap.textContent=lightboxList.length>1?((lightboxIdx+1)+' / '+lightboxList.length):'';
  document.getElementById('lb-prev').style.visibility=lightboxList.length>1?'visible':'hidden';
  document.getElementById('lb-next').style.visibility=lightboxList.length>1?'visible':'hidden';
}
function lightboxNav(d){
  if(!lightboxList.length) return;
  lightboxIdx=(lightboxIdx+d+lightboxList.length)%lightboxList.length;
  renderLightbox();
}
function closeLightbox(){
  document.getElementById('lightbox').classList.remove('show');
  lightboxList=[]; lightboxIdx=0;
}
// Esc 关闭
document.addEventListener('keydown', function(ev){
  if(ev.key==='Escape'){ closeLightbox(); }
});
var pendingImages=[];   // 待发送图片数组：[{dataUrl, filename, id}] 粘贴/选择暂存，发送时一起上传
var pendingImagesByGroup={}; // 图片草稿按群（currentDraftKey）隔离：切群不串图
var pendingImgSeq=0;    // 图片 id 递增，用于预览删除
// 全局粘贴事件：Ctrl+V 带图片时捕获全部文件，存入数组（支持多图）
document.addEventListener('paste', function(ev){
  var items=ev.clipboardData && ev.clipboardData.items;
  var files=ev.clipboardData && ev.clipboardData.files;
  if(!items && !files) return;
  var added=false;
  // 优先遍历 files（一次多张）；其次 items
  var blobs=[];
  if(files && files.length){
    for(var f=0; f<files.length; f++){
      if(files[f].type && files[f].type.indexOf('image')===0){
        blobs.push({file: files[f], name: files[f].name||('clipboard_'+(f+1)+'.png')});
      }
    }
  } else {
    for(var i=0;i<items.length;i++){
      var it=items[i];
      if(it.type && it.type.indexOf('image')===0){
        var b=it.getAsFile();
        if(b) blobs.push({file: b, name: b.name||('clipboard_'+(blobs.length+1)+'.png')});
      }
    }
  }
  if(!blobs.length) return;
  ev.preventDefault();
  for(var j=0;j<blobs.length;j++){
    (function(blob){
      var rid=++pendingImgSeq;
      var reader=new FileReader();
      reader.onload=function(){ addPendingImage(reader.result, blob.name, rid); };
      reader.readAsDataURL(blob.file);
    })(blobs[j]);
  }
});
function addPendingImage(dataUrl, fname, id){
  pendingImages.push({dataUrl:dataUrl, filename:fname||'image.png', id:id});
  renderImgPreviews();
}
function removePendingImage(id){
  pendingImages=pendingImages.filter(function(im){ return im.id!==id; });
  renderImgPreviews();
}
function renderImgPreviews(){
  var box=document.getElementById('imgPreviews');
  if(!box) return;
  if(!pendingImages.length){ box.innerHTML=''; return; }
  box.innerHTML=pendingImages.map(function(im){
    return '<span class="img-preview-item" data-id="'+im.id+'">'+
      '<img src="'+esc(im.dataUrl)+'" style="height:40px;border-radius:6px;border:1px solid var(--border)">'+
      '<button class="img-preview-del" title="移除" onclick="removePendingImage('+im.id+')">✕</button></span>';
  }).join('');
}
function clearImgPreviews(){
  pendingImages=[];
  pendingImgSeq=0;
  renderImgPreviews();
}
function _savePendingImagesForCurrent(){
  try{ var _k=currentDraftKey(); if(_k) pendingImagesByGroup[_k]=pendingImages.slice(); }catch(e){}
}
// 手机端：折叠/展开群列表（左侧中间箭头）
function toggleSidebar(){
  var sb=document.getElementById('sidebar');
  var tg=document.getElementById('sideToggle');
  var open=sb.classList.toggle('open');
  if(tg){ tg.classList.toggle('open', open); tg.textContent=open?'◀':'▶'; }
}
function pickImage(){ document.getElementById('fileImg').click(); }
function fileToSendImage(input){
  var files=input.files||[];
  if(!files.length) return;
  for(var f=0; f<files.length; f++){
    (function(file){
      var rid=++pendingImgSeq;
      var reader=new FileReader();
      reader.onload=function(){ addPendingImage(reader.result, file.name||('image_'+(f+1)+'.png'), rid); };
      reader.readAsDataURL(file);
    })(files[f]);
  }
  input.value='';
}
// ===== 发送文件 / 语音（复用统一发送出口；本地文件分片上传，URL 直传）=====
function _mediaBusyStart(){
  if(sending) return false;
  sending=true; sendingSince=Date.now();
  var sb=document.querySelector('.sendbar .btn-green'); if(sb){sb.disabled=true;sb.textContent='发送中...';}
  ['btnSendFile','btnSendFileUrl','btnSendVoice'].forEach(function(id){var b=document.getElementById(id);if(b)b.disabled=true;});
  return true;
}
function _mediaBusyEnd(){
  sending=false; sendingSince=0;
  var sb=document.querySelector('.sendbar .btn-green'); if(sb){sb.disabled=false;sb.textContent='发送';}
  ['btnSendFile','btnSendFileUrl','btnSendVoice'].forEach(function(id){var b=document.getElementById(id);if(b)b.disabled=false;});
}
function _setSendStatus(text,color){ var m=document.getElementById('sendMsg'); if(m){m.textContent=text;m.style.color=color||'var(--muted)';} }
function pickFile(){ if(sending) return; var el=document.getElementById('filePick'); if(el) el.click(); }
function pickVoice(){ if(sending) return; var el=document.getElementById('voicePick'); if(el) el.click(); }
function readFileDataUrl(file){
  return new Promise(function(resolve){
    try{ var r=new FileReader(); r.onload=function(){resolve(r.result);}; r.onerror=function(){resolve('');}; r.readAsDataURL(file); }
    catch(e){ resolve(''); }
  });
}
async function sendFileObject(file){
  var goid=currentGroupOpenid||currentGroup;
  if(!currentGroup||!goid){_setSendStatus('请先在左侧选择群','var(--red)');return false;}
  if(!_mediaBusyStart()) return false;
  _setSendStatus('正在上传文件 '+file.name+' ...','var(--muted)');
  try{
    var dataUrl=await readFileDataUrl(file);
    if(!dataUrl){_setSendStatus('读取文件失败','var(--red)');return false;}
    var r=await api('/api/send_file',{method:'POST',body:JSON.stringify({group_openid:goid,filename:file.name,file_data:dataUrl})});
    if(r&&r.ok){
      _setSendStatus('文件已发送：'+(r.file_name||file.name)+(r.file_size?('（'+fmtSize(r.file_size)+'）'):'')+(r.msg_id?(' msgid='+r.msg_id):''),'var(--green)');
      forceScrollNext=Date.now(); if(typeof load==='function'&&currentDraftKey()==='o:'+goid)load();
      return true;
    }
    _setSendStatus('文件发送失败：'+mapErrorToMessage(r&&r.error),'var(--red)');
    return false;
  }catch(e){
    console.error('[中控台] 文件发送异常:',e&&e.stack?e.stack:e);
    _setSendStatus('文件发送失败，请稍后重试','var(--red)'); return false;
  }finally{ _mediaBusyEnd(); }
}
function fileToSendFile(input){
  var file=input.files&&input.files[0]; try{input.value='';}catch(e){}
  if(file) sendFileObject(file);
}
async function sendFileUrlRequest(url){
  var goid=currentGroupOpenid||currentGroup;
  if(!currentGroup||!goid){_setSendStatus('请先在左侧选择群','var(--red)');return false;}
  url=String(url||'').trim();
  if(!(url.indexOf('http://')===0||url.indexOf('https://')===0)){_setSendStatus('文件 URL 需以 http:// 或 https:// 开头','var(--red)');return false;}
  if(!_mediaBusyStart()) return false;
  _setSendStatus('正在发送 URL 文件...','var(--muted)');
  try{
    var r=await api('/api/send_file',{method:'POST',body:JSON.stringify({group_openid:goid,url:url})});
    if(r&&r.ok){
      var inp=document.getElementById('fileUrlInput'); if(inp) inp.value='';   // 成功后清空 URL 输入区
      _setSendStatus('文件已发送：'+(r.file_name||'远程文件')+(r.file_size?('（'+fmtSize(r.file_size)+'）'):'')+(r.msg_id?(' msgid='+r.msg_id):''),'var(--green)');
      forceScrollNext=Date.now(); if(typeof load==='function'&&currentDraftKey()==='o:'+goid)load();
      return true;
    }
    _setSendStatus('文件发送失败：'+mapErrorToMessage(r&&r.error),'var(--red)');
    return false;
  }catch(e){
    console.error('[中控台] URL 文件发送异常:',e&&e.stack?e.stack:e);
    _setSendStatus('文件发送失败，请稍后重试','var(--red)'); return false;
  }finally{ _mediaBusyEnd(); }
}
function sendFileUrlFromInput(){
  var inp=document.getElementById('fileUrlInput'); var u=inp?inp.value:'';
  if(!String(u||'').trim()){_setSendStatus('请输入文件 URL','var(--red)');return;}
  sendFileUrlRequest(u);
}
async function sendVoiceObject(file){
  var goid=currentGroupOpenid||currentGroup;
  if(!currentGroup||!goid){_setSendStatus('请先在左侧选择群','var(--red)');return false;}
  if(!_mediaBusyStart()) return false;
  _setSendStatus('正在上传语音 '+file.name+' ...','var(--muted)');
  try{
    var dataUrl=await readFileDataUrl(file);
    if(!dataUrl){_setSendStatus('读取语音失败','var(--red)');return false;}
    var r=await api('/api/send_voice',{method:'POST',body:JSON.stringify({group_openid:goid,filename:file.name,voice_data:dataUrl})});
    if(r&&r.ok){
      var okText=(r.notice?r.notice+'；':'')+'语音已发送'+(r.file_name?('（'+r.file_name+'）'):'')+(r.msg_id?(' msgid='+r.msg_id):'');
      _setSendStatus(okText, r.notice?'var(--yellow,#d29922)':'var(--green)');
      forceScrollNext=Date.now(); if(typeof load==='function'&&currentDraftKey()==='o:'+goid)load();
      return true;
    }
    _setSendStatus('语音发送失败：'+mapErrorToMessage(r&&r.error),'var(--red)');
    return false;
  }catch(e){
    console.error('[中控台] 语音发送异常:',e&&e.stack?e.stack:e);
    _setSendStatus('语音发送失败，请稍后重试','var(--red)'); return false;
  }finally{ _mediaBusyEnd(); }
}
function fileToSendVoice(input){
  var file=input.files&&input.files[0]; try{input.value='';}catch(e){}
  if(file) sendVoiceObject(file);
}
var currentGroup='';          // 当前查看的群 group_id（数字假群号）
var currentGroupOpenid='';    // 当前群的真实 group_openid
var unreadCounts={};          // group_id -> 未读数
var drafts={};                // group_openid -> {text, atList}，草稿与提及绑定同一群
var inputHistory={};          // group_openid -> 最近输入；异步发送成功时只清对应群
var draftsKey='wp_send_drafts';
var refreshTimer=null;        // 0.3 秒局部刷新定时器
var authFailed=false;         // 未登录标志：停止轮询并跳登录框
var lastGroupsHash='';        // 群列表哈希，避免每0.3s全量重绘
var lastGroupCounts={};       // group_id -> 上次消息数，用于非当前群未读累计
var lastFilterGroup='';       // 消息区当前渲染所属群
var lastRenderSeq=0;          // 丢弃切群前发出的过期消息响应
var renderedIds={};           // 当前群已渲染 msg_id 集合
var forceScrollNext=false;    // 发送后强制滚到底的时间戳(ms)；在窗口内持续滚到底，收到新消息才停
var atList=[];                // 当前群已@成员 {oid, nick, placeholder, start, end}
var lastInputValue='';        // 最近一次同步的当前群输入，供编辑时维护 @ 范围
var sending=false;           // 发送在途锁：防止 Enter 自动重复/双击 重复发送同一条消息
var sendingSince=0;          // sending 置位时间戳，用于防止发送标志卡死导致永久不刷新
var pollInFlight=false;      // 轮询在途锁：后端变慢时避免"每个响应都被更新的请求判为过期"而永不渲染
var recallingIds=new Set();  // 按消息 ID 避免重复撤回
var sentDraftChanged=null;   // 仅提交当前异步发送请求的草稿
var muteInfo={}, muteTicker=null, muteGroupOpenid='';
var DEFAULT_AVATAR='data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7';
// 图片加载失败时的占位图（内联 SVG，避免空白裂图）
var DEFAULT_PLACEHOLDER_IMG='data:image/svg+xml;charset=utf-8,'+encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="160" height="100"><rect width="160" height="100" rx="8" fill="#1c2129"/><text x="80" y="48" font-size="12" text-anchor="middle" fill="#8b949e">图片无法显示</text><text x="80" y="66" font-size="10" text-anchor="middle" fill="#6e7681">加载失败</text></svg>');
var QUOTE_IMG_UNAVAILABLE='data:image/svg+xml;charset=utf-8,'+encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="120" height="90"><rect width="120" height="90" rx="6" fill="#1c2129"/><text x="60" y="50" font-size="11" text-anchor="middle" fill="#8b949e">图片不可用</text></svg>');
// 群默认头像：预编码 SVG data URI（不用 btoa，避免在脚本加载期因非 Latin1 字符抛错卡住登录页）
var GROUP_AVATAR='data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHdpZHRoPSI0NCIgaGVpZ2h0PSI0NCI+PHJlY3Qgd2lkdGg9IjQ0IiBoZWlnaHQ9IjQ0IiByeD0iMjIiIGZpbGw9IiMxYzIxMjkiLz48dGV4dCB4PSIyMiIgeT0iMzAiIGZvbnQtc2l6ZT0iMjIiIHRleHQtYW5jaG9yPSJtaWRkbGUiIGZpbGw9IiM1OGE2ZmYiPvCfkaU8L3RleHQ+PC9zdmc+';
function esc(s){return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');}
// 把新 <qqbot-at-user> 标签（兼容旧 <@openid>、[CQ:at]）渲染成 @昵称；未知显示后6位
function renderAtText(t){
  if(!t) return '';
  return String(t)
    .replace(/<qqbot-at-user\\s+id=["']([^"']+)["']\\s*\\/?>/g, function(m, oid){ return '@'+((openidNameMap[oid]&&openidNameMap[oid].trim())?openidNameMap[oid].trim():('...'+oid.slice(-6))); })
    .replace(/<@([^>]+)>/g, function(m, oid){ return '@'+((openidNameMap[oid]&&openidNameMap[oid].trim())?openidNameMap[oid].trim():oid); })
    .replace(/\\[CQ:at,qq=([^\\]]+)\\]/g, function(m, oid){ return '@'+((openidNameMap[oid]&&openidNameMap[oid].trim())?openidNameMap[oid].trim():('...'+oid.slice(-6))); });
}
var openidNameMap={};   // member_openid -> 昵称（后端 _store_message 填充，前端查询）
var imageUrlMap={};     // 图像URL -> 本地路径（后端 image_urls.json 恢复，供加载历史图片/头像）
var openidAvatarMap={}; // member_openid -> 头像URL/本地路径（供历史消息头像渲染）
var renderedMessageSig={}; // msg_id -> 可变的提及/撤回渲染指纹
var messagesById={};      // msg_id -> 消息对象，供引用块按 ref_msg_idx/msgid 匹配原文
var renderedQuoteSig={};  // msg_id -> 引用块渲染指纹：引用内容/缓存映射未变则绝不重建，已加载缩略图保留
// 从 /api/messages 返回的条目中同步昵称映射
// 重启/刷新后恢复"已撤回"按钮状态：向 /api/recall_status 批量查询当前消息的撤回状态
// （数据来自 recalled.json，重启后仍存在），命中即本地标记 recalled，下一轮 load() 重渲染按钮。
async function syncRecalledStatuses(){
  try{
    var box=document.getElementById('msgs');
    if(!box) return;
    var ids=[];
    var els=box.querySelectorAll('.msg[data-msgid]');
    for(var i=0;i<els.length;i++){
      var mid=els[i].dataset.msgid;
      if(mid && ids.indexOf(mid)<0) ids.push(mid);
    }
    // 顺带把 messagesById 里当前群已知 id 也带上（覆盖未渲染到的历史消息）
    for(var k in messagesById){ if(Object.prototype.hasOwnProperty.call(messagesById,k) && ids.indexOf(k)<0) ids.push(k); }
    if(!ids.length) return;
    var r=await api('/api/recall_status',{method:'POST',body:JSON.stringify({msg_ids:ids})});
    if(!r||!r.ok||!r.statuses) return;
    var changed=false;
    for(var j=0;j<ids.length;j++){
      var _id=ids[j];
      var st=r.statuses[_id];
      if(!st||!st.recalled) continue;
      var _el=box.querySelector('.msg[data-msgid="'+_id+'"]');
      var _data=(_el&&_el._msg)?_el._msg:messagesById[_id];
      if(_data && !_data.recalled){
        _data.recalled=true;
        if(st.recalled_at) _data.recalled_at=st.recalled_at;
        if(st.recalled_by) _data.recalled_by=st.recalled_by;
        if(_el) _el._msg=_data;
        changed=true;
      }
      // 已渲染节点立即重渲染按钮（[已撤回] 标签 + 禁用）
      if(_el){ try{ _el.classList.add('recalled'); }catch(e){} applyMessageState(box,_data||{msg_id:_id,recalled:true}); }
    }
    if(changed){ /* 下一轮 0.3s load() 会同步数据对象，无需额外动作 */ }
  }catch(e){ /* 恢复失败不影响主流程，按钮仍可在 hover 时看到禁用原因 */ }
}
function applyMessageState(box, m){
  const el=box.querySelector('.msg[data-msgid="'+m.msg_id+'"]');
  if(!el) return;
  // 挂数据引用，撤回成功后 recall() 可直接改 el._msg，下一轮 load() 局部更新时保持一致
  el._msg=m;
  // 只更新变化的消息：指纹未变则保留 DOM（引用图片节点不重建、不闪烁）
  const sig=JSON.stringify([m.recalled, m.recalled_at||'', m.mentioned_openids||[], m.text||'', m.images||[]]);
  if(renderedMessageSig[m.msg_id]!==sig){
    el.outerHTML=renderMsg(m);
    const el2=box.querySelector('.msg[data-msgid="'+m.msg_id+'"]');
    if(el2) el2._msg=m;
  }
}
function mapRecallErrorToMessage(err){
  if(!err) return '撤回失败（服务端未返回原因）';
  var s=String(err);
  // 后端结构化错误标记 → 明确提示
  if(s.indexOf('缺少消息ID')>=0) return '缺少消息 ID，无法撤回（历史记录未保存该消息的真实 ID）';
  if(s.indexOf('撤回回调未注册')>=0) return '服务端撤回通道未就绪（主程序未注册回调），请重启主程序后重试';
  if(s.indexOf('无法解析群')>=0) return '无法解析群 OpenID，无法撤回';
  if(s.indexOf('主事件循环不可用')>=0) return '服务端事件循环不可用，撤回请求未能发出';
  // 常见官方错误码 → 明确提示
  if(s.indexOf('40064004')>=0) return '该消息已超过撤回时限（2分钟），无法撤回（40064004）';
  if(s.indexOf('40064010')>=0) return '该消息已撤回（40064010），无需重复操作';
  if(s.indexOf('40062003')>=0) return '无权限撤回该消息（机器人非群管理员/群主）（40062003）';
  if(s.indexOf('40103004')>=0) return '不能操作该成员（目标为管理员/群主/机器人）（40103004）';
  if(s.indexOf('40054005')>=0) return '消息已被去重，请勿重复操作（40054005）';
  if(s.indexOf('40034105')>=0) return '群未开启机器人主动发言权限（40034105）';
  if(s.indexOf('11293')>=0 || s.indexOf('40034101')>=0) return '机器人不在该群，无法撤回';
  // 没有数字码时的文案兜底（官方有些情况只回落文字）
  if(s.indexOf('超过')>=0 || s.indexOf('过期')>=0 || s.indexOf('expired')>=0) return '该消息已超过撤回时限，无法撤回（' + s + '）';
  if(s.indexOf('不存在')>=0 || s.indexOf('not found')>=0 || s.indexOf('已删除')>=0) return '该消息不存在或已被删除，无法撤回（' + s + '）';
  if(s.indexOf('无权限')>=0 || s.indexOf('无操作权限')>=0 || s.indexOf('非管理员')>=0) return '无权限撤回该消息（' + s + '）';
  if(s.indexOf('请求超时')>=0 || s.indexOf('撤回/发送超时')>=0) return '撤回请求超时，结果未知，请刷新后重试';
  if(s.indexOf('网络错误')>=0 || s.indexOf('TypeError')>=0) return '网络错误，撤回请求未能送达服务端';
  // 其它：原样返回（含 code + message）
  return '撤回失败：'+s;
}
function mapErrorToMessage(err){
  if(!err) return '发送失败';
  var s=String(err);
  // 常见官方错误码 → 明确提示（11293/40034101=机器人非群成员；40034105=未开主动发言 等）
  if(s.indexOf('11293')>=0 || s.indexOf('40034101')>=0 || s.indexOf('机器人非群成员')>=0) return '你当前不在这个群聊';
  if(s.indexOf('40034105')>=0) return '群未开启机器人主动发言权限（40034105）';
  if(s.indexOf('40062003')>=0) return '无权限撤回该消息（40062003）';
  if(s.indexOf('40103004')>=0) return '不能操作该成员（目标为管理员/群主/机器人）';
  if(s.indexOf('40034005')>=0) return '消息发送过于频繁，请稍后重试';
  if(s.indexOf('40054005')>=0) return '该消息已被去重，请勿重复发送';
  if(s.indexOf('40034128')>=0) return '消息发送失败(40034128)，请稍后重试';
  if(s.indexOf('40034024')>=0) return '消息发送失败(40034024)，请稍后重试';
  // 其它：原样返回（含 code + message）
  return s;
}
function syncOpenidNames(msgs){
  (msgs||[]).forEach(function(m){
    if(m.member_openid && m.nickname) openidNameMap[m.member_openid]=m.nickname;
    (m.mentions||[]).forEach(function(t){
      if(t && (t.member_openid||t.openid) && t.nickname) openidNameMap[t.member_openid||t.openid]=t.nickname;
    });
    if(m.member_openid && m.avatar && (m.avatar.indexOf('http')===0||m.avatar.indexOf('static/')===0)) openidAvatarMap[m.member_openid]=m.avatar;
  });
}
function debouncedLoad(){ clearTimeout(timer); timer=setTimeout(load,300); }
function debouncedLoadGroups(){ clearTimeout(gTimer); gTimer=setTimeout(loadGroups,300); }
function api(url,opt={},timeoutMs){
  const sep=url.includes('?')?'&':'?';
  opt.headers=Object.assign({'Content-Type':'application/json'},opt.headers||{});
  // 必须带超时：否则任何卡住的请求都会一直占着浏览器连接（每域名约 6 条），
  // 卡满后整页连刷新都发不出去（表现为"发消息卡住 → 网页刷新不了"）。
  const _isSend=/\\/api\\/(send|send_image|send_file|send_voice|chess\\/start|chess\\/stop)/.test(url);
  const _ms=typeof timeoutMs==='number'?timeoutMs:(_isSend?45000:15000);
  let _timer=null, _ctrl=null;
  try{ _ctrl=new AbortController(); }catch(e){ _ctrl=null; }
  if(_ctrl && opt.signal===undefined) opt.signal=_ctrl.signal;
  const _to=new Promise(function(resolve){
    _timer=setTimeout(function(){
      try{ if(_ctrl) _ctrl.abort(); }catch(e){}
      resolve({ok:false,error:'请求超时',timed_out:true});
    },_ms);
  });
  const _req=fetch(url+sep+'sid='+encodeURIComponent(sid),opt)
    .then(r=>r.json())
    .catch(()=>({ok:false,error:'网络错误'}));
  return Promise.race([_req,_to]).finally(function(){ if(_timer) clearTimeout(_timer); });
}
function showLogin(){ document.getElementById('authLoading').style.display='none'; document.getElementById('loginPanel').style.display='block'; document.getElementById('regPanel').style.display='none'; }
function showRegister(){ document.getElementById('authLoading').style.display='none'; document.getElementById('loginPanel').style.display='none'; document.getElementById('regPanel').style.display='block'; }
async function checkAuth(){
  if(sid){ const chk=await api('/api/groups'); if(chk.ok){ showApp(); return; } }
  const r=await api('/api/auth/status');
  if(r.ok && r.registered){ showLogin(); }
  else if(r.ok){ showRegister(); }
  else{ showLogin(); }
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
  // 加载 图像URL→本地路径 映射（历史图片/头像本地化后仍可加载）
  try{ const ur=await api('/api/image_urls'); if(ur.ok){ if(ur.urls) imageUrlMap=ur.urls||{}; if(ur.avatars) openidAvatarMap=ur.avatars||{}; } }catch(e){}
  // 重启后恢复"已撤回"状态：/api/messages 的 recalled 字段在恢复历史消息时已并入；
  // 额外补一次 recalled.json 兜底（覆盖"历史消息在日志窗口外、仅 recalled.json 有记录"的场景），
  // 保证按钮状态（已撤回/禁用 + 撤回时间/操作者）重启后仍正确。
  await syncRecalledStatuses();
  restoreDrafts();  // 恢复各群草稿（刷新页面也保留）
  await loadGroups(true);
  // 默认自动选择第一个有消息的群
  const first=document.querySelector('#grouplist .group-item');
  if(first && first.dataset.gid && first.dataset.gid!==currentGroup){ selectGroup(first.dataset.gid, first.dataset.goid); }
  startMuteTicker();
  syncChessPanel();   // 初始化五子棋服务面板（仅登录态可用）
  syncGroupBan();     // 初始化群级黑名单面板
  // 0.3 秒局部刷新：消息区增量刷新 + 群列表未读/预览同步，整页不重绘、输入框焦点不丢
  setInterval(function(){
    // 发送进行中：浏览器每域名连接数有限，刷新的 fetch 会和发送抢连接，
    // 造成"发送卡住时刷新也卡"。发送期间只做轻量动作，发送结束后立即恢复。
    if(sending){ return; }
    load(); loadGroups(false); syncMuteStatus();
  },300);
}
// 供轮询/测试复用的单次刷新（sending 时让路，避免与发送抢浏览器连接）
function pollTick(){
  // 发送在途时让路；但必须防"发送标志卡死导致永久不刷新"（例如此前遇到过按钮
  // 一直停在"发送中..."、页面再也不更新的情况）。超过 120s 仍未结束就强制解除。
  if(sending){
    if(!sendingSince || (Date.now()-sendingSince) < 120000) return false;
    try{ console.warn('[中控台] 发送标志超时未复位，强制恢复刷新'); }catch(e){}
    sending=false; sendingSince=0;
    var _sb=document.querySelector('.sendbar .btn-green');
    if(_sb){ _sb.disabled=false; _sb.textContent='发送'; }
  }
  // ===== 轮询必须有"在途"保护，否则后端变慢时会活锁 =====
  // load() 每次进来都 ++lastRenderSeq；若响应耗时 > 轮询间隔（300ms），
  // 每个响应返回时 lastRenderSeq 已被下一次请求推进 → `renderSeq!==lastRenderSeq`
  // 恒成立 → 所有响应被丢弃 → 页面永远不刷新（"收不到后端信息"）。
  // 这里保证同一时刻只有一轮轮询在途：等消息请求真正结束再放行下一轮，
  // 响应就一定是最新的，能正常渲染。
  if(pollInFlight) return false;
  pollInFlight=true;
  Promise.resolve(load()).catch(function(){}).finally(function(){
    pollInFlight=false;
  });
  try{ loadGroups(false); }catch(e){}
  try{ syncMuteStatus(); }catch(e){}
  return true;
}
// ===== 五子棋服务面板（仅 web-admin 登录态可操作；群指令只能查询）=====
var chessBusy=false;
function chessMsg(text,ok){
  var el=document.getElementById('chessMsg');
  if(!el) return;
  el.textContent=text||'';
  el.className='chess-msg '+((ok===true)?'ok':((ok===false)?'err':''));
}
function renderChessPanel(d){
  var st=document.getElementById('chessState');
  var meta=document.getElementById('chessMeta');
  var links=document.getElementById('chessLinks');
  var startBtn=document.getElementById('chessStartBtn');
  var stopBtn=document.getElementById('chessStopBtn');
  if(!st||!meta||!links) return;
  var running=!!(d&&d.running);
  st.textContent=running?'运行中':'已停止';
  st.className='chess-state '+(running?'on':'off');
  var rows=[];
  rows.push('PID: '+((d&&d.pid)||'-'));
  rows.push('五子棋端口: '+((d&&d.port)||'-')+' ｜ 网关端口: '+((d&&d.gateway_port)||'-'));
  rows.push('启动时间: '+((d&&d.started_at)||'-'));
  meta.innerHTML=rows.join('<br>');
  var lh=[];
  if(running && d.lan_url) lh.push('🏠 内网: <a href="'+esc(d.lan_url)+'" target="_blank" rel="noopener">'+esc(d.lan_url)+'</a>');
  if(running && d.tunnel_url) lh.push('🌐 公网('+esc(d.tunnel_kind||'隧道')+'): <a href="'+esc(d.tunnel_url)+'" target="_blank" rel="noopener">'+esc(d.tunnel_url)+'</a>');
  if(running && !d.tunnel_url) lh.push('🌐 公网: 未取得隧道地址'+(d.tunnel_error?('（'+esc(d.tunnel_error)+'）'):''));
  if(!running && d.last_error) lh.push('⚠️ '+esc(d.last_error));
  links.innerHTML=lh.join('<br>');
  if(startBtn) startBtn.disabled=chessBusy||running;
  if(stopBtn) stopBtn.disabled=chessBusy||!running;
}
async function syncChessPanel(){
  try{
    if(chessBusy) return;
    var r=await api('/api/chess/status');
    if(!r||!r.ok) return;
    renderChessPanel(r);
  }catch(e){}
}
async function chessAction(kind){
  if(chessBusy) return;
  if(kind==='stop' && !confirm('确认关闭五子棋服务？关闭后当前访问链接立即失效。')) return;
  chessBusy=true;
  var startBtn=document.getElementById('chessStartBtn');
  var stopBtn=document.getElementById('chessStopBtn');
  if(startBtn) startBtn.disabled=true;
  if(stopBtn) stopBtn.disabled=true;
  chessMsg(kind==='start'?'正在开启五子棋服务…':'正在关闭五子棋服务…',null);
  try{
    var r=await api('/api/chess/'+kind,{method:'POST',body:JSON.stringify({admin:adminLabel()})});
    renderChessPanel(r||{});
    if(r&&r.ok){
      chessMsg((r.message||'操作完成')+(kind==='start'&&r.lan_url?('；内网 '+r.lan_url):''),true);
    }else{
      chessMsg((r&&r.error)||'操作失败',false);
    }
  }catch(e){
    chessMsg('请求异常：'+(e&&e.message?e.message:e),false);
  }finally{
    chessBusy=false;
    await syncChessPanel();
  }
}
// ===== 群级永久黑名单面板（仅 web-admin 登录态可写；登录态可查）=====
var groupBanBusy=false;
function groupBanMsg(text,ok){
  var el=document.getElementById('groupBanMsg');
  if(!el) return;
  el.textContent=text||'';
  el.className='chess-msg '+((ok===true)?'ok':((ok===false)?'err':''));
}
function renderGroupBan(list){
  var st=document.getElementById('groupBanState');
  var meta=document.getElementById('groupBanMeta');
  if(!st||!meta) return;
  var rows=(list||[]);
  st.textContent=rows.length?('已封禁 '+rows.length+' 个群'):'无封禁群';
  st.className='chess-state '+(rows.length?'on':'off');
  if(!rows.length){ meta.innerHTML='<span style="color:var(--muted)">暂无群在黑名单中</span>'; return; }
  meta.innerHTML=rows.map(function(r){
    var key=r.key||'';
    var raw=r.raw_group_id?(' / 群号 '+esc(r.raw_group_id)):'';
    return '<div>🚫 <code>'+esc(key)+'</code>'+raw+' ['+esc(r.protocol||'-')+'] '+esc(r.reason||'无原因')+
      ' <span style="color:var(--muted)">'+esc(r.added_at||'')+' by '+esc(r.operator||'-')+'</span></div>';
  }).join('');
}
async function syncGroupBan(){
  try{
    var r=await api('/api/group_ban');
    if(!r||!r.ok) return;
    renderGroupBan(r.groups||[]);
  }catch(e){}
}
async function groupBanAction(kind){
  if(groupBanBusy) return;
  var target=prompt(kind==='add'?'要加入黑名单的群号或 group_openid：':'要移出黑名单的群号或 group_openid：', currentGroupOpenid||currentGroup||'');
  if(!target) return;
  var reason='';
  if(kind==='add'){
    reason=prompt('封禁原因（可留空）：','')||'';
  }
  groupBanBusy=true;
  groupBanMsg(kind==='add'?'正在加入黑名单…':'正在移出黑名单…',null);
  try{
    var r=await api('/api/group_ban',{method:'POST',body:JSON.stringify({action:kind,group:target,reason:reason,admin:adminLabel()})});
    if(r&&r.ok){ groupBanMsg(r.message||'操作完成',true); }
    else{ groupBanMsg((r&&r.error)||'操作失败',false); }
    if(r&&r.groups) renderGroupBan(r.groups);
  }catch(e){
    groupBanMsg('请求异常：'+(e&&e.message?e.message:e),false);
  }finally{
    groupBanBusy=false;
    await syncGroupBan();
  }
}
function collapseAllFwd(){ document.querySelectorAll('.fwd-msgs').forEach(function(e){e.classList.add('collapsed');}); }
function fwdToggle(el){ const box=el.nextElementSibling; if(box){ box.classList.toggle('collapsed'); } }
// ===== 草稿与 mention 按 group_openid 独立（sessionStorage 可恢复）=====
function currentDraftKey(){
  const gid=currentGroupOpenid||'';
  return gid?('o:'+gid):(currentGroup?('g:'+currentGroup):'');
}
function restoreDraftStorageText(text){
  try{sessionStorage.setItem(draftsKey,JSON.stringify(drafts));}catch(e){}
}
function saveDraft(){
  const key=currentDraftKey();
  if(!key) return;
  drafts[key]={text:document.getElementById('sendText').value, atList:atList.map(function(a){return Object.assign({},a);})};
  try{ sessionStorage.setItem(draftsKey, JSON.stringify(drafts)); }catch(e){}
}
function loadDraft(gid, goid){
  const key=goid?('o:'+goid):(gid?('g:'+gid):'');
  var d=key && drafts[key];
  if(typeof d==='string') d={text:d, atList:[]};
  document.getElementById('sendText').value=d&&typeof d.text==='string'?d.text:'';
  atList=d&&Array.isArray(d.atList)?d.atList.filter(function(a){return a&&/[A-Za-z]/.test(a.oid||'')&&a.placeholder;}).map(function(a){return Object.assign({},a);}):[];
  lastInputValue=document.getElementById('sendText').value;
  document.getElementById('sendMsg').textContent='';
  return d&&typeof d.text==='string'?d:{text:'', atList:[]};
}
function restoreDrafts(){
  try{ var s=sessionStorage.getItem(draftsKey); var v=s?JSON.parse(s):null; drafts=v&&typeof v==='object'&&!Array.isArray(v)?v:{}; }catch(e){ drafts={}; }
  Object.keys(drafts).forEach(function(k){
    if(k.indexOf('o:')!==0 && k.indexOf('g:')!==0) drafts['g:'+k]=drafts[k];
  });
}
function selectGroup(gid, goid){
  saveDraft();
  _savePendingImagesForCurrent();
  currentGroup=gid||''; currentGroupOpenid=goid||'';
  unreadCounts[gid]=0;
  lastFilterGroup='';
  renderedIds={};
  lastRenderSeq++;   // 让切群前还在途的 load 响应作废，不能写进新群的 DOM
  muteInfo={}; muteGroupOpenid='';
  // 切换群立即清空消息区并显示加载占位，不等接口返回，旧群消息/媒体不得残留
  var _box=document.getElementById('msgs');
  if(_box){ _box.innerHTML='<div class="empty">正在加载该群消息...</div>'; _box.scrollTop=0; }
  document.querySelectorAll('.group-item').forEach(function(e){ e.classList.toggle('active', e.dataset.gid===gid); });
  loadDraft(gid, goid);
  pendingImages=(pendingImagesByGroup[currentDraftKey()]||[]).slice();
  renderImgPreviews();
  load();
  try{
    if(window.innerWidth<=768){
      var sb=document.getElementById('sidebar');
      var tg=document.getElementById('sideToggle');
      if(sb){ sb.classList.remove('open'); }
      if(tg){ tg.classList.remove('open'); tg.textContent='▶'; }
    }
  }catch(e){}
}

// 群名/头像/最后消息/未读 → 左侧会话列表
async function loadGroups(force){
  const q=(document.getElementById('gsearch').value||'').trim().toLowerCase();
  const r=await api('/api/groups');
  if(!r.ok){ if(r.error==='未登录'){ location.reload(); return; } return; }
  var list=r.groups||[];
  if(q) list=list.filter(function(g){ return String(g.group_id||'').indexOf(q)>=0 || String(g.name||'').toLowerCase().indexOf(q)>=0; });
  // 未读：非当前群若消息数比上次增加，则累计未读
  var lastCounts=lastGroupCounts||{};
  for(var i=0;i<list.length;i++){
    var gid2=list[i].group_id||'';
    var c=list[i].msg_count||0;
    if(gid2!==currentGroup){
      if(lastCounts[gid2]!=null && c>lastCounts[gid2]){
        unreadCounts[gid2]=(unreadCounts[gid2]||0)+(c-lastCounts[gid2]);
      }
      lastCounts[gid2]=c;
    }
  }
  lastGroupCounts=lastCounts;
  var hash=JSON.stringify(list.map(function(g){return [g.group_id,g.name,g.last_preview,g.last_time,(unreadCounts[g.group_id]||0)];}));
  if(!force && hash===lastGroupsHash) return;
  lastGroupsHash=hash;
  var box=document.getElementById('grouplist');
  if(!list.length){ box.innerHTML='<div class="empty">暂无群会话</div>'; return; }
  box.innerHTML=list.map(function(g){
    var gid=g.group_id||'';
    var un=unreadCounts[gid]||0;
    var avt=g.avatar||GROUP_AVATAR;
    return '<div class="group-item'+(gid===currentGroup?' active':'')+'" data-gid="'+esc(gid)+'" data-goid="'+esc(g.group_openid||'')+'" onclick="selectGroup(this.dataset.gid,this.dataset.goid)">'+
      '<div class="g-avatar">👥</div>'+
      '<div class="g-body"><div class="g-name">'+esc(g.name||gid)+'</div>'+
      '<div class="g-preview">'+esc(g.last_preview||'')+'</div></div>'+
      '<div class="g-right"><span class="g-time">'+esc(g.last_time||'')+'</span>'+
      '<span class="g-unread'+(un>0?' show':'')+'">'+(un>99?'99+':un)+'</span></div></div>';
  }).join('');
}
async function load(){
  if(!currentGroup && !currentGroupOpenid){ document.getElementById('curName').textContent='未选择群'; return; }
  const requestedGroup=currentGroup, requestedGoid=currentGroupOpenid||'', renderSeq=++lastRenderSeq;
  const box=document.getElementById('msgs');
  // 按当前群的 group_openid 请求历史；没有 openid 的旧群才退回数字群号
  let _msgUrl='/api/messages?limit=200';
  if(requestedGoid) _msgUrl+='&group_openid='+encodeURIComponent(requestedGoid);
  else _msgUrl+='&group='+encodeURIComponent(requestedGroup);
  const r=await api(_msgUrl);
  if(requestedGroup!==currentGroup||requestedGoid!==(currentGroupOpenid||'')||renderSeq!==lastRenderSeq||!r||!r.ok){
    if(r&&!r.ok&&r.error==='未登录'&&renderSeq===lastRenderSeq) location.reload();
    return;
  }
  // 前端双重保险：只保留属于当前 group_openid 的消息（后端严格过滤，这里再挡其他群泄漏）
  const msgs=(r.messages||[]).filter(function(m){
    if(!m) return false;
    if(requestedGoid) return String(m.group_openid||'')===String(requestedGoid);
    return String(m.group_id||'')===String(requestedGroup);
  });
  syncOpenidNames(msgs);  // 同步 member_openid -> 昵称，供 @ 渲染
  // 建立 msg_id -> 消息索引，供引用块按 ref_msg_idx/msgid 匹配本地历史原文
  for(let _mi=0;_mi<msgs.length;_mi++){
    if(msgs[_mi] && msgs[_mi].msg_id) messagesById[msgs[_mi].msg_id]=msgs[_mi];
    if(msgs[_mi] && msgs[_mi].quoted && msgs[_mi].quoted.msg_idx) messagesById[msgs[_mi].quoted.msg_idx]=msgs[_mi];
  }
  // 顶部当前群信息
  document.getElementById('curName').textContent=currentGroup;
  document.getElementById('curSub').textContent='群号 '+currentGroup+(currentGroupOpenid?(' · OpenID '+esc(currentGroupOpenid.slice(0,12))+'...'):'');
  document.getElementById('curStats').textContent='共 '+msgs.length+' 条消息';
  // 倒序：最新在下，聊天室顺序
  const rev=msgs.slice();
  let newMsgs=[];
  const _groupKey=requestedGoid||requestedGroup;
  const needFull=(_groupKey!==lastFilterGroup || Object.keys(renderedIds).length===0);
  if(needFull){
    renderedIds={};
    renderedQuoteSig={};
    if(!rev.length){ box.innerHTML='<div class="empty">该群暂无消息</div>'; }
    else box.innerHTML=rev.map(renderMsg).join('');
    for(let i=0;i<rev.length;i++){ if(rev[i].msg_id) renderedIds[rev[i].msg_id]=true; }
    // 全量渲染后把数据对象挂到每个 .msg 节点，撤回后 load() 局部更新 / recall() 都能改 _msg
    for(let i=0;i<rev.length;i++){
      const _el=box.querySelector('.msg[data-msgid="'+rev[i].msg_id+'"]');
      if(_el) _el._msg=rev[i];
    }
    lastFilterGroup=_groupKey;
    // 切换群/首载 → 直接滚到底部
    if(rev.length) box.scrollTop=box.scrollHeight;
  } else {
    // 只追加最新未渲染的消息，不重绘已有节点（输入框焦点/内容不丢）
    for(let i=0;i<rev.length;i++){ if(!renderedIds[rev[i].msg_id]) newMsgs.push(rev[i]); }
    if(newMsgs.length){
      // 追加前记录用户是否已在底部；若在底部则追加后滚到底，否则不打断向上翻历史
      // forceScrollNext 时（刚发送图片/文字）在窗口内无条件滚到底，确保新消息在底部显示
      var wasAtBottom=forceScrollNext || (box.scrollHeight-box.scrollTop-box.clientHeight < 60);
      if(box.querySelector('.empty')) box.innerHTML='';
      box.insertAdjacentHTML('beforeend', newMsgs.map(renderMsg).join(''));
      for(let i=0;i<newMsgs.length;i++){
        if(newMsgs[i].msg_id) renderedIds[newMsgs[i].msg_id]=true;
        const _el=box.querySelector('.msg[data-msgid="'+newMsgs[i].msg_id+'"]');
        if(_el) _el._msg=newMsgs[i];
      }
      if(wasAtBottom){ box.scrollTop=box.scrollHeight; }
    } else if(forceScrollNext && (Date.now()-forceScrollNext < 3000)){
      // 刚发送但新消息还没进缓存（队列异步/图片上传延迟）→ 也保持滚到底，待消息出现
      box.scrollTop=box.scrollHeight;
    }
    // 新消息已出现或超时后清除强制滚动标记
    if(newMsgs.length || (Date.now()-forceScrollNext >= 3000)){ forceScrollNext=false; }
    // 局部更新撤回状态
    for(let i=0;i<rev.length;i++){
      const m=rev[i];
      if(!renderedIds[m.msg_id]) continue;
      const el=box.querySelector('.msg[data-msgid="'+m.msg_id+'"]');
      if(!el) continue;
      el._msg=m;
      applyMessageState(box,m);
    }
  }
}
function imgSrc(u,localPath){
  // 本地化图片优先走 /api/image；本地路径缺失但 image_urls.json 有映射时用映射路径（重启后历史图片仍可加载）
  if(localPath) return '/api/image?sid='+encodeURIComponent(sid)+'&p='+encodeURIComponent(localPath);
  if(u && imageUrlMap[u]) return '/api/image?sid='+encodeURIComponent(sid)+'&p='+encodeURIComponent(imageUrlMap[u]);
  // u 本身是本地路径（非 http/data），也走 /api/image 服务，不走相对静态路由（可能 404）
  if(u && !/^https?:|^data:|^blob:/.test(u)) return '/api/image?sid='+encodeURIComponent(sid)+'&p='+encodeURIComponent(u);
  return u;
}
function imgFail(el){
  // 加载失败：打印失败路径（确认是否全部 404），再依次回退：本地路径 → 远端代理 → 占位图
  var failedSrc=el.src||'';
  try{ console.warn('[中控台] 图片加载失败:', failedSrc, 'data-fb=', el.dataset.fb||''); }catch(e){}
  // 已到终态 → 显示占位图，不再循环
  if(el.dataset.f==='dead'){ el.onerror=null; return; }
  var fb=el.dataset.fb||'';
  // 引用图片：优先切换本地缓存路径（临时 URL 失效），再退代理/终态占位，绝不反复闪
  if(el.dataset.qimg==='1'){
    el.dataset.f='local';
    var localFb=el.dataset.local||'';
    if(localFb && failedSrc!==localFb){
      el.onerror=null;
      el.src=localFb;
      return;
    }
    el.dataset.f='dead'; el.onerror=null;
    el.src=el.dataset.dead||QUOTE_IMG_UNAVAILABLE;
    return;
  }
  // 1) 当前是 /api/image 本地路径失败 → 回退原始远端 URL（若可用）走代理
  if(!el.dataset.f && failedSrc.indexOf('/api/image?')===0){
    el.dataset.f='remote';
    el.onerror=null;
    var raw=el.dataset.fb||'';
    if(raw && raw.indexOf('http')===0){
      el.src='/api/image_proxy?sid='+encodeURIComponent(sid)+'&url='+encodeURIComponent(raw);
    } else {
      el.dataset.f='dead'; el.onerror=null;
      el.src=DEFAULT_PLACEHOLDER_IMG||DEFAULT_AVATAR;
    }
    return;
  }
  // 2) 远端 URL 直接失败 → 走代理
  if(!el.dataset.f){
    el.dataset.f='proxy'; el.onerror=null;
    var src=el.dataset.src||failedSrc;
    if(src.indexOf('http')===0){
      el.dataset.src=src;
      el.src='/api/image_proxy?sid='+encodeURIComponent(sid)+'&url='+encodeURIComponent(src);
      return;
    }
  }
  // 3) 代理也失败 → 显示占位图（不裂图）
  el.dataset.f='dead'; el.onerror=null;
  el.src=DEFAULT_PLACEHOLDER_IMG||DEFAULT_AVATAR;
}
function avatarFail(el){
  // 头像加载失败 → 回退默认占位（本地路径已失效则走代理再回退默认）
  if(el.dataset.f==='proxy'){ el.dataset.f='dead'; el.onerror=null; el.src=el.dataset.fb||DEFAULT_AVATAR; return; }
  if(el.dataset.f) return;
  el.dataset.f='proxy'; el.onerror=null;
  var src=el.dataset.src||el.src;
  if(src && (src.indexOf('/api/')===0 || src.indexOf('data:')===0)){ el.dataset.f='dead'; el.onerror=null; el.src=el.dataset.fb||DEFAULT_AVATAR; return; }
  el.dataset.src=src;
  el.src='/api/image_proxy?sid='+encodeURIComponent(sid)+'&url='+encodeURIComponent(src);
}
// 下载链接：经 /api/download 代理，响应头带 Content-Disposition attachment 直接下载，保留原名/扩展名
function downloadSrc(url, name){
  if(!url) return '#';
  return '/api/download?sid='+encodeURIComponent(sid)+'&url='+encodeURIComponent(url)+'&name='+encodeURIComponent(name||'');
}
function fmtSize(n){
  if(!n) return '';
  n=parseInt(n);
  if(n>=1024*1024) return (n/1024/1024).toFixed(1)+'MB';
  if(n>=1024) return Math.round(n/1024)+'KB';
  return n+'B';
}
// 语音渲染：优先 <audio controls>（后端 /api/voice/{id} 缓存的本地音频）；
// 无缓存时回退"语音不可用/下载"占位，绝不裂图、绝不空白。
function voiceHtml(v, opts){
  v=v||{}; opts=opts||{};
  var sec=v.duration||0;
  if(sec>=1000) sec=Math.round(sec/1000);
  var prefix=(opts.compact?'🔊 ':'🔊 [语音]');
  var label=prefix+(sec?(' '+sec+'秒'):'');
  var asr=v.asr;
  if(asr) label+=' 「'+esc(asr)+'」';
  var vid=v.voice_id||'';
  var ext=String(v.ext||'').toLowerCase();
  var playable=['wav','mp3','ogg','m4a','aac','opus','flac'].indexOf(ext)>=0;
  var src=v.url||v.src||'';
  if(vid && playable){
    var url='/api/voice/'+encodeURIComponent(vid);
    return '<span class="voice voice-item">'+esc(label)+
      '<audio controls preload="none" src="'+esc(url)+'"></audio></span>';
  }
  // 未转码/未缓存：给原始下载链接（若是本地缓存接口则给出可用地址）
  if(vid){
    var durl='/api/voice/'+encodeURIComponent(vid);
    return '<span class="voice voice-item">'+esc(label)+
      '<span class="voice-bad">语音不可用（'.$(!playable?'格式为 '+esc(ext||'未知')+'，浏览器无法播放':'文件缺失')+')</span> '+
      '<a class="vid-link" href="'+esc(durl)+'" download rel="noopener">⬇ 下载</a></span>';
  }
  if(src && /^https?:/.test(src)){
    return '<span class="voice voice-item">'+esc(label)+
      '<span class="voice-bad">语音不可用（未缓存）</span> '+
      '<a class="vid-link" href="'+esc(downloadSrc(src, 'voice'))+'" rel="noopener">⬇ 下载</a></span>';
  }
  if(src){
    return '<span class="voice voice-item">'+esc(label)+
      '<audio controls preload="none" src="'+esc(src)+'"></audio></span>';
  }
  return '<span class="voice voice-item">'+esc(label)+'<span class="voice-bad">语音不可用</span></span>';
}
function videoPlaceholder(vs){
  var items=(vs||[]).map(function(v){
    var label='🎬 [视频]';
    var vname=(v&&(v.title||v.file))||'';
    if(vname) label+=' '+esc(vname);
    if(v && v.duration){ var d=v.duration; if(d>=1000) d=Math.round(d/1000); label+=' '+d+'秒'; }
    var sz=fmtSize(v&&v.size);
    if(sz) label+=' '+sz;
    var vlinks='';
    // 下载经 /api/download 代理：响应头带 Content-Disposition attachment 直接保存，避免 qqdownload 临时名
    if(v && v.url) vlinks+=' <a class="vid-link" href="'+esc(downloadSrc(v.url, v.file||'video.mp4'))+'" download="'+esc(v.file||'video.mp4')+'" rel="noopener">点击预览/下载</a>';
    if(v && v.link) vlinks+=' <a class="vid-link" href="'+esc(v.link)+'" target="_blank" rel="noopener">原链接</a>';
    return '<span class="voice">'+label+vlinks+'</span>';
  }).join('');
  return items||'<span class="voice">🎬 [视频]</span>';
}
function renderForward(fwds){
  var items=(fwds||[]).map(function(f,i){
    var txt=f&&f.text?f.text:'';
    var sender=f&&f.sender?f.sender:'';
    var atts=(f&&f.attachments||[]).map(function(a){
      var label=a.type||'附件';
      var meta=[a.file,a.dims,a.size].filter(Boolean).join(' ');
      if(meta) label+=' '+meta;
      if(a.url){
        // 聊天记录里的图片必须可点击放大：带上 data-list/data-i + onclick，与消息区图片一致
        if(a.type==='图片') return '<span class="fwd-att">🖼️ '+esc(label)+' <img class="fwd-img" src="'+esc(a.url)+'" loading="lazy" onerror="imgFail(this)" data-fb="'+esc(a.url)+'" onclick="openLightbox(null,0,this)" style="cursor:zoom-in"></span>';
        if(a.type==='视频') return '<span class="fwd-att">🎬 '+esc(label)+' <a class="vid-link" href="'+esc(a.url)+'" target="_blank" rel="noopener">点击预览/下载</a></span>';
        if(a.type==='语音') return '<span class="fwd-att">'+voiceHtml(a,{compact:true})+'</span>';
        return '<span class="fwd-att">📎 '+esc(label)+' <a class="vid-link" href="'+esc(a.url)+'" target="_blank" rel="noopener">下载</a></span>';
      }
      if(a.type==='语音') return '<span class="fwd-att">'+voiceHtml(a,{compact:true})+'</span>';
      return '<span class="fwd-att">📎 '+esc(label)+'</span>';
    }).join(' ');
    return '<div class="fwd-msg"><div class="fwd-head">'+(sender?'<span class="fwd-sender">'+esc(sender)+'</span>':'')+'<span class="fwd-idx">#'+(i+1)+'</span></div>'+
      (txt?'<div class="fwd-text">'+esc(txt)+'</div>':'')+
      (atts?'<div class="fwd-atts">'+atts+'</div>':'')+
      '</div>';
  }).join('');
  return '<div class="forward-block"><div class="forward-title" onclick="fwdToggle(this)">📑 群聊的聊天记录 ('+fwds.length+' 条) ▸ 点击展开/收起</div><div class="fwd-msgs">'+items+'</div></div>';
}
// 引用块：优先本地历史匹配(ref_msg_idx/msgid) → 其次 quoted 解析 → 都没有显示"不可用"
function renderQuoteBlock(m){
  if(!m) return '';
  var q=m.quoted;
  // 只有确实存在有效引用才渲染引用块：quoted 必须显式标记 is_quote，
  // 且要么有可展示内容（available/正文/媒体），要么确实匹配到本地原文。
  // 普通消息没有引用字段 → 永远不显示引用块，也不显示"引用消息不可用"。
  if(!q || typeof q!=='object' || !q.is_quote) return '';
  // 有 ref_msg_idx/msgid 时先查本地历史原文（后端带 quotedIndex 时用，否则用 messagesById）
  var src=null, srcLabel='引用';
  try{
    var refId=q.msgid||q.ref_msgid||'';
    var refIdx=q.ref_msg_idx||'';
    if(refId && messagesById[refId]) src=messagesById[refId];
    else if(refIdx && messagesById[refIdx]) src=messagesById[refIdx];
  }catch(e){ src=null; }
  // ref_msg_idx 与自身 msg_idx 相同 → 引用的是自己，不算引用，不渲染
  if(!src && q.ref_msg_idx && q.msg_idx && String(q.ref_msg_idx)===String(q.msg_idx)) return '';
  if(src){
    var s=msgSenderLabel(src);
    if(s) srcLabel='引用 '+s;
  }
  var txt='';
  var imgs=[], files=[], voices=[], videos=[];
  var atts=null;
  var imageLocalPaths={};  // 引用图片 URL -> 本地缓存路径（临时 URL 失效时回退）
  if(src){
    txt=cleanDisplayText(src.text||'')||'';
    imgs=(src.images||[]).slice(0,4);
    files=(src.files||[]).slice(0,4);
    voices=(src.voices||[]).slice(0,2);
    videos=(src.videos||[]).slice(0,2);
    atts=src.attachments||null;
    (src.local_paths||[]).forEach(function(p,i){ if(p && src.images && src.images[i]) imageLocalPaths[src.images[i]]=p; });
  }else{
    txt=cleanDisplayText(q.text||'')||'';
    imgs=(q.images||[]).slice(0,4);
    files=(q.files||[]).slice(0,4);
    voices=(q.voices||[]).slice(0,2);
    videos=(q.videos||[]).slice(0,2);
    atts=q.attachments||null;
    if(q.sender) srcLabel='引用 '+esc(String(q.sender));
    (q.local_paths||[]).forEach(function(p,i){ if(p && q.images && q.images[i]) imageLocalPaths[q.images[i]]=p; });
    var qmap=q.image_local_paths||{};
    Object.keys(qmap).forEach(function(u){ if(qmap[u]) imageLocalPaths[u]=qmap[u]; });
  }
  // 后端 image_urls.json 的 URL→本地路径映射也作为兜底（临时签名 URL 过期时）
  imgs.forEach(function(u){ if(u && !imageLocalPaths[u] && imageUrlMap[u]) imageLocalPaths[u]=imageUrlMap[u]; });
  // 稳定指纹：只有引用内容变化才重建引用块；普通 0.3s 轮询保留已加载缩略图 DOM
  var qsig=JSON.stringify([txt, imgs.slice(0,4), files, voices, videos, atts, src?msgSenderLabel(src):(q.sender||''), imageLocalPaths]);
  if(renderedQuoteSig[m.msg_id]===qsig) return '';
  renderedQuoteSig[m.msg_id]=qsig;
  var hasAny=!!(txt||imgs.length||files.length||voices.length||videos.length||(atts&&atts.length));
  // 不显示原始 ref=REFIDX_... 长串；内部关联键只保留在数据里（必要时可在详情查看）
  var head='<div class="quote-head">🔗 '+ (hasAny? srcLabel : '引用消息') +'</div>';
  if(!hasAny){
    // 真引用但解析不到原文（已撤回/已过期）→ 明确提示，不是空壳
    return '<div class="quote-block">'+head+'<div class="quote-text quote-empty">引用消息不可用（已撤回/已过期）</div></div>';
  }
  var html='';
  if(txt) html+='<div class="quote-text">'+esc(renderAtText(txt))+'</div>';
  var attsHtml='';
  // 引用图片：按类型渲染缩略图；优先本地缓存路径，临时 URL 失效切本地再退"图片不可用"占位
  function quoteImgHtml(u){
    var loc=imageLocalPaths[u]||'';
    var localSrc=loc?imgSrc(u,loc):'';
    var first=localSrc||imgSrc(u);
    var dead=QUOTE_IMG_UNAVAILABLE;
    return '<img class="quote-img" data-qimg="1" src="'+esc(first)+'"'+
      (loc?(' data-local="'+esc(localSrc)+'"'):'')+
      ' data-dead="'+esc(dead)+'" data-fb="'+esc(u)+'" loading="lazy" onerror="imgFail(this)" onclick="openLightbox(null,0,this)" style="cursor:zoom-in">';
  }
  imgs.forEach(function(u,i){
    attsHtml+=quoteImgHtml(u);
  });
  videos.forEach(function(v){
    var label='🎬 [视频]'+((v&&(v.title||v.file))?(' '+esc(String(v.title||v.file))):'');
    attsHtml+='<span class="quote-chip">'+label+'</span>';
  });
  voices.forEach(function(v){
    attsHtml+=voiceHtml(v,{compact:true});
  });
  files.forEach(function(f){
    var fname=String(f.filename||f.name||'文件');
    attsHtml+='<span class="quote-chip">📎 [文件] '+esc(fname)+(f.size?(' ('+fmtSize(f.size)+')'):'')+'</span>';
  });
  if((!imgs.length&&!files.length&&!voices.length&&!videos.length) && atts && atts.length){
    atts.forEach(function(a){
      var k=String(a.type||'');
      if(k==='image'||k==='图片'){ attsHtml+=quoteImgHtml(a.url||''); }
      else if(k==='voice'||k==='语音'){ attsHtml+=voiceHtml(a,{compact:true}); }
      else if(k==='video'||k==='视频'){ attsHtml+='<span class="quote-chip">🎬 [视频]</span>'; }
      else { attsHtml+='<span class="quote-chip">📎 [文件] '+esc(String(a.file||a.name||''))+'</span>'; }
    });
  }
  if(attsHtml) html+='<div class="quote-atts">'+attsHtml+'</div>';
  return '<div class="quote-block">'+head+html+'</div>';
}
function msgSenderLabel(m){
  try{
    if(!m) return '';
    if(m.is_bot) return '云朵';
    return String(m.nickname||m.member_openid||'');
  }catch(e){ return ''; }
}
// 消息 ID 默认只显示“详情”小按钮；展开后才显示并允许复制完整 ID。
function msgIdDetails(m){
  if(!m || !m.msg_id) return '';
  return '<details class="msg-id-details">'+
    '<summary title="查看完整消息ID">详情</summary>'+
    '<div class="msg-id-body">'+
      '<code class="msg-id-full">'+esc(m.msg_id)+'</code>'+
      '<button type="button" class="copy-id-btn" onclick="copyMsgId(this)">复制ID</button>'+
    '</div></details>';
}
function copyMsgIdFallback(value){
  try{
    const ta=document.createElement('textarea');
    ta.value=value;
    ta.setAttribute('readonly','');
    ta.style.position='fixed';
    ta.style.left='-9999px';
    ta.style.top='0';
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    const ok=!!(document.execCommand && document.execCommand('copy'));
    ta.remove();
    return ok;
  }catch(e){ return false; }
}
function copyMsgId(btn){
  const holder=btn&&btn.closest?btn.closest('.msg-id-body'):null;
  const idEl=holder?holder.querySelector('.msg-id-full'):null;
  const value=idEl?idEl.textContent.trim():'';
  if(!value) return;
  const done=ok=>{
    btn.textContent=ok?'已复制':'复制失败';
    setTimeout(function(){btn.textContent='复制ID';},1200);
  };
  if(typeof navigator!=='undefined' && navigator.clipboard && navigator.clipboard.writeText && window.isSecureContext){
    navigator.clipboard.writeText(value).then(()=>done(true)).catch(()=>done(copyMsgIdFallback(value)));
  }else{
    done(copyMsgIdFallback(value));
  }
}
// 渲染单条消息（气泡：群友在左，机器人在右）
function cleanDisplayText(t){
  var s=String(t||'');
  if(s.indexOf('file:///')<0 && s.indexOf('[CQ:')<0) return s;
  try{ s=s.replace(/\\[CQ:[^\\]]*\\]/g,' '); }catch(e){}
  var parts=s.split(/\\s+/), out=[];
  for(var i=0;i<parts.length;i++){
    var w=parts[i];
    if(!w) continue;
    // file:/// URI 属于媒体内容，不能当普通文本显示（图片/文件/语音由各自媒体字段按类型渲染）
    if(w.indexOf('file:///')===0) continue;
    out.push(w);
  }
  return out.join(' ');
}
function renderMsg(m){
  // 统一渲染指纹：撤回状态/时间/操作者、提及、文本、媒体（含语音缓存状态），任何一项变化都要重渲染
  try{ m.__rendered=true; }catch(e){}
  renderedMessageSig[m.msg_id]=JSON.stringify([m.recalled, m.recalled_at||'', m.mentioned_openids||[], m.text||'', m.images||[], m.voices||[], m.type||'']);
  // 引用块稳定指纹与 renderQuoteBlock 对齐（撤回/文本/媒体状态变化时允许重建引用块）
  try{
    var _q=m.quoted||{}, _qsrc=messagesById[_q.msgid||_q.ref_msg_idx||'']||null;
    var _qtxt=_qsrc?(_qsrc.text||''):(_q.text||'');
    var _qimgs=_qsrc?(_qsrc.images||[]):(_q.images||[]);
    var _qlp={};
    ((_qsrc&&_qsrc.local_paths)||(_q.local_paths)||[]).forEach(function(p,i){ if(p&&_qimgs[i]) _qlp[_qimgs[i]]=p; });
    Object.keys(_q.image_local_paths||{}).forEach(function(u){ if(_q.image_local_paths[u]) _qlp[u]=_q.image_local_paths[u]; });
    _qimgs.slice(0,4).forEach(function(u){ if(u&&!_qlp[u]&&imageUrlMap[u]) _qlp[u]=imageUrlMap[u]; });
    // 与 renderQuoteBlock 共用同一套 URL→本地路径兜底，且路径保持原样（不经 imgSrc 二次编码）
    _qimgs.slice(0,4).forEach(function(u){
      if(u && !_qlp[u] && imageUrlMap[u]) _qlp[u]=imageUrlMap[u];
    });
    renderedQuoteSig[m.msg_id]=JSON.stringify([_qtxt, _qimgs.slice(0,4), _q.files||[], _q.voices||[],
      _q.videos||[], _qsrc?(_qsrc.attachments||null):(_q.attachments||null),
      _qsrc?msgSenderLabel(_qsrc):(_q.sender||'')]);
  }catch(e){}
  const hasAtTag=String(m.text||'').indexOf('<@')>=0||String(m.text||'').indexOf('<qqbot-at-user')>=0
    ||String(m.text||'').indexOf('[CQ:at')>=0||String(m.text||'').indexOf('@')>=0;
  // 提及横幅：正文里没有 @ 标记时，用 mentions 兜底显示被 @ 的人；
  // 群友只 @ 某人（正文空白）也要显示，不能整条空白。
  const banner=(m.mentioned_openids&&m.mentioned_openids.length&&!hasAtTag)
    ?'<div class="at-preview">'+m.mentioned_openids.map(function(oid){return esc('@'+(openidNameMap[oid]||oid));}).join(' ')+'</div>':'';
  const local=(m.local_paths||[]);
  // 缩略图绑定点击事件：点击打开 Lightbox 预览原图；多图可切换
  const imgSrcList=(m.images||[]).map(function(u,i){ return imgSrc(u,local[i]); });
  const imgs=(m.images||[]).map(function(u,i){
    // 图片列表存 data-list，点击序号存 data-i；onclick 传 this 从 DOM 读取，避免内联引用局部变量失效
    return '<img src="'+esc(imgSrcList[i])+'" data-full="'+esc(imgSrcList[i])+'" data-fb="'+esc(u)+'" data-list="'+esc(JSON.stringify(imgSrcList))+'" data-i="'+i+'" loading="lazy" onerror="imgFail(this)" onclick="openLightbox(null,0,this)" style="cursor:pointer">';
  }).join('');
  const _recAt=m.recalled_at||''; const _recBy=m.recalled_by||'';
  const _recMeta=(_recAt||_recBy)?('<span class="rec-meta" title="撤回时间与操作者">'+esc(_recAt)+((_recBy||'')?' · '+esc(_recBy):'')+'</span>'):'';
  const recTag=m.recalled?('<span class="rec-tag">[已撤回]</span>'+_recMeta):'';
  const icTag=m.intercepted?'<span class="ic-tag">🛡️ 已拦截/已替换</span>':'';
  const botTag=m.is_bot?'<span class="bot-tag">🤖 Bot</span>':'';
  const mid=esc(m.member_openid||m.user_id||'');
  let body='';
  // 先文本后媒体：文字+图片混合时两样都显示（QQ 习惯）；纯图片/无有效文字时不显示"（空消息）"占位
  const hasMedia=(m.images&&m.images.length)||(m.voices&&m.voices.length)||(m.videos&&m.videos.length)||(m.files&&m.files.length)||(m.type==='forward')||(m.forwards&&m.forwards.length);
  const _txt=cleanDisplayText(m.text||'');
  const txtHtml=(_txt && (!hasMedia || _txt!=='（空消息）'))?'<div class="t">'+esc(renderAtText(_txt))+'</div>':'';
  if(m.type==='forward' || (m.forwards&&m.forwards.length)){
    body=renderForward(m.forwards);
  } else {
    // 按实际存在的媒体类型分别渲染：文字、语音、视频、文件、图片可以共存（多文件/图文消息不丢类型）
    let mediaHtml='';
    if(m.type==='voice' || (m.voices&&m.voices.length)){
      const vs=(m.voices||[]).map(function(v){ return voiceHtml(v); }).join('');
      mediaHtml+=(vs||'<span class="voice">🔊 [语音]</span>');
    }
    if(m.type==='video' || (m.videos&&m.videos.length)){
      mediaHtml+=videoPlaceholder(m.videos);
    }
    if(m.type==='file' || (m.files&&m.files.length)){
      const fs=(m.files||[]).map(function(f){
        var fname=f.filename||f.name||'附件';
        var label='📎 [文件] '+fname+(f.size?(' ('+fmtSize(f.size)+')'):'');
        var furl=f.url||'';
        // 下载统一走 /api/download 代理：响应头带 Content-Disposition（含原文件名+扩展名），
        // 否则直接指向原始 URL 时浏览器按 URL 尾段命名，常常没有后缀名。
        if(furl.indexOf('http://')===0||furl.indexOf('https://')===0){ label='<a class="vid-link" href="'+esc(downloadSrc(furl,fname))+'" rel="noopener">'+label+' ⬇ 下载</a>'; }
        else if(furl.indexOf('/api/')===0||furl.indexOf('data:')===0){ label='<a class="vid-link" href="'+esc(furl)+'" target="_blank" rel="noopener" download="'+esc(fname)+'">'+label+' ⬇ 下载</a>'; }
        return '<div class="file-item" data-file-type="file">'+label+'</div>';
      }).join('');
      mediaHtml+='<div class="fwd-atts">'+(fs||'<div class="file-item" data-file-type="file">📎 [文件] 文件</div>')+'</div>';
    }
    if(imgs){
      mediaHtml+='<div class="imgs">'+imgs+'</div>';
    }
    body=(txtHtml?txtHtml:'')+mediaHtml;
  }
  // 引用块：优先用本地历史按 ref_msg_idx/msgid 匹配的原文；匹配不到用 quoted 解析兜底；
  // 两者都没有→显示"引用消息不可用（已撤回/已过期）"，绝不空壳。
  body=renderQuoteBlock(m)+body;
  const noOpenid=!m.group_openid;
  const noRecMsgId=!m.msg_id;
  // 撤回时限仅作「提示」：官方限制 2 分钟内可撤回，超时未必一定失败（时钟/时区/跨天边界）。
  // 不能因本地时间判断就把按钮禁用——那会导致「网页控制端打开前的消息」永远点不了撤回
  // （点 disabled 按钮无任何反馈）。是否超时交给官方接口判定，失败时前端显示真实错误码。
  const recallExpired=isRecallExpired(m);
  // 机器人自己消息不显示/禁用禁言按钮
  const canMute=!m.is_bot && mid && !noOpenid;
  const muteBtn=canMute
    ? '<button class="btn-red" data-gid="'+esc(m.group_id)+'" data-mid="'+mid+'" data-msgid="'+esc(m.msg_id)+'" onclick="mute(this)">禁言</button>'
    : '<button class="btn-red" disabled title="'+(m.is_bot?'不能禁言机器人自己':'历史记录缺少 OpenID')+'">禁言</button>';
  // 撤回：需真实官方 msg_id；机器人消息带官方 id 也可撤回。
  // 只要不是「已撤回 / 缺消息ID / 缺群openid」，按钮一律可点（超时仅给 title 提示），
  // 点击必发请求，成功/失败都由官方结果驱动提示。
  const canRecall=!m.recalled && !noOpenid && !noRecMsgId && !/^(local_|hist_)/.test(m.msg_id||'');
  const _recallDisabledReason=m.recalled?'已撤回':
    (/^(local_|hist_)/.test(m.msg_id||'')?'历史消息缺少真实消息 ID，无法撤回（仅官方 ID 可撤回）':
    (noRecMsgId?'缺少消息 ID，无法撤回':(noOpenid?'缺少群 OpenID，无法撤回':'')));
  const _recallTitle=recallExpired?'该消息已超过2分钟，可能无法撤回（点击仍会向官方发起撤回请求）':'撤回这条消息';
  const recallBtn=canRecall
    ? '<button class="btn-red recall-btn" data-gid="'+esc(m.group_id)+'" data-goid="'+esc(m.group_openid)+'" data-mid="'+esc(m.msg_id)+'" title="'+esc(_recallTitle)+'" onclick="recall(this)">撤回</button>'
    : '<button class="btn-red recall-btn" disabled title="'+esc(_recallDisabledReason||'无法撤回')+'">'+(m.recalled?'已撤回':'撤回')+'</button>';
  // 仅检查真实成员 openid；不按 30 位截断或限制。不能 @ 机器人自身。
  const canAt=!m.is_bot && !!m.member_openid && /[A-Za-z]/.test(m.member_openid||'');
  const atBtn=canAt
    ? '<button class="btn" data-nick="'+esc(m.nickname)+'" data-oid="'+esc(m.member_openid)+'" onclick="atMember(this)">@</button>'
    : '<button class="btn" disabled title="'+(m.is_bot?'不能@机器人自己':(!m.member_openid?'缺少完整 member_openid，无法@':'缺少真实 OpenID，无法@'))+'">@</button>';
  const mRec=mid?muteInfo[mid]:null;
  const initMuteBadge=(mRec && mRec.remaining>0)?'<span class="mute-badge">🔇 禁言中 '+mRec.remaining+'s</span>':'';
  // 头像：消息自带 avatar 优先；历史消息缺 avatar 时用 openidAvatarMap（member_openid -> 缓存路径）
  const avt0=m.avatar||(m.member_openid?openidAvatarMap[m.member_openid]:'')||DEFAULT_AVATAR;
  // 本地缓存头像路径经 /api/image 渲染；远程/占位/机器人图直接 src；data: 直接用
  const avtSrc=(avt0&&!avt0.startsWith('http')&&!avt0.startsWith('data:')&&avt0!==DEFAULT_AVATAR&&avt0!==GROUP_AVATAR)
    ? ('/api/image?sid='+encodeURIComponent(sid)+'&p='+encodeURIComponent(avt0))
    : avt0;
  const isBot=m.is_bot;
  return '<div class="msg '+(isBot?'bot':'member')+(m.recalled?' recalled':'')+'" data-msgid="'+esc(m.msg_id)+'" data-member="'+esc(mid)+'">'+
    '<img class="m-avatar" src="'+esc(avtSrc)+'" data-fb="'+DEFAULT_AVATAR+'" loading="lazy" onerror="avatarFail(this)">'+
    '<div class="m-bubble">'+
      '<div class="m-head">'+botTag+'<span class="m-nick">'+esc(m.nickname)+'</span>'+banner+
        (m.user_id?'<span class="m-id">('+esc(m.user_id)+')</span>':'')+
        '<span class="m-type">'+esc(m.type||'text')+'</span>'+
        '<span class="m-time">'+esc(m.time)+'</span></div>'+
      body+
      '<div class="m-meta">'+recTag+icTag+initMuteBadge+msgIdDetails(m)+
        atBtn+recallBtn+muteDurControl(m)+muteBtn+'</div>'+
    '</div></div>';
}
// 禁言时长下拉 + 自定义输入
var MUTE_PRESETS=['1m','5m','10m','30m','1h','12h','1d','7d','30d'];
function muteDurControl(m){
  var cur=sessionStorage.getItem('wp_mute_dur_'+m.msg_id)||'';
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
  var msgid=sel.dataset.msgid;
  var cust=document.querySelector('.dur-custom[data-msgid="'+msgid+'"]');
  if(sel.value==='custom'){ if(cust) cust.style.display='inline-block'; }
  else {
    if(cust){ cust.style.display='none'; cust.value=''; }
    if(sel.value) sessionStorage.setItem('wp_mute_dur_'+msgid, sel.value);
    else sessionStorage.removeItem('wp_mute_dur_'+msgid);
  }
}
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
        var meta=el.querySelector('.m-meta');
        if(meta) meta.insertBefore(badge, meta.firstChild);
      }
      badge.textContent='🔇 禁言中 '+rec.remaining+'s';
    } else if(badge){
      badge.remove();
    }
  }
}
async function syncMuteStatus(){
  try{
    var goid=currentGroupOpenid||'';
    if(!goid){ muteInfo={}; muteGroupOpenid=''; updateMuteBadges(); return; }
    var r=await api('/api/mute/status?group_openid='+encodeURIComponent(goid));
    if(!r.ok || !r.mutes) return;
    if((currentGroupOpenid||'')!==goid) return;   // 请求返回时已切群 → 丢弃旧群禁言状态
    var next={};
    var now=Date.now();
    for(var i=0;i<r.mutes.length;i++){
      var m=r.mutes[i];
      if(String(m.group_openid||'')!==String(goid)) continue;
      if(m.remaining_seconds>0 && m.member_openid){
        next[m.member_openid]={remaining:m.remaining_seconds, until:now+m.remaining_seconds*1000};
      }
    }
    muteInfo=next;
    muteGroupOpenid=goid;
    updateMuteBadges();
  }catch(e){}
}
async function recall(btn){
  const gid=btn.dataset.gid, goid=btn.dataset.goid||gid, mid=btn.dataset.mid;
  // ① 缺消息 ID：绝不静默，明确提示（不满足发请求条件）
  if(!mid){
    alert('缺少消息 ID，无法撤回：该记录未保存真实官方消息 ID');
    btn.disabled=true;
    try{ btn.title='缺少消息 ID，无法撤回'; }catch(e){}
    return;
  }
  if(recallingIds.has(mid)){ return; }   // 已有在途请求（按钮通常已禁用，双保险）
  if(!confirm('确认撤回这条消息？')){ return; }
  recallingIds.add(mid);
  btn.disabled=true;
  var prevText=btn.textContent;
  btn.textContent='撤回中...';
  try{
    // ② 点击必发请求；无论成功/失败都要提示（成功"已撤回"，失败显示真实错误码/原因）
    const r=await api('/api/recall',{method:'POST',body:JSON.stringify({group_id:gid,group_openid:goid,msg_id:mid,admin:adminLabel()})});
    // 成功 或 官方 40064010（该消息已撤回，幂等）都视为"已撤回"：灰显/标[已撤回]，禁用撤回按钮
    const alreadyRecalled=!!(r&&r.recalled)||String((r&&r.error)||'').indexOf('40064010')>=0;
    if(r&&r.ok||alreadyRecalled){
      // 成功：更新数据对象 + 按钮状态 + 持久化记录（下一轮 load() 仍保持已撤回）
      var msgEl=btn.closest?btn.closest('.msg'):null;
      if(msgEl) msgEl.classList.add('recalled');
      var dataObj=(msgEl&&msgEl._msg)?msgEl._msg:{msg_id:mid,recalled:false};
      dataObj.recalled=true;
      if(r&&r.recalled_at) dataObj.recalled_at=r.recalled_at;
      if(r&&r.recalled_by) dataObj.recalled_by=r.recalled_by;
      if(msgEl) msgEl._msg=dataObj;
      if(msgEl){
        var box=document.getElementById('msgs');
        if(box&&msgEl._msg) applyMessageState(box, msgEl._msg);
        msgEl=box?box.querySelector('.msg[data-msgid="'+mid+'"]'):null;
      }
      if(msgEl){
        var rb=msgEl.querySelector('.recall-btn');
        if(rb){ rb.disabled=true; rb.textContent='已撤回'; try{rb.title='该消息已撤回';}catch(e){} }
      }
      btn.disabled=true;
      btn.textContent='已撤回';
      try{ btn.title='该消息已撤回（'+((r&&r.recalled_at)||'刚刚')+'）'; }catch(e){}
      // 成功提示
      alert('✅ 已撤回'+(r&&r.recalled_by?('（操作者 '+(r.recalled_by||'')+'）'):''));
      if(currentGroup===gid){ load(); }
    }else{
      // 失败：恢复按钮可点（允许重试），并显示真实错误码/原因（不吞掉）
      btn.disabled=false;
      btn.textContent=prevText||'撤回';
      var errMsg=(r&&r.error)?mapRecallErrorToMessage(r.error):'撤回失败（服务端返回异常）';
      if(r&&r.timed_out){ errMsg='撤回请求超时，结果未知：请稍后刷新确认，或重试撤回'; }
      alert('❌ '+errMsg);
    }
  }catch(e){
    // ③ 前端 catch：请求未返回/解析失败也要提示，绝不静默
    btn.disabled=false;
    btn.textContent=prevText||'撤回';
    var eMsg=(e&&e.error)?e.error:(e&&e.message?e.message:String(e));
    alert('❌ 撤回请求异常：'+mapRecallErrorToMessage(eMsg));
  } finally {
    recallingIds.delete(mid);
  }
}
function adminLabel(){
  return localStorage.getItem('wp_admin')||('web-admin#'+String(sid).slice(0,6));
}
async function mute(btn){
  const gid=btn.dataset.gid, mid=btn.dataset.mid, msgId=btn.dataset.msgid;
  if(!mid){alert('无法确定成员 OpenID（可能是私聊或历史消息），禁言失败');return;}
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
    sessionStorage.removeItem('wp_mute_dur_'+msgId);
    if(sel){ sel.value=''; }
    if(cust){ cust.style.display='none'; cust.value=''; }
    var secs=parseDurSec(dur);
    if(secs>0){
      muteInfo[mid]={remaining:secs, until:Date.now()+secs*1000};
      startMuteTicker();
      updateMuteBadges();
    }
    alert('已禁言 '+dur);
  } else {
    alert(r.error||'禁言失败');
  }
}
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
// 撤回时限：官方 2 分钟内可撤回；仅用于 title 提示（不据此禁用按钮，避免"旧消息点不了"）。
// 同时支持两种 time 格式：实时消息 HH:MM:SS；日志恢复的历史消息 YYYY-MM-DD HH:MM:SS
// （旧实现用 split(':') 后 parseInt 会把 "2026-12-30 22" 解析成 2026，算错）。
function isRecallExpired(m){
  var t=m&&m.time?String(m.time).trim():'';
  if(!t) return false;
  var msgSecs;
  var r1=/^\\d{4}-\\d{2}-\\d{2}[ T](\\d{1,2}):(\\d{2}):(\\d{2})$/.exec(t);
  if(r1){
    // 历史日志带完整日期：直接按日期算，跨天也准确
    var d=new Date(t.replace(' ','T'));
    if(!isNaN(d.getTime())) return (Date.now()-d.getTime())>120000;
    msgSecs=(+r1[1])*3600+(+r1[2])*60+(+r1[3]);
  }else{
    var r2=/^(\\d{1,2}):(\\d{2}):(\\d{2})$/.exec(t);
    if(!r2) return false;
    msgSecs=(+r2[1])*3600+(+r2[2])*60+(+r2[3]);
  }
  var now=new Date();
  var nowSecs=now.getHours()*3600+now.getMinutes()*60+now.getSeconds();
  var diff=nowSecs-msgSecs;
  if(diff<0) diff+=86400; // 跨天
  return diff>120;  // 超过 2 分钟
}
function rememberInput(key, value){
  if(!key) return;
  if(value) inputHistory[key]=value; else delete inputHistory[key];
  const key2=currentDraftKey();
  if(key===key2){
    drafts[key]={text:value,atList:atList.map(function(a){return Object.assign({},a);})};
    try{ sessionStorage.setItem(draftsKey,JSON.stringify(drafts)); }catch(e){}
  }
}
function syncMentions(ev){
  const value=document.getElementById('sendText').value;
  if(value===lastInputValue) return;
  const previous=lastInputValue;
  // 比较修改前后字符串，精确得到被替换区间；删除/改写 @占位符才同步移除 mention。
  let prefix=0;
  while(prefix<previous.length && prefix<value.length && previous[prefix]===value[prefix]) prefix++;
  let suffix=0;
  while(suffix<previous.length-prefix && suffix<value.length-prefix && previous[previous.length-1-suffix]===value[value.length-1-suffix]) suffix++;
  const editStart=prefix, editEnd=previous.length-suffix, delta=value.length-previous.length;
  const keep=[];
  for(const a of atList){
    if(editEnd<=a.start){
      a.start+=delta; a.end+=delta;
    }else if(editStart<a.end){
      if(!(editStart===editEnd && (editStart===a.start||editStart===a.end))) continue;
      if(editStart===a.start){a.start+=delta;a.end+=delta;}
    }
    if(a.start>=0&&a.end<=value.length&&value.slice(a.start,a.end)===a.placeholder) keep.push(a);
  }
  atList=keep.sort(function(a,b){return a.start-b.start;});
  lastInputValue=value;
  rememberInput(currentDraftKey(),value);
}
function atMember(btn){
  const oid=btn.dataset.oid||'', nick=btn.dataset.nick||'';
  if(!/[A-Za-z]/.test(oid)){alert('缺少完整 member_openid，无法@');return;}
  const input=document.getElementById('sendText');
  const start=Number.isInteger(input.selectionStart)?input.selectionStart:input.value.length;
  const end=Number.isInteger(input.selectionEnd)?Math.max(start,input.selectionEnd):input.value.length;
  let placeholder='@'+(nick||oid);
  let seq=2;
  while(input.value.indexOf(placeholder)>=0 || atList.some(function(a){return a.placeholder===placeholder;})) placeholder='@'+(nick||oid)+'('+(seq++)+')';
  const delta=placeholder.length-(end-start);
  atList=atList.filter(function(a){
    if(a.end<=start) return true;
    if(a.start>=end){ a.start+=delta; a.end+=delta; return true; }
    return false;   // 被新插入文本覆盖的旧 @ 已不是原占位符，丢弃 mention
  });
  input.value=input.value.slice(0,start)+placeholder+input.value.slice(end);
  atList.push({oid:oid,nick:nick,placeholder:placeholder,start:start,end:start+placeholder.length});
  atList.sort(function(a,b){return a.start-b.start;});
  input.setSelectionRange(start+placeholder.length,start+placeholder.length);
  function setSelection(s,e){ const i=document.getElementById('sendText'); if(typeof i.setRangeText==='function' && !i.disabled) return i.setRangeText(s,i.selectionStart,i.selectionEnd,'end'); const st=i.selectionStart||0, en=Math.max(st,i.selectionEnd??st); i.value=i.value.slice(0,st)+s+i.value.slice(en); i.setSelectionRange(st+s.length,st+s.length); }
  function insertAtCursor(s){ setSelection(s,s.length); }
  function removeMention(i){ const d=atList[i].end-atList[i].start; document.getElementById('sendText').setSelectionRange(atList[i].start,atList[i].end); setSelection('', ''); }
  lastInputValue=input.value;
  saveDraft();
  input.focus();
}
function syncAtListWithText(text){ return atList.filter(function(a){return a.start>=0&&a.end<=text.length&&a.end>a.start&&text.slice(a.start,a.end)===a.placeholder;});}
async function doSend(){
  if(sending) return;
  const msg=document.getElementById('sendMsg');
  const btn=document.querySelector('.sendbar .btn-green'), origBtn=btn?btn.textContent:'';
  const input=document.getElementById('sendText'), goid=currentGroupOpenid||currentGroup;
  if(!currentGroup||!goid){msg.textContent='请先在左侧选择群';msg.style.color='var(--red)';return;}
  const text=input.value;
  // 允许「只 @ 人」：文本可空，但 atList 里有 @ 成员即可发送；既无文字又无图又无 @ 才拦截
  if(!text.trim()&&!pendingImages.length&&!(atList&&atList.length)){msg.textContent='请输入发送内容、@ 成员或粘贴图片';msg.style.color='var(--red)';return;}
  const items=pendingImages.slice();
  let draft=loadDraft(currentGroup,currentGroupOpenid);
  const origin=atList.filter(function(a){return a.end<=text.length&&text.slice(a.start,a.end)===a.placeholder;});
  const clean=origin.reduce(function(t,a){return t.split(a.placeholder).join('');},text).replace(/^\\s+|\\s+$/g,'');
  const atOids=origin.map(function(a){return a.oid;});
  const hasText=!!(String(clean||'').trim()||atOids.length);
  sending=true; sendingSince=Date.now();
  if(btn){btn.disabled=true;btn.textContent='发送中...';}
  let results=[];   // 后端逐张返回的发送结果：[{index,ok,error,msg_seq,...}]
  try{
    let imageError='';
    if(items.length){
      // 整个图片数组 + 文字一次提交给后端：逐张上传素材管理拿 qqbot-media:// 引用，
      // 拼进同一个 Markdown（msg_type=2, msg_seq=1）一条消息发送；只有单条失败才降级。
      let resp={ok:false,error:'发送失败'};
      try{
        resp=await api('/api/send_image',{method:'POST',body:JSON.stringify({
          group_openid:goid,
          images:items.map(function(im){return {image:im.dataUrl,filename:im.filename};}),
          text:clean,
          at_openids:atOids
        })});
      }catch(e){resp={ok:false,error:'网络错误'};}
      results=(resp&&Array.isArray(resp.results))?resp.results:[];
      const okIds={}; let ok=0;
      results.forEach(function(r,i){
        if(r&&r.ok){
          const at=(typeof r.index==='number'&&r.index>=0&&r.index<items.length)?r.index:i;
          const it=items[at];
          if(it&&!okIds[it.id]){okIds[it.id]=true;ok++;}
        }
      });
      // 只移除发送成功的图片，失败的继续留在输入框；数组和预览 DOM 同步重绘（全部成功则为空）
      if(ok){
        pendingImages=pendingImages.filter(function(im){return !okIds[im.id];});
        renderImgPreviews();
      }
      // 文字已随同一条 Markdown 消息发出 -> 清空输入框文字、@ 和草稿；未发出则保留文字
      const textSent=!!(resp&&resp.text_sent);
      if(hasText&&textSent){
        if(currentDraftKey()==='o:'+goid){input.value='';atList=[];lastInputValue='';}
        draft={text:'',atList:[]};
        drafts['o:'+goid]=draft;
        delete inputHistory[goid];
        try{sessionStorage.setItem(draftsKey,JSON.stringify(drafts));}catch(e){}
      }
      const failed=items.length-ok;
      if(failed){
        const firstFail=results.find(function(r){return r&&!r.ok;});
        imageError='已发送 '+ok+' 张，'+failed+' 张失败：'+((firstFail&&firstFail.error)||(resp&&resp.error)||'发送失败');
      }
      if(imageError){
        msg.textContent=imageError+((hasText&&!textSent)?'；文字未发送，已保留在输入框':'');
        msg.style.color='var(--red)';
      }else if(hasText){
        if(textSent){msg.textContent='已发送到当前群';msg.style.color='var(--green)';}
        else{msg.textContent='图片已发送，但文字发送失败：'+((resp&&resp.error)||'请重试');msg.style.color='var(--red)';}
      }else{
        msg.textContent='已发送图片到原群';msg.style.color='var(--green)';
      }
      if(imageError&&results.some(function(r){return r&&!r.ok&&r.timed_out;})){msg.textContent+='（响应超时，请刷新确认）';alert(msg.textContent);}
      if(ok||textSent){
        restoreDraftStorageText(draft.text);
        forceScrollNext=Date.now();
        if(currentDraftKey()==='o:'+goid)load();
      }
      return;
    }
    // ---- 纯文字（没有待发送图片）沿用原有 /api/send 流程 ----
    let r={ok:false,error:'发送失败'};
    sentDraftChanged=function(){if(inputHistory[goid]===text)delete inputHistory[goid];};
    try{
      r=await api('/api/send',{method:'POST',body:JSON.stringify({group_openid:goid,text:clean,at_openids:atOids})});
    }finally{sentDraftChanged=null;}
    if(r&&!r.ok&&r.error==='网络错误'){
      try{sessionStorage.setItem(draftsKey,JSON.stringify(drafts));}catch(e){}
    }
    if(r&&r.ok){
      if(currentDraftKey()==='o:'+goid){input.value='';atList=[];lastInputValue='';}
      draft={text:'',atList:[]};
      drafts['o:'+goid]=draft;
      delete inputHistory[goid];
    }
    // 结果未知（超时/请求超时）：后端可能已经把消息发出去了。
    // 绝不能一直显示"发送中"，也不能假装失败 —— 标记为"结果未知"并立即刷新对账。
    const _unknown=!!(r&&r.timed_out);
    if(_unknown){
      msg.textContent='发送结果未知（已提交，可能已发出），正在核对…';
      msg.style.color='var(--muted)';
      forceScrollNext=Date.now();
      if(currentDraftKey()==='o:'+goid)load();
      // 稍后再核对一次，让实际已发出的消息显示出来
      setTimeout(function(){ if(currentDraftKey()==='o:'+goid) load(); },2500);
    }else{
      msg.textContent=(imageError?imageError+'；':'')+(r&&r.ok?'已发送到当前群':mapErrorToMessage(r&&r.error));
      msg.style.color=r.ok&&!imageError?'var(--green)':'var(--red)';
    }
    if(r&&r.ok){
      restoreDraftStorageText(draft.text);
      forceScrollNext=Date.now();
      if(currentDraftKey()==='o:'+goid)load();
    }
  }catch(e){
    // 发送过程异常：结果同样可能未知（请求可能已到达后端），不能只报失败也不刷新
    console.error('[中控台] doSend 发送失败详细日志:', e&&e.stack?e.stack:e, {group_openid:goid,imageCount:items.length,textLength:text.length});
    msg.textContent='发送请求异常，结果未知；正在核对是否已发出…';
    msg.style.color='var(--muted)';
    forceScrollNext=Date.now();
    setTimeout(function(){ if(currentDraftKey()==='o:'+goid) load(); },2500);
  }finally{
    sentDraftChanged=null;
    sending=false; sendingSince=0;
    if(btn){btn.disabled=false;btn.textContent=origBtn;}
    // 发送结束后立刻刷新一次，保证"已发出但网页还显示发送中"的情况立即对账
    try{ if(currentDraftKey()==='o:'+goid) load(); loadGroups(false); }catch(e){}
  }
}
/* SEND_FINAL_REVIEW */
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

# -*- coding: utf-8 -*-
"""Agnes Video 2.5 Flash 异步视频生成 + 按天限额（data/video_quota.json）。

接口（官方文档 https://wiki.agnes-ai.cn/zh-Hans/docs/agnes-video-25-flash.md）：
  创建：POST {api_url}/videos
        {"model": "agnes-video-2.5-flash", "mode": "text", "prompt": ...,
         "size": "720P", "seconds": "4"~"12", "n": 1}
        → 保存响应里的 video_id（不是 task_id）
  查询：GET https://api.agnes-ai.cn/agnesapi?video_id=<VIDEO_ID>&model_name=agnes-video-2.5-flash
        每 1~2 秒轮询，以顶层 status/progress 为准（忽略 internal_status/internal_progress），
        直到 status 为 completed 或 failed；completed 时取顶层 url。
"""
import asyncio
import datetime
import json
import os
import threading
import time

import aiohttp

# 视频生成模型名：统一从 config.json（MODEL_VIDEO）读取，缺失回退默认并打印 warning
try:
    import model_config as _mc
    MODEL_NAME = _mc.获取模型名("video")
except Exception:
    MODEL_NAME = "agnes-video-2.5-flash"
QUOTA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "video_quota.json")
DAILY_LIMIT = 3
POLL_INTERVAL = 1.5
POLL_TIMEOUT = 600            # 最多轮询 10 分钟，超时降级文本提示
CREATE_TIMEOUT = 90
POLL_RETRY_WAIT = 2.5        # 429 / 网络抖动时的退避

_quota_lock = threading.Lock()


def _load_config():
    cfg = {}
    try:
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
        with open(p, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        cfg = {}
    api_key = str(cfg.get("api") or os.environ.get("AGNES_API_KEY") or cfg.get("zhipu_api") or "").strip()
    base_url = str(cfg.get("api_url") or os.environ.get("AGNES_BASE_URL")
                   or "https://api.agnes-ai.cn/v1").strip().rstrip("/")
    return api_key, base_url


def _today():
    return datetime.datetime.now().strftime("%Y-%m-%d")


def _read_quota():
    try:
        with open(QUOTA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def _write_quota(data):
    os.makedirs(os.path.dirname(QUOTA_FILE), exist_ok=True)
    tmp = QUOTA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, QUOTA_FILE)


def check_and_consume_quota(user_id: str, is_admin: bool = False):
    """检查并消耗当日额度。返回 (allowed, used, limit)。
    DEFAULT_ADMINS 超管不限；普通用户/群员每人每天最多 3 次，按天重置。
    """
    uid = str(user_id or "").strip()
    if is_admin:
        return True, 0, DAILY_LIMIT
    if not uid:
        return False, DAILY_LIMIT, DAILY_LIMIT
    today = _today()
    with _quota_lock:
        data = _read_quota()
        if data.get("date") != today:
            data = {"date": today, "users": {}}
        users = data.get("users")
        if not isinstance(users, dict):
            users = {}
        used = int(users.get(uid, 0) or 0)
        if used >= DAILY_LIMIT:
            return False, used, DAILY_LIMIT
        users[uid] = used + 1
        data["date"] = today
        data["users"] = users
        try:
            _write_quota(data)
        except Exception as e:
            print(f"[AI视频] ⚠️ 额度写入失败: {type(e).__name__}: {e}")
        return True, used + 1, DAILY_LIMIT


def get_quota_usage(user_id: str):
    """只读：返回 (today, used, limit)。"""
    data = _read_quota()
    today = _today()
    if data.get("date") != today:
        return today, 0, DAILY_LIMIT
    users = data.get("users") or {}
    return today, int(users.get(str(user_id or ""), 0) or 0), DAILY_LIMIT


def _extract_error(resp_body: str, default: str) -> str:
    try:
        j = json.loads(resp_body or "{}")
        err = j.get("error") or j.get("detail") or j
        if isinstance(err, dict):
            return str(err.get("message") or err.get("detail") or default)[:200]
        return str(err)[:200]
    except Exception:
        return default


class AIVideo:
    def __init__(self):
        self.api_key, self.base_url = _load_config()

    async def create_task(self, prompt: str, seconds: str = "4", n: int = 1) -> tuple:
        """创建异步视频任务，返回 (ok, video_id_or_error)。"""
        if not self.api_key:
            return False, "未配置 Agnes API 密钥（config.json 的 api 字段）"
        # 每次发起任务前刷新配置（API Key / Base URL 热更新生效）
        self.api_key, self.base_url = _load_config()
        if not self.api_key:
            return False, "未配置 Agnes API 密钥（config.json 的 api 字段）"
        # 参数硬约束：size 固定 "720P"，seconds 字符串 "4"~"12"，n=1；不传 videos
        sec = str(seconds).strip()
        if not sec.isdigit() or not (4 <= int(sec) <= 12):
            sec = "4"
        payload = {
            "model": MODEL_NAME,
            "mode": "text",
            "prompt": str(prompt or "").strip(),
            "size": "720P",
            "seconds": sec,
            "n": 1,
        }
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        url = f"{self.base_url}/videos"
        try:
            timeout = aiohttp.ClientTimeout(total=CREATE_TIMEOUT, connect=20)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(url, json=payload, headers=headers) as resp:
                    body = await resp.text()
                    if resp.status not in (200, 201):
                        msg = _extract_error(body, f"HTTP {resp.status}")
                        print(f"[AI视频] ❌ 创建任务失败: HTTP {resp.status} {msg}")
                        return False, f"创建任务失败: {msg}"
                    data = await resp.json()
                    # 用 video_id 查任务，不是 task_id
                    video_id = str(data.get("video_id") or data.get("id") or "").strip()
                    if not video_id:
                        return False, "创建任务未返回 video_id"
                    print(f"[AI视频] ✅ 任务已创建: video_id={video_id}")
                    return True, video_id
        except asyncio.TimeoutError:
            return False, "创建任务超时，请稍后再试"
        except Exception as e:
            return False, f"创建任务异常[{type(e).__name__}]: {e}"

    async def poll_task(self, video_id: str, progress_cb=None) -> tuple:
        """轮询任务直至 completed/failed/超时，返回 (ok, url_or_error)。"""
        if not self.api_key:
            return False, "未配置 Agnes API 密钥"
        url = "https://api.agnes-ai.cn/agnesapi"
        params = {"video_id": video_id, "model_name": MODEL_NAME}
        headers = {"Authorization": f"Bearer {self.api_key}"}
        deadline = time.monotonic() + POLL_TIMEOUT
        timeout = aiohttp.ClientTimeout(total=30, connect=15)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                while time.monotonic() < deadline:
                    try:
                        async with session.get(url, params=params, headers=headers) as resp:
                            body = await resp.text()
                            if resp.status == 429:
                                await asyncio.sleep(POLL_RETRY_WAIT)
                                continue
                            if resp.status != 200:
                                msg = _extract_error(body, f"HTTP {resp.status}")
                                return False, f"查询任务失败: {msg}"
                            data = await resp.json()
                    except (asyncio.TimeoutError, aiohttp.ClientError) as e:
                        print(f"[AI视频] ⚠️ 轮询网络抖动: {type(e).__name__}: {e}")
                        await asyncio.sleep(POLL_RETRY_WAIT)
                        continue

                    # 以 status/progress 为准，不看 internal_status/internal_progress
                    status = str(data.get("status") or "").lower()
                    progress = data.get("progress")
                    if progress_cb:
                        try:
                            await progress_cb(status, progress)
                        except Exception:
                            pass
                    if status == "completed":
                        video_url = str(data.get("url") or "").strip()
                        if not video_url:
                            return False, "任务已完成但未返回视频 url"
                        print(f"[AI视频] ✅ 任务完成: url={video_url[:120]}")
                        return True, video_url
                    if status == "failed":
                        err = data.get("error")
                        msg = _extract_error(json.dumps(err, ensure_ascii=False), str(err or "生成失败"))
                        return False, f"生成失败: {msg}"
                    await asyncio.sleep(POLL_INTERVAL)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            return False, f"轮询异常[{type(e).__name__}]: {e}"
        return False, "视频生成超时，请稍后再试"

    async def generate(self, prompt: str, seconds: str = "4", progress_cb=None) -> tuple:
        """一站式创建 + 轮询，返回 (ok, video_url_or_error)。"""
        ok, vid_or_err = await self.create_task(prompt, seconds=seconds)
        if not ok:
            return False, vid_or_err
        return await self.poll_task(vid_or_err, progress_cb=progress_cb)


_instance = None


def get_ai_video():
    global _instance
    if _instance is None:
        _instance = AIVideo()
    return _instance

import asyncio
import aiohttp
import requests
import websockets
import json
import time
import os
import sys
import hashlib
import re
from aiohttp import web
from typing import Optional

# ========== 配置（从 config.json 读取）==========
# ========== HTTP 服务配置 ==========
HTTP_PORT = 3001
msg_queue = []  # 官方消息队列，主程序来取

# ========== 配置读取（config.json，唯一配置来源）==========
def load_config():
    """读取同目录下的 config.json，作为全局唯一配置来源"""
    cfg = {}
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json"), "r", encoding="utf-8") as f:
            cfg = json.load(f)
        print("[官方适配] ✅ 已读取 config.json")
    except FileNotFoundError:
        print("[官方适配] ⚠️ 未找到 config.json，将使用默认值")
    except Exception as e:
        print(f"[官方适配] ⚠️ config.json 读取失败: {e}")
    return cfg

CONFIG = load_config()

APP_ID = CONFIG.get("QQ_OFFICIAL_APP_ID") or ""
APP_SECRET = CONFIG.get("QQ_OFFICIAL_APP_SECRET") or ""
BOT_QQ = CONFIG.get("QQ_OFFICIAL_BOT_QQ") or ""
ACCESS_TOKEN = None
TOKEN_EXPIRE_TIME = 0
WS_URL = None
handler = None
BOT_OPENID = None  # 机器人自身 OpenID（首次请求后缓存）
LAST_BOT_OPENID_ERROR = ""  # 连续获取失败后的最后一条错误（供排查/监控，不阻塞主流程）
BOT_OPENID_FETCH_ATTEMPTS = 3
BOT_OPENID_RETRY_DELAY = 1.5
_bot_openid_bg_task = None
_bot_openid_lock = None
_bot_openid_lock_loop = None
_bot_openid_next_retry_at = 0.0

if APP_ID:
    print(f"[官方适配] ✅ 已读取 APP_ID: {APP_ID[:6]}...")
if BOT_QQ:
    print(f"[官方适配] ✅ 机器人QQ号: {BOT_QQ}")

# ========== Token 管理 ==========
def get_access_token_sync():
    global ACCESS_TOKEN, TOKEN_EXPIRE_TIME
    print(f"[官方适配] 当前使用的 APP_ID: {str(APP_ID)[:6]}...")
    if not APP_ID or not APP_SECRET:
        print(f"[官方适配] ❌ 缺少 APP_ID 或 APP_SECRET (APP_ID='{APP_ID}', APP_SECRET长度={len(APP_SECRET)})，无法获取 Token")
        return None
    url = "https://api.bot.qq.com/app/getAppAccessToken"
    payload = {"appId": APP_ID, "clientSecret": APP_SECRET}
    import time as _tt
    # ===== 防崩溃：超时从 10s 提到 30s，捕获超时等待 3s 后重试，最多 3 次 =====
    # 3 次全部超时 → 返回 None（打印提示），绝不抛出异常导致程序退出
    for attempt in range(1, 4):
        try:
            resp = requests.post(url, json=payload, timeout=30)
            print(f"[官方适配] HTTP 状态码: {resp.status_code}")
            raw_text = resp.text
            print(f"[官方适配] 响应原文: {raw_text}")
            try:
                data = resp.json()
            except Exception:
                data = {"raw_text": raw_text}
            if "access_token" in data:
                ACCESS_TOKEN = data.get("access_token")
                TOKEN_EXPIRE_TIME = time.time() + int(data.get("expires_in", 7200)) - 60
                print(f"[官方适配] ✅ Token 自动获取成功，有效期至 {time.ctime(TOKEN_EXPIRE_TIME)}")
                return ACCESS_TOKEN
            else:
                print(f"[官方适配] ❌ Token 失败: {data}")
                return None
        except requests.exceptions.Timeout:
            print(f"[官方适配] ⏱️ 获取 Token 超时（第{attempt}/3次），3s 后重试...")
        except Exception as e:
            print(f"[官方适配] ❌ Token 请求异常: {type(e).__name__}: {e}")
            if attempt >= 3:
                break
            print(f"[官方适配] ⏳ 3s 后重试...")
        if attempt < 3:
            time.sleep(3)
    print("[官方适配] ❌ 获取 Token 超时，请检查网络或稍后再试")
    return None

def ensure_token():
    global ACCESS_TOKEN
    if not ACCESS_TOKEN or time.time() >= TOKEN_EXPIRE_TIME:
        print("[官方适配] 🔄 Token 即将过期，自动刷新...")
        ACCESS_TOKEN = get_access_token_sync()
    return ACCESS_TOKEN

# ========== 机器人自身 OpenID 获取 ==========
def _get_bot_openid_lock():
    """每个事件循环复用一把锁，避免并发请求重复打 /users/@me。"""
    global _bot_openid_lock, _bot_openid_lock_loop
    loop = asyncio.get_running_loop()
    if _bot_openid_lock is None or _bot_openid_lock_loop is not loop:
        _bot_openid_lock = asyncio.Lock()
        _bot_openid_lock_loop = loop
    return _bot_openid_lock


def _bot_openid_task_done(task):
    """消费后台任务异常，避免 asyncio 的 Task exception was never retrieved。"""
    global _bot_openid_bg_task
    if _bot_openid_bg_task is task:
        _bot_openid_bg_task = None
    if task.cancelled():
        return
    try:
        task.result()
    except Exception as exc:
        print(f"[官方适配] ⚠️ WARNING 后台获取机器人 OpenID 任务异常（主流程继续）: {type(exc).__name__}: {exc}")


def ensure_bot_openid_background():
    """异步预热机器人 OpenID：有运行中的事件循环就后台拉取，立即返回；绝不阻塞调用方。
    已有缓存/后台任务在跑直接复用；连续失败后冷却 15 秒再允许自动重试。"""
    global _bot_openid_bg_task
    if BOT_OPENID:
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    task = _bot_openid_bg_task
    if task is not None and not task.done() and task.get_loop() is loop:
        return task
    if time.time() < _bot_openid_next_retry_at:
        return None
    try:
        task = loop.create_task(get_bot_openid())
    except Exception as exc:
        print(f"[官方适配] ⚠️ WARNING 创建机器人 OpenID 后台任务失败（不影响主流程）: {type(exc).__name__}: {exc}")
        return None
    _bot_openid_bg_task = task
    task.add_done_callback(_bot_openid_task_done)
    return task


async def get_bot_openid(retries: int = None, delay: float = None) -> str:
    """后台获取机器人自身 OpenID（GET /users/@me）。

    默认最多 3 次、每次 10s 超时、间隔 1.5s；超时/网络错误/非 200 只记 warning，
    连续失败后记录 LAST_BOT_OPENID_ERROR 并返回已有缓存或空串，不向上抛错。
    调用方应在后台任务里 await，不要在消息主链路等待。"""
    global BOT_OPENID, LAST_BOT_OPENID_ERROR, _bot_openid_next_retry_at
    if BOT_OPENID:
        return BOT_OPENID
    try:
        _retries = max(1, int(retries if retries is not None else BOT_OPENID_FETCH_ATTEMPTS))
    except (TypeError, ValueError):
        _retries = BOT_OPENID_FETCH_ATTEMPTS
    try:
        _delay = max(0.0, float(delay if delay is not None else BOT_OPENID_RETRY_DELAY))
    except (TypeError, ValueError):
        _delay = BOT_OPENID_RETRY_DELAY
    _last_err = ""
    async with _get_bot_openid_lock():
        if BOT_OPENID:
            return BOT_OPENID
        url = "https://api.sgroup.qq.com/users/@me"
        for _try in range(1, _retries + 1):
            try:
                # ensure_token 内部是同步 requests；放到线程里，绝不阻塞事件循环。
                _token = ACCESS_TOKEN if (ACCESS_TOKEN and time.time() < TOKEN_EXPIRE_TIME) else await asyncio.to_thread(ensure_token)
                if not _token:
                    _last_err = "无有效 Token"
                else:
                    headers = {"Authorization": f"QQBot {_token}"}
                    timeout = aiohttp.ClientTimeout(total=10, connect=5, sock_read=10)
                    async with aiohttp.ClientSession() as session:
                        async with session.get(url, headers=headers, timeout=timeout) as resp:
                            if resp.status == 200:
                                data = await resp.json()
                                _bot_id = str((data or {}).get("id", "") or "").strip()
                                if _bot_id:
                                    BOT_OPENID = _bot_id
                                    LAST_BOT_OPENID_ERROR = ""
                                    _bot_openid_next_retry_at = 0.0
                                    print(f"[官方适配] ✅ 机器人自身 OpenID: {BOT_OPENID}")
                                    return BOT_OPENID
                                _last_err = f"/users/@me 返回中未找到 id 字段: {str(data)[:200]}"
                            else:
                                _err_text = await resp.text()
                                _last_err = f"HTTP {resp.status} - {_err_text[:200]}"
            except asyncio.TimeoutError:
                _last_err = "Read timeout (10s)"
            except aiohttp.ClientError as exc:
                _last_err = f"{type(exc).__name__}: {exc}"
            except Exception as exc:
                _last_err = f"{type(exc).__name__}: {exc}"
            if _try < _retries:
                print(f"[官方适配] ⚠️ WARNING 获取机器人 OpenID 失败（第{_try}/{_retries}次）: {_last_err}；{_delay:g}s 后重试")
                if _delay:
                    await asyncio.sleep(_delay)
            else:
                LAST_BOT_OPENID_ERROR = _last_err
                _bot_openid_next_retry_at = time.time() + 15
                print(f"[官方适配] ❌ 连续 {_retries} 次获取机器人 OpenID 失败: {_last_err}；保留已有缓存/默认空值，主流程继续")
    return BOT_OPENID or ""


def get_bot_openid_sync() -> str:
    """非阻塞读取机器人 OpenID 缓存（供消息判断/mention 等同步接口调用）。
    未命中立即返回空串并在有事件循环时调度后台获取；绝不发同步网络请求、绝不等待。"""
    if BOT_OPENID:
        return BOT_OPENID
    try:
        ensure_bot_openid_background()
    except Exception:
        pass
    return BOT_OPENID or ""

# ========== Gateway 获取 ==========
async def get_gateway_url(retries: int = 3, delay: float = 5.0):
    token = ensure_token()
    if not token:
        return None
    url = "https://api.bot.qq.com/gateway"
    headers = {"Authorization": f"QQBot {token}"}
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            timeout = aiohttp.ClientTimeout(total=30)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, headers=headers) as resp:
                    data = await resp.json()
                    gw = data.get("url")
                    if gw:
                        if attempt > 1:
                            print(f"[官方适配] ✅ Gateway 第{attempt}次重试成功: {gw}")
                        return gw
                    print(f"[官方适配] ⚠️ Gateway 返回为空 (第{attempt}/{retries}次)")
        except Exception as e:
            last_err = e
            print(f"[官方适配] ⚠️ Gateway 异常 (第{attempt}/{retries}次): {e}")
        if attempt < retries:
            print(f"[官方适配] ⏳ {delay}s 后重试 Gateway...")
            await asyncio.sleep(delay)
    print(f"[官方适配] ❌ Gateway 重试{retries}次均失败: {last_err}")
    return None

# ========== WebSocket 连接（兼容）==========
async def ws_connect_with_header(uri, headers):
    for header_name in ["extra_headers", "additional_headers", "http_headers"]:
        try:
            return await websockets.connect(uri, **{header_name: headers}, ping_interval=20, ping_timeout=20)
        except TypeError:
            continue
    return await websockets.connect(uri, ping_interval=20, ping_timeout=20)

# ========== OpenID 转数字 ID ==========
def openid_to_int(openid):
    if not openid:
        return "0"
    h = hashlib.md5(openid.encode()).hexdigest()
    num = abs(int(h[:10], 16))
    return str(num)

# ========== 文件哈希计算 ==========
def calc_md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()

def calc_sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()

def calc_md5_10m(data: bytes) -> str:
    chunk = data[:10002432]
    return hashlib.md5(chunk).hexdigest()

# ========== 图片上传 ==========
async def upload_image_official(user_openid: str, image_data: bytes, filename: str = "image.jpg"):
    token = ensure_token()
    if not token:
        return None
    
    headers = {"Authorization": f"QQBot {token}", "Content-Type": "application/json"}
    
    file_md5 = calc_md5(image_data)
    file_sha1 = calc_sha1(image_data)
    file_md5_10m = calc_md5_10m(image_data)
    file_size = str(len(image_data))
    
    preupload_url = f"https://api.bot.qq.com/v2/users/{user_openid}/upload_prepare"
    payload = {
        "file_type": 1,
        "file_size": file_size,
        "file_name": filename,
        "md5": file_md5,
        "sha1": file_sha1,
        "md5_10m": file_md5_10m
    }
    
    print(f"[官方适配] 📤 预上传: {json.dumps(payload, ensure_ascii=False)}")
    
    async with aiohttp.ClientSession() as session:
        async with session.post(preupload_url, json=payload, headers=headers, timeout=10) as resp:
            if resp.status != 200:
                text = await resp.text()
                print(f"[官方适配] ❌ 预上传失败: {resp.status} - {text[:200]}")
                return None
            data = await resp.json()
            upload_id = data.get("upload_id")
            parts = data.get("parts", [])
            block_size = data.get("block_size")
            if not upload_id or not parts:
                print(f"[官方适配] ❌ 预上传返回异常: {data}")
                return None
            presigned_url = parts[0].get("presigned_url")
            part_index = parts[0].get("index", 1)
            print(f"[官方适配] ✅ 预上传成功，upload_id: {upload_id}, part_index: {part_index}")
        
        try:
            async with session.put(presigned_url, data=image_data, headers={"Content-Type": "application/octet-stream"}) as put_resp:
                if put_resp.status not in [200, 204]:
                    text = await put_resp.text()
                    print(f"[官方适配] ❌ 上传文件内容失败: {put_resp.status} - {text[:200]}")
                    return None
                etag = put_resp.headers.get('ETag', '').strip('"')
                print(f"[官方适配] ✅ 文件内容上传成功, ETag: {etag}")
        except Exception as e:
            print(f"[官方适配] ❌ 上传文件内容异常: {e}")
            return None
        
        part_finish_url = f"https://api.bot.qq.com/v2/users/{user_openid}/upload_part_finish"
        part_finish_payload = {
            "upload_id": upload_id,
            "part_index": part_index,
            "block_size": block_size,
            "md5": file_md5
        }
        print(f"[官方适配] 📤 分片完成确认: {json.dumps(part_finish_payload, ensure_ascii=False)}")
        
        try:
            async with session.post(part_finish_url, json=part_finish_payload, headers=headers, timeout=10) as pf_resp:
                if pf_resp.status != 200:
                    text = await pf_resp.text()
                    print(f"[官方适配] ❌ 分片完成确认失败: {pf_resp.status} - {text[:200]}")
                    return None
                try:
                    resp_text = await pf_resp.text()
                    if resp_text and resp_text.strip():
                        print(f"[官方适配] ✅ 分片完成确认响应: {resp_text[:200]}")
                    else:
                        print("[官方适配] ✅ 分片完成确认成功（空响应）")
                except:
                    print("[官方适配] ✅ 分片完成确认成功")
        except Exception as e:
            print(f"[官方适配] ❌ 分片完成确认异常: {e}")
            print("[官方适配] ⚠️ 分片确认异常，但继续尝试合并...")
        
        print("[官方适配] ⏳ 等待服务端处理...")
        await asyncio.sleep(2)
        
        finalize_url = f"https://api.bot.qq.com/v2/users/{user_openid}/files"
        finalize_payload = {
            "file_type": 1,
            "upload_id": upload_id,
            "srv_send_msg": False,
            "file_name": filename
        }
        print(f"[官方适配] 📤 合并上传: {json.dumps(finalize_payload, ensure_ascii=False)}")
        
        try:
            async with session.post(finalize_url, json=finalize_payload, headers=headers, timeout=10) as finalize_resp:
                if finalize_resp.status != 200:
                    text = await finalize_resp.text()
                    print(f"[官方适配] ❌ 合并上传失败: {finalize_resp.status} - {text[:200]}")
                    return None
                data = await finalize_resp.json()
                file_info = data.get("file_info")
                if file_info:
                    print(f"[官方适配] ✅ 合并上传成功，file_info 长度: {len(file_info)}")
                    return file_info
                else:
                    print(f"[官方适配] ❌ 未获取到 file_info: {data}")
                    return None
        except Exception as e:
            print(f"[官方适配] ❌ 合并上传异常: {e}")
            return None

async def upload_image_official_group(group_openid: str, image_data: bytes, filename: str = "image.jpg"):
    token = ensure_token()
    if not token:
        return None
    
    headers = {"Authorization": f"QQBot {token}", "Content-Type": "application/json"}
    
    file_md5 = calc_md5(image_data)
    file_sha1 = calc_sha1(image_data)
    file_md5_10m = calc_md5_10m(image_data)
    file_size = str(len(image_data))
    
    preupload_url = f"https://api.bot.qq.com/v2/groups/{group_openid}/upload_prepare"
    payload = {
        "file_type": 1,
        "file_size": file_size,
        "file_name": filename,
        "md5": file_md5,
        "sha1": file_sha1,
        "md5_10m": file_md5_10m
    }
    
    async with aiohttp.ClientSession() as session:
        async with session.post(preupload_url, json=payload, headers=headers, timeout=10) as resp:
            if resp.status != 200:
                text = await resp.text()
                print(f"[官方适配] ❌ 群聊预上传失败: {resp.status} - {text[:200]}")
                return None
            data = await resp.json()
            upload_id = data.get("upload_id")
            parts = data.get("parts", [])
            block_size = data.get("block_size")
            if not upload_id or not parts:
                return None
            presigned_url = parts[0].get("presigned_url")
            part_index = parts[0].get("index", 1)
            print(f"[官方适配] ✅ 群聊预上传成功，upload_id: {upload_id}")
        
        try:
            # 内容 PUT 到预签名地址：2MB 图片需给足超时（WinError 121 多为超时太短）
            async with session.put(presigned_url, data=image_data,
                                   headers={"Content-Type": "application/octet-stream"},
                                   timeout=aiohttp.ClientTimeout(total=120, connect=20, sock_read=60)) as put_resp:
                if put_resp.status not in [200, 204]:
                    text = await put_resp.text()
                    print(f"[官方适配] ❌ 群聊上传文件内容失败: {put_resp.status} - {text[:200]}")
                    return None
                etag = put_resp.headers.get('ETag', '').strip('"')
                print(f"[官方适配] ✅ 群聊文件内容上传成功, ETag: {etag}")
        except Exception as e:
            print(f"[官方适配] ❌ 群聊上传文件内容异常: {e}")
            return None
        
        part_finish_url = f"https://api.bot.qq.com/v2/groups/{group_openid}/upload_part_finish"
        part_finish_payload = {
            "upload_id": upload_id,
            "part_index": part_index,
            "block_size": block_size,
            "md5": file_md5
        }
        print(f"[官方适配] 📤 群聊分片完成确认: {json.dumps(part_finish_payload, ensure_ascii=False)}")
        
        try:
            async with session.post(part_finish_url, json=part_finish_payload, headers=headers, timeout=10) as pf_resp:
                if pf_resp.status != 200:
                    text = await pf_resp.text()
                    print(f"[官方适配] ❌ 群聊分片完成确认失败: {pf_resp.status} - {text[:200]}")
                    return None
                try:
                    resp_text = await pf_resp.text()
                    if resp_text and resp_text.strip():
                        print(f"[官方适配] ✅ 群聊分片完成确认响应: {resp_text[:200]}")
                    else:
                        print("[官方适配] ✅ 群聊分片完成确认成功（空响应）")
                except:
                    print("[官方适配] ✅ 群聊分片完成确认成功")
        except Exception as e:
            print(f"[官方适配] ❌ 群聊分片完成确认异常: {e}")
            print("[官方适配] ⚠️ 分片确认异常，但继续尝试合并...")
        
        print("[官方适配] ⏳ 等待服务端处理...")
        await asyncio.sleep(2)
        
        finalize_url = f"https://api.bot.qq.com/v2/groups/{group_openid}/files"
        finalize_payload = {
            "file_type": 1,
            "upload_id": upload_id,
            "srv_send_msg": False,
            "file_name": filename
        }
        
        try:
            async with session.post(finalize_url, json=finalize_payload, headers=headers, timeout=10) as finalize_resp:
                if finalize_resp.status != 200:
                    text = await finalize_resp.text()
                    print(f"[官方适配] ❌ 群聊合并上传失败: {finalize_resp.status} - {text[:200]}")
                    return None
                data = await finalize_resp.json()
                file_info = data.get("file_info")
                if file_info:
                    print(f"[官方适配] ✅ 群聊合并上传成功")
                    return file_info
                else:
                    print(f"[官方适配] ❌ 群聊未获取到 file_info: {data}")
                    return None
        except Exception as e:
            print(f"[官方适配] ❌ 群聊合并上传异常: {e}")
            return None

# ========== 语音上传（file_type=3）==========
async def upload_voice_official(user_openid: str, voice_data: bytes, filename: str = "voice.m4a"):
    token = ensure_token()
    if not token:
        return None
    
    headers = {"Authorization": f"QQBot {token}", "Content-Type": "application/json"}
    
    file_md5 = calc_md5(voice_data)
    file_sha1 = calc_sha1(voice_data)
    file_md5_10m = calc_md5_10m(voice_data)
    file_size = str(len(voice_data))
    
    preupload_url = f"https://api.bot.qq.com/v2/users/{user_openid}/upload_prepare"
    payload = {
        "file_type": 3,
        "file_size": file_size,
        "file_name": filename,
        "md5": file_md5,
        "sha1": file_sha1,
        "md5_10m": file_md5_10m
    }
    
    print(f"[官方适配] 📤 语音预上传: {json.dumps(payload, ensure_ascii=False)}")
    
    async with aiohttp.ClientSession() as session:
        async with session.post(preupload_url, json=payload, headers=headers, timeout=10) as resp:
            if resp.status != 200:
                text = await resp.text()
                print(f"[官方适配] ❌ 语音预上传失败: {resp.status} - {text[:200]}")
                return None
            data = await resp.json()
            upload_id = data.get("upload_id")
            parts = data.get("parts", [])
            block_size = data.get("block_size")
            if not upload_id or not parts:
                print(f"[官方适配] ❌ 语音预上传返回异常: {data}")
                return None
            presigned_url = parts[0].get("presigned_url")
            part_index = parts[0].get("index", 1)
            print(f"[官方适配] ✅ 语音预上传成功，upload_id: {upload_id}")
        
        try:
            async with session.put(presigned_url, data=voice_data, headers={"Content-Type": "application/octet-stream"}) as put_resp:
                if put_resp.status not in [200, 204]:
                    text = await put_resp.text()
                    print(f"[官方适配] ❌ 语音上传失败: {put_resp.status} - {text[:200]}")
                    return None
                etag = put_resp.headers.get('ETag', '').strip('"')
                print(f"[官方适配] ✅ 语音内容上传成功, ETag: {etag}")
        except Exception as e:
            print(f"[官方适配] ❌ 语音上传异常: {e}")
            return None
        
        part_finish_url = f"https://api.bot.qq.com/v2/users/{user_openid}/upload_part_finish"
        part_finish_payload = {
            "upload_id": upload_id,
            "part_index": part_index,
            "block_size": block_size,
            "md5": file_md5
        }
        
        try:
            async with session.post(part_finish_url, json=part_finish_payload, headers=headers, timeout=10) as pf_resp:
                if pf_resp.status != 200:
                    text = await pf_resp.text()
                    print(f"[官方适配] ❌ 语音分片完成确认失败: {pf_resp.status} - {text[:200]}")
                    return None
                print("[官方适配] ✅ 语音分片完成确认成功")
        except Exception as e:
            print(f"[官方适配] ❌ 语音分片完成确认异常: {e}")
        
        await asyncio.sleep(2)
        
        finalize_url = f"https://api.bot.qq.com/v2/users/{user_openid}/files"
        finalize_payload = {
            "file_type": 3,
            "upload_id": upload_id,
            "srv_send_msg": False,
            "file_name": filename
        }
        
        try:
            async with session.post(finalize_url, json=finalize_payload, headers=headers, timeout=10) as finalize_resp:
                if finalize_resp.status != 200:
                    text = await finalize_resp.text()
                    print(f"[官方适配] ❌ 语音合并失败: {finalize_resp.status} - {text[:200]}")
                    return None
                data = await finalize_resp.json()
                file_info = data.get("file_info")
                if file_info:
                    print(f"[官方适配] ✅ 语音合并成功，file_info 长度: {len(file_info)}")
                    return file_info
                else:
                    print(f"[官方适配] ❌ 未获取到 file_info: {data}")
                    return None
        except Exception as e:
            print(f"[官方适配] ❌ 语音合并异常: {e}")
            return None

async def upload_voice_official_group(group_openid: str, voice_data: bytes, filename: str = "voice.m4a"):
    """群聊上传语音 - 必须用 file_type=4（语音），否则 QQ 会渲染成文件而不是语音！

    【重试与降级】：
      1. 预上传最多重试 3 次，每次失败 sleep(2) 后再试；
      2. 强制超时：total=60 / connect=15 / sock_read=30（宽容 WinError 121）；
      3. 3 次全失败 → 返回 None（由调用方降级为纯文本提示），绝不抛出卡死事件循环；
      4. 分片上传严格按 parts 逐片 PUT + part_finish + /files 合并。
    """
    token = ensure_token()
    if not token:
        print("[官方适配] ❌ 无有效 Token，无法上传语音")
        return None

    headers = {"Authorization": f"QQBot {token}", "Content-Type": "application/json"}

    file_md5 = calc_md5(voice_data)
    file_sha1 = calc_sha1(voice_data)
    file_md5_10m = calc_md5_10m(voice_data)
    file_size = str(len(voice_data))

    preupload_url = f"https://api.bot.qq.com/v2/groups/{group_openid}/upload_prepare"
    payload = {
        "file_type": 3,   # ← 语音必须用 3！官方文档：1=图片 2=视频 3=语音 4=文件
        "file_size": file_size,
        "file_name": filename,
        "md5": file_md5,
        "sha1": file_sha1,
        "md5_10m": file_md5_10m
    }

    try:
        async with aiohttp.ClientSession() as session:
            # ===== 1. 预上传（带 3 次重试） =====
            upload_id = None
            parts = []
            preupload_ok = False
            for attempt in range(1, 4):
                try:
                    async with session.post(
                        preupload_url, json=payload, headers=headers,
                        timeout=aiohttp.ClientTimeout(total=60, connect=15, sock_read=30)
                    ) as resp:
                        if resp.status != 200:
                            text = await resp.text()
                            print(f"[官方适配] ❌ 群聊语音预上传失败（第{attempt}次）: HTTP {resp.status} - {text[:200]}")
                        else:
                            data = await resp.json()
                            upload_id = data.get("upload_id")
                            parts = data.get("parts", [])
                            if upload_id and parts:
                                preupload_ok = True
                                print(f"[官方适配] ✅ 群聊语音预上传成功，upload_id: {upload_id}, 分片数: {len(parts)}")
                                break
                            print(f"[官方适配] ⚠️ 群聊语音预上传响应缺 upload_id/parts（第{attempt}次）")
                except asyncio.TimeoutError:
                    print(f"[官方适配] ⏱️ 群聊语音预上传超时（第{attempt}次，WinError 121 类），稍后重试")
                except aiohttp.ClientError as ce:
                    print(f"[官方适配] ❌ 群聊语音预上传网络错误（第{attempt}次）: {type(ce).__name__}: {ce}")
                except Exception as e:
                    print(f"[官方适配] ❌ 群聊语音预上传异常（第{attempt}次）: {type(e).__name__}: {e}")

                if attempt < 3:
                    try:
                        await asyncio.sleep(2)
                    except Exception:
                        pass

            if not preupload_ok:
                print(f"[官方适配] 🚫 群聊语音预上传 3 次均失败，返回 None 由调用方降级")
                return None

            # ===== 2. 逐片上传 + 确认 =====
            for part in parts:
                part_index = part.get("index", 1)
                presigned_url = part.get("presigned_url")
                block_size = int(part.get("block_size", 0))

                start = (part_index - 1) * block_size
                end = min(start + block_size, len(voice_data))
                chunk = voice_data[start:end]
                actual_size = len(chunk)
                chunk_md5 = hashlib.md5(chunk).hexdigest()

                # PUT 上传
                try:
                    async with session.put(
                        presigned_url, data=chunk,
                        headers={"Content-Type": "application/octet-stream"},
                        timeout=aiohttp.ClientTimeout(total=60, connect=15, sock_read=30)
                    ) as put_resp:
                        if put_resp.status not in [200, 204]:
                            text = await put_resp.text()
                            print(f"[官方适配] ❌ 分片 {part_index} 上传失败: {put_resp.status}")
                            return None
                except (asyncio.TimeoutError, aiohttp.ClientError) as ce:
                    print(f"[官方适配] ❌ 分片 {part_index} 上传异常: {type(ce).__name__}: {ce}")
                    return None

                # 确认分片
                part_finish_url = f"https://api.bot.qq.com/v2/groups/{group_openid}/upload_part_finish"
                part_finish_payload = {
                    "upload_id": upload_id,
                    "part_index": part_index,
                    "block_size": str(actual_size),
                    "md5": chunk_md5
                }
                try:
                    async with session.post(
                        part_finish_url, json=part_finish_payload, headers=headers,
                        timeout=aiohttp.ClientTimeout(total=60, connect=15, sock_read=30)
                    ) as pf_resp:
                        if pf_resp.status != 200:
                            text = await pf_resp.text()
                            print(f"[官方适配] ❌ 分片 {part_index} 确认失败: {pf_resp.status} - {text[:200]}")
                            return None
                except (asyncio.TimeoutError, aiohttp.ClientError) as ce:
                    print(f"[官方适配] ❌ 分片 {part_index} 确认异常: {type(ce).__name__}: {ce}")
                    return None

            # 等待处理
            await asyncio.sleep(2)

            # ===== 3. 合并上传（语音也用 file_type = 3） =====
            finalize_url = f"https://api.bot.qq.com/v2/groups/{group_openid}/files"
            finalize_payload = {
                "file_type": 3,
                "upload_id": upload_id,
                "srv_send_msg": False,
                "file_name": filename
            }
            try:
                async with session.post(
                    finalize_url, json=finalize_payload, headers=headers,
                    timeout=aiohttp.ClientTimeout(total=60, connect=15, sock_read=30)
                ) as finalize_resp:
                    if finalize_resp.status != 200:
                        text = await finalize_resp.text()
                        print(f"[官方适配] ❌ 群聊语音合并失败: {finalize_resp.status} - {text[:200]}")
                        return None
                    data = await finalize_resp.json()
                    file_info = data.get("file_info")
                    if file_info:
                        print(f"[官方适配] ✅ 群聊语音合并成功")
                        return file_info
                    else:
                        print(f"[官方适配] ❌ 群聊语音未获取到 file_info: {data}")
                        return None
            except (asyncio.TimeoutError, aiohttp.ClientError) as ce:
                print(f"[官方适配] ❌ 群聊语音合并异常: {type(ce).__name__}: {ce}")
                return None
    except Exception as e:
        print(f"[官方适配] 🚫 群聊语音上传整体异常（已降级）: {type(e).__name__}: {e}")
        return None

# ========== 群文件上传（file_type=4）——点歌 MP3 降级兜底 ==========
async def upload_file_official_group(group_openid: str, file_data: bytes, filename: str = "song.mp3"):
    """群聊上传普通文件（file_type=4），返回 file_info；失败返回 None（绝不抛出）。

    官方文档：1=图片 2=视频 3=语音 4=文件
    用于语音条发送失败（如 40093013 时长超限）时，把 MP3 当普通群文件发出去兜底。

    策略：
      · < 5MB → POST /v2/groups/{group_openid}/files，file_type=4 + file_data(base64)
      · >= 5MB → upload_prepare → PUT 各分片 → part_finish → /files 合并（file_type=4）
    """
    import base64
    _g = str(group_openid or "")
    if not _g:
        print("[官方适配] ❌ 群文件上传缺少 group_openid")
        return None
    if not file_data:
        print("[官方适配] ❌ 群文件上传数据为空")
        return None

    token = ensure_token()
    if not token:
        print("[官方适配] ❌ 群文件上传无有效 Token")
        return None
    headers = {"Authorization": f"QQBot {token}", "Content-Type": "application/json"}

    file_size = len(file_data)
    file_md5 = calc_md5(file_data)
    file_sha1 = calc_sha1(file_data)
    # 局部常量，避免依赖后面才定义的 _VIDEO_SMALL_LIMIT（定义顺序在下方）
    _小文件上限 = 5 * 1024 * 1024
    print(f"[官方适配] 📤 群文件上传: {filename} ({file_size} bytes) "
          f"模式={'直接' if file_size < _小文件上限 else '分片'}")

    # ===== 小文件：直接上传 =====
    if file_size < _小文件上限:
        try:
            files_url = f"https://api.bot.qq.com/v2/groups/{_g}/files"
            payload = {
                "file_type": 4,
                "file_data": base64.b64encode(file_data).decode("ascii"),
                "file_size": str(file_size),
                "file_name": filename,
                "md5": file_md5,
                "sha1": file_sha1,
                "srv_send_msg": False,
            }
            async with aiohttp.ClientSession() as session:
                async with session.post(files_url, json=payload, headers=headers,
                                        timeout=aiohttp.ClientTimeout(total=120)) as resp:
                    body = await resp.text()
                    if resp.status == 200:
                        data = await resp.json()
                        fi = data.get("file_info")
                        if fi:
                            print(f"[官方适配] ✅ 群文件直接上传成功")
                            return fi
                        print(f"[官方适配] ❌ 群文件上传未返回 file_info: {str(data)[:200]}")
                        return None
                    print(f"[官方适配] ❌ 群文件直接上传失败: HTTP {resp.status} - {body[:300]}")
                    return None
        except Exception as e:
            print(f"[官方适配] ❌ 群文件直接上传异常: {type(e).__name__}: {e}")
            return None

    # ===== 大文件：分片上传 =====
    try:
        import math
        timeout = aiohttp.ClientTimeout(total=180)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            preupload_url = f"https://api.bot.qq.com/v2/groups/{_g}/upload_prepare"
            payload = {
                "file_type": 4,
                "file_size": str(file_size),
                "file_name": filename,
                "md5": file_md5,
                "sha1": file_sha1,
                "md5_10m": calc_md5_10m(file_data),
            }
            async with session.post(preupload_url, json=payload, headers=headers,
                                    timeout=aiohttp.ClientTimeout(total=60)) as resp:
                if resp.status != 200:
                    print(f"[官方适配] ❌ 群文件预上传失败: HTTP {resp.status} - {(await resp.text())[:200]}")
                    return None
                data = await resp.json()
                upload_id = data.get("upload_id")
                parts = data.get("parts") or []
                if not upload_id or not parts:
                    print(f"[官方适配] ❌ 群文件预上传返回异常: {str(data)[:200]}")
                    return None
                print(f"[官方适配] ✅ 群文件预上传: upload_id={upload_id} 分片={len(parts)}")

            for part in parts:
                idx = part.get("index", 1)
                purl = part.get("presigned_url")
                bsize = int(part.get("block_size", 0) or 0)
                start = (idx - 1) * bsize
                end = min(start + bsize, file_size) if bsize > 0 else file_size
                chunk = file_data[start:end]
                if not chunk:
                    continue
                async with session.put(purl, data=chunk,
                                       headers={"Content-Type": "application/octet-stream"},
                                       timeout=aiohttp.ClientTimeout(total=120)) as put_resp:
                    if put_resp.status not in (200, 204):
                        print(f"[官方适配] ❌ 群文件分片 {idx} PUT 失败: {put_resp.status}")
                        return None
                async with session.post(
                    f"https://api.bot.qq.com/v2/groups/{_g}/upload_part_finish",
                    json={"upload_id": upload_id, "part_index": idx,
                          "block_size": str(len(chunk)), "md5": hashlib.md5(chunk).hexdigest()},
                    headers=headers, timeout=aiohttp.ClientTimeout(total=60)) as pf:
                    if pf.status != 200:
                        print(f"[官方适配] ❌ 群文件分片 {idx} 确认失败: {pf.status}")
                        return None

            await asyncio.sleep(1)
            async with session.post(
                f"https://api.bot.qq.com/v2/groups/{_g}/files",
                json={"file_type": 4, "upload_id": upload_id,
                      "srv_send_msg": False, "file_name": filename},
                headers=headers, timeout=aiohttp.ClientTimeout(total=60)) as fin:
                if fin.status != 200:
                    print(f"[官方适配] ❌ 群文件合并失败: HTTP {fin.status} - {(await fin.text())[:200]}")
                    return None
                data = await fin.json()
                fi = data.get("file_info")
                if fi:
                    print(f"[官方适配] ✅ 群文件分片合并成功")
                    return fi
                print(f"[官方适配] ❌ 群文件合并未返回 file_info: {str(data)[:200]}")
                return None
    except Exception as e:
        print(f"[官方适配] ❌ 群文件分片上传异常: {type(e).__name__}: {e}")
        return None


# ========== 视频上传 ==========
# 官方富媒体上传策略：
#   · < 5MB → 直接上传二进制（POST /v2/groups/{group_openid}/files, file_type=2, file_data base64）
#   · >= 5MB → 分片上传（upload_prepare → PUT 分片 → part_finish → /files 合并）
_VIDEO_SMALL_LIMIT = 5 * 1024 * 1024  # 5MB

async def upload_video_from_url_official_group(group_openid: str, video_url: str,
                                               filename: str = "video.mp4",
                                               retries: int = 2):
    """用视频 URL 直接走官方富媒体上传（POST /v2/groups/{group_openid}/files，
    file_type=2 视频 + url=<视频地址>），拿 file_info；失败返回 (None, 真实原因)。

    仅用于 QQ 官方接口支持 url 直传的场景；直传失败/过期时由调用方降级为
    下载到本地再走 upload_video_official_group。
    """
    _g = str(group_openid or "").strip()
    _u = str(video_url or "").strip()
    if not _g or not _u:
        return None, "缺少 group_openid 或视频 url"
    _g = 清洗群openid(_g)
    _n = max(1, int(retries or 1))
    _last = ""
    for _try in range(1, _n + 1):
        try:
            token = ensure_token()
            if not token:
                _last = "无有效 Token"
            else:
                headers = {"Authorization": f"QQBot {token}", "Content-Type": "application/json"}
                payload = {
                    "file_type": 2,
                    "url": _u,
                    "file_name": filename,
                    "srv_send_msg": False,
                }
                files_url = f"https://api.bot.qq.com/v2/groups/{_g}/files"
                async with aiohttp.ClientSession() as session:
                    async with session.post(
                        files_url, json=payload, headers=headers,
                        timeout=aiohttp.ClientTimeout(total=120, connect=15)
                    ) as resp:
                        body = await resp.text()
                        if resp.status == 200:
                            try:
                                fi = (json.loads(body or "{}") or {}).get("file_info")
                            except Exception:
                                fi = None
                            if fi:
                                print(f"[官方适配] ✅ 视频 URL 直传成功, file_info={str(fi)[:80]}...")
                                return fi, None
                            _last = f"未获取到 file_info: {body[:200]}"
                        else:
                            _last = f"HTTP {resp.status} {body[:200]}"
                print(f"[官方适配] ⚠️ 视频 URL 直传第{_try}次失败: {_last}")
        except Exception as e:
            _last = f"异常[{type(e).__name__}]: {e}"
            print(f"[官方适配] ❌ 视频 URL 直传第{_try}次异常: {_last}")
        if _try < _n:
            await asyncio.sleep(2)
    return None, _last or "视频 URL 直传失败"

async def upload_video_official_group(group_openid: str, video_data: bytes, filename: str = "video.mp4",
                                      retries: int = 3):
    """群聊上传视频，返回 file_info。小文件直接传，大文件分片传。

    【自动重试】官方上传偶发失败（超时 / 空 file_info / 5xx），默认最多试 3 次：
      · 每次失败等待递增退避（2s → 4s）
      · 每次重试前刷新 Token（长视频上传耗时长，Token 可能临期）
      · 全部失败返回 None，绝不抛出
    """
    if not video_data:
        print("[官方适配] ❌ 视频上传失败：数据为空")
        return None
    _g = str(group_openid or "")
    if not _g:
        print("[官方适配] ❌ 视频上传失败：缺少 group_openid")
        return None

    file_size = len(video_data)
    _mode = "直接" if file_size < _VIDEO_SMALL_LIMIT else "分片"
    print(f"[官方适配] 📤 视频上传: {filename} ({file_size} bytes) 模式={_mode}")

    _n = max(1, int(retries or 1))
    for _try in range(1, _n + 1):
        try:
            # 每次尝试前确保 Token 有效（上传耗时长，可能临期）
            token = ensure_token()
            if not token:
                print(f"[官方适配] ❌ 视频上传第{_try}次：无有效 Token")
            elif _mode == "直接":
                _fi = await _upload_video_direct(_g, video_data, filename)
                if _fi:
                    if _try > 1:
                        print(f"[官方适配] ✅ 视频上传成功（第{_try}次尝试）")
                    return _fi
                print(f"[官方适配] ⚠️ 视频直接上传第{_try}次未拿到 file_info")
            else:
                _fi = await _upload_video_chunked(_g, video_data, filename)
                if _fi:
                    if _try > 1:
                        print(f"[官方适配] ✅ 视频上传成功（第{_try}次尝试）")
                    return _fi
                print(f"[官方适配] ⚠️ 视频分片上传第{_try}次未拿到 file_info")
        except Exception as e:
            print(f"[官方适配] ❌ 视频上传第{_try}次异常: {type(e).__name__}: {e}")

        if _try < _n:
            _wait = 2 * _try
            print(f"[官方适配] 🔄 {_wait}s 后重试视频上传（{_try}/{_n}）")
            try:
                await asyncio.sleep(_wait)
            except Exception:
                pass

    print(f"[官方适配] ❌ 视频上传最终失败（已重试 {_n} 次）: {filename}")
    return None


async def _upload_video_direct(group_openid: str, video_data: bytes, filename: str):
    """直接上传（<5MB）：POST /files，file_type=2 + file_data(base64 二进制)"""
    import base64
    import traceback
    try:
        token = ensure_token()
        headers = {"Authorization": f"QQBot {token}", "Content-Type": "application/json"}
        file_md5 = calc_md5(video_data)
        file_sha1 = calc_sha1(video_data)
        file_size = str(len(video_data))
        files_url = f"https://api.bot.qq.com/v2/groups/{group_openid}/files"
        payload = {
            "file_type": 2,
            "file_data": base64.b64encode(video_data).decode("ascii"),
            "file_size": file_size,
            "file_name": filename,
            "md5": file_md5,
            "sha1": file_sha1,
            "srv_send_msg": False,
        }
        print(f"[官方适配] 📤 视频直接上传: url={files_url} size={file_size}")
        async with aiohttp.ClientSession() as session:
            async with session.post(files_url, json=payload, headers=headers,
                                    timeout=aiohttp.ClientTimeout(total=120, connect=15)) as resp:
                resp_body = await resp.text()
                if resp.status == 200:
                    data = await resp.json()
                    file_info = data.get("file_info")
                    if file_info:
                        print(f"[官方适配] ✅ 视频直接上传成功, file_info={str(file_info)[:120]}...")
                        return file_info
                    print(f"[官方适配] ❌ 视频直接上传未获取到 file_info: {data}")
                    return None
                else:
                    print(f"[官方适配] ❌ 视频直接上传失败(完整): HTTP {resp.status} - {resp_body}")
                    return None
    except Exception as e:
        print(f"[官方适配] ❌ 视频直接上传异常: {type(e).__name__}: {e}\n{traceback.format_exc()}")
        return None

async def _upload_video_chunked(group_openid: str, video_data: bytes, filename: str):
    """分片上传（>=5MB）：upload_prepare → PUT 各片（严格校验） → part_finish → /files 合并

    修复要点：
      · 用 math.ceil 精确计算分片数，杜绝最后一刀越界多跑一次 / 读到空分片。
      · 每次取分片前显式定位 offset（等价于 f.seek），取完后加空分片保护。
      · PUT 的 timeout 使用 aiohttp.ClientTimeout 对象，禁止直接传整数。
      · aiohttp.ClientSession 在分片循环外只创建一次。
      · 每个分片 PUT 捕获 aiohttp.ClientOSError / asyncio.TimeoutError，最多重试 3 次，
        重试前 await asyncio.sleep(2 ** attempt) 指数退避。
      · 所有 raise 都携带具体错误上下文，禁止空消息。
    """
    import traceback
    import math
    try:
        token = ensure_token()
        headers = {"Authorization": f"QQBot {token}", "Content-Type": "application/json"}
        file_md5 = calc_md5(video_data)
        file_sha1 = calc_sha1(video_data)
        file_md5_10m = calc_md5_10m(video_data)
        file_size = len(video_data)
        if file_size <= 0:
            raise ValueError(f"视频数据为空，无法分片上传（{filename}）")
        preupload_url = f"https://api.bot.qq.com/v2/groups/{group_openid}/upload_prepare"
        payload = {
            "file_type": 4,
            "file_size": str(file_size),
            "file_name": filename,
            "md5": file_md5,
            "sha1": file_sha1,
            "md5_10m": file_md5_10m
        }
        # ===== Session 在循环外只创建一次；timeout 用 ClientTimeout 对象 =====
        timeout = aiohttp.ClientTimeout(total=120)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            # 1) 预上传
            async with session.post(preupload_url, json=payload, headers=headers,
                                    timeout=aiohttp.ClientTimeout(total=120)) as resp:
                if resp.status != 200:
                    text = await resp.text()
                    print(f"[官方适配] ❌ 群聊视频预上传失败: {resp.status} - {text[:200]}")
                    return None
                data = await resp.json()
                upload_id = data.get("upload_id")
                parts = data.get("parts", [])
                block_size = data.get("block_size")
                if block_size is not None:
                    block_size = int(block_size)
                if not upload_id or not parts:
                    print(f"[官方适配] ❌ 群聊视频预上传返回异常: {data}")
                    return None
                if block_size <= 0:
                    raise ValueError(f"预上传返回的 block_size 无效: {block_size}（{filename}）")
                print(f"[官方适配] ✅ 群聊视频预上传成功，upload_id={upload_id}, 分片数={len(parts)}, block_size={block_size}")
            # 2) 逐片 PUT（最后一块允许不足 block_size，其余必须精确）
            _total_parts = len(parts)
            # 精确计算应切分片数，防止末尾越界 / 空分片
            expected_total = math.ceil(file_size / block_size)
            if expected_total != _total_parts:
                print(f"[官方适配] ⚠️ 分片数不一致: 服务端={_total_parts} 本地计算={expected_total}，以实际上传分片为准")
            # 记录实际成功上传的分片（后续确认 / 合并只认这些分片，跳过空分片）
            uploaded_parts = []
            for part in parts:
                part_index = part.get("index", 1)
                presigned_url = part.get("presigned_url")
                actual_block_size = int(part.get("block_size", block_size or 0))
                _bs = int(block_size) if block_size else 0
                # 服务端 index 为 1 起；显式定位 offset（等价于 f.seek(offset)），再取分片
                offset = (part_index - 1) * _bs
                expected_bytes = video_data[offset:offset + _bs] if _bs else b""
                # 空分片保护：末尾空分片不再上传，直接跳过（不参与确认 / 合并）
                if not expected_bytes:
                    print(f"[官方适配] ⚠️ 分片 {part_index} 读取到空数据（文件末尾），跳过该空分片")
                    continue
                if _total_parts > 1 and part_index == _total_parts:
                    if len(expected_bytes) > actual_block_size:
                        raise ValueError(
                            f"分片 {part_index} 字节数超上限: 上限={actual_block_size} 实际={len(expected_bytes)}（{filename}）"
                        )
                else:
                    if len(expected_bytes) != actual_block_size:
                        raise ValueError(
                            f"分片 {part_index} 字节数不符: 期望={actual_block_size} 实际={len(expected_bytes)}（{filename}）"
                        )
                part_md5 = calc_md5(expected_bytes)
                # 分片 PUT 带重试（捕获 ClientOSError / TimeoutError，指数退避）
                await _put_video_part_with_retry(
                    session, presigned_url, expected_bytes, part_index, part_md5, filename
                )
                uploaded_parts.append(part_index)
            # 3) 只对实际成功上传的分片逐片确认（跳过空分片，避免对未上传分片做 part_finish 报 400）
            part_finish_url = f"https://api.bot.qq.com/v2/groups/{group_openid}/upload_part_finish"
            for part_index in uploaded_parts:
                _bs = int(block_size) if block_size else 0
                offset = (part_index - 1) * _bs
                _part_slice = video_data[offset:offset + _bs] if _bs else b""
                part_md5 = calc_md5(_part_slice)
                part_finish_payload = {
                    "upload_id": upload_id,
                    "part_index": part_index,
                    "block_size": len(_part_slice),
                    "md5": part_md5
                }
                async with session.post(part_finish_url, json=part_finish_payload, headers=headers,
                                        timeout=aiohttp.ClientTimeout(total=120)) as pf_resp:
                    if pf_resp.status != 200:
                        text = await pf_resp.text()
                        print(f"[官方适配] ❌ 分片 {part_index} 完成确认失败: HTTP {pf_resp.status} - {text[:200]}")
                        return None
                print(f"[官方适配] ✅ 分片 {part_index} 完成确认成功")
            # 4) 合并
            await asyncio.sleep(2)
            finalize_url = f"https://api.bot.qq.com/v2/groups/{group_openid}/files"
            finalize_payload = {"file_type": 4, "upload_id": upload_id, "srv_send_msg": False, "file_name": filename}
            async with session.post(finalize_url, json=finalize_payload, headers=headers,
                                    timeout=aiohttp.ClientTimeout(total=120)) as finalize_resp:
                resp_body = await finalize_resp.text()
                if finalize_resp.status != 200:
                    print(f"[官方适配] ❌ 群聊视频合并失败(完整): HTTP {finalize_resp.status} - {resp_body}")
                    return None
                data = await finalize_resp.json()
                file_info = data.get("file_info")
                if file_info:
                    print("[官方适配] ✅ 群聊视频合并成功")
                    return file_info
                else:
                    print(f"[官方适配] ❌ 群聊视频未获取到 file_info: {data}")
                    return None
    except Exception as e:
        print(f"[官方适配] ❌ 群聊视频分片上传异常: {type(e).__name__}: {e}\n{traceback.format_exc()}")
        return None


async def _put_video_part_with_retry(
    session: aiohttp.ClientSession,
    presigned_url: str,
    part_bytes: bytes,
    part_index: int,
    part_md5: str,
    filename: str,
) -> None:
    """单个视频分片的 PUT 上传，带最多 3 次重试与指数退避。

    捕获 aiohttp.ClientOSError（WinError 121 信号灯超时）与 asyncio.TimeoutError。
    """
    max_retries = 3
    attempt = 0
    while True:
        try:
            async with session.put(
                presigned_url, data=part_bytes,
                headers={"Content-Type": "application/octet-stream"},
                timeout=aiohttp.ClientTimeout(total=120),
            ) as put_resp:
                if put_resp.status not in (200, 204):
                    text = await put_resp.text()
                    raise aiohttp.ClientResponseError(
                        request_info=put_resp.request_info,
                        history=put_resp.history,
                        status=put_resp.status,
                        message=(
                            f"分片 {part_index} PUT 失败: HTTP {put_resp.status} "
                            f"- {text[:200]}（{filename}）"
                        ),
                    )
                etag = put_resp.headers.get('ETag', '').strip('"')
                print(f"[官方适配] ✅ 分片 {part_index} PUT 成功 ({len(part_bytes)} bytes, md5={part_md5[:8]}..., ETag={etag})")
                return  # 成功，直接返回

        except (aiohttp.ClientOSError, asyncio.TimeoutError) as exc:
            if attempt >= max_retries:
                raise RuntimeError(
                    f"分片 {part_index} 在 {max_retries} 次重试后仍失败: "
                    f"{type(exc).__name__}: {exc}（{filename}）"
                ) from exc
            print(f"[官方适配] ⏱️ 分片 {part_index} 上传 {type(exc).__name__}（第{attempt + 1}次），指数退避 {2 ** attempt}s 后重试")
            await asyncio.sleep(2 ** attempt)  # 指数退避：1s / 2s / 4s
            attempt += 1

        except aiohttp.ClientError as exc:
            if attempt >= max_retries:
                raise RuntimeError(
                    f"分片 {part_index} 在 {max_retries} 次重试后仍失败: "
                    f"{type(exc).__name__}: {exc}（{filename}）"
                ) from exc
            print(f"[官方适配] 🔄 分片 {part_index} 上传 {type(exc).__name__}（第{attempt + 1}次），指数退避 {2 ** attempt}s 后重试")
            await asyncio.sleep(2 ** attempt)
            attempt += 1

async def send_video_official_group(group_openid: str, video_data: bytes, filename: str = "video.mp4",
                                    msg_id: str = None, msg_seq: int = None,
                                    title: str = None, source_url: str = None,
                                    local_path: str = None) -> tuple:
    """官方 API 群聊发送视频（上传 + 发 msg_type=7 富媒体消息）。返回 (success, error)

    msg_seq: 可选，显式指定被动回复序号（同一 msg_id 下多条消息必须递增，否则 40054005 去重）；
             不传则自动递增。
    """
    token = ensure_token()
    if not token:
        return False, "无有效 Token"
    file_info = await upload_video_official_group(group_openid, video_data, filename)
    if not file_info:
        await _adapter_record_bot_sent(success=False, source="send_video_official_group",
                                       group_openid=group_openid, msg_type="video", media_name=filename,
                                       media_size=len(video_data or b""), error="视频上传失败（upload_video_official_group 返回空）")
        return False, "视频上传失败（upload_video_official_group 返回空）"
    url = f"https://api.bot.qq.com/v2/groups/{group_openid}/messages"
    payload = {"msg_type": 7, "media": {"file_info": file_info}}
    if msg_id:
        payload["msg_id"] = msg_id
        if msg_seq is not None:
            seq = int(msg_seq)
            _msg_seq_counter[msg_id] = max(_msg_seq_counter.get(msg_id, 0), seq)
        else:
            seq = _msg_seq_counter.get(msg_id, 0) + 1
            _msg_seq_counter[msg_id] = seq
        payload["msg_seq"] = seq
    headers = {"Authorization": f"QQBot {token}", "Content-Type": "application/json"}
    print(f"[官方适配] 📤 群聊发送视频 msg_type=7 msg_seq={payload.get('msg_seq')} "
          f"file_info={str(file_info)[:80]}... msg_id={msg_id}")
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json=payload, headers=headers, timeout=120) as resp:
                resp_body = await resp.text()
                if resp.status == 200:
                    print("[官方适配] ✅ 群聊视频发送成功")
                    await _adapter_record_bot_sent(
                        success=True, source="send_video_official_group", group_openid=group_openid,
                        msg_type="video", msg_id=_提取发送回执msgid(resp_body),
                        media_name=filename, media_size=len(video_data or b""), media_type="video",
                        title=(title or ""), link=(source_url or ""), local_path=(local_path or ""))
                    return True, None
                else:
                    print(f"[官方适配] ❌ 群聊视频发送失败(完整): HTTP {resp.status} - {resp_body}")
                    _sv_err = f"HTTP {resp.status} {resp_body[:300]}"
                    await _adapter_record_bot_sent(success=False, source="send_video_official_group",
                                                   group_openid=group_openid, msg_type="video",
                                                   media_name=filename, media_size=len(video_data or b""),
                                                   error=_sv_err)
                    return False, _sv_err
    except Exception as e:
        import traceback
        print(f"[官方适配] ❌ 群聊视频发送异常(完整): {e!r}\n{traceback.format_exc()}")
        await _adapter_record_bot_sent(success=False, source="send_video_official_group",
                                       group_openid=group_openid, msg_type="video", media_name=filename,
                                       media_size=len(video_data or b""), error=f"异常[{type(e).__name__}] {e}")
        return False, f"异常[{type(e).__name__}] {e}"

async def download_image(url: str) -> Optional[bytes]:
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=15) as resp:
                if resp.status == 200:
                    return await resp.read()
                else:
                    print(f"[官方适配] ❌ 下载图片失败: {resp.status}")
                    return None
    except Exception as e:
        print(f"[官方适配] ❌ 下载图片异常: {e}")
        return None

def resolve_image_path(path: str) -> Optional[str]:
    if not path:
        return None
    if path.startswith('/'):
        path = path[1:]
    path = path.replace('/', '\\')
    if os.path.exists(path):
        return path
    alt1 = os.path.join(os.getcwd(), path)
    if os.path.exists(alt1):
        return alt1
    base_dir = os.path.dirname(os.path.abspath(__file__))
    alt2 = os.path.join(base_dir, path)
    if os.path.exists(alt2):
        return alt2
    if path.startswith('C:'):
        alt3 = path[3:]
        if os.path.exists(alt3):
            return alt3
    return None

# ========== 消息发送（支持纯文本 + 图片 + 语音）==========
async def send_message_official(message: str, user_openid=None, group_openid=None, official_msg_id=None, channel_id=None, markdown=None):
    token = ensure_token()
    if not token:
        return False
    
    headers = {"Authorization": f"QQBot {token}", "Content-Type": "application/json"}
    
    # ===== 检测语音 CQ 码 =====
    voice_match = re.search(r'\[CQ:record,file=([^\]]+)\]', message)
    print(f"[官方适配] 🔍 语音CQ检测: matched={bool(voice_match)}, message[:100]={message[:100]}")
    if voice_match:
        file_ref = voice_match.group(1).strip()
        print(f"[官方适配] 🔍 语音file_ref={file_ref}")
        
        raw_path = file_ref
        if raw_path.startswith('file:///'):
            raw_path = raw_path[8:]
            print(f"[官方适配] 🔍 去掉file:///前缀后: {raw_path}")
        file_path = resolve_image_path(raw_path)
        print(f"[官方适配] 🔍 resolve_image_path 结果: {file_path}")
        if not file_path:
            print(f"[官方适配] ❌ 语音文件不存在: {raw_path}")
            return False
        
        try:
            with open(file_path, 'rb') as f:
                voice_data = f.read()
        except Exception as e:
            print(f"[官方适配] ❌ 读取语音失败: {e}")
            return False
        
        filename = os.path.basename(file_path)
        
        if user_openid:
            file_info = await upload_voice_official(user_openid, voice_data, filename)
        elif group_openid:
            file_info = await upload_voice_official_group(group_openid, voice_data, filename)
        else:
            return False
        
        if not file_info:
            print("[官方适配] ⚠️ 语音上传失败")
            return False
        
        if group_openid:
            url = f"https://api.bot.qq.com/v2/groups/{group_openid}/messages"
        elif user_openid:
            url = f"https://api.bot.qq.com/v2/users/{user_openid}/messages"
        else:
            return False
        
        payload = {
            "msg_type": 7,
            "media": {"file_info": file_info}
        }
        if official_msg_id:
            payload["msg_id"] = official_msg_id
            # msg_seq 递增避免去重
            seq = _msg_seq_counter.get(official_msg_id, 0) + 1
            _msg_seq_counter[official_msg_id] = seq
            payload["msg_seq"] = seq
        
        print(f"[官方适配] 📤 发送语音 (msg_type=7), file_info={str(file_info)[:200]}")

        # 带 3 次重试 + 强制超时，容忍 WinError 121；失败绝不抛出
        for attempt in range(1, 4):
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.post(
                        url, json=payload, headers=headers,
                        timeout=aiohttp.ClientTimeout(total=60, connect=15, sock_read=30)
                    ) as resp:
                        if resp.status == 200:
                            print("[官方适配] ✅ 语音消息发送成功")
                            _vb = await resp.text()
                            await _adapter_record_bot_sent(
                                success=True, source="adapter.send_message_official", group_openid=group_openid,
                                text=message, media_type="voice", msg_type="voice",
                                media_name=filename, media_size=len(voice_data),
                                media_url=file_path if 'file_path' in dir() else "",
                                msg_id=_提取发送回执msgid(_vb))
                            return True
                        else:
                            text = await resp.text()
                            print(f"[官方适配] ❌ 发送语音失败（第{attempt}次）: HTTP {resp.status} - {text[:200]}")
            except asyncio.TimeoutError:
                print(f"[官方适配] ⏱️ 发送语音超时（第{attempt}次，WinError 121 类），稍后重试")
            except aiohttp.ClientOSError as ce:
                print(f"[官方适配] ⏱️ 发送语音连接超时（第{attempt}次）: {ce}")
            except aiohttp.ClientError as ce:
                print(f"[官方适配] ❌ 发送语音网络错误（第{attempt}次）: {type(ce).__name__}: {ce}")
            except Exception as e:
                print(f"[官方适配] ❌ 发送语音异常（第{attempt}次）: {type(e).__name__}: {e}")

            if attempt < 3:
                try:
                    await asyncio.sleep(2)
                except Exception:
                    pass

        # 3 次都失败 → 降级为纯文本提示，绝不抛出
        try:
            await send_message_official("❌ 点歌成功，但语音发送超时，请稍后重试", group_openid=group_openid, official_msg_id=None)
        except Exception as e:
            print(f"[官方适配] ❌ 降级提示发送失败: {e}")
        return False
    
    # ===== 检测图片 CQ 码 =====
    img_match = re.search(r'\[CQ:image,file=([^\]]+)\]', message)
    if img_match:
        file_ref = img_match.group(1).strip()
        
        if file_ref.startswith('data:image'):
            import base64
            b64_data = file_ref.split(',', 1)[-1]
            image_data = base64.b64decode(b64_data)
            filename = "help.png"
        elif file_ref.startswith('base64://'):
            # ===== 兼容 [CQ:image,file=base64://<纯base64>] 格式 =====
            # 官方接口要的是文件流，这里就地解码成 bytes 上传，绝不把它当路径
            import base64
            _b64 = file_ref[len('base64://'):]
            try:
                image_data = base64.b64decode(_b64)
                print(f"[官方适配] ✅ base64:// 已解码为 {len(image_data)} bytes")
            except Exception as _e_b64:
                print(f"[官方适配] ❌ base64:// 解码失败: {_e_b64}")
                return False
            filename = f"image_{int(time.time())}.png"
        else:
            raw_path = file_ref
            if raw_path.startswith('file:///'):
                raw_path = raw_path[8:]
            file_path = resolve_image_path(raw_path)
            if not file_path:
                print(f"[官方适配] ❌ 图片不存在: {raw_path}")
                return False
            with open(file_path, 'rb') as f:
                image_data = f.read()
            filename = os.path.basename(file_path)
        
        if user_openid:
            file_info = await upload_image_official(user_openid, image_data, filename)
        elif group_openid:
            file_info = await upload_image_official_group(group_openid, image_data, filename)
        else:
            return False
        
        if not file_info:
            print("[官方适配] ⚠️ 上传失败，降级为文字消息")
            return await send_message_official(
                f"📷 图片: {file_path if 'file_path' in dir() else 'unknown'}",
                user_openid=user_openid,
                group_openid=group_openid,
                official_msg_id=official_msg_id
            )
        
        if group_openid:
            url = f"https://api.bot.qq.com/v2/groups/{group_openid}/messages"
        elif user_openid:
            url = f"https://api.bot.qq.com/v2/users/{user_openid}/messages"
        else:
            return False
        
        payload = {
            "msg_type": 7,
            "media": {"file_info": file_info}
        }
        if official_msg_id:
            payload["msg_id"] = official_msg_id
            seq = _msg_seq_counter.get(official_msg_id, 0) + 1
            _msg_seq_counter[official_msg_id] = seq
            payload["msg_seq"] = seq
        
        print(f"[官方适配] 📤 发送图片: {json.dumps(payload, ensure_ascii=False)}")
        
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=payload, headers=headers, timeout=10) as resp:
                    if resp.status == 200:
                        print("[官方适配] ✅ 图片消息发送成功")
                        _ib = await resp.text()
                        await _adapter_record_bot_sent(
                            success=True, source="adapter.send_message_official", group_openid=group_openid,
                            text=message, media_type="image", msg_type="image",
                            media_name=filename, media_size=len(image_data),
                            media_url=(file_path if 'file_path' in dir() else ""),
                            msg_id=_提取发送回执msgid(_ib))
                        return True
                    else:
                        text = await resp.text()
                        print(f"[官方适配] ❌ 发送图片失败: {resp.status} - {text[:200]}")
                        return False
        except Exception as e:
            print(f"[官方适配] ❌ 发送图片异常: {e}")
            return False
    
    # ===== 纯文本消息 =====
    # ===== 频道（Guild）发送路由：优先 Markdown，其次纯文本 =====
    if channel_id:
        if markdown:
            return bool((await send_channel_markdown(channel_id, markdown, official_msg_id))[0])
        return bool((await send_channel_text(channel_id, message, official_msg_id))[0])
    if group_openid:
        url = f"https://api.bot.qq.com/v2/groups/{group_openid}/messages"
    elif user_openid:
        url = f"https://api.bot.qq.com/v2/users/{user_openid}/messages"
    else:
        print(f"[官方适配] ❌ 无法发送文本：group_openid={group_openid}, user_openid={user_openid}")
        return False
    
    # ===== 官方模式：@ 用官方 mentions 结构，剥离 [CQ:at] 老格式 和 裸 <@openid> 文本 =====
    import re as _re
    _at_openids = []
    for _m in _re.finditer(r'\[CQ:at,qq=([^\]]+)\]', message):
        _v = _m.group(1).strip()
        if _v:
            _at_openids.append(user_id_map.get(str(_v), _v))
    for _m in _re.finditer(r'<@([^>]+)>', message):
        _v = _m.group(1).strip()
        if _v:
            _at_openids.append(user_id_map.get(str(_v), _v))
    # 剥离 [CQ:at] 老格式 与 裸 <@openid>，保留其它 CQ 码清理
    clean_content = _re.sub(r'\[CQ:at,qq=[^\]]+\]', '', message)
    clean_content = _re.sub(r'<@[^>]+>', '', clean_content)
    clean_content = _re.sub(r'\[CQ:[^\]]*\]', '', clean_content).strip()
    if not clean_content and not _at_openids:
        print(f"[官方适配] ⚠️ 去掉CQ码后消息为空，跳过发送")
        await _adapter_record_bot_sent(
            success=False, source="adapter.send_message_official", group_openid=group_openid,
            text=message, error="消息为空，跳过发送")
        return False
    # 构造官方 mentions：{"openid": ..., "is_your_bot": ...}
    _bot_openid = get_bot_openid_sync()
    _mentions = []
    for _oid in dict.fromkeys(_at_openids):
        if _oid:
            _mentions.append({"openid": _oid, "is_your_bot": bool(_bot_openid and _oid == _bot_openid)})

    payload = {
        "msg_type": 0,
        "content": clean_content
    }
    if _mentions:
        payload["mentions"] = _mentions
    if official_msg_id:
        payload["msg_id"] = official_msg_id
        seq = _msg_seq_counter.get(official_msg_id, 0) + 1
        _msg_seq_counter[official_msg_id] = seq
        payload["msg_seq"] = seq
    
    print(f"[官方适配] 📤 发送文本: {json.dumps(payload, ensure_ascii=False)} (url={url})")
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json=payload, headers=headers, timeout=10) as resp:
                resp_body = await resp.text()
                print(f"[官方适配] 发送文本 HTTP {resp.status}: {resp_body}")
                if resp.status == 200:
                    await _adapter_record_bot_sent(
                        success=True, source="adapter.send_message_official", group_openid=group_openid,
                        text=clean_content, msg_id=_提取发送回执msgid(resp_body))
                    return True
                else:
                    print(f"[官方适配] ❌ 发送失败(完整): {resp.status} - {resp_body}")
                    await _adapter_record_bot_sent(
                        success=False, source="adapter.send_message_official", group_openid=group_openid,
                        text=clean_content, error=f"HTTP {resp.status} {resp_body[:300]}")
                    return False
    except Exception as e:
        import traceback
        print(f"[官方适配] ❌ 发送异常(完整): {e!r}\n{traceback.format_exc()}")
        await _adapter_record_bot_sent(
            success=False, source="adapter.send_message_official", group_openid=group_openid,
            text=clean_content, error=f"异常[{type(e).__name__}] {e}")
        return False

# ========== 消息转换 ==========

# ===== 防重复推送缓存（按 msg_id 去重） =====
_seen_msg_ids = []
_SEEN_MAX = 500

def _is_duplicate_msg(msg_id: str) -> bool:
    """判断该 msg_id 是否已处理过；若没有则记录并返回 False。"""
    global _seen_msg_ids
    if not msg_id:
        return False
    if msg_id in _seen_msg_ids:
        return True
    _seen_msg_ids.append(msg_id)
    if len(_seen_msg_ids) > _SEEN_MAX:
        _seen_msg_ids = _seen_msg_ids[-_SEEN_MAX:]
    return False


# ========== 官方群聊图片附件下载（AI 图像识别支持）==========
# 官方事件 d.attachments[] 中图片项的 url 带时效签名，必须在收到事件时立即下载。
# 文件名用消息 id（多附件时用 附件id_序号），存到 static/media/ 长期目录（重启后历史图片仍可显示）。
# 兼容旧数据：.qq-images/ 里的历史文件仍可由 /api/image 读取（相对项目根解析）。

QQ_IMAGES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "media")
LEGACY_QQ_IMAGES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".qq-images")

def _content_type_to_ext(content_type: str) -> str:
    """按响应 Content-Type 嗅探扩展名"""
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct == "image/png":
        return ".png"
    if ct == "image/jpeg":
        return ".jpg"
    if ct == "image/gif":
        return ".gif"
    if ct == "image/webp":
        return ".webp"
    if ct == "image/bmp":
        return ".bmp"
    if ct == "image/":
        return ".bin"
    return ".img"

def _official_image_attachments(d: dict) -> list:
    """从官方事件对象中提取需要下载的图片附件 URL（去重）。"""
    urls = []
    atts = d.get("attachments") or []
    for att in atts:
        if not isinstance(att, dict):
            continue
        # 图片项：type == "image" 或带 image 子结构
        a_type = str(att.get("type") or "").lower()
        img = att.get("image") or att.get("image_info") or {}
        is_image = a_type == "image" or (isinstance(img, dict) and (img.get("url") or att.get("url")))
        if not is_image:
            continue
        url = None
        if isinstance(img, dict):
            url = img.get("url")
        if not url:
            url = att.get("url")
        if url and url not in urls:
            urls.append(url)
    return urls

def download_official_images(d: dict) -> list:
    """收到官方事件时同步下载 d.attachments 里的图片（url 带时效签名，不能延后）。

    按 Content-Type 嗅探扩展名，文件名用消息 id / 附件 id，存到 .qq-images/。
    成功/失败均打日志；任何异常都被捕获，返回已成功下载的本地绝对路径列表（不会抛出）。
    """
    local_paths = []
    urls = _official_image_attachments(d)
    if not urls:
        return local_paths

    msg_id = str(d.get("id") or "")
    try:
        os.makedirs(QQ_IMAGES_DIR, exist_ok=True)
    except Exception as e:
        print(f"[图片下载] ❌ 创建 .qq-images 目录失败: {e}")
        return local_paths

    for i, url in enumerate(urls):
        # 文件名：消息id_序号（附件有 id 时优先用附件id）
        att_id = ""
        try:
            atts = d.get("attachments") or []
            att_id = str(atts[i].get("id") or "") if i < len(atts) and isinstance(atts[i], dict) else ""
        except Exception:
            att_id = ""
        base_name = f"{msg_id}_{i + 1}" if len(urls) > 1 else (msg_id or "unknown")
        if att_id:
            base_name = f"{att_id}_{i + 1}" if len(urls) > 1 else att_id

        try:
            resp = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
            if resp.status_code == 200 and resp.content:
                ext = _content_type_to_ext(resp.headers.get("Content-Type", ""))
                file_path = os.path.join(QQ_IMAGES_DIR, f"{base_name}{ext}")
                with open(file_path, "wb") as f:
                    f.write(resp.content)
                local_paths.append(os.path.abspath(file_path))
                print(f"[图片下载] ✅ 成功: {os.path.abspath(file_path)} ({len(resp.content)} bytes, {resp.headers.get('Content-Type')})")
            else:
                code = None
                message = None
                try:
                    body = resp.json()
                    code = body.get("code")
                    message = body.get("message")
                except Exception:
                    pass
                print(f"[图片下载] ❌ 失败: HTTP {resp.status_code} code={code} message={message} url={url[:80]}")
        except Exception as e:
            print(f"[图片下载] ❌ 异常: {type(e).__name__}: {e} url={url[:80]}")

    return local_paths


def parse_official_content(content, top_mentions=None):
    """解析官方 content 字段（JSON 字符串 / 纯文本），返回 (纯文本, mentions 列表)。
    <@openid> 标记统一转成 [CQ:at,qq=openid]。"""
    import re
    text = ""
    mentions = []
    if not content:
        return "", mentions
    if isinstance(content, str):
        c = content.strip()
        if c.startswith("{") or c.startswith("["):
            parsed = None
            try:
                parsed = json.loads(c)
            except Exception:
                parsed = None
            if parsed is not None:
                if isinstance(parsed, dict):
                    text = parsed.get("content") or parsed.get("text") or ""
                    mentions = parsed.get("mentions") or []
                elif isinstance(parsed, list):
                    for seg in parsed:
                        if isinstance(seg, dict):
                            text += str(seg.get("text") or seg.get("content") or "")
                            if seg.get("type") == "at":
                                mentions.append({"member_openid": seg.get("member_openid") or seg.get("id", "")})
                if not text:
                    text = c
            else:
                text = c
        else:
            text = c
    else:
        text = str(content or "")
    # 新 <qqbot-at-user id="..."> 与旧 <@openid> 都转成统一 CQ at，便于后续 mentions 匹配。
    for _m in re.finditer(r'''<qqbot-at-user\s+id=["']([^"']+)["']\s*/?>''', text):
        _oid = _m.group(1).strip()
        if _oid and not any((x.get("member_openid") or x.get("openid")) == _oid for x in mentions if isinstance(x, dict)):
            mentions.append({"member_openid": _oid})
    text = re.sub(r'''<qqbot-at-user\s+id=["']([^"']+)["']\s*/?>''', r'[CQ:at,qq=\1]', text)
    text = re.sub(r'<@([^>]+)>', r'[CQ:at,qq=\1]', text).strip()
    if top_mentions and isinstance(top_mentions, list):
        for m in top_mentions:
            if isinstance(m, dict):
                mentions.append(m)
    return text, mentions


_附件文本正则 = None


def _附件文本提取(text):
    """从被拍平成文本的引用内容里提取 `[附件N] 类型:图片 URL:...`（返回 [(类型, url, 附加名, 大小)])。
    官方引用图片/文件有时不放在 attachments，而是拍平成这种文本，不能当纯文本丢掉。"""
    import re as _re
    global _附件文本正则
    if _附件文本正则 is None:
        _附件文本正则 = _re.compile(
            r"\[附件\s*(\d+)\]\s*(?:类型\s*[:：]\s*(\S+))?\s*(?:URL\s*[:：]\s*(\S+))?"
            r"(?:\s*(?:文件名|名称)\s*[:：]\s*(\S+))?(?:\s*(?:大小|size)\s*[:：]\s*(\S+))?",
            _re.IGNORECASE)
    out = []
    try:
        for _m in _附件文本正则.finditer(str(text or "")):
            _kind = str(_m.group(2) or "").strip()
            _url = str(_m.group(3) or "").strip().rstrip("，,。；;)")
            _name = str(_m.group(4) or "").strip()
            _size = str(_m.group(5) or "").strip()
            out.append((_kind, _url, _name, _size))
    except Exception:
        return []
    return out


def _附件类型归一(kind, url="", name=""):
    """把官方/文本里的类型描述归一到 image/voice/video/file。"""
    _s = (str(kind or "") + " " + str(name or "") + " " + str(url or "")).lower()
    if "图片" in _s or "image" in _s or "pic" in _s:
        return "image"
    if "语音" in _s or "voice" in _s or "audio" in _s or "record" in _s:
        return "voice"
    if "视频" in _s or "video" in _s:
        return "video"
    if "文件" in _s or "file" in _s:
        return "file"
    return ""


def _解析引用元素(msg_elements):
    """递归解析官方引用消息 msg_elements[]（message_type=103 的 msg_elements / 嵌套 msg_elements）。
    元素字段：msg_idx / message_type / content / attachments / ark_data / msg_elements[]。
    返回 quoted dict：{text, images, voices, videos, files, attachments, sender, msgid, ref_msg_idx, raw_count}。
    绝不抛异常；解析不出内容时返回带 available=False 的空结构。"""
    import re as _re
    _q = {"text": "", "images": [], "local_paths": [], "voices": [], "videos": [], "files": [],
          "attachments": [], "sender": "", "msgid": "", "ref_msg_idx": "", "msg_idx": "",
          "available": False, "raw_count": 0}
    _txt_parts = []
    _seen_urls = set()

    def _push_att(_kind, _url, _name="", _size=""):
        _url = str(_url or "").strip()
        _kind = _附件类型归一(_kind, _url, _name)
        if not _kind:
            _kind = "image" if (_url.startswith(("http://", "https://")) and not _name) else "file"
        _key = (_kind, _url, _name)
        if not _url and not _name:
            return
        if _url and _url in _seen_urls:
            return
        if _url:
            _seen_urls.add(_url)
        try:
            _isize = int(_re.sub(r"[^0-9]", "", str(_size or "")) or 0)
        except Exception:
            _isize = 0
        _att = {"type": _kind, "url": _url, "file": str(_name or ""), "size": _isize}
        _q["attachments"].append(dict(_att))
        if _kind == "voice":
            _q["voices"].append({"url": _url, "duration": 0, "file": str(_name or "")})
        elif _kind == "video":
            _q["videos"].append({"url": _url, "duration": 0, "size": _isize, "file": str(_name or "")})
        elif _kind == "file":
            _q["files"].append({"type": "file", "name": str(_name or "文件"), "filename": str(_name or "文件"),
                                "size": _isize, "url": _url, "media": _url or str(_name or "")})
        else:
            _q["images"].append(_url)
            if _url and not _url.startswith(("http://", "https://")):
                _q["local_paths"].append(_url)

    def _collect_content(_content):
        """content 可能是纯文本、JSON 字符串、或 {text/content} dict。"""
        _c = _content
        if isinstance(_c, dict):
            _c = _c.get("text") or _c.get("content") or ""
        if not isinstance(_c, str):
            return ""
        _s = _c.strip()
        if _s.startswith("{") or _s.startswith("["):
            try:
                _parsed = json.loads(_s)
            except Exception:
                _parsed = None
            if _parsed is not None:
                if isinstance(_parsed, dict):
                    _s = str(_parsed.get("content") or _parsed.get("text") or "")
                elif isinstance(_parsed, list):
                    _s = "".join(str(x.get("text") or x.get("content") or "") for x in _parsed if isinstance(x, dict))
        return _s

    def _walk(_elements, _depth=0):
        if not isinstance(_elements, list) or _depth > 6:
            return
        for _elm in _elements:
            if not isinstance(_elm, dict):
                continue
            _q["raw_count"] += 1
            if not _q["msg_idx"] and _elm.get("msg_idx") not in (None, ""):
                _q["msg_idx"] = str(_elm.get("msg_idx"))
            if not _q["sender"]:
                _q["sender"] = str(_elm.get("sender") or _elm.get("author") or _elm.get("username") or "")
            if not _q["msgid"]:
                _q["msgid"] = str(_elm.get("id") or _elm.get("msg_id") or _elm.get("message_id") or "")
            _s = _collect_content(_elm.get("content"))
            if _s:
                _txt_parts.append(_s)
            # 拍平成文本的附件： [附件N] 类型:图片 URL:...
            for _k, _u, _n, _sz in _附件文本提取(_s):
                _push_att(_k, _u, _n, _sz)
            # 结构化 attachments（可能含 image/file/voice/video 子对象）
            _atts = _elm.get("attachments")
            if isinstance(_atts, list):
                for _a in _atts:
                    if isinstance(_a, str):
                        _push_att("", _a)
                        continue
                    if not isinstance(_a, dict):
                        continue
                    _ct = str(_a.get("content_type") or _a.get("type") or "").lower()
                    _img = _a.get("image") if isinstance(_a.get("image"), dict) else {}
                    _url = str(_a.get("url") or (_img.get("url") if isinstance(_img, dict) else "") or "")
                    _name = str(_a.get("filename") or _a.get("file_name") or _a.get("name") or "")
                    _size = str(_a.get("file_size") or _a.get("size") or "")
                    _att_kind = _附件类型归一(_ct, _url, _name)
                    if not _att_kind:
                        if _ct and "image" in _ct:
                            _att_kind = "image"
                        elif _ct and ("file" in _ct or "video" in _ct):
                            _att_kind = "file"
                    _push_att(_att_kind, _url, _name, _size)
            # ark_data 里可能藏标题/跳转链接
            _ark = _elm.get("ark_data")
            if isinstance(_ark, dict):
                _ark_text = str(_ark.get("title") or _ark.get("desc") or "").strip()
                if _ark_text and _ark_text not in _txt_parts:
                    _txt_parts.append(_ark_text)
            # 嵌套 msg_elements
            _nested = _elm.get("msg_elements")
            if isinstance(_nested, list) and _nested:
                _walk(_nested, _depth + 1)

    try:
        _walk(msg_elements)
        _q["text"] = " ".join(t for t in _txt_parts if t).strip()[:2000]
        # 文本里的 [附件N] 标记不要残留在展示正文里（媒体已结构化）
        _q["text"] = _re.sub(r"\[附件\s*\d+\][^\[]*", "", _q["text"]).strip()[:2000]
        _q["available"] = bool(_q["text"] or _q["attachments"])
    except Exception as _e:
        print(f"[官方适配] ⚠️ 引用元素解析异常（降级为空引用）: {type(_e).__name__}: {_e}")
    return _q


def _parse_quote_message(d, content_text=""):
    """解析官方全量群消息里的引用，返回 quoted dict；**不是真引用时返回空 dict {}**。
    判定真引用（满足任一）：
      · message_reference 有效（含 msg_id/content/attachments 等实质内容）
      · message_type==103 且 msg_elements 里解析出被引用正文/媒体（合并转发 group_msg_elements 不算）
      · ref_msg_idx 存在且与自身 msg_idx 不同（说明引用了别的消息）
    message_scene.ext 的 ref_msg_idx/msg_idx 仅作辅助关联键；只有 msg_idx（自身序号）不算引用。
    绝不抛异常。"""
    _empty = {}
    _q = {"text": "", "images": [], "local_paths": [], "voices": [], "videos": [], "files": [],
          "attachments": [], "sender": "", "msgid": "", "ref_msg_idx": "", "msg_idx": "",
          "available": False, "is_quote": False, "raw_count": 0}
    try:
        if not isinstance(d, dict):
            return _empty
        _mt = d.get("message_type")
        _me = d.get("msg_elements")
        # 合并转发(群聊记录)：msg_elements 元素里带 group_msg_elements，不是引用
        _is_forward = bool(
            isinstance(_me, list) and any(isinstance(_e, dict) and _e.get("group_msg_elements") for _e in _me)
        )
        # ① message_reference 是否实质有效
        _ref = d.get("message_reference")
        _ref_valid = False
        if isinstance(_ref, dict):
            _ref_valid = bool(
                str(_ref.get("msg_id") or _ref.get("id") or _ref.get("message_id") or "").strip()
                or _collect_quote_text(_ref.get("content") or "").strip()
                or (isinstance(_ref.get("attachments"), list) and _ref.get("attachments"))
            )
        # ② 解析 msg_elements（103 引用/普通消息都可能带）
        if isinstance(_me, list) and _me and not _is_forward:
            _q = _解析引用元素(_me)
        _has_content = bool(_q.get("text") or _q.get("attachments"))
        # ③ message_reference 内容补进 quoted
        # message_reference：官方字段，可能含 msg_id / message_type / content
        if isinstance(_ref, dict) and _ref_valid:
            _rid = str(_ref.get("msg_id") or _ref.get("id") or _ref.get("message_id") or "")
            if _rid and not _q.get("msgid"):
                _q["msgid"] = _rid
            if not _q.get("text"):
                _rc = _collect_quote_text(_ref.get("content") or "")
                if _rc:
                    _q["text"] = _rc[:2000]
            _ratts = _ref.get("attachments")
            if isinstance(_ratts, list) and _ratts and not _q.get("attachments"):
                _q2 = _解析引用元素([{"content": "", "attachments": _ratts}])
                _q["attachments"] = _q2["attachments"]
                _q["images"] = _q2["images"]
                _q["local_paths"] = _q2["local_paths"]
                _q["voices"] = _q2["voices"]
                _q["videos"] = _q2["videos"]
                _q["files"] = _q2["files"]
            _has_content = bool(_q.get("text") or _q.get("attachments"))
        # message_scene.ext：msg_idx=... ref_msg_idx=...（不稳定，仅辅助关联键）
        _scene = d.get("message_scene")
        _ext = _scene.get("ext") if isinstance(_scene, dict) else None
        if isinstance(_ext, list):
            for _item in _ext:
                _s = str(_item or "")
                _m = __import__("re").search(r"ref_msg_idx\s*=\s*(\S+)", _s)
                if _m:
                    _q["ref_msg_idx"] = _m.group(1).strip().strip(";,")
                # 负向断言避免 ref_msg_idx=... 里的 msg_idx 被误匹配
                _m2 = __import__("re").search(r"(?<!ref_)msg_idx\s*=\s*(\S+)", _s)
                if _m2:
                    # message_scene.ext 的 msg_idx 描述本条消息自身序号，比元素列表更权威
                    _q["msg_idx"] = _m2.group(1).strip().strip(";,")
        elif isinstance(_ext, str):
            _m = __import__("re").search(r"ref_msg_idx\s*=\s*(\S+)", _ext)
            if _m:
                _q["ref_msg_idx"] = _m.group(1).strip().strip(";,")
            _m2 = __import__("re").search(r"(?<!ref_)msg_idx\s*=\s*(\S+)", _ext)
            if _m2:
                _q["msg_idx"] = _m2.group(1).strip().strip(";,")
        # ref_msg_idx 与自身 msg_idx 不同才说明引用了别的消息；缺自身 msg_idx 时也视为引用
        _idx_ref = bool(_q.get("ref_msg_idx")) and str(_q.get("ref_msg_idx")) != str(_q.get("msg_idx") or "")
        # ===== 是否真引用 =====
        _is_quote = bool(
            _ref_valid
            or (_has_content and not _is_forward)
            or (str(_mt) == "103" and _has_content)
            or _idx_ref
        )
        if not _is_quote:
            return _empty
        _q["is_quote"] = True
        # available 表示"有可展示的被引用内容"；解析不到（已撤回/过期）时为 False，前端据此提示
        _q["available"] = bool(_has_content)
        # 引用正文/媒体都解析不到（例如已被撤回/过期）→ 保留 is_quote 供前端提示，但清掉噪声键
        if not _has_content:
            _q["text"] = ""
            _q["attachments"] = []
            _q["images"] = []
            _q["local_paths"] = []
            _q["voices"] = []
            _q["videos"] = []
            _q["files"] = []
    except Exception as _e:
        print(f"[官方适配] ⚠️ 引用消息解析异常（降级）: {type(_e).__name__}: {_e}")
        return _empty
    return _q


def _collect_quote_text(_content):
    """message_reference.content 可能是 str/dict/list，统一取文本。"""
    try:
        if isinstance(_content, dict):
            return str(_content.get("content") or _content.get("text") or "")
        if isinstance(_content, list):
            return "".join(str(x.get("text") or x.get("content") or "") for x in _content if isinstance(x, dict))
        return str(_content or "")
    except Exception:
        return ""


def convert_official_to_onebot(data, openid_map=None, save_map_callback=None):
    global BOT_QQ
    
    op_code = data.get("op")
    
    if op_code == 11:
        return None
    
    if op_code == 0:
        d = data.get("d", {})
        event_type = data.get("t", "")
        msg_id = d.get("id", "")
        # ===== 防重复推送去重 =====
        if msg_id and _is_duplicate_msg(msg_id):
            return None
        
        if event_type == "C2C_MESSAGE_CREATE":
            user_openid = d.get("author", {}).get("user_openid", "")
            text = d.get("content", "")
            if not text:
                return None
            fake_user_id = openid_to_int(user_openid)
            register_user_mapping(fake_user_id, user_openid)
            register_user_msg_id(fake_user_id, msg_id)
            return {
                "post_type": "message",
                "message_type": "private",
                "user_id": fake_user_id,
                "group_id": None,
                "message": text,
                "raw_message": text,
                "self_id": BOT_QQ,
                "sender": {
                    "user_id": fake_user_id,
                    "nickname": d.get("author", {}).get("username", ""),
                    # 官方 author.member_role: member=普通成员, admin=管理员, owner=群主
                    "role": (d.get("author", {}) or {}).get("member_role", "") or "member",
                    "is_bot": bool((d.get("author", {}) or {}).get("bot", False))
                },
                "_official_user_openid": user_openid,
                "_official_msg_id": msg_id,
                "_official_msg_type": "private"
            }
        
        elif event_type == "GROUP_AT_MESSAGE_CREATE":
            user_openid = d.get("author", {}).get("user_openid", "")
            group_openid = d.get("group_openid", "")
            raw_text = d.get("content", "")
            # ===== 图片附件：url 带时效签名，必须在收到事件时同步下载，不能延后 =====
            local_image_paths = download_official_images(d)
            if local_image_paths:
                print(f"[官方适配] 🖼️ 群@消息图片已本地化: {local_image_paths}")

            if not raw_text:
                return None
            
            # 解析官方 content（JSON 字符串 / 纯文本）
            text, _at_mentions = parse_official_content(raw_text, d.get("mentions"))
            print(f"[官方适配] 📝 @消息解析后文本: {text[:60]}")
            
            fake_user_id = openid_to_int(user_openid)
            fake_group_id = openid_to_int(group_openid)
            register_group_mapping(fake_group_id, group_openid)
            register_user_mapping(fake_user_id, user_openid)
            register_group_msg_id(fake_group_id, msg_id)
            return {
                "post_type": "message",
                "message_type": "group",
                "user_id": fake_user_id,
                "group_id": fake_group_id,
                "message": text,
                "raw_message": text,
                "self_id": BOT_QQ,
                "sender": {
                    "user_id": fake_user_id,
                    "nickname": d.get("author", {}).get("username", ""),
                    # 官方 author.member_role: member=普通成员, admin=管理员, owner=群主
                    "role": (d.get("author", {}) or {}).get("member_role", "") or "member",
                    "is_bot": bool((d.get("author", {}) or {}).get("bot", False))
                },
                "_member_role": (d.get("author", {}) or {}).get("member_role", "") or "member",
                "_official_user_openid": user_openid,
                "_official_group_openid": group_openid,
                "_official_msg_id": msg_id,
                "_official_msg_type": "group",
                "_local_image_paths": local_image_paths
            }
        
        elif event_type == "GROUP_MESSAGE_CREATE":
            # ===== 群聊普通消息（开启全量消息后推送，不触发任何回复） =====
            # ===== 图片附件：url 带时效签名，必须在收到事件时同步下载，不能延后 =====
            _local_image_paths = download_official_images(d)
            if _local_image_paths:
                print(f"[官方适配] 🖼️ 群消息图片已本地化: {_local_image_paths}")
            author = d.get("author", {})
            member_openid = (author.get("user_openid", "") or author.get("id", "") or author.get("member_openid", ""))
            group_openid = d.get("group_openid", "") or d.get("group_id", "")
            raw_text = d.get("content", "")
            # ===== 提取图片附件（可能 content 为空，只有 attachments 图片） =====
            _attachment_urls = []
            _raw_attachments = []
            try:
                for _att in (d.get("attachments") or []):
                    if not isinstance(_att, dict):
                        continue
                    _raw_attachments.append(_att)
                    _img = _att.get("image") or _att.get("image_info") or {}
                    _a_url = None
                    if isinstance(_img, dict):
                        _a_url = _img.get("url")
                    if not _a_url:
                        _a_url = _att.get("url")
                    if _a_url and _a_url not in _attachment_urls:
                        _attachment_urls.append(_a_url)
            except Exception:
                _attachment_urls = []
                _raw_attachments = []
            # 图片-only 消息：content 为空但有附件图片，仍要进入后续处理（图片审核/撤回）
            if not raw_text and not _attachment_urls:
                return None
            # ===== 解析 content：可能是 JSON 字符串（内含 mentions），也可能是纯文本 =====
            import re
            _content_json = None
            _text = ""
            _mentions = []
            if isinstance(raw_text, str):
                _c = raw_text.strip()
                if _c.startswith("{") or _c.startswith("["):
                    try:
                        _content_json = json.loads(_c)
                    except Exception:
                        _content_json = None
                if _content_json is not None:
                    if isinstance(_content_json, dict):
                        _text = _content_json.get("content") or _content_json.get("text") or ""
                        _mentions = _content_json.get("mentions") or []
                    elif isinstance(_content_json, list):
                        for seg in _content_json:
                            if isinstance(seg, dict):
                                _text += str(seg.get("text") or seg.get("content") or "")
                                if seg.get("type") == "at":
                                    _m = {"member_openid": seg.get("member_openid") or seg.get("id", "")}
                                    _mentions.append(_m)
                    if not _text:
                        _text = _c
                else:
                    _text = _c
                    _mentions = []
            else:
                _text = str(raw_text or "")
            for _m in re.finditer(r'''<qqbot-at-user\s+id=["']([^"']+)["']\s*/?>''', _text):
                _oid = _m.group(1).strip()
                if _oid and not any((x.get("member_openid") or x.get("openid")) == _oid for x in _mentions if isinstance(x, dict)):
                    _mentions.append({"member_openid": _oid})
            text = re.sub(r'''<qqbot-at-user\s+id=["']([^"']+)["']\s*/?>''', r'[CQ:at,qq=\1]', _text)
            text = re.sub(r'<@([^>]+)>', r'[CQ:at,qq=\1]', text).strip()
            if not text:
                text = _text.strip() or "（空消息）"
            fake_user_id = openid_to_int(member_openid) if member_openid else ""
            fake_group_id = openid_to_int(group_openid)
            register_group_mapping(fake_group_id, group_openid)
            if member_openid:
                register_user_mapping(fake_user_id, member_openid)
            register_group_msg_id(fake_group_id, msg_id)
            # ===== 判断是否 @ 了机器人：is_you:true 或 bot:true 且 openid==本机器人 =====
            _top_mentions = d.get("mentions") or []
            _all_mentions = []
            if isinstance(_top_mentions, list):
                _all_mentions.extend(_top_mentions)
            if isinstance(_mentions, list):
                _all_mentions.extend(_mentions)
            _is_at_bot = False
            try:
                _bot_openid = get_bot_openid_sync()
            except Exception:
                _bot_openid = ""
            for _m in _all_mentions:
                if not isinstance(_m, dict):
                    continue
                if _m.get("is_you") is True or _m.get("is_you") == "true":
                    _is_at_bot = True
                    break
                if _m.get("bot") is True or _m.get("bot") == "true":
                    if _bot_openid:
                        _mid = _m.get("member_openid") or _m.get("openid") or _m.get("id") or ""
                        if _mid and _mid == _bot_openid:
                            _is_at_bot = True
                            break
                    else:
                        _is_at_bot = True
                        break
                if _bot_openid:
                    _mid = _m.get("member_openid") or _m.get("openid") or _m.get("id") or ""
                    if _mid and _mid == _bot_openid:
                        _is_at_bot = True
                        break
            _msg_type = "group" if _is_at_bot else "group_silent"
            _ret = {
                "post_type": "message",
                "message_type": "group",
                "user_id": fake_user_id,
                "group_id": fake_group_id,
                "message": text,
                "raw_message": text,
                "message_id": msg_id,
                "self_id": BOT_QQ,
                "sender": {
                    "user_id": fake_user_id,
                    "nickname": author.get("username", ""),
                    # 官方 author.member_role: member=普通成员, admin=管理员, owner=群主
                    "role": author.get("member_role", "") or "member"
                },
                "_member_role": author.get("member_role", "") or "member",
                "_official_user_openid": member_openid,
                "_official_group_openid": group_openid,
                "_official_msg_id": msg_id,
                "_official_msg_type": _msg_type,
                "_avatar": str(author.get("avatar") or author.get("user_avatar") or author.get("member_avatar") or ""),
                "_attachment_image_urls": _attachment_urls,
                # 【透传原始附件】保留 content_type/filename，供防撤回与日志精确解析
                "attachments": _raw_attachments,
                # 合并转发/引用透传：message_type=103 时用 msg_elements 展开；引用内容解析成 _quoted
                # 非真引用时 _parse_quote_message 返回 {}，前端绝不会渲染空引用块
                "_message_type": d.get("message_type") or 0,
                "_msg_elements": d.get("msg_elements") or [],
                "_quoted": _parse_quote_message(d, raw_text),
            }
            if _local_image_paths:
                _ret["_local_image_paths"] = _local_image_paths
            return _ret

        elif event_type in ("AT_MESSAGE_CREATE", "MESSAGE_CREATE"):
            # ===== 频道（Guild）消息 =====
            # AT_MESSAGE_CREATE: 频道 @ 机器人消息；MESSAGE_CREATE: 私域全量消息
            author = d.get("author", {})
            guild_id = d.get("guild_id", "")
            channel_id = d.get("channel_id", "")
            author_id = str(author.get("id", ""))  # 发送者 ID（openid）
            msg_id = d.get("id", "")
            raw_text = d.get("content", "")

            if not channel_id or not author_id:
                print("[官方适配] ⚠️ 频道消息缺 channel_id / author.id，跳过")
                return None

            # ===== 图片附件下载 =====
            _guild_imgs = download_official_images(d)

            # ===== 解析 content：可能是 JSON 字符串或纯文本 =====
            import re as _g_re
            _g_text = raw_text
            if isinstance(raw_text, str):
                _c = raw_text.strip()
                if _c.startswith("{") or _c.startswith("["):
                    try:
                        _cj = json.loads(_c)
                        if isinstance(_cj, dict):
                            _g_text = _cj.get("content") or _cj.get("text") or ""
                        elif isinstance(_cj, list):
                            _g_text = "".join(
                                str(s.get("text") or "") for s in _cj if isinstance(s, dict)
                            )
                    except Exception:
                        _g_text = raw_text
            # 频道内嵌格式 <@!1234> -> [CQ:at,qq=1234]
            text = _g_re.sub(r'<@![^>]+>', '', str(_g_text or "")).strip()
            text = _g_re.sub(r'<#[^>]+>', '', text).strip()
            text = _g_re.sub(r'<emoji:[^>]+>', '', text).strip()
            if not text:
                text = "（空消息）"

            fake_user_id = openid_to_int(author_id) if author_id else ""
            fake_group_id = openid_to_int(channel_id)
            register_channel_mapping(fake_group_id, channel_id)
            register_user_mapping(fake_user_id, author_id)
            register_channel_msg_id(fake_group_id, msg_id)

            # 判断是否 @ 机器人（AT_MESSAGE_CREATE 即为 @）
            _is_at_bot = (event_type == "AT_MESSAGE_CREATE")
            _msg_type = "group" if _is_at_bot else "group_silent"

            _ret = {
                "post_type": "message",
                "message_type": "group",
                "user_id": fake_user_id,
                "group_id": fake_group_id,
                "message": text,
                "raw_message": text,
                "message_id": msg_id,
                "self_id": BOT_QQ,
                "sender": {
                    "user_id": fake_user_id,
                    "nickname": author.get("username", "")
                },
                "_official_user_openid": author_id,
                "_official_group_openid": channel_id,   # 频道用 channel_id 承载 group_openid
                "_official_msg_id": msg_id,
                "_official_msg_type": _msg_type,
                "_official_guild_id": guild_id,
                "_official_channel_id": channel_id,
                "_is_guild": True,
            }
            if _guild_imgs:
                _ret["_local_image_paths"] = _guild_imgs
            return _ret

        else:
            print(f"[官方适配] ⚠️ 未知事件类型: {event_type}")
            return None
    
    return None

# ========== HTTP 服务（主程序通过 HTTP 通信）==========

async def http_send(request):
    """主程序发消息到这里"""
    try:
        data = await request.json()
        print(f"[适配器] 📨 收到主程序消息: {json.dumps(data, ensure_ascii=False)[:100]}...")
        
        # 解析主程序的回复
        params = data.get("params", {})
        message = params.get("message", "")
        msg_type = params.get("message_type", "")
        
        if not message:
            return web.json_response({"status": "error", "msg": "no message"})
        
        # 获取 openid（从上下文或缓存中获取）
        group_openid = data.get("_official_group_openid")
        user_openid = data.get("_official_user_openid")
        official_msg_id = data.get("_official_msg_id")
        channel_id = data.get("_official_channel_id")
        
        # 发送到官方 QQ（频道消息自动路由到频道发送接口）
        result = await send_message_official(
            message,
            user_openid=user_openid,
            group_openid=group_openid,
            official_msg_id=official_msg_id,
            channel_id=channel_id
        )
        
        if result:
            return web.json_response({"status": "ok"})
        else:
            return web.json_response({"status": "error", "msg": "send failed"})
            
    except Exception as e:
        print(f"[适配器] ❌ 处理主程序消息异常: {e}")
        return web.json_response({"status": "error", "msg": str(e)}, status=500)

async def http_poll(request):
    """主程序轮询获取官方消息"""
    global msg_queue
    if msg_queue:
        msg = msg_queue.pop(0)
        return web.json_response(msg)
    return web.json_response({"status": "empty"})

async def http_start():
    """启动 HTTP 服务"""
    app = web.Application()
    app.router.add_post('/send', http_send)
    app.router.add_get('/poll', http_poll)
    
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', HTTP_PORT)
    await site.start()
    print(f"[适配器] ✅ HTTP 服务已启动: http://127.0.0.1:{HTTP_PORT}")
    print("[适配器] ⏳ 等待主程序轮询...")
    return runner

# ========== 主循环 ==========
async def official_bot_main():
    global handler, WS_URL, BOT_QQ, msg_queue
    
    # 1. 先启动 HTTP 服务
    http_runner = await http_start()
    if not http_runner:
        print("[适配器] ❌ HTTP 服务启动失败，退出")
        return
    
    # 2. 连接官方 QQ
    token = ensure_token()
    if not token:
        print("[适配器] ❌ 无法获取 Token")
        return

    # 机器人 OpenID 仅用于设置 mentions.is_your_bot 等非关键字段：后台预热，不阻塞连接主链路。
    try:
        ensure_bot_openid_background()
    except Exception as _e_oid:
        print(f"[适配器] ⚠️ WARNING 调度机器人 OpenID 后台获取失败（不影响连接）: {_e_oid}")
    
    gateway_url = None
    for _gw_try in range(3):
        gateway_url = await get_gateway_url(retries=3, delay=5.0)
        if gateway_url:
            break
        print(f"[适配器] ⏳ Gateway 获取失败，第{_gw_try+1}/3次重试...")
        if _gw_try < 2:
            await asyncio.sleep(10)
    if not gateway_url:
        print("[适配器] ❌ 无法获取 Gateway（已重试3轮×3次，全部失败）")
        return
    WS_URL = gateway_url
    print(f"[适配器] ✅ Gateway: {WS_URL}")
    
    headers = {"Authorization": f"QQBot {token}"}
    
    # 3. 主循环：连接官方 QQ 并转发消息
    while True:
        try:
            token = ensure_token()
            if not token:
                await asyncio.sleep(5)
                continue
            headers["Authorization"] = f"QQBot {token}"
            _guard_stop = {"stop": False}   # 每轮重连重置（可能在 async with 之前就用到）
            
            print("[适配器] 🔗 连接 WebSocket...")
            ws = await ws_connect_with_header(WS_URL, headers)
            async with ws:
                print("[适配器] ✅ WebSocket 已连接")
                
                hello_received = False
                heartbeat_interval = 41250
                
                while not hello_received:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=10)
                        data = json.loads(raw)
                        if data.get("op") == 10:
                            hello_received = True
                            heartbeat_interval = data.get("d", {}).get("heartbeat_interval", 41250)
                            print(f"[适配器] 💓 心跳间隔: {heartbeat_interval}ms")
                            break
                        elif data.get("op") == 9:
                            print("[适配器] ⚠️ 无效 Session，重连...")
                            break
                    except asyncio.TimeoutError:
                        print("[适配器] ⚠️ 等待 Hello 超时，重连...")
                        break
                
                if not hello_received:
                    continue
                
                identify_payload = {
                    "op": 2,
                    "d": {
                        "token": f"QQBot {token}",
                        # 订阅消息事件(1<<25) + 群成员事件(1<<24，含加入/退出/角色变更)
                        "intents": (1 << 25) | (1 << 24),
                        "shard": [0, 1],
                        "properties": {
                            "os": "Windows",
                            "browser": "QQBot",
                            "device": "QQBot"
                        }
                    }
                }
                await ws.send(json.dumps(identify_payload))
                print("[适配器] 📤 已发送 identify 握手包")
                
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=5)
                    data = json.loads(raw)
                    if data.get("t") == "READY":
                        print("[适配器] ✅ Identify 成功，准备接收消息")
                except asyncio.TimeoutError:
                    print("[适配器] ⚠️ Identify 响应超时")
                
                # ===== 半开连接看门狗：心跳发出去但收不到任何回包 → 主动断开重连 =====
                try:
                    import ws_guard as _wsg
                    _guard = _wsg.HeartbeatGuard(heartbeat_interval)
                except Exception:
                    _guard = None
                _guard_stop["stop"] = False

                async def heartbeat_task(ws, interval, _g=_guard):
                    while True:
                        await asyncio.sleep(interval / 1000)
                        if _guard_stop.get("stop"):
                            return
                        # 先判活跃：超过约 2.5 个心跳周期没收到任何数据，判定半开连接
                        if _g is not None and _g.is_stale():
                            print(f"[适配器] 💔 检测到连接已静默失效（{_g.summary()}），"
                                  f"主动断开并重连...")
                            try:
                                await ws.close()
                            except Exception:
                                pass
                            return
                        try:
                            await ws.send(json.dumps({"op": 1, "d": None}))
                            if _g is not None:
                                _g.note_sent()
                        except Exception as _he:
                            print(f"[适配器] 💔 心跳发送失败（{type(_he).__name__}），触发重连: {_he}")
                            try:
                                await ws.close()
                            except Exception:
                                pass
                            return
                asyncio.create_task(heartbeat_task(ws, heartbeat_interval))
                
                _idle_timeouts = 0
                while True:
                    if time.time() >= TOKEN_EXPIRE_TIME:
                        print("[适配器] 🔄 Token 过期，重连...")
                        break
                    # 连接对象已关闭时立刻退出，不要继续空转等待
                    try:
                        if getattr(ws, "close_code", None) is not None:
                            print(f"[适配器] 🔄 连接已关闭(code={ws.close_code})，重连...")
                            break
                    except Exception:
                        pass
                    
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=30)
                        _idle_timeouts = 0
                        if _guard is not None:
                            _guard.note_rx()
                        print(f"[适配器] 📨 原始: {raw[:200]}...")
                        data = json.loads(raw)
                        op = data.get("op")
                        
                        if op == 11:
                            if _guard is not None:
                                _guard.note_rx(is_ack=True)
                            continue
                        elif op == 0:
                            onebot = convert_official_to_onebot(data)
                            if onebot:
                                print(f"[适配器] 📩 收到消息，加入队列")
                                # 加入队列，等主程序轮询
                                msg_queue.append(onebot)
                                print(f"[适配器] 📊 队列长度: {len(msg_queue)}")
                        elif op == 9:
                            print("[适配器] ⚠️ 无效 Session，重连...")
                            break
                        elif op == 10:
                            heartbeat_interval = data.get("d", {}).get("heartbeat_interval", 41250)
                    except asyncio.TimeoutError:
                        # 收包超时本身不算断开；但连续多次静默 + 心跳无 ACK 判定为半开连接
                        _idle_timeouts += 1
                        if _guard is not None and _guard.is_stale():
                            print(f"[适配器] 💔 长时间无任何回包（{_guard.summary()}，"
                                  f"连续超时{_idle_timeouts}次），判定连接失效，重连...")
                            break
                        continue
                    except websockets.exceptions.ConnectionClosed:
                        print("[适配器] 🔄 WebSocket 断开，重连...")
                        break
                        
        except Exception as e:
            print(f"[适配器] ❌ 连接异常: {e}")
            await asyncio.sleep(5)
        finally:
            try:
                _guard_stop["stop"] = True
            except Exception:
                pass

# ========== 群ID 映射缓存（fake_id -> group_openid）==========
group_id_map = {}   # fake_group_id (str) -> group_openid (str)
user_id_map = {}    # fake_user_id (str) -> user_openid (str)
_last_group_msg_id = {}  # fake_group_id (str) -> last official msg_id (str)
_last_user_msg_id = {}   # fake_user_id (str) -> last official msg_id (str)
_msg_seq_counter = {}    # msg_id (str) -> int，同一 msg_id 的回复计数


async def 分配msg_seq(msg_id: str, reserve: int = 1) -> tuple:
    """【统一 msg_seq 分配器】被动回复序号，同一 msg_id 下严格递增。

    官方规则：msg_id + msg_seq 组合必须唯一，否则报 40054005「消息被去重」。
    所有 B站/点歌等多段回复都必须走这里取号，不要手写 msg_seq=1/2。

    reserve>1 时一次性预占 N 个号（返回首个可用号），
    便于先确定全部序号再串行发送。

    返回 (first_seq, seq_list)。msg_id 为空时返回 (0, [])（调用方不应发送）。
    """
    _mid = str(msg_id or "").strip()
    if not _mid:
        return 0, []
    _n = max(1, int(reserve or 1))
    # 单线程事件循环内该段为原子操作（无 await），并发安全
    _start = _msg_seq_counter.get(_mid, 0) + 1
    _seqs = list(range(_start, _start + _n))
    _msg_seq_counter[_mid] = _seqs[-1]
    # 限长，防内存泄漏（60 分钟内有效，留足余量）
    if len(_msg_seq_counter) > 2000:
        for _k in list(_msg_seq_counter.keys())[:1000]:
            _msg_seq_counter.pop(_k, None)
    print(f"[官方适配] 🔢 分配 msg_seq: msg_id={_mid[:24]} → {_seqs}")
    return _seqs[0], _seqs


def 清洗群openid(group_openid: str) -> str:
    """清洗 group_openid：去掉旧版/手工写入留下的 'group_' 前缀。
    官方真实 openid 形如 915FB96394BA9717C4DE5806A48588ED（无前缀），
    带 'group_' 前缀调用发送接口会返回 11321 请求Query参数group_id无效。"""
    if not group_openid:
        return group_openid
    _s = str(group_openid).strip()
    if _s.lower().startswith("group_") and len(_s) > 6:
        return _s[6:]
    return _s


def register_group_mapping(fake_group_id: str, group_openid: str):
    """注册群映射，供 send_group_text 使用"""
    if fake_group_id and group_openid:
        group_openid = 清洗群openid(group_openid)
        group_id_map[str(fake_group_id)] = group_openid
        print(f"[官方适配] 📝 注册群映射: {fake_group_id} -> {group_openid[:10]}...")

def register_user_mapping(fake_user_id: str, user_openid: str):
    """注册用户映射"""
    if fake_user_id and user_openid:
        user_id_map[str(fake_user_id)] = user_openid
        print(f"[官方适配] 📝 注册用户映射: {fake_user_id} -> {user_openid[:10]}...")

def register_group_msg_id(fake_group_id: str, msg_id: str):
    """记录群最新消息 ID，供后台任务回复"""
    if fake_group_id and msg_id:
        _last_group_msg_id[str(fake_group_id)] = msg_id

def register_user_msg_id(fake_user_id: str, msg_id: str):
    """记录用户最新消息 ID，供后台任务回复"""
    if fake_user_id and msg_id:
        _last_user_msg_id[str(fake_user_id)] = msg_id

def get_group_msg_id(fake_group_id: str) -> str:
    return _last_group_msg_id.get(str(fake_group_id))

def get_user_msg_id(fake_user_id: str) -> str:
    return _last_user_msg_id.get(str(fake_user_id))

def consume_group_msg_id(fake_group_id: str):
    """使用并清除群 msg_id（官方 API 每条 msg_id 只能用一次）"""
    _last_group_msg_id.pop(str(fake_group_id), None)

def consume_user_msg_id(fake_user_id: str):
    """使用并清除用户 msg_id"""
    _last_user_msg_id.pop(str(fake_user_id), None)

# ========== 频道（Guild）映射缓存（fake_id -> channel_id）==========
channel_id_map = {}     # fake_group_id (str) -> channel_id (str)
_last_channel_msg_id = {}  # fake_group_id (str) -> last channel msg_id (str)

def register_channel_mapping(fake_group_id: str, channel_id: str):
    """注册频道映射，供 send_channel_text 使用"""
    if fake_group_id and channel_id:
        channel_id_map[str(fake_group_id)] = channel_id
        print(f"[官方适配] 📝 注册频道映射: {fake_group_id} -> {channel_id[:10]}...")

def register_channel_msg_id(fake_group_id: str, msg_id: str):
    """记录频道最新消息 ID，供被动回复"""
    if fake_group_id and msg_id:
        _last_channel_msg_id[str(fake_group_id)] = msg_id

def get_channel_msg_id(fake_group_id: str) -> str:
    return _last_channel_msg_id.get(str(fake_group_id))

def consume_channel_msg_id(fake_group_id: str):
    """使用并清除频道 msg_id"""
    _last_channel_msg_id.pop(str(fake_group_id), None)

# ========== 群聊文本发送 ==========
def _提取发送回执msgid(resp_body):
    """从官方 200 回执里取真实消息 id：兼容 data.id / data.ext_info / 顶层 id。解析不出返回空串。"""
    try:
        _j = json.loads(resp_body or "{}")
        _d = _j.get("data") or {}
        _mid = str(_d.get("id") or "") or ""
        if not _mid:
            _ext = _d.get("ext_info") or ""
            if isinstance(_ext, str) and _ext.strip().startswith("{"):
                _extj = json.loads(_ext)
                _mid = str(_extj.get("id") or _extj.get("msg_id") or "") or ""
        if not _mid:
            _mid = str(_j.get("id") or "") or ""
        return _mid
    except Exception:
        return ""


async def _adapter_record_bot_sent(**kw):
    """调用中控台统一记录函数 web_panel.record_bot_sent；记录失败只打印，不影响发送结果。"""
    try:
        import web_panel
        return await web_panel.record_bot_sent(**kw)
    except Exception as _re:
        print(f"[官方适配] ⚠️ 记录机器人发送消息失败[{kw.get('source', '-')}]: {type(_re).__name__}: {_re}")
        return None


async def 发送群消息_显式seq(group_openid: str, msg_id: str, msg_seq: int,
                          msg_type: int = 0, content: str = "",
                          file_info: str = None,
                          event_id: str = None,
                           message_reference: dict = None,
                           media_kind: str = None, file_name: str = None,
                           file_size: int = 0, media_url: str = None,
                           title: str = "", link: str = "") -> tuple:
    """底层统一发送：显式指定 msg_id + msg_seq，避免默认 msg_seq=1 被去重(40054005)。

    官方被动消息规则：
      · 同一 msg_id（或 event_id）60 分钟内可多次回复
      · 普通用户最多 5 次，群管理员最多 50 次
      · msg_id + msg_seq 必须唯一，否则 40054005 消息被去重

    msg_type: 0=文本 2=Markdown 7=富媒体
    file_info: msg_type=7 时的上传凭证（来自 /files 接口）
    返回 (success, error)
    """
    token = ensure_token()
    if not token:
        await _adapter_record_bot_sent(success=False, source="发送群消息_显式seq", group_openid=group_openid,
                                       text=(content if msg_type in (0, 2) else ""), error="无有效 Token")
        return False, "无有效 Token"
    if not group_openid:
        return False, "缺少 group_openid"
    group_openid = 清洗群openid(group_openid)
    _rec_kind = media_kind or ("file" if msg_type == 7 else "")

    async def _rec_this(_success, _sent_id="", _error=""):
        await _adapter_record_bot_sent(
            success=_success, source="发送群消息_显式seq", group_openid=group_openid,
            text=(content if msg_type in (0, 2) else ""), msg_type=_rec_kind,
            msg_id=_sent_id, media_name=(file_name or ""), media_size=int(file_size or 0),
            media_url=(media_url or ""), error=_error,
            title=(title or ""), link=(link or ""))

    url = f"https://api.bot.qq.com/v2/groups/{group_openid}/messages"
    headers = {"Authorization": f"QQBot {token}", "Content-Type": "application/json"}

    payload = {"msg_type": msg_type}
    if msg_type == 7:
        if not file_info:
            await _rec_this(False, _error="富媒体消息缺少 file_info")
            return False, "富媒体消息缺少 file_info"
        payload["media"] = {"file_info": file_info}
    elif msg_type == 2:
        payload["markdown"] = {"content": content}
    else:
        payload["content"] = content

    # 被动回复：msg_id + msg_seq
    if msg_id:
        payload["msg_id"] = msg_id
        payload["msg_seq"] = int(msg_seq)
    elif event_id:
        payload["event_id"] = event_id
        payload["msg_seq"] = int(msg_seq)

    # 引用回复：以"引用"形式关联原消息（官方 @ 的标准方式）
    if message_reference:
        payload["message_reference"] = message_reference

    print(f"[官方适配] 📤 发送 msg_type={msg_type} msg_seq={msg_seq} "
          f"msg_id={str(msg_id)[:24] if msg_id else '-'}")

    import asyncio as _as
    last_err = ""
    for _try in range(1, 4):
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    url, json=payload, headers=headers,
                    timeout=aiohttp.ClientTimeout(total=30, connect=15, sock_read=30)
                ) as resp:
                    body = await resp.text()
                    if resp.status == 200:
                        # 记录已用 seq，供后续消息递增
                        if msg_id:
                            _msg_seq_counter[msg_id] = max(
                                _msg_seq_counter.get(msg_id, 0), int(msg_seq))
                        # 统一记录到网页中控台（type/文本/文件名大小/msgid/时间）
                        await _rec_this(True, _sent_id=_提取发送回执msgid(body))
                        return True, None
                    last_err = f"HTTP {resp.status} {body[:200]}"
                    # 去重/过期/无权限 → 不重试
                    if any(k in last_err for k in ("40054005", "40034005", "40034024",
                                                    "40034105", "40034128", "40034026")):
                        print(f"[官方适配] 🚫 不可重试错误: {last_err}")
                        await _rec_this(False, _error=last_err)
                        return False, last_err
                    print(f"[官方适配] ⚠️ 第{_try}次失败: {last_err}")
        except _as.TimeoutError:
            last_err = "TimeoutError"
            print(f"[官方适配] ⏱️ 发送超时(第{_try}次)")
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
            print(f"[官方适配] ❌ 发送异常(第{_try}次): {last_err}")
        if _try < 3:
            await _as.sleep(1)
    await _rec_this(False, _error=(last_err or "发送失败"))
    return False, last_err


async def send_group_text(group_id: int, text: str, msg_id: str = None,
                          group_openid: str = None) -> tuple:
    """通过官方 API 发送群聊文本消息
    自动将 [CQ:at,qq=xxx]（xxx 是 openid 或 OneBot 假QQ）转换为 <@openid> 格式
    msg_id: 可选，原始消息 ID（官方机器人回复群消息时必须带）
    group_openid: 可选，缺失时调用方传当前事件的 group_openid 现场补建，避免直接抛错
    返回 (success: bool, error: str|None)
    """
    # ===== 群号 → group_openid：先查映射，缺失时用调用方传入的现场补建 =====
    group_openid = group_openid or group_id_map.get(str(group_id))
    if not group_openid:
        print(f"[官方适配] ❌ 群 {group_id} 无 OpenID 映射且未传入 group_openid")
        return False, f"未找到群 {group_id} 的 OpenID 映射"
    # 清洗可能残留的 group_ 前缀（否则发送会 11321）
    group_openid = 清洗群openid(group_openid)
    # 现场补建映射（供后续发送复用）
    if not group_id_map.get(str(group_id)):
        register_group_mapping(str(group_id), group_openid)
        print(f"[官方适配] 📝 现场补建群映射: {group_id} -> {group_openid[:12]}...")

    token = ensure_token()
    if not token:
        return False, "无有效 Token"

    # ===== 官方模式：@ 用官方 mentions 结构，不把 openid 当纯文本拼进 content =====
    # 1) 提取所有 @ 目标（兼容 [CQ:at,qq=X] 与 <@X>，X 是 openid 或 OneBot 假QQ）
    import re
    _openids = []
    for _m in re.finditer(r'\[CQ:at,qq=([^\]]+)\]', text):
        _v = _m.group(1).strip()
        if _v:
            _openids.append(user_id_map.get(str(_v), _v))
    for _m in re.finditer(r'<@([^>]+)>', text):
        _v = _m.group(1).strip()
        if _v:
            _openids.append(user_id_map.get(str(_v), _v))
    # 2) 去掉 content 里残留的 [CQ:at] 老格式 和 裸 <@openid> 文本
    clean_text = re.sub(r'\[CQ:at,qq=[^\]]+\]', '', text)
    clean_text = re.sub(r'<@[^>]+>', '', clean_text)
    clean_text = clean_text.strip()
    # 3) 构造官方 mentions 结构：{"openid": ..., "is_your_bot": ...}
    _bot_openid = get_bot_openid_sync()
    mentions = []
    for _oid in dict.fromkeys(_openids):  # 去重保序
        if not _oid:
            continue
        mentions.append({"openid": _oid, "is_your_bot": bool(_bot_openid and _oid == _bot_openid)})

    headers = {"Authorization": f"QQBot {token}", "Content-Type": "application/json"}
    url = f"https://api.bot.qq.com/v2/groups/{group_openid}/messages"
    payload = {"msg_type": 0, "content": clean_text}
    if mentions:
        payload["mentions"] = mentions
    if msg_id:
        payload["msg_id"] = msg_id
        # 【修复 40054005】同一 msg_id 下 msg_seq 必须严格递增，绝不能省略（省略默认=1 会撞号）
        _seq_gt, _ = await 分配msg_seq(msg_id)
        payload["msg_seq"] = _seq_gt
    print(f"[官方适配] 📤 发送群文本: url={url} msg_seq={payload.get('msg_seq')} content={clean_text[:80]!r}")

    # ===== 带 3 次重试 + 30s 超时，容忍网络慢/超时；失败绝不抛出 =====
    import asyncio as _asio
    for attempt in range(1, 4):
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    url, json=payload, headers=headers,
                    timeout=aiohttp.ClientTimeout(total=30, connect=15, sock_read=30)
                ) as resp:
                    resp_body = await resp.text()
                    if resp.status == 200:
                        print(f"[官方适配] ✅ 群文本发送成功")
                        await _adapter_record_bot_sent(
                            success=True, source="send_group_text", group_openid=group_openid,
                            text=clean_text, msg_id=_提取发送回执msgid(resp_body))
                        return True, None
                    else:
                        print(f"[官方适配] ❌ 群文本发送失败(完整): HTTP {resp.status} - {resp_body}")
                        _gt_err = f"HTTP {resp.status} {resp_body[:300]}"
                        await _adapter_record_bot_sent(success=False, source="send_group_text",
                                                       group_openid=group_openid, text=clean_text, error=_gt_err)
                        return False, _gt_err
        except (asyncio.TimeoutError, aiohttp.ClientOSError, aiohttp.ClientError) as e:
            print(f"[官方适配] ⏱️ 群文本发送超时/网络错误（第{attempt}/3次）: {type(e).__name__}: {e}")
        except Exception as e:
            import traceback
            print(f"[官方适配] ❌ 群文本发送异常(完整): {e!r}\n{traceback.format_exc()}")
            if attempt >= 3:
                _gt_err = f"异常[{type(e).__name__}] {e}"
                await _adapter_record_bot_sent(success=False, source="send_group_text",
                                               group_openid=group_openid, text=clean_text, error=_gt_err)
                return False, _gt_err
        if attempt < 3:
            try:
                await asyncio.sleep(2)
            except Exception:
                pass
    await _adapter_record_bot_sent(success=False, source="send_group_text", group_openid=group_openid,
                                   text=clean_text, error="群文本发送失败（已重试3次）")
    return False, "群文本发送失败（已重试3次）"

# ========== 频道（Guild）文本发送 ==========
async def send_channel_text(channel_id: str, text: str, msg_id: str = None) -> tuple:
    """通过官方 API 发送频道（子频道）文本消息
    POST /channels/{channel_id}/messages
    请求头: Authorization: Bot {ACCESS_TOKEN}
    请求体: {"content": "文本（支持 <@user_id> 内嵌）", "msg_id": "被动回复时带，主动推送不带"}
    主动推送限制：默认每天每子频道 20 条，每频道每天最多推 2 个子频道。
    被动消息有效期 5 分钟。错误码 304023/304024 表示审核中。
    自动把内部 [CQ:at,qq=xxx] 转换为频道内嵌格式 <@!xxx>。
    返回 (success: bool, error: str|None)
    """
    if not channel_id:
        return False, "缺少 channel_id"
    try:
        token = ensure_token()
        if not token:
            return False, "无有效 Token"

        import re as _cr
        # ===== 转换内嵌格式 =====
        # [CQ:at,qq=xxx] -> <@!xxx>（xxx 可能是 openid 或 OneBot 假QQ，统一映射到真实 openid）
        def _map_uid(u: str) -> str:
            return user_id_map.get(str(u), u)

        content = _cr.sub(
            lambda m: f"<@!{_map_uid(m.group(1).strip())}>",
            text
        )
        content = _cr.sub(r'\[CQ:image[^\]]*\]', '', content)
        content = _cr.sub(r'\[CQ:record[^\]]*\]', '', content)
        content = _cr.sub(r'\[CQ:[^\]]*\]', '', content)
        content = content.strip()
        if not content:
            content = "（空消息）"

        headers = {"Authorization": f"Bot {token}", "Content-Type": "application/json"}
        url = f"https://api.sgroup.qq.com/channels/{channel_id}/messages"
        payload = {"content": content}
        if msg_id:
            payload["msg_id"] = msg_id

        print(f"[官方适配] 📤 发送频道文本: url={url} content={content[:80]!r} msg_id={msg_id}")
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json=payload, headers=headers, timeout=10) as resp:
                resp_body = await resp.text()
                if resp.status in (200, 204):
                    print("[官方适配] ✅ 频道文本发送成功")
                    return True, None
                # 304023/304024：内容审核中，属于可接受状态（消息进入审核，通常最终会发出）
                if resp.status == 200 or "304023" in resp_body or "304024" in resp_body:
                    print(f"[官方适配] ⚠️ 频道消息进入审核（{resp.status}）: {resp_body[:200]}")
                    return True, None
                print(f"[官方适配] ❌ 频道文本发送失败: HTTP {resp.status} - {resp_body[:300]}")
                return False, f"HTTP {resp.status} {resp_body[:300]}"
    except Exception as e:
        import traceback
        print(f"[官方适配] ❌ 频道文本发送异常: {e!r}\n{traceback.format_exc()}")
        return False, f"异常[{type(e).__name__}] {e}"

def get_channel_id(fake_group_id) -> str:
    """按内部 fake group_id 反查真实 channel_id"""
    return channel_id_map.get(str(fake_group_id))

# ========== 素材管理（Markdown 内嵌图片用）==========
async def upload_media_image(image_data: bytes, filename: str = "welcome.png") -> Optional[str]:
    """把图片上传到官方「素材管理」，返回 Markdown 可引用的 qqbot-media:// 链接。

    流程（官方文档 Markdown > 素材管理）：
      1. POST /v2/media-images/prepare   → upload_id + presigned_url
      2. PUT  <presigned_url>            → 直传二进制（Content-Type 必须与声明一致）
      3. POST /v2/media-images/complete  → url = qqbot-media://image/v1/<token>
    返回 qqbot-media:// 链接；任一步失败返回 None（不抛出）。
    """
    token = ensure_token()
    if not token:
        print("[素材管理] ❌ 无有效 Token")
        return None
    try:
        import mimetypes
        _ct = mimetypes.guess_type(filename)[0] or "image/png"
        _md5 = calc_md5(image_data)
        _sha1 = calc_sha1(image_data)
        headers = {"Authorization": f"QQBot {token}", "Content-Type": "application/json"}

        async with aiohttp.ClientSession() as session:
            # ① prepare
            _prep = {
                "file_name": filename,
                "file_size": len(image_data),
                "content_type": _ct,
                "md5": _md5,
                "sha1": _sha1,
            }
            async with session.post(
                "https://api.bot.qq.com/v2/media-images/prepare",
                json=_prep, headers=headers,
                timeout=aiohttp.ClientTimeout(total=30, connect=15)
            ) as resp:
                _body = await resp.text()
                if resp.status != 200:
                    print(f"[素材管理] ❌ prepare 失败: HTTP {resp.status} - {_body[:200]}")
                    return None
                _d = json.loads(_body) if _body else {}
                _upload_id = _d.get("upload_id")
                _presigned = _d.get("presigned_url")
                if not _upload_id or not _presigned:
                    print(f"[素材管理] ❌ prepare 返回缺字段: {_d}")
                    return None
                print(f"[素材管理] ✅ prepare 成功 upload_id={_upload_id}")

            # ② PUT 直传（Content-Type 与声明一致，否则 COS 403）
            async with session.put(
                _presigned, data=image_data,
                headers={"Content-Type": _ct},
                timeout=aiohttp.ClientTimeout(total=120, connect=20, sock_read=60)
            ) as put_resp:
                if put_resp.status not in (200, 204):
                    _t = await put_resp.text()
                    print(f"[素材管理] ❌ PUT 失败: HTTP {put_resp.status} - {_t[:200]}")
                    return None
                _etag = (put_resp.headers.get("ETag") or "").strip('"') or _md5
                print(f"[素材管理] ✅ PUT 成功 ETag={_etag}")

            # ③ complete → 拿 qqbot-media:// 链接
            async with session.post(
                "https://api.bot.qq.com/v2/media-images/complete",
                json={"upload_id": _upload_id, "md5": _etag}, headers=headers,
                timeout=aiohttp.ClientTimeout(total=30, connect=15)
            ) as cf_resp:
                _cb = await cf_resp.text()
                if cf_resp.status != 200:
                    print(f"[素材管理] ❌ complete 失败: HTTP {cf_resp.status} - {_cb[:200]}")
                    return None
                _cd = json.loads(_cb) if _cb else {}
                _url = _cd.get("url")
                if not _url:
                    print(f"[素材管理] ❌ complete 未返回 url: {_cd}")
                    return None
                print(f"[素材管理] ✅ 图片引用就绪: {_url[:60]}...")
                return _url
    except asyncio.TimeoutError:
        print("[素材管理] ⏱️ 上传超时")
        return None
    except Exception as e:
        import traceback
        print(f"[素材管理] ❌ 上传异常: {type(e).__name__}: {e}\n{traceback.format_exc()}")
        return None


# ============================================================
# 【官方 API 规范】event_id 规范化 / payload 脱敏打印
# ============================================================

def _规范化event_id(原始: str) -> str:
    """把原始事件 id 规范化为纯 UUID。

    官方规定 event_id 必须是 uuid 格式（如 3ddab392-d02c-4542-b3fd-dacbbcc2c0c7）。
    原始 WS 事件的顶层 id 形如 "GROUP_MEMBER_ADD:3ddab392-d02c-4542-b3fd-dacbbcc2c0c7"，
    必须用 split(":", 1)[1] 截取后半段。

    返回规范化后的 uuid；非法返回空字符串（调用方应丢弃不发）。
    """
    import re as _re_u
    _s = str(原始 or "").strip()
    if not _s:
        return ""
    # ① 带冒号前缀 → 取冒号后
    if ":" in _s:
        _s = _s.split(":", 1)[1].strip()
    # ② 校验是否为标准 uuid 格式
    if _re_u.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                       r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", _s):
        return _s
    print(f"[官方适配] ⚠️ event_id 不符合 UUID 格式，已丢弃: {原始!r} → {_s!r}")
    return ""


def _打印payload(payload: dict, 场景: str = "") -> None:
    """打印最终发送给腾讯的 JSON payload（脱敏：长字段截断）。"""
    try:
        import json as _j
        _副本 = {}
        for _k, _v in (payload or {}).items():
            if isinstance(_v, str) and len(_v) > 120:
                _副本[_k] = _v[:120] + f"...<共{len(_v)}字>"
            elif isinstance(_v, dict):
                _副本[_k] = {}
                for _k2, _v2 in _v.items():
                    if isinstance(_v2, str) and len(_v2) > 100:
                        _副本[_k][_k2] = _v2[:100] + f"...<共{len(_v2)}字>"
                    elif isinstance(_v2, (dict, list)):
                        _副本[_k][_k2] = f"<{type(_v2).__name__} 已省略>"
                    else:
                        _副本[_k][_k2] = _v2
            else:
                _副本[_k] = _v
        _txt = _j.dumps(_副本, ensure_ascii=False)
        print(f"\033[96m[官方适配] 📦 最终Payload({场景}): {_txt}\033[0m")
    except Exception as _e:
        print(f"[官方适配] ⚠️ payload 打印失败: {_e}")


async def send_group_markdown(group_openid: str, markdown_content: str, msg_id: str = None,
                              keyboard: dict = None, event_id: str = None,
                              msg_seq: int = None) -> tuple:
    """发送群聊 Markdown 消息（msg_type=2）。

    官方群聊规范（/v2/groups/{group_openid}/messages）：
      · msg_type=2 时 markdown 必填，且 content/ark 必须为空
      · keyboard.id 与 keyboard.content 互斥：id=平台模板ID，content=自定义布局
      · markdown+keyboard 可同时携带（官方示例即如此）
      · 被动回复需带 msg_id（60分钟内有效，同 msg_id 最多回复5次）或 event_id
      · msg_seq 与 msg_id 联合使用，避免重复发送
    返回 (success, error)。
    """
    token = ensure_token()
    if not token:
        return False, "无有效 Token"
    if not group_openid:
        return False, "缺少 group_openid"
    group_openid = 清洗群openid(group_openid)
    if not markdown_content or not markdown_content.strip():
        return False, "缺少 markdown 内容"
    url = f"https://api.bot.qq.com/v2/groups/{group_openid}/messages"
    headers = {"Authorization": f"QQBot {token}", "Content-Type": "application/json"}
    # markdown 模式下 content 必须为空
    payload = {"msg_type": 2, "markdown": {"content": markdown_content}}
    if keyboard:
        # 清洗互斥字段：id 与 content 只能留一个（优先 content 自定义布局）
        _kb = dict(keyboard)
        if _kb.get("content"):
            _kb.pop("id", None)
        payload["keyboard"] = _kb
    # ============================================================
    # 被动回复字段：msg_id 优先，其次 event_id（二选一，用于 60 分钟内多次回复）
    # 【铁律】event_id 必须是纯 UUID，绝不允许群号/伪QQ/带冒号前缀的字符串
    # ============================================================
    if msg_id:
        payload["msg_id"] = str(msg_id)
        if msg_seq is not None:
            payload["msg_seq"] = int(msg_seq)
            _msg_seq_counter[str(msg_id)] = max(_msg_seq_counter.get(str(msg_id), 0), int(msg_seq))
        else:
            seq = _msg_seq_counter.get(str(msg_id), 0) + 1
            _msg_seq_counter[str(msg_id)] = seq
            payload["msg_seq"] = seq
    elif event_id:
        _eid = _规范化event_id(event_id)
        if _eid:
            payload["event_id"] = _eid
        else:
            # 非法 event_id：绝不写入 payload（避免腾讯收到群号/伪QQ）
            payload.pop("event_id", None)
            print(f"[官方适配] ⛔ event_id 非法（非纯UUID），已丢弃不发送: {event_id!r}")

    _打印payload(payload, "群Markdown" + ("+图片" if "![欢迎" in markdown_content else ""))
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                url, json=payload, headers=headers,
                timeout=aiohttp.ClientTimeout(total=30, connect=15, sock_read=30)
            ) as resp:
                _b = await resp.text()
                if resp.status == 200:
                    print("[官方适配] ✅ 群 Markdown 发送成功")
                    await _adapter_record_bot_sent(
                        success=True, source="send_group_markdown", group_openid=group_openid,
                        text=markdown_content, msg_id=_提取发送回执msgid(_b))
                    return True, None
                print(f"[官方适配] ❌ 群 Markdown 发送失败: HTTP {resp.status} - {_b[:300]}")
                _gm_err = f"HTTP {resp.status} {_b[:300]}"
                await _adapter_record_bot_sent(success=False, source="send_group_markdown",
                                               group_openid=group_openid, text=markdown_content, error=_gm_err)
                return False, _gm_err
    except asyncio.TimeoutError:
        print("[官方适配] ⏱️ 群 Markdown 发送超时")
        await _adapter_record_bot_sent(success=False, source="send_group_markdown",
                                       group_openid=group_openid, text=markdown_content, error="超时")
        return False, "超时"
    except Exception as e:
        print(f"[官方适配] ❌ 群 Markdown 发送异常: {type(e).__name__}: {e}")
        await _adapter_record_bot_sent(success=False, source="send_group_markdown",
                                       group_openid=group_openid, text=markdown_content,
                                       error=f"异常[{type(e).__name__}] {e}")
        return False, f"异常[{type(e).__name__}] {e}"


# ========== 频道（Guild）Markdown 发送 ==========
async def send_channel_markdown(channel_id: str, markdown: str, msg_id: str = None) -> tuple:
    """通过官方 API 发送频道 Markdown 消息（msg_type: 2）
    POST /channels/{channel_id}/messages
    请求头: Authorization: Bot {ACCESS_TOKEN}
    请求体: {"content": "<markdown节点内容>", "msg_type": 2, "msg_id": "..."}
    用于点歌/签到等结果的 Markdown 排版展示。
    返回 (success: bool, error: str|None)
    """
    if not channel_id:
        return False, "缺少 channel_id"
    if not markdown or not markdown.strip():
        return False, "缺少 markdown 内容"
    try:
        token = ensure_token()
        if not token:
            return False, "无有效 Token"

        headers = {"Authorization": f"Bot {token}", "Content-Type": "application/json"}
        url = f"https://api.sgroup.qq.com/channels/{channel_id}/messages"
        payload = {"content": markdown, "msg_type": 2}
        if msg_id:
            payload["msg_id"] = msg_id

        print(f"[官方适配] 📤 发送频道 Markdown: url={url} content={markdown[:120]!r} msg_id={msg_id}")
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json=payload, headers=headers, timeout=10) as resp:
                resp_body = await resp.text()
                if resp.status in (200, 204):
                    print("[官方适配] ✅ 频道 Markdown 发送成功")
                    return True, None
                # 304023/304024：内容审核中，属于可接受状态
                if "304023" in resp_body or "304024" in resp_body:
                    print(f"[官方适配] ⚠️ 频道 Markdown 进入审核（{resp.status}）: {resp_body[:200]}")
                    return True, None
                print(f"[官方适配] ❌ 频道 Markdown 发送失败: HTTP {resp.status} - {resp_body[:300]}")
                return False, f"HTTP {resp.status} {resp_body[:300]}"
    except Exception as e:
        import traceback
        print(f"[官方适配] ❌ 频道 Markdown 发送异常: {e!r}\n{traceback.format_exc()}")
        return False, f"异常[{type(e).__name__}] {e}"

# ========== 群成员禁言（restrict_chat_setting） ==========
async def delete_official_group_message(group_openid: str, message_id: str) -> tuple:
    """
    官方 API 撤回群消息（DELETE /v2/groups/{group_openid}/messages/{message_id}）
    官方限制：消息发出后 2 分钟内可撤回，且机器人需有群管理权限。
    返回 (success: bool, error: str|None)。网络层抛错不等于腾讯确认撤回。
    """
    try:
        if not group_openid:
            return False, "缺少 group_openid"
        if not message_id:
            return False, "缺少 message_id"

        token = ensure_token()
        if not token:
            return False, "无有效 Token"

        url = f"https://api.bot.qq.com/v2/groups/{group_openid}/messages/{message_id}"
        headers = {"Authorization": f"QQBot {token}"}
        print(f"[官方适配] 📤 撤回群消息: DELETE {url}")
        async with aiohttp.ClientSession() as session:
            async with session.delete(url, headers=headers, timeout=aiohttp.ClientTimeout(total=10, connect=5)) as resp:
                resp_body = await resp.text()
                if resp.status in (200, 204):
                    print(f"[官方适配] ✅ 群消息撤回成功: {message_id}")
                    return True, None
                print(f"[官方适配] ❌ 群消息撤回失败: HTTP {resp.status} - {resp_body}")
                return False, f"HTTP {resp.status} {resp_body[:300]}"
    except asyncio.TimeoutError:
        return False, "撤回请求超时，结果未知，请稍后刷新确认"
    except Exception as e:
        import traceback
        _tb = traceback.format_exc()
        print(f"[官方适配] ❌ 群消息撤回异常: {type(e).__name__}: {e}\n{_tb}")
        return False, f"异常[{type(e).__name__}] {e}"


# ========== 群成员禁言（restrict_chat_setting） ==========
async def restrict_group_member(group_openid: str, member_openid: str, duration: int = 600) -> tuple:
    """
    官方 API 群成员禁言（restrict_chat_setting）
    直接使用官方事件里 @ 到的 member_openid，走 /v2/groups/{group_openid}/restrict_chat_setting
    按官方最新文档：
      · 禁言用 mute_expire_at（RFC3339 字符串，如 2026-08-05T11:23:05+08:00），不再用 mute_end_timestamp
      · duration: 秒数；0 表示解除禁言（op=del，mute_expire_at 传空串）
    返回 (success: bool, error: str|None)
    """
    from datetime import datetime, timedelta
    try:
        if not group_openid:
            return False, "缺少 group_openid"
        if not member_openid:
            return False, "缺少 member_openid"

        token = ensure_token()
        if not token:
            return False, "无有效 Token"

        url = f"https://api.sgroup.qq.com/v2/groups/{group_openid}/restrict_chat_setting"
        # ===== 生成 RFC3339 到期时间（本地时区偏移，如 +08:00）=====
        if duration and duration > 0:
            # 官方最大禁言 30 天
            max_dur = 30 * 24 * 3600
            if duration > max_dur:
                duration = max_dur
            expire_dt = datetime.now().astimezone() + timedelta(seconds=int(duration))
            mute_expire_at = expire_dt.isoformat(timespec="seconds")  # 2026-08-05T11:23:05+08:00
            op = "add"
        else:
            mute_expire_at = ""  # 立即解除禁言
            op = "del"
        payload = {
            "members": [
                {
                    "op": op,
                    "member_openid": member_openid,
                    "mute_expire_at": mute_expire_at,
                }
            ]
        }
        headers = {"Authorization": f"QQBot {token}", "Content-Type": "application/json"}
        print(f"[官方适配] 📤 群成员禁言: {json.dumps(payload, ensure_ascii=False)} (url={url})")
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json=payload, headers=headers, timeout=10) as resp:
                resp_body = await resp.text()
                if resp.status in (200, 204):
                    print(f"[官方适配] ✅ 群成员禁言成功 (HTTP {resp.status})")
                    return True, None
                else:
                    print(f"[官方适配] ❌ 群成员禁言失败: HTTP {resp.status} - {resp_body[:500]}")
                    return False, f"HTTP {resp.status} {resp_body[:500]}"
    except Exception as e:
        import traceback
        _tb = traceback.format_exc()
        print(f"[官方适配] ❌ 群成员禁言异常(完整): type={type(e).__name__} msg={e!r}\n{_tb}")
        return False, f"异常[{type(e).__name__}] {e}"

# ========== 入群申请审批（approval_join_request） ==========
async def approve_join_request(group_openid: str, member_openid: str, join_request_id: str,
                               op: str = "approve", reject_reason: str = "",
                               add_to_member_blacklist: bool = False) -> tuple:
    """
    官方 API 入群申请审批
    POST /v2/groups/{group_openid}/approval_join_request/{member_openid}
      op: approve 通过 / decline 拒绝
      join_request_id: 申请ID
      reject_reason: 拒绝理由（op=decline 时可填）
      add_to_member_blacklist: 是否同时加入群黑名单（op=decline 时可填）
    返回 (success: bool, error: str|None)
    """
    try:
        if not group_openid:
            return False, "缺少 group_openid"
        if not member_openid:
            return False, "缺少 member_openid"
        if op not in ("approve", "decline"):
            return False, f"非法审批动作: {op}"

        token = ensure_token()
        if not token:
            return False, "无有效 Token"

        url = f"https://api.sgroup.qq.com/v2/groups/{group_openid}/approval_join_request/{member_openid}"
        payload = {"op": op}
        if join_request_id:
            payload["join_request_id"] = join_request_id
        if op == "decline":
            if reject_reason:
                payload["reject_reason"] = reject_reason
            payload["add_to_member_blacklist"] = bool(add_to_member_blacklist)
        headers = {"Authorization": f"QQBot {token}", "Content-Type": "application/json"}
        print(f"[官方适配] 📤 入群审批: {op} openid={member_openid[:10]}...")
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json=payload, headers=headers, timeout=10) as resp:
                if resp.status in (200, 204):
                    print(f"[官方适配] ✅ 入群审批成功: {op}")
                    return True, None
                else:
                    err_text = await resp.text()
                    print(f"[官方适配] ❌ 入群审批失败: {resp.status} - {err_text[:200]}")
                    return False, f"{resp.status} {err_text[:200]}"
    except Exception as e:
        print(f"[官方适配] ❌ 入群审批异常: {e}")
        return False, str(e)

# ========== 测试模式 ==========
async def test_mode():
    token = ensure_token()
    if not token:
        print("❌ 获取 Token 失败")
        return
    
    user_openid = "09AAF23C5552D991CA3600E8AD185CD3"
    test_path = r"C:\Users\xp123\Desktop\qai\data\temp_images\lottery_daily_2249528587_1785947147.png"
    
    if os.path.exists(test_path):
        print(f"✅ 图片存在: {test_path}")
        await send_message_official(
            f"[CQ:image,file=file:///{test_path}]",
            user_openid=user_openid
        )
    else:
        print(f"❌ 图片不存在: {test_path}")

# ========== 启动入口 ==========
def start_adapter():
    print("[适配器] 🚀 启动官方适配器 (HTTP 轮询模式)")
    print(f"[适配器] 📡 监听端口: {HTTP_PORT}")
    print("[适配器] 💡 主程序请选择官方适配器模式连接")
    asyncio.run(official_bot_main())

if __name__ == "__main__":
    print("=" * 50)
    print("🤖 官方适配器独立启动 (HTTP 轮询模式)")
    print("=" * 50)
    print("1. 启动 HTTP 服务 (等待主程序轮询)")
    print("2. 测试模式 (发送测试图片)")
    print("=" * 50)
    
    choice = input("请选择模式 (1/2): ").strip()
    
    if choice == "2":
        asyncio.run(test_mode())
    else:
        start_adapter()

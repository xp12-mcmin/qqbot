# -*- coding: utf-8 -*-
"""签到节日祝福：当天节日 AG 实时生成（30~60字，云朵温柔/俏皮味）+ 按天全群缓存 + 本地固定兜底。"""
import asyncio
import json
import os
import threading
import time

import aiohttp

ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(ROOT, "config.json")
CACHE_FILE = os.path.join(ROOT, "data", "holiday_blessing_cache.json")
AG_TIMEOUT = 6.0          # AG 超时上限，绝不卡签到
AG_RETRIES = 2            # AG 500/超时最多重试 2 次
AG_RETRY_WAIT = 1.5       # 重试间隔 1.5 秒


def _resolve_ag_models() -> tuple:
    """节日祝福模型：主模型 MODEL_AI、备用模型 MODEL_AI_FALLBACK；缺失回退默认并打印 warning。"""
    try:
        import model_config as _mc
        primary = _mc.获取模型名("chat")
        fallback = _mc.获取模型名("chat_fallback")
        return (primary, fallback) if fallback and fallback != primary else (primary,)
    except Exception:
        return ("agnes-3.0-flash",)


AG_MODELS = _resolve_ag_models()  # 主模型 + 备用模型（同账户）
_lock = threading.Lock()
_MEM_CACHE = {}            # 内存缓存 {date_key: blessing}，保证同一天全群只生成一次

# 本地固定祝福兜底（AG 失败/超时/违规时使用；按节日匹配，最后一条为通用）
LOCAL_BLESSINGS = {
    "元旦": "新年的第一缕阳光落下来啦，愿你把去年没来得及兑现的小愿望，都慢慢变成今年的惊喜，云朵陪你一起轻轻启程～",
    "春节": "新春到啦，祝你阖家团圆、热气腾腾，烦恼都随风散去，好运像红包一样一个个蹦出来，云朵给你拜年咯～",
    "元宵节": "月圆人圆，汤圆软软，愿你的日子也这般甜甜蜜蜜，今晚记得抬头看看月亮呀～",
    "清明节": "春风轻轻，思念慢慢，愿你在缅怀里留一点温柔，也把眼前的日子过得安稳明亮～",
    "劳动节": "辛苦啦，今天要把闹钟关掉、把烦恼放空，好好犒劳认真生活的自己，云朵给你递上一阵小清风～",
    "端午节": "粽叶香香，龙舟咚咚，愿你生活清甜、心事顺遂，每一口都尝到稳稳的幸福呀～",
    "七夕": "愿有情人都能被温柔接住，也愿独自发光的你，照样把今天过得亮晶晶的～",
    "中秋节": "月色正好，月饼分你一半，愿所有奔波都有归处，所有想念都被好好安放～",
    "国庆节": "山河锦绣，假期悠长，愿你一路好风景、一路好心情，把日子过得热气腾腾～",
    "重阳节": "秋高气爽，愿长辈安康、岁月温柔，也愿你记得给牵挂的人捎去一句问候～",
    "元旦节": "新年的第一缕阳光落下来啦，愿你把去年没来得及兑现的小愿望，都慢慢变成今年的惊喜，云朵陪你一起轻轻启程～",
    "妇女节": "愿你自在发光，不必被任何标签定义，今天先把最好的偏爱留给自己呀～",
    "劳动节假期": "辛苦啦，今天要把闹钟关掉、把烦恼放空，好好犒劳认真生活的自己，云朵给你递上一阵小清风～",
    "五四青年节": "愿你永远保有好奇和热气，敢想敢试，把喜欢的事做得闪闪发亮～",
    "建军节": "致敬守护，愿你岁月安宁、心有暖光，平凡的日子也踏实又明亮～",
    "澳门回归纪念日": "盛世莲花，岁岁安好，愿这份团圆的暖意，也悄悄落进你今天的小确幸里～",
    "长津湖战役胜利纪念日": "山河无恙，英雄不曾远去，愿我们带着敬重，把今天过得安稳而明亮～",
}
GENERAL_LOCAL_BLESSING = "节日快乐呀～愿你今天被温柔和好运轻轻包围，想吃就吃、想笑就笑，云朵在这里陪你打卡～"

# 庄重纪念日不写俏皮祝福，仅保留肃穆短句
SOLEMN_MD = {"07-07", "09-18", "12-13", "12-24"}
SOLEMN_BLESSING = "铭记历史，珍爱和平，愿岁月静好、人间安康。"


def _load_config():
    cfg = {}
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        pass
    key = str(cfg.get("api") or os.environ.get("AGNES_API_KEY") or cfg.get("zhipu_api") or "").strip()
    base = str(cfg.get("api_url") or os.environ.get("AGNES_BASE_URL")
               or "https://api.agnes-ai.cn/v1").strip().rstrip("/")
    return key, base


def build_request(festival: str, lunar: str = "") -> tuple:
    """构造 AG chat/completions 请求 (url, payload, headers)，供调用与检查参数合法性。"""
    key, base = _load_config()
    prompt = (
        f"今天是{festival}，请替QQ机器人「云朵」写一句给群友的节日祝福。\n"
        f"要求：30~60个汉字，温柔又带一点俏皮，像朋友间轻轻打招呼；"
        f"结合节日氛围{'（今日农历：' + lunar + '）' if lunar else ''}，"
        f"只输出祝福正文一句，不要称呼、不要落款、不要引号、不要解释、不要换行、不要表情符号。"
    ).strip()
    # 请求参数：合法模型名 + 非空 prompt + 常规 max_tokens；不传 reasoning_effort（该模型不支持）
    payload = {
        "model": _resolve_ag_models()[0],
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 160,
        "temperature": 0.8,
    }
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    return f"{base}/chat/completions", payload, headers


def local_blessing(festival: str, md: str = "") -> str:
    """本地固定祝福：庄重纪念日优先肃穆文案，否则按节日名匹配，最后通用。"""
    if md in SOLEMN_MD:
        return SOLEMN_BLESSING
    name = str(festival or "").strip()
    if name in LOCAL_BLESSINGS:
        return LOCAL_BLESSINGS[name]
    for k, v in LOCAL_BLESSINGS.items():
        if k and (k in name or name in k):
            return v
    return GENERAL_LOCAL_BLESSING


def _read_cache(date_key: str) -> str:
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get("date") == date_key:
            return str(data.get("blessing") or "").strip()
    except Exception:
        pass
    return ""


def _write_cache(date_key: str, blessing: str):
    os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
    tmp = CACHE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"date": date_key, "blessing": blessing}, f, ensure_ascii=False)
    os.replace(tmp, CACHE_FILE)


async def _ag_generate(festival: str, lunar: str = "") -> str:
    """调用 AG 实时生成 30~60 字简短祝福；500/超时最多重试 2 次，失败返回空串。

    每次非 200 都打印完整状态码 + 错误体到日志；任何异常都不抛出，绝不卡签到。
    """
    url, payload, headers = build_request(festival, lunar)
    if not payload["messages"][0]["content"] or not headers["Authorization"].removeprefix("Bearer "):
        print("[节日祝福] ⚠️ AG 请求参数不合法（prompt/key 为空），回退本地祝福")
        return ""

    timeout = aiohttp.ClientTimeout(total=AG_TIMEOUT, connect=3)
    # 总尝试次数 = 1 次首发 + 最多 AG_RETRIES 次重试；同模型重试一次，仍失败则换备用模型一次
    primary = payload["model"]
    secondary = _resolve_ag_models()[1] if len(_resolve_ag_models()) > 1 else primary
    attempts = [(primary, 0), (primary, AG_RETRY_WAIT), (secondary, AG_RETRY_WAIT)] if AG_RETRIES >= 2 else \
               [(primary, 0), (primary, AG_RETRY_WAIT)]
    for idx, (model, wait) in enumerate(attempts, 1):
        if wait:
            try:
                await asyncio.sleep(wait)
            except asyncio.CancelledError:
                raise
        req = dict(payload, model=model)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(url, json=req, headers=headers) as resp:
                    body = await resp.text()
                    if resp.status != 200:
                        print(f"[节日祝福] ❌ AG 失败（第{idx}/{len(attempts)}次）: "
                              f"model={model} HTTP {resp.status} 完整响应体={body[:1500]}")
                        continue
                    try:
                        data = json.loads(body)
                    except Exception:
                        print(f"[节日祝福] ❌ AG 200 但响应非 JSON（第{idx}/{len(attempts)}次）: "
                              f"model={model} 完整响应体={body[:1500]}")
                        continue
            text = str((((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")).strip()
            if text:
                print(f"[节日祝福] ✅ AG 生成成功（第{idx}次, model={model}）")
                return text.replace("\r", "").replace("\n", " ").strip('"“”\' ')
            print(f"[节日祝福] ⚠️ AG 200 但无正文（第{idx}/{len(attempts)}次）: "
                  f"model={model} 完整响应体={body[:1500]}")
        except asyncio.TimeoutError:
            print(f"[节日祝福] ⏱️ AG 超时（第{idx}/{len(attempts)}次, {AG_TIMEOUT}s, model={model}）")
        except Exception as e:
            print(f"[节日祝福] ❌ AG 异常（第{idx}/{len(attempts)}次, model={model}）: "
                  f"{type(e).__name__}: {e}")
    print("[节日祝福] ⚠️ AG 重试耗尽，回退本地固定祝福")
    return ""


async def get_blessing(date_key: str, festival: str, md: str = "", lunar: str = "",
                       safety_check=None) -> tuple:
    """返回 (blessing, source)。同一天只生成一次并缓存（内存+磁盘），全群复用。"""
    if not festival:
        return "", ""
    # 一、内存/磁盘按天复用
    with _lock:
        hit = _read_cache(date_key)
        if hit:
            _MEM_CACHE[date_key] = hit
        if not hit:
            hit = _MEM_CACHE.get(date_key)
    if hit:
        return hit, "cache"
    # 二、庄重纪念日不烧 token，直接本地肃穆文案
    if md in SOLEMN_MD:
        text = local_blessing(festival, md)
        _save_with_lock(date_key, text)
        return text, "local"
    # 三、AG 实时生成（含 500/超时重试，失败立即回退本地固定祝福）
    if safety_check is None:
        safety_check = lambda s: s
    try:
        text = await asyncio.wait_for(_ag_generate(festival, lunar),
                                      timeout=(AG_TIMEOUT + AG_RETRY_WAIT) * (AG_RETRIES + 1) + 3)
    except asyncio.TimeoutError:
        print("[节日祝福] ⏱️ AG 总耗时超时，回退本地固定祝福")
        text = ""
    except Exception as _e:
        print(f"[节日祝福] ⚠️ AG 调用异常[{type(_e).__name__}]: {_e}，回退本地固定祝福")
        text = ""
    text = str(safety_check(text) if text else "").strip()
    # 安全气囊拦截 / 长度不合格 → 本地固定祝福
    if not text or len(text) < 20 or len(text) > 100 or "无法回答" in text:
        text = local_blessing(festival, md)
        source = "local"
    else:
        source = "ag"
    _save_with_lock(date_key, text)
    return text, source


def _save_with_lock(date_key: str, text: str):
    try:
        with _lock:
            _MEM_CACHE[date_key] = text
            _write_cache(date_key, text)
    except Exception as e:
        print(f"[节日祝福] ⚠️ 缓存写入失败: {type(e).__name__}: {e}")

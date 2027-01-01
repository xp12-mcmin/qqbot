# -*- coding: utf-8 -*-
"""统一管理所有模型名：从 config.json 读取，缺失/为空时回退默认值并打印 warning，绝不崩溃。

config.json 支持键：
  MODEL_AI          聊天/总结/祝福/联网搜索等默认文本模型
  MODEL_DRAW        画图模型
  MODEL_VIDEO       视频生成模型
  MODEL_AI_FALLBACK 聊天备用文本模型（MODEL_AI 失败时切换）
  MODEL_AUDIT       AI 违禁词/安全审核模型（缺省回退 MODEL_AI）
  MODEL_MEMORY      记忆/总结模型（可选，缺省回退 MODEL_AI）
兼容旧键：XP12_VISION_MODEL / AI_MODERATION_MODEL 仍生效（作为相应用途的覆盖）。
"""
import json
import os

ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(ROOT, "config.json")

# 各用途默认模型（与现有行为一致）
DEFAULT_MODELS = {
    "chat": "agnes-3.0-flash",        # 聊天/总结/祝福/联网搜索等默认文本模型
    "chat_fallback": "agnes-3.0-flash",
    "draw": "agnes-image-2.5-flash",
    "video": "agnes-video-2.5-flash",
    "audit": "agnes-3.0-flash",
    "memory": "agnes-3.0-flash",
}

# 用途 -> config.json 键（主键优先，备选键兼容旧配置）
_USAGE_KEYS = {
    "chat": ("MODEL_AI",),
    "chat_fallback": ("MODEL_AI_FALLBACK",),
    "draw": ("MODEL_DRAW",),
    "video": ("MODEL_VIDEO",),
    "audit": ("MODEL_AUDIT", "AI_MODERATION_MODEL", "XP12_VISION_MODEL"),
    "memory": ("MODEL_MEMORY",),
}


def load_config() -> dict:
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def _resolve(usage: str, cfg: dict) -> tuple:
    """返回 (模型名, 实际来源, 是否回退默认)。"""
    keys = _USAGE_KEYS.get(usage, ())
    for key in keys:
        val = str(cfg.get(key) or "").strip()
        if val:
            return val, key, False
    # 缺省回退
    default = DEFAULT_MODELS[usage]
    if not keys:
        return default, "default", True
    return default, "default(" + "/".join(keys) + " missing)", True


def 获取模型名(usage: str = "chat", cfg: dict = None) -> str:
    """统一入口：按用途返回模型名。usage ∈ chat/chat_fallback/draw/video/audit/memory。"""
    if cfg is None:
        cfg = load_config()
    model, source, _fallback = _resolve(usage, cfg)
    if _fallback:
        print(f"⚠️ [模型配置] 用途「{usage}」未配置{source}，回退默认 {model}")
    return model


def 模型优先级(usage: str = "chat", cfg: dict = None) -> list:
    """文本聊天的模型优先级列表（主模型 -> 备用模型），供失败切换遍历。"""
    if cfg is None:
        cfg = load_config()
    primary = 获取模型名("chat", cfg)
    secondary = 获取模型名("chat_fallback", cfg)
    out = [primary]
    if secondary and secondary != primary:
        out.append(secondary)
    return out


def 打印生效模型配置(cfg: dict = None):
    """启动时打印当前各用途生效的模型名与来源。"""
    if cfg is None:
        cfg = load_config()
    lines = []
    for u in ("chat", "chat_fallback", "draw", "video", "audit", "memory"):
        model, source, _ = _resolve(u, cfg)
        lines.append(f"  {u:<14} = {model}   (来源: {source})")
    print("[模型配置] ✅ 当前生效模型名：\n" + "\n".join(lines))


def 模型配置摘要(cfg: dict = None) -> dict:
    """返回各用途当前生效模型名的纯数据（不打印），供测试与状态展示。"""
    if cfg is None:
        cfg = load_config()
    return {u: _resolve(u, cfg)[0] for u in ("chat", "chat_fallback", "draw", "video", "audit", "memory")}

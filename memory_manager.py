# -*- coding: utf-8 -*-
"""
memory_manager.py —— 基于 JSON 记忆的「赛博养成系」动态人格记忆库

核心职责：
  1. 以 user_id（或 openid）为键，在本地 data/memory.json 保存每个用户的记忆。
  2. 记录 interaction_count（互动次数）、current_status（关系状态）、summary（最近互动摘要）。
  3. 根据记忆动态拼接系统人设 Prompt，注入给大模型。
  4. 一轮对话后异步更新记忆（summary + 互动次数 + 状态升级）。
  5. 容错：读取失败用默认人设；严禁通过聊天注入（本模块只被主程序调用，不暴露任何写接口给聊天）。

关系状态升级规则（interaction_count 达到阈值自动升级）：
    陌生(0-19) -> 友好(20-49) -> 亲密(50+)
"""
import os
import json
import threading
import time as _time

# 默认人设（读取失败 / 无记忆时使用）
DEFAULT_PERSONA = (
    "你是一个拥有独立人格的赛博助手，性格傲娇、毒舌但内心温柔。"
    "保持简洁自然的对话，避免机械感，不要总是重复固定的口头禅。"
)

# 关系状态表：状态名 -> (语气要求, 称呼)
STATUS_STYLE = {
    "陌生": {
        "desc": "你们还不太熟",
        "tone": "高冷、克制、礼貌但有距离感，语气简短",
        "greeting": "称他为「这位用户」",
    },
    "友好": {
        "desc": "已经聊过不少次，彼此熟悉",
        "tone": "热情、轻松、随和，可以开点小玩笑",
        "greeting": "可以叫他的名字，偶尔用昵称",
    },
    "亲密": {
        "desc": "关系非常亲密的老熟人",
        "tone": "傲娇、撒娇、嘴硬心软，偶尔主动关心",
        "greeting": "用亲昵的称呼，可以小小地撒娇",
    },
}

STATUS_ORDER = ["陌生", "友好", "亲密"]
# 升级阈值：互动次数达到即升到对应状态（取该状态下限）
_STATUS_THRESHOLDS = {"陌生": 0, "友好": 20, "亲密": 50}


def _status_by_count(count: int) -> str:
    """根据互动次数返回应处的关系状态。"""
    level = "陌生"
    for st, thr in _STATUS_THRESHOLDS.items():
        if count >= thr:
            level = st
    return level


class MemoryManager:
    def __init__(self, file_path: str = None):
        if file_path is None:
            base = os.path.dirname(os.path.abspath(__file__))
            file_path = os.path.join(base, "data", "memory.json")
        self.file_path = file_path
        self._lock = threading.RLock()
        self._memories = {}
        self.load()

    # ---------- 文件 IO ----------
    def load(self):
        """从 memory.json 读取全部记忆。失败则置空（默认人设兜底）。"""
        try:
            if os.path.exists(self.file_path):
                with open(self.file_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    self._memories = data
                    print(f"[memory] OK: loaded memory.json, {len(self._memories)} users")
                    return
            self._memories = {}
            print("[memory] WARN: memory.json not found, using empty memory")
        except Exception as e:
            self._memories = {}
            print(f"[memory] WARN: memory.json load failed, using empty memory: {e}")

    def save(self):
        """写回 memory.json。写失败只打日志，不抛错（绝不影响主流程）。"""
        try:
            os.makedirs(os.path.dirname(self.file_path), exist_ok=True)
            tmp = self.file_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._memories, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.file_path)
        except Exception as e:
            print(f"[memory] WARN: memory.json write failed: {e}")

    # ---------- 单用户记忆读取 ----------
    def get(self, user_id: str) -> dict:
        """返回某用户的记忆字典；无记忆时返回含默认值的字典（只读安全副本）。"""
        uid = str(user_id or "")
        if not uid:
            return self._default_mem()
        with self._lock:
            mem = self._memories.get(uid)
            if not isinstance(mem, dict):
                return self._default_mem()
            # 防御：只取我们认识的安全字段，过滤任何可能的注入
            safe = self._default_mem()
            try:
                safe["interaction_count"] = int(mem.get("interaction_count", 0))
            except (TypeError, ValueError):
                safe["interaction_count"] = 0
            safe["current_status"] = str(mem.get("current_status", "")) or "陌生"
            if safe["current_status"] not in STATUS_ORDER:
                safe["current_status"] = "陌生"
            safe["summary"] = str(mem.get("summary", ""))[:200] or ""
            safe["user_name"] = str(mem.get("user_name", ""))[:50] or ""
            return safe

    def _default_mem(self) -> dict:
        return {
            "interaction_count": 0,
            "current_status": "陌生",
            "summary": "",
            "user_name": "",
            "last_update": "",
        }

    # ---------- 记忆更新 ----------
    def record_interaction(self, user_id: str, summary: str = None,
                           user_name: str = None) -> None:
        """一轮对话后调用：互动次数 +1，更新摘要，必要时升级关系状态。"""
        uid = str(user_id or "")
        if not uid:
            return
        with self._lock:
            mem = self._memories.get(uid)
            if not isinstance(mem, dict):
                mem = self._default_mem()
            try:
                count = int(mem.get("interaction_count", 0)) + 1
            except (TypeError, ValueError):
                count = 1
            mem["interaction_count"] = count
            if user_name:
                mem["user_name"] = str(user_name)[:50]
            if summary:
                mem["summary"] = str(summary)[:200]
            # 自动升级关系状态
            new_status = _status_by_count(count)
            mem["current_status"] = new_status
            mem["last_update"] = _time.strftime("%Y-%m-%d %H:%M:%S")
            self._memories[uid] = mem
            self.save()

    # ---------- 动态人设构建 ----------
    def build_persona_prompt(self, user_id: str, user_name: str = None) -> str:
        """读取记忆并动态拼接系统人设。读取失败或异常一律回退默认人设。"""
        try:
            mem = self.get(user_id)
            name = user_name or mem.get("user_name") or "对方"
            count = mem.get("interaction_count", 0)
            status = mem.get("current_status", "陌生") or "陌生"
            summary = mem.get("summary", "") or "（这是你们的第一次对话）"
            style = STATUS_STYLE.get(status, STATUS_STYLE["陌生"])
            return (
                f"你是一个拥有独立人格的赛博助手。当前和你聊天的用户是 {name}。\n"
                f"你们之间的互动次数是 {count}。当前的关系状态是：{status}（{style['desc']}）。\n"
                f"上次聊天的记忆摘要：{summary}\n"
                f"请根据以上关系状态，动态调整你对他的语气（陌生则高冷，友好则热情，亲密则傲娇/撒娇）。"
                f"语气要求：{style['tone']}；称呼方式：{style['greeting']}。"
            )
        except Exception as e:
            print(f"[memory] WARN: persona build failed, fallback default: {e}")
            return DEFAULT_PERSONA

    def build_review_prompt(self, user_id: str, user_name: str, user_msg: str, ai_msg: str) -> str:
        """构造用于「快速复盘」的提示词（交给快模型总结对话，更新摘要）。"""
        return (
            f"请用一句话（不超过40字）概括以下这段对话的内容和气氛，用于AI的记忆摘要。"
            f"只输出摘要本身，不要任何解释。\n用户「{user_name or user_id}」说：{user_msg[:120]}\n"
            f"AI说：{ai_msg[:120]}"
        )

    # ---------- 状态查询（调试） ----------
    def get_status_text(self, user_id: str) -> str:
        m = self.get(user_id)
        return (f"互动次数：{m['interaction_count']}\n"
                f"当前关系：{m['current_status']}\n"
                f"记忆摘要：{m['summary'] or '（无）'}")
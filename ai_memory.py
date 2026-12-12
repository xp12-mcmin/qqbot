


import sys
import os
import json
import time
import builtins
from datetime import datetime
from typing import Dict, Optional, List
import asyncio
from typing import Optional
from typing import List


# ==================== 授权验证 ====================
def _verify_module():
    """验证模块授权（静默，仅失败时报错）"""
    module_name = "ai_memory"
    try:
        license_key = getattr(builtins, 'XP12_LICENSE_KEY', '')
        expected_key = ''
        if os.path.exists("data/.module_license"):
            with open("data/.module_license", "r") as f:
                expected_key = json.load(f).get("license_key", '')
        if license_key != expected_key or not expected_key:
            print(f"❌ 模块 [{module_name}] 授权失败！请通过主程序调用本模块")
            sys.exit(1)
    except SystemExit:
        raise
    except Exception:
        print(f"❌ 模块 [{module_name}] 授权校验异常，请通过主程序调用本模块")
        sys.exit(1)

_verify_module()
# ==================== 正常代码 ====================
"""
模块名：ai_memory
功能：待补充
"""

# ==================== 正常代码 ====================


class AIMemoryModule:
    """AI记忆模块 - 自然的对话记忆，无需消息ID"""
    
    def __init__(self, data_dir="data/ai_memory"):
        self.data_dir = data_dir
        self.memory_file = os.path.join(data_dir, "conversation_memory.json")
        self.memory_expiry_hours = 1  # 记忆过期时间1小时
        self.max_context_messages = 10  # 最大上下文消息数
        
        # 确保目录存在
        os.makedirs(data_dir, exist_ok=True)
        
        # 用户对话记忆 {user_id: [{"timestamp": ..., "message": ..., "response": ...}]}
        self.user_memory = {}
        
        self.load_memory()
        # ===== 启动时清洗串台脏数据（旧版本把复读的回复也写进了记忆）=====
        try:
            self.sanitize_memory()
        except Exception as _e_san:
            print(f"[AI记忆] ⚠️ 启动清洗失败（不影响运行）: {_e_san}")
        print(f"[AI记忆] 模块初始化完成 - 已加载 {sum(len(v) for v in self.user_memory.values())} 条对话记忆")
    
    def load_memory(self):
        """加载记忆数据"""
        try:
            if os.path.exists(self.memory_file):
                with open(self.memory_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    self.user_memory = data
                    
                    # 清理过期记忆
                    self.clean_expired_memory()
                    
                print(f"[AI记忆] 成功加载记忆文件")
            else:
                print(f"[AI记忆] 记忆文件不存在，创建新文件")
                self.save_memory()
        except Exception as e:
            print(f"[AI记忆] 加载记忆失败: {e}")
            self.user_memory = {}
    
    def save_memory(self):
        """保存记忆数据"""
        try:
            with open(self.memory_file, 'w', encoding='utf-8') as f:
                json.dump(self.user_memory, f, ensure_ascii=False, indent=2)
            return True
        except Exception as e:
            print(f"[AI记忆] 保存记忆失败: {e}")
            return False
    
    def clean_expired_memory(self):
        """清理过期记忆（1小时）"""
        current_time = time.time()
        expiry_seconds = self.memory_expiry_hours * 3600
        removed_count = 0
        
        for user_id in list(self.user_memory.keys()):
            # 过滤过期消息
            valid_messages = []
            for msg in self.user_memory[user_id]:
                if current_time - msg.get("timestamp", 0) <= expiry_seconds:
                    valid_messages.append(msg)
                else:
                    removed_count += 1
            
            # 更新或删除用户记录
            if valid_messages:
                self.user_memory[user_id] = valid_messages
            else:
                del self.user_memory[user_id]
        
        if removed_count > 0:
            print(f"[AI记忆] 清理了 {removed_count} 条过期记录")
            self.save_memory()
    
    def add_conversation(self, user_id: str, message: str, response: str):
        """添加对话记录（带串台脏数据拦截）"""
        user_id_str = str(user_id)
        timestamp = time.time()
        _msg = str(message)[:300]
        _resp = str(response)[:300]

        # ===== 防串台：本轮回复与上一轮回复完全相同，且用户问的不是同一句 → 判定为复读/串台，不入库 =====
        try:
            _hist = self.user_memory.get(user_id_str) or []
            if _hist:
                _last = _hist[-1]
                _last_msg = str(_last.get("message") or "").strip()
                _last_resp = str(_last.get("response") or "").strip()
                if _resp.strip() and _resp.strip() == _last_resp and _msg.strip() != _last_msg:
                    print(f"[AI记忆] ⛔ 拦截串台脏数据：新问题 {_msg[:30]!r} 的回复与上一条完全相同，已丢弃")
                    return
        except Exception as _e_dup:
            print(f"[AI记忆] ⚠️ 串台检查异常（继续写入）: {_e_dup}")

        # 确保用户记录存在
        if user_id_str not in self.user_memory:
            self.user_memory[user_id_str] = []
        
        # 添加新记录
        record = {
            "timestamp": timestamp,
            "message": _msg,
            "response": _resp,
            "time_str": datetime.fromtimestamp(timestamp).strftime("%H:%M")
        }
        
        self.user_memory[user_id_str].append(record)
        
        # 限制每个用户的记录数量
        if len(self.user_memory[user_id_str]) > self.max_context_messages:
            self.user_memory[user_id_str] = self.user_memory[user_id_str][-self.max_context_messages:]
        
        # 保存记忆
        self.save_memory()
        
        print(f"[AI记忆] 为用户 {user_id_str} 添加了对话记录")
    
    def get_conversation_context(self, user_id: str, current_message: str, limit: int = 5) -> str:
        """获取对话上下文（防串台版）。

        修复要点：
          · 当前输入放在最前面并明确标注，历史只作为"参考背景"
          · 历史里若出现与当前输入完全相同的记录（重复推送/串台）→ 直接丢弃
          · 结尾指令要求"回答现在这句话"，而不是"根据对话历史来回复"，
            避免模型顺着历史最后一条复读上一轮回复
          · 完全重复的 (消息, 回复) 只保留一次
        """
        user_id_str = str(user_id)
        _cur = str(current_message or "").strip()

        # ===== 当前输入永远置顶，且必须是唯一需要回答的对象 =====
        head = f"【现在用户说的是】\n{_cur}"
        tail = "请直接回答【现在用户说的是】里的内容，不要复读之前的任何回复。"

        _hist = self.user_memory.get(user_id_str) or []
        if not _hist:
            return f"{head}\n\n{tail}"

        # ===== 清洗历史：去重 + 丢弃与当前输入重复的条目 =====
        _seen_pairs = set()
        _clean = []
        for conv in _hist[-limit:]:
            try:
                _m = str(conv.get("message") or "").strip()
                _r = str(conv.get("response") or "").strip()
            except Exception:
                continue
            if not _m and not _r:
                continue
            # 当前问题已出现在历史里 → 不属于"上下文"，跳过
            if _m and _m == _cur:
                print(f"[AI记忆] ⏭️ 跳过与当前输入重复的历史条目: {_m[:30]!r}")
                continue
            # 同一组 (消息, 回复) 重复出现 → 只留一次
            _pair = (_m, _r)
            if _pair in _seen_pairs:
                print(f"[AI记忆] ⏭️ 跳过重复历史条目: {_m[:30]!r}")
                continue
            _seen_pairs.add(_pair)
            _clean.append((conv.get("time_str", ""), _m, _r))

        if not _clean:
            return f"{head}\n\n{tail}"

        parts = ["（以下是更早的聊天记录，仅供参考话题，不要复读）"]
        for _t, _m, _r in _clean:
            if _m:
                parts.append(f"[{_t}] 用户: {_m}")
            if _r:
                parts.append(f"[{_t}] 你: {_r}")

        return "\n".join(parts) + f"\n\n{head}\n\n{tail}"
    
    def sanitize_memory(self) -> int:
        """【脏数据清洗】清理历史记忆中的串台记录。

        判定规则：
          1. 同一用户下，相邻两条记录的 response 完全相同但 message 不同
             → 后一条的回复是复读上一轮的串台产物，删掉该条
          2. 完全重复的 (message, response) → 只保留最早的一条
        返回清理掉的条数，并把结果落盘。
        """
        removed = 0
        try:
            for _uid in list(self.user_memory.keys()):
                _recs = self.user_memory.get(_uid)
                if not isinstance(_recs, list) or not _recs:
                    continue
                _out = []
                _seen = set()
                _prev_resp = ""
                for _r in _recs:
                    if not isinstance(_r, dict):
                        removed += 1
                        continue
                    _m = str(_r.get("message") or "").strip()
                    _a = str(_r.get("response") or "").strip()
                    # 规则2：完全重复
                    _key = (_m, _a)
                    if _key in _seen:
                        removed += 1
                        print(f"[AI记忆] 🧹 删除重复记录 user={_uid} msg={_m[:24]!r}")
                        continue
                    # 规则1：回复与上一条相同但问题不同 → 串台
                    if _a and _a == _prev_resp and _m != str(_out[-1].get("message") or "").strip():
                        removed += 1
                        print(f"[AI记忆] 🧹 删除串台记录 user={_uid} msg={_m[:24]!r} "
                              f"resp={_a[:24]!r}")
                        continue
                    _seen.add(_key)
                    _out.append(_r)
                    _prev_resp = _a
                if len(_out) != len(_recs):
                    self.user_memory[_uid] = _out
                if not _out:
                    del self.user_memory[_uid]
            if removed:
                self.save_memory()
                print(f"[AI记忆] 🧹 脏数据清洗完成，共删除 {removed} 条")
            else:
                print(f"[AI记忆] ✅ 记忆库无串台脏数据")
        except Exception as e:
            print(f"[AI记忆] ⚠️ 清洗记忆异常: {e}")
        return removed

    def get_previous_message(self, user_id: str) -> Optional[Dict]:
        """获取用户上一条消息"""
        user_id_str = str(user_id)
        
        if user_id_str not in self.user_memory or len(self.user_memory[user_id_str]) < 2:
            return None
        
        # 返回倒数第二条消息（最后一条是当前消息）
        return self.user_memory[user_id_str][-2]
    
    def get_recent_messages(self, user_id: str, limit: int = 5) -> List[Dict]:
        """获取用户最近的几条消息"""
        user_id_str = str(user_id)
        
        if user_id_str not in self.user_memory:
            return []
        
        return self.user_memory[user_id_str][-limit:]
    
    def clear_user_memory(self, user_id: str) -> int:
        """清除特定用户的记忆"""
        user_id_str = str(user_id)
        if user_id_str not in self.user_memory:
            return 0
        
        count = len(self.user_memory[user_id_str])
        del self.user_memory[user_id_str]
        self.save_memory()
        
        print(f"[AI记忆] 已清除用户 {user_id_str} 的 {count} 条记忆")
        return count
    
    def clear_all_memory(self) -> int:
        """清除所有记忆"""
        total_count = sum(len(v) for v in self.user_memory.values())
        self.user_memory = {}
        self.save_memory()
        
        print(f"[AI记忆] 已清除所有 {total_count} 条记忆")
        return total_count
    
    def get_memory_stats(self) -> Dict:
        """获取记忆统计"""
        return {
            "total_users": len(self.user_memory),
            "total_messages": sum(len(v) for v in self.user_memory.values()),
            "memory_expiry_hours": self.memory_expiry_hours
        }

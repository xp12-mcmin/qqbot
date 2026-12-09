


import sys
import os
import json
import time
import builtins
from datetime import datetime
from typing import Dict, Optional, List
import asyncio
from typing import Optional


# ==================== 授权验证 ====================
def _verify_module():
    """验证模块授权（静默，仅失败时报错）"""
    module_name = "spammer_manager"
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
模块名：spammer_manager
功能：待补充
"""

# ==================== 正常代码 ====================


class SpamCommandManager:
    """刷屏命令管理器"""
    
    def __init__(self, spammer, admin_manager):
        self.spammer = spammer
        self.admin_manager = admin_manager
    
    def check_permission(self, user_id: str) -> bool:
        """检查权限"""
        return self.admin_manager.is_admin(str(user_id))
    
    def extract_command_info(self, text: str) -> Optional[Dict]:
        """提取命令信息"""
        text = text.strip()
        
        # 模式1: @机器人 QQ号 [时长]
        if text.startswith("@机器人"):
            return self._parse_at_command(text)
        
        # 模式2: !刷屏 QQ号 [时长]
        elif text.lower().startswith("!刷屏"):
            return self._parse_spam_command(text)
        
        return None
    

    
    def _parse_at_command(self, text: str) -> Optional[Dict]:
        """解析@机器人命令 - 已禁用"""
        # 返回一个标准格式，让主程序知道这是已禁用的刷屏命令
        return {
            "type": "spam_command_disabled",
            "message": "⚠️ 刷屏功能因安全原因已被永久禁用。"
        }

    def _parse_spam_command(self, text: str) -> Optional[Dict]:
        """解析!刷屏命令 - 已禁用"""
        return {
            "type": "spam_command_disabled", 
            "message": "⚠️ 刷屏功能因安全原因已被永久禁用。"
        }
    def get_help_text(self) -> str:
        """获取帮助文本"""
        return """
你好，该功能被禁用
        """.strip()

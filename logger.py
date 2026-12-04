# -*- coding: utf-8 -*-
"""
logger.py —— 全局彩色日志系统（logging + RotatingFileHandler）

- 日志文件：data/logs/bot_runtime.log（目录不存在自动创建）
- 轮转规则：单文件最大 10MB，最多保留 5 个备份（backupCount=5）
- 控制台彩色输出：INFO 绿 / WARNING 黄 / ERROR 红（ANSI 转义码，Windows 需 os.system("") 激活）
- 全程非阻塞，绝不用 time.sleep
"""
import os
import sys
import logging
import logging.handlers

# ==================== 目录准备 ====================
def 准备日志目录() -> str:
    """创建日志目录，返回日志文件路径。"""
    目录 = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "logs")
    try:
        os.makedirs(目录, exist_ok=True)
    except Exception:
        pass
    return os.path.join(目录, "bot_runtime.log")


日志路径 = 准备日志目录()

# ==================== ANSI 颜色（激活 Windows 彩色终端） ====================
def 激活彩色终端():
    """Windows 下激活 ANSI 转义码支持（os.system("") 刷新控制台属性）。"""
    try:
        if sys.platform == "win32":
            os.system("")  # 让 cmd 启用 VT100 处理
    except Exception:
        pass


激活彩色终端()

_ANSI = {
    "红": "\033[91m",
    "绿": "\033[92m",
    "黄": "\033[93m",
    "青": "\033[96m",
    "加粗": "\033[1m",
    "重置": "\033[0m",
}


class _彩色日志过滤器(logging.Formatter):
    """按日志级别给控制台输出上色。"""
    def format(self, record):
        _色 = _ANSI["重置"]
        if record.levelno >= logging.ERROR:
            _色 = _ANSI["红"]
        elif record.levelno >= logging.WARNING:
            _色 = _ANSI["黄"]
        elif record.levelno >= logging.INFO:
            _色 = _ANSI["绿"]
        # 对 message 加色，其余部分保持原样
        _原 = record.msg
        record.msg = f"{_色}{record.msg}{_ANSI['重置']}"
        _out = super().format(record)
        record.msg = _原  # 还原，避免文件输出也带色
        return _out


# ==================== 构建 Logger ====================
_logger = logging.getLogger("QAI")
_logger.setLevel(logging.INFO)
_logger.propagate = False

# 1) 文件 Handler（RotatingFileHandler，轮转 10MB / 备份 5）
try:
    _文件Handler = logging.handlers.RotatingFileHandler(
        日志路径, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    _文件Handler.setLevel(logging.INFO)
    _文件Handler.setFormatter(logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    ))
    _logger.addHandler(_文件Handler)
except Exception as _e:
    print(f"[logger] 文件 Handler 初始化失败: {_e}")

# 2) 控制台 Handler（带颜色）
try:
    _控制台Handler = logging.StreamHandler()
    _控制台Handler.setLevel(logging.INFO)
    _控制台Handler.setFormatter(_彩色日志过滤器("%(message)s"))
    _logger.addHandler(_控制台Handler)
except Exception as _e:
    print(f"[logger] 控制台 Handler 初始化失败: {_e}")


# ==================== 中文便捷接口 ====================
def 信息(msg: str) -> None:
    """INFO（绿色）。"""
    _logger.info(msg)


def 警告(msg: str) -> None:
    """WARNING（黄色）。"""
    _logger.warning(msg)


def 错误(msg: str) -> None:
    """ERROR（红色）。"""
    _logger.error(msg)


def 原始(msg: str) -> None:
    """直接输出，不上色不落文件。"""
    try:
        sys.stdout.write(f"{msg}\n")
    except Exception:
        pass


# 兼容英文名
def info(msg: str) -> None:
    信息(msg)


def warning(msg: str) -> None:
    警告(msg)


def error(msg: str) -> None:
    错误(msg)

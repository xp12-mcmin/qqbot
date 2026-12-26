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
_logger = logging.getLogger("云朵")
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


# ==================== 群消息专用日志（独立文件） ====================
# 只记录：群号 + 发送者 + 消息内容（含完整图片/文件/视频链接），不落控制台
群消息日志路径 = os.path.join(os.path.dirname(日志路径), "group_messages.log")

_群消息logger = logging.getLogger("云朵.群消息")
_群消息logger.setLevel(logging.INFO)
_群消息logger.propagate = False   # 不冒泡到主 logger，避免进 bot_runtime.log
try:
    _群消息Handler = logging.handlers.RotatingFileHandler(
        群消息日志路径, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    _群消息Handler.setLevel(logging.INFO)
    # 单行格式，便于 grep / 统计分析
    _群消息Handler.setFormatter(logging.Formatter(
        "%(asctime)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    ))
    _群消息logger.addHandler(_群消息Handler)
except Exception as _e:
    print(f"[logger] 群消息日志 Handler 初始化失败: {_e}")


def 展开消息内容(内容) -> str:
    """把消息内容（CQ 码字符串 或 OneBot 段数组）展开成可读文本，保留完整链接。

    · 段数组：[{"type":"image","data":{"url":...}}] → "[图片] https://..."
    · CQ 字符串：[CQ:image,file=x,url=https://...] → "[图片] https://..."
    """
    try:
        import re as _re

        # ===== 段数组 =====
        if isinstance(内容, list):
            _parts = []
            for _seg in 内容:
                if not isinstance(_seg, dict):
                    if isinstance(_seg, str):
                        _parts.append(_seg)
                    continue
                _ty = str(_seg.get("type", ""))
                _d = _seg.get("data", {}) or {}
                if _ty == "text":
                    _parts.append(str(_d.get("text", "")))
                elif _ty == "at":
                    _q = _d.get("qq") or _d.get("user_id") or ""
                    _parts.append(f"@{_q}" if _q else "@")
                elif _ty == "image":
                    _u = str(_d.get("url") or _d.get("file") or "")
                    if _u.startswith("data:"):
                        _parts.append(f"[图片] <base64 数据，长度 {len(_u)}>")
                    elif _u:
                        _parts.append(f"[图片] {_u}")
                    else:
                        _parts.append("[图片]")
                elif _ty in ("file",):
                    _u = str(_d.get("url") or _d.get("file") or "")
                    _n = str(_d.get("name") or _d.get("file_name") or "")
                    _parts.append(f"[文件] {_u or _n}" if (_u or _n) else "[文件]")
                elif _ty in ("video",):
                    _u = str(_d.get("url") or _d.get("file") or "")
                    _parts.append(f"[视频] {_u}" if _u else "[视频]")
                elif _ty in ("record",):
                    _u = str(_d.get("url") or _d.get("file") or "")
                    _parts.append(f"[语音] {_u}" if _u else "[语音]")
                elif _ty == "face":
                    _parts.append("[表情]")
                elif _ty == "reply":
                    pass
                else:
                    _parts.append(f"[{_ty}]")
            return "".join(_parts).replace("\r", " ").replace("\n", " \\n ").strip()

        # ===== CQ 码字符串 =====
        _t = str(内容 or "")

        def _展开(m):
            _全 = m.group(0)
            _类型 = m.group(1)
            _mu = _re.search(r'[,]url=([^,\]]+)', _全)
            _url = _mu.group(1) if _mu else ""
            _mf = _re.search(r'file=([^,\]]+)', _全)
            _file = _mf.group(1) if _mf else ""
            _链接 = _url or _file

            if _类型 == "image":
                _tag = "[图片]"
            elif _类型 == "file":
                _tag = "[文件]"
            elif _类型 == "video":
                _tag = "[视频]"
            elif _类型 == "record":
                _tag = "[语音]"
            elif _类型 == "at":
                _mq = _re.search(r'qq=([^,\]]+)', _全)
                return f"@{_mq.group(1)}" if _mq else "@"
            elif _类型 == "face":
                return "[表情]"
            elif _类型 == "reply":
                return ""
            else:
                _tag = f"[{_类型}]"

            if not _链接:
                return _tag
            if _链接.startswith("data:"):
                return f"{_tag} <base64 数据，长度 {len(_链接)}>"
            return f"{_tag} {_链接}"

        _t = _re.sub(r'\[CQ:([a-zA-Z_]+)((?:,[^\]]*)?)\]', _展开, _t)
        return _t.replace("\r", " ").replace("\n", " \\n ").strip()
    except Exception as _e:
        print(f"[logger] 展开消息内容失败: {_e}")
        return str(内容 or "")[:200]


def _提取附件url(_att) -> str:
    """从单个官方附件里挖真实 url（或本地文件路径），挖不到返回 ""。"""
    if not isinstance(_att, dict):
        return ""
    try:
        for _k in ("image", "image_info", "video", "video_info", "voice", "voice_info",
                   "audio", "file", "file_info", "media"):
            _sub = _att.get(_k)
            if isinstance(_sub, dict):
                _u = _sub.get("url") or _sub.get("src") or _sub.get("file_url") or _sub.get("file") or _sub.get("path") or _sub.get("local_file")
                if _u:
                    return str(_u)
            elif isinstance(_sub, str) and (_sub.startswith(("http://", "https://", "/", "file:")) or ".qq-images" in _sub):
                return _sub
        for _k in ("url", "src", "file_url", "download_url", "file", "path", "local_file"):
            _u = _att.get(_k)
            if _u:
                return str(_u)
    except Exception:
        pass
    return ""


def _附件类型(_att, _url: str) -> str:
    try:
        _ct = str(_att.get("content_type") or _att.get("contentType") or "").lower()
        _tp = str(_att.get("type") or "").lower()
        if _ct.startswith("image/") or _tp == "image":
            return "图片"
        if _ct.startswith("video/") or _tp == "video":
            return "视频"
        if _ct.startswith("audio/") or _tp in ("voice", "audio"):
            return "语音"
        if _ct == "file" or _tp == "file":
            return "文件"
        _low = (_url or "").lower().split("?")[0]
        for _ext, _kind in ((".jpg", "图片"), (".jpeg", "图片"), (".png", "图片"),
                            (".gif", "图片"), (".webp", "图片"), (".mp4", "视频")):
            if _low.endswith(_ext):
                return _kind
    except Exception:
        pass
    return ""


def _引用段(引用):
    """把引用消息的解析结果编码成日志字段 `引用=<base64>`（避免正文里的 | 与换行破坏日志结构）。
    无法编码时返回空串（不写该字段）。"""
    try:
        if not isinstance(引用, dict) or not 引用:
            return ""
        import base64 as _b64, json as _json
        _s = _json.dumps(引用, ensure_ascii=False, separators=(",", ":"))
        if not _s or _s == "{}":
            return ""
        return " | 引用=" + _b64.b64encode(_s.encode("utf-8")).decode("ascii")
    except Exception:
        return ""


def 群消息日志(群号, 发送者: str, 内容, 附件=None, 本地路径=None,
             group_openid="", member_openid="", msg_id="", avatar="", 引用=None):
    """记录一条群消息到 data/logs/group_messages.log。

    格式：时间 | 群号 | 群openid | 发送者 | 成员openid | 消息id | 头像=... | 内容（含完整图片/文件/视频链接）
    附件：官方模式 attachments 数组（图片/文件/视频的真实链接在这里，不在 content 里）
    本地路径：官方附件本地化后的文件路径（.qq-images/...），一并写入日志，供网页重启恢复时经 /api/image 展示。
    解析不出 url 的富媒体一律降级打印为 [未知附件/表情]。
    """
    try:
        _t = 展开消息内容(内容)

        # ===== 官方 mode：从 attachments 补全媒体链接（content 里只有 <faceType=..> 之类占位）=====
        _媒体段 = []
        try:
            # 先合并本地路径（持久、不随签名过期），避免网页重启后裂图
            if 本地路径:
                for _lp in ([本地路径] if isinstance(本地路径, str) else (本地路径 or [])):
                    if _lp and isinstance(_lp, str):
                        _媒体段.append(f"[图片] {_lp}")
            if isinstance(附件, (list, tuple)):
                for _att in 附件:
                    # 附件元素可能是 dict 或 直接是 url 字符串（_attachment_image_urls）
                    if isinstance(_att, str):
                        if _att.startswith(("http://", "https://", "/", "file:")) or ".qq-images" in _att:
                            _媒体段.append(f"[图片] {_att}")
                        else:
                            _媒体段.append("[未知附件/表情]")
                        continue
                    if not isinstance(_att, dict):
                        _媒体段.append("[未知附件/表情]")
                        print(f"[logger] ⚠️ 非 dict 附件，降级: {str(_att)[:60]}")
                        continue
                    _url = _提取附件url(_att)
                    if not _url:
                        # 拉不出真实 url → 降级，不让日志出现半截附件
                        _媒体段.append("[未知附件/表情]")
                        print(f"[logger] ⚠️ 附件无可用 url，降级为 [未知附件/表情]: "
                              f"type={_att.get('type')!r} content_type={_att.get('content_type')!r}")
                        continue
                    _类型 = _附件类型(_att, _url) or "附件"
                    _fname = str(_att.get("filename") or _att.get("file_name") or "")
                    if _类型 in ("文件", "视频") and _fname:
                        _媒体段.append(f"[{_类型}] {_fname} {_url}")
                    else:
                        _媒体段.append(f"[{_类型}] {_url}")
        except Exception as _e:
            print(f"[logger] ⚠️ attachments 解析异常，已降级: {_e}")
            _媒体段.append("[未知附件/表情]")

        # ===== 表情代码 → [表情]；残余未知标签 → [未知附件/表情] =====
        import re as _re3
        _t = _re3.sub(r"<(?:faceType|emoji|mface|face)\b[^>]*>", "[表情]", _t, flags=_re3.IGNORECASE)

        def _兜底标签(m):
            print(f"[logger] ⚠️ 未识别标签，降级为 [未知附件/表情]: {m.group(0)[:60]}")
            return "[未知附件/表情]"
        _t = _re3.sub(r"<[^<>]{1,200}>", _兜底标签, _t)

        # 去掉内容里的空占位（如只剩表情标签 → 视为空）
        _纯 = _t.replace("[表情]", "").replace("[未知附件/表情]", "").strip()
        if not _纯 and _媒体段:
            _t = ""
        if _媒体段:
            _尾 = " ".join(_媒体段)
            _t = f"{_t} {_尾}".strip() if _t else _尾
        if not _t:
            _t = "（空消息）"

        _群消息logger.info(
            f"群={群号} | 群openid={group_openid} | 发送者={发送者} | 成员openid={member_openid} "
            f"| 消息id={msg_id} | 头像={str(avatar or '').strip()}"
            f"{_引用段(引用)} | 内容={_t}")
    except Exception as _e:
        print(f"[logger] 群消息日志写入失败: {_e}")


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

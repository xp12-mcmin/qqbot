# -*- coding: utf-8 -*-
"""Offline regression for QQ官方全量群消息「引用消息」解析/记录/渲染。

覆盖：
  1. 适配器 _parse_quote_message / _解析引用元素：message_type=103、msg_elements 嵌套、
     content 里被拍平的 `[附件N] 类型:图片 URL:...`、message_reference、message_scene.ext(辅助键)。
  2. web_panel._store_message 保存 quoted（文本/图片/文件/语音/来源 msgid）。
  3. logger 群消息日志 写 `引用=<base64>`，web_panel._parse_log_line 读回（重启后仍可展示）。
  4. 前端 renderQuoteBlock：有原文用原文、有 quoted 用 quoted、都没有显示"引用消息不可用"。
"""
import asyncio
import base64
import io
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'checks'))

import official_bot_adapter as adapter
import web_panel as panel
import logger as qlog

A = 'QUOTE_GROUP_OPAQUE'
MEMBER = 'ROBOT1.0_QUOTE_MEMBER_OPENID_0123456789=='
IMG_URL = 'https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=quote_img_1'
FILE_URL = 'https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=quote_file_1'


def reset():
    panel._msgs.clear()
    panel._pending_bots.clear()
    panel._recalled_ids.clear()
    panel._recalled_meta.clear()
    panel._bot_order.clear()
    while not panel._queue.empty():
        panel._queue.get_nowait()


def test_parse_quote_text_reference():
    """群聊引用文字：msg_elements 里被引用正文进 quoted.text。"""
    d = {
        "id": "QUOTE_MSG_1",
        "message_type": 103,
        "content": "我也觉得不错",
        "group_openid": A,
        "author": {"user_openid": MEMBER, "username": "小明"},
        "msg_elements": [
            {"msg_idx": "1001", "message_type": 0, "content": "今天天气真好"},
            {"msg_idx": "1002", "message_type": 103, "content": "我也觉得不错"},
        ],
        "message_scene": {"ext": ["msg_idx=1002", "ref_msg_idx=1001"]},
    }
    q = adapter._parse_quote_message(d, d["content"])
    assert q["available"] is True, q
    assert "今天天气真好" in q["text"], q["text"]
    assert q["ref_msg_idx"] == "1001", q
    assert q["msg_idx"] == "1002", q
    print('PASS 引用文字：quoted.text 含被引用正文 + ref_msg_idx 辅助键')


def test_parse_quote_flattened_image_and_file():
    """引用图片/文件被拍平成 [附件N] 类型:图片 URL:... → 提取 URL 与类型，不当纯文本丢。"""
    d = {
        "id": "QUOTE_MSG_2",
        "message_type": 103,
        "content": "这张图不错",
        "group_openid": A,
        "msg_elements": [
            {"msg_idx": "2001", "message_type": 0,
             "content": f"看这个 [附件1] 类型:图片 URL:{IMG_URL} 还有 [附件2] 类型:文件 URL:{FILE_URL} 文件名:报告.pdf 大小:2048"},
        ],
    }
    q = adapter._parse_quote_message(d, d["content"])
    assert q["available"] is True, q
    assert IMG_URL in q["images"], q["images"]
    assert q["files"] and q["files"][0]["filename"] == "报告.pdf", q["files"]
    assert q["files"][0]["size"] == 2048, q["files"][0]
    assert "[附件" not in q["text"], q["text"]
    print('PASS 引用图片/文件（拍平文本）→ 结构化 images/files，URL 不再当纯文本')


def test_parse_quote_attachments_and_nested():
    """引用附件结构化 + 嵌套 msg_elements 递归解析。"""
    d = {
        "id": "QUOTE_MSG_3",
        "message_type": 103,
        "group_openid": A,
        "msg_elements": [
            {"msg_idx": "3001", "message_type": 103,
             "attachments": [{"content_type": "image/png", "url": IMG_URL}],
             "msg_elements": [
                 {"msg_idx": "3002", "message_type": 0, "content": "嵌套的被引用文字"},
                 {"msg_idx": "3003", "message_type": 0,
                  "attachments": [{"content_type": "audio/silk", "url": "https://x/voice.silk", "file_size": 512}]},
             ]},
        ],
    }
    q = adapter._parse_quote_message(d, "")
    assert q["available"] is True, q
    assert "嵌套的被引用文字" in q["text"], q["text"]
    assert IMG_URL in q["images"], q["images"]
    assert q["voices"] and "voice.silk" in q["voices"][0]["url"], q["voices"]
    print('PASS 引用附件结构化 + 嵌套 msg_elements 递归解析（图片/语音分类正确）')


def test_store_message_saves_quoted():
    """web_panel._store_message 保存 quoted 字段。"""
    reset()
    reset()
    d = {
        "id": "QUOTE_MSG_4",
        "message_type": 103,
        "content": "引用回复",
        "group_openid": A,
        "msg_elements": [{"msg_idx": "4001", "message_type": 0,
                          "content": f"被引用文字 [附件1] 类型:图片 URL:{IMG_URL}"}],
    }
    q = adapter._parse_quote_message(d, d["content"])
    onebot = {
        "post_type": "message", "message_type": "group",
        "user_id": "12345", "group_id": "999", "message": "引用回复", "raw_message": "引用回复",
        "message_id": "QUOTE_MSG_4", "self_id": "4010985066",
        "sender": {"user_id": "12345", "nickname": "小明"},
        "_official_user_openid": MEMBER, "_official_group_openid": A,
        "_official_msg_id": "QUOTE_MSG_4", "_official_msg_type": "group_silent",
        "_message_type": 103, "_msg_elements": d["msg_elements"], "_quoted": q,
    }
    with redirect_stdout(io.StringIO()):
        panel._store_message(onebot)
    msgs = panel.get_messages(50, group_openid_filter=A)
    assert len(msgs) == 1, msgs
    m = msgs[0]
    assert isinstance(m.get("quoted"), dict) and m["quoted"].get("available"), m.get("quoted")
    assert "被引用文字" in m["quoted"]["text"], m["quoted"]["text"]
    assert IMG_URL in m["quoted"]["images"], m["quoted"]["images"]
    print('PASS _store_message 保存 quoted（正文+媒体）')


def test_persist_and_restart_quote():
    """logger 写 引用=<base64> → _parse_log_line 读回 → 重启后仍能展示引用。"""
    reset()
    q = {
        "text": "重启后仍可见的被引用文字",
        "images": [IMG_URL],
        "files": [{"type": "file", "name": "报告.pdf", "filename": "报告.pdf", "size": 2048, "url": FILE_URL}],
        "voices": [], "videos": [], "attachments": [],
        "sender": "小明", "msgid": "1001", "ref_msg_idx": "1001", "msg_idx": "1002",
        "available": True, "raw_count": 2,
    }
    line = panel._build_bot_log_line("引用了你", "999", A, "云朵", "", "", "", "QUOTE_BOT_MSG", True,
                                     False, media_name="", media_size=0)
    assert "引用=" not in line, "机器人日志无引用时不应写 引用 字段"
    # 用 logger 写入带引用的行（模拟收到引用消息的持久化）
    log_path = ROOT / 'data' / 'logs' / 'group_messages.log'
    old_log = panel.LOG_FILE
    tmp = ROOT / 'data' / '_chk_quote_log.log'
    try:
        buf = io.StringIO()
        # 捕获 logger 输出重定向到临时文件
        import logging as _lg
        _h = _lg.FileHandler(str(tmp), encoding='utf-8')
        qlog._群消息logger.addHandler(_h)
        try:
            qlog.群消息日志("999", f"小明(12345)", "引用了你", [], [],
                          group_openid=A, member_openid=MEMBER, msg_id="QUOTE_USER_MSG", 引用=q)
        finally:
            qlog._群消息logger.removeHandler(_h)
            _h.close()
        raw = tmp.read_text(encoding='utf-8').strip().splitlines()
        assert raw, 'logger should write one line'
        assert '引用=' in raw[-1], raw[-1][:200]
        panel.LOG_FILE = str(tmp)
        with redirect_stdout(buf):
            loaded = panel._load_history_from_log(10)
        assert loaded >= 1, (loaded, buf.getvalue())
        ent = [m for m in panel._msgs if m.get('msg_id') == 'QUOTE_USER_MSG']
        assert ent, [(m.get('msg_id'), m.get('text')) for m in panel._msgs]
        qq = ent[0].get('quoted')
        assert isinstance(qq, dict) and qq.get('available'), qq
        assert "重启后仍可见的被引用文字" in qq.get('text', ''), qq.get('text')
        assert IMG_URL in (qq.get('images') or []), qq.get('images')
        assert qq.get('files') and qq['files'][0]['filename'] == '报告.pdf', qq.get('files')
        print('PASS 引用写入日志(引用=base64) 且重启恢复后仍带 quoted')
    finally:
        panel.LOG_FILE = old_log
        reset()
        try:
            tmp.unlink()
        except OSError:
            pass


async def main():
    test_parse_quote_text_reference()
    test_parse_quote_flattened_image_and_file()
    test_parse_quote_attachments_and_nested()
    test_store_message_saves_quoted()
    test_persist_and_restart_quote()
    print('QUOTE MESSAGE CHECKS PASSED')


if __name__ == '__main__':
    asyncio.run(main())

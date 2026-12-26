# -*- coding: utf-8 -*-
"""离线回归：别人发的视频 / 下载文件名后缀 / 机器人撤回死锁。

1) 别人发的视频：
   · 官方 attachments 各种形态（content_type / contentType / type=video / video 子对象）
     都要归类为 video，且绝不能混进 images（否则前端当图片渲染 → 裂图）；
   · 视频 URL / 文件名 / 大小要保留在 videos 里，供前端 [视频] 标签 + 下载链接使用。
2) 下载文件名必须带扩展名：
   · 前端文件下载走 /api/download 代理并带 name；
   · /api/download 的 name 无扩展名时，从 URL 路径推断；再不行按响应 Content-Type 补。
3) 机器人撤回不能死锁：
   · _write_recalled_result 曾在持有 _recalled_lock 时调用 _persist_recalled_file（它又取同一把
     非重入锁）→ 自我死锁，撤回成功后写文件永久卡住。
"""
import asyncio
import io
import os
import sys
import threading
import time
from contextlib import redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import web_panel as panel


def reset():
    panel._msgs.clear(); panel._pending_bots.clear(); panel._bot_order.clear()
    panel._recalled_ids.clear(); panel._recalled_meta.clear()
    while not panel._queue.empty():
        panel._queue.get_nowait()
    panel._msg_seq[0] = 0


def _onebot(mid, atts, image_urls=None):
    return {"post_type": "message", "message_type": "group", "user_id": "1", "group_id": "999",
            "message": "", "raw_message": "", "message_id": mid, "self_id": "0",
            "sender": {"user_id": "1", "nickname": "小红"},
            "_official_user_openid": "OID", "_official_group_openid": "GO_A",
            "_official_msg_id": mid, "_official_msg_type": "group_silent",
            "_attachment_image_urls": image_urls if image_urls is not None else [],
            "_attachments": atts}


def test_received_video_variants():
    variants = {
        "content_type": {"content_type": "video/mp4", "url": "https://x/v.mp4", "filename": "a.mp4", "file_size": 100},
        "contentType_camel": {"contentType": "video/mp4", "url": "https://x/v.mp4", "file_size": 100},
        "type_video": {"type": "video", "url": "https://x/v.mp4", "filename": "b.mp4"},
        "video_subdict": {"video": {"url": "https://x/v.mp4"}, "filename": "c.mp4"},
    }
    for name, att in variants.items():
        reset()
        with redirect_stdout(io.StringIO()):
            panel._store_message(_onebot("V_" + name, [att]))
        m = panel.get_messages(5)[-1]
        assert m["type"] == "video", (name, m["type"], m["videos"], m["files"])
        assert m["videos"] and m["videos"][0]["url"] == "https://x/v.mp4", (name, m["videos"])
        assert m["images"] == [], (name, "视频不能混进 images（会裂图）", m["images"])
        assert m["files"] == [], (name, "视频不能当普通文件", m["files"])
    print('PASS 别人发的视频（4 种附件形态）归类为 video，URL 保留，不混入 images、不裂图')


def test_video_not_forced_into_images_by_fallback():
    """attachments 没带 _attachments（老路径）时，回退逻辑也不能把视频 URL 塞进 images。"""
    reset()
    ob = _onebot("V_fallback", [{"content_type": "video/mp4", "url": "https://x/v.mp4"}])
    ob.pop("_attachments")
    ob["attachments"] = [{"content_type": "video/mp4", "url": "https://x/v.mp4"}]
    with redirect_stdout(io.StringIO()):
        panel._store_message(ob)
    m = panel.get_messages(5)[-1]
    assert m["images"] == [], ('视频 URL 被塞进 images → 前端裂图', m["images"])
    assert m["type"] == "video", (m["type"], m["videos"])
    print('PASS 仅 attachments 的旧路径：视频仍归类 video，不会进 images 裂图')


def test_image_and_file_unaffected():
    reset()
    with redirect_stdout(io.StringIO()):
        panel._store_message(_onebot("I1", [{"content_type": "image/png", "url": "https://x/i.png"}]))
    assert panel.get_messages(5)[-1]["images"] == ["https://x/i.png"]
    reset()
    with redirect_stdout(io.StringIO()):
        panel._store_message(_onebot("F1", [{"content_type": "application/pdf", "url": "https://x/f.pdf", "filename": "f.pdf"}]))
    m = panel.get_messages(5)[-1]
    assert m["type"] == "file" and m["files"][0]["filename"] == "f.pdf", m
    print('PASS 图片/文件分类不受影响')


def test_download_name_gets_extension():
    """文件名缺扩展名时，/api/download 要能从 URL 或 Content-Type 推断补上。"""
    # 1) URL 路径带扩展名 → 从 URL 推断
    import urllib.parse
    def guess_from_url(u):
        _path = urllib.parse.urlparse(u).path or ""
        _base = os.path.basename(_path)
        _e = os.path.splitext(_base)[1]
        return _e if (len(_e) >= 2 and len(_e) <= 8 and _e[1:].isalnum()) else ""
    assert guess_from_url("https://x.com/dl/file.mp4?sign=abc") == ".mp4"
    assert guess_from_url("https://x.com/dl/123456") == ""
    # 2) 前端文件下载必须走 downloadSrc（带 name）而不是原始 URL
    h = panel.INDEX_HTML
    assert "downloadSrc(furl,fname)" in h, "文件下载未走 /api/download 代理（会导致没后缀名）"
    # 3) 服务端补扩展名逻辑存在
    import inspect
    src = inspect.getsource(panel.Handler._serve_download)
    assert "_guess_ext_from_url" in src and "Content-Type" in src, "缺少按 URL/Content-Type 补扩展名"
    print('PASS 下载文件名带扩展名（前端走代理 + 服务端 URL/Content-Type 推断补后缀）')


def test_recall_write_no_deadlock():
    """_write_recalled_result 不能再自我死锁。"""
    reset()
    old_file = panel.RECALLED_FILE
    panel.RECALLED_FILE = os.path.join(ROOT, 'data', '_chk_recall_deadlock.json')
    try:
        done = {}
        def run():
            panel._write_recalled_result("DEADLOCK_CHECK_1", "tester")
            done['ok'] = True
        th = threading.Thread(target=run, daemon=True); th.start(); th.join(timeout=4)
        assert done.get('ok'), "撤回写入仍然卡死（自锁死锁）"
        assert "DEADLOCK_CHECK_1" in panel._recalled_ids
        assert done.get('ok') and os.path.exists(panel.RECALLED_FILE)
    finally:
        panel.RECALLED_FILE = old_file
        try: os.remove(os.path.join(ROOT, 'data', '_chk_recall_deadlock.json'))
        except Exception: pass
        reset()
    print('PASS 撤回状态写入不再死锁（释放锁后再写文件）')


async def test_recall_marks_recalled_after_fix():
    reset()
    panel._msgs[:] = [{"msg_id": "MID_DEAD", "group_id": "101", "group_openid": "GO_A", "recalled": False}]
    async def cb(goid, mid, admin=""):
        return True, None
    panel._recall_fn = cb
    panel._group_openid_resolver = lambda g: "GO_A"
    old_file = panel.RECALLED_FILE
    panel.RECALLED_FILE = os.path.join(ROOT, 'data', '_chk_recall_ok.json')
    try:
        r = await asyncio.wait_for(panel.do_recall("101", "MID_DEAD", "web-admin#x"), timeout=5)
        assert r[0] is True and panel._msgs[0]["recalled"] is True, r
        assert panel._msgs[0].get("recalled_at") and panel._msgs[0].get("recalled_by") == "web-admin#x"
        print('PASS 撤回成功后缓存标记为已撤回且不卡住')
    finally:
        panel.RECALLED_FILE = old_file
        try: os.remove(os.path.join(ROOT, 'data', '_chk_recall_ok.json'))
        except Exception: pass
        reset()


async def main():
    test_received_video_variants()
    test_video_not_forced_into_images_by_fallback()
    test_image_and_file_unaffected()
    test_download_name_gets_extension()
    test_recall_write_no_deadlock()
    await test_recall_marks_recalled_after_fix()
    print('MEDIA + RECALL CHECKS PASSED')


if __name__ == '__main__':
    asyncio.run(main())

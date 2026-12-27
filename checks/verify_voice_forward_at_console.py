# -*- coding: utf-8 -*-
"""Offline regression for 网页中控台语音回放 + 合并转发/@ 解析。

覆盖用户报告的六类问题：
  1. 语音消息落地缓存（voice_wav_url / 语音附件 URL / silk → 可播放 wav/mp3）。
  2. 后端 /api/voice/{id} 可访问，返回音频；缺失/被删 → 404（前端显示"语音不可用"）。
  3. 前端渲染 <audio controls src=...>；不可播放给下载链接/占位，不裂图。
  4. 机器人自己发的语音（临时文件被 finally 清理前）也被缓存并可回放。
  5. 重启后（voice_index.json 恢复）历史语音仍可播放；文件不存在 → 语音不可用。
  6. 不影响图片/文件/文本消息。
  7. 合并转发 [群聊的聊天记录] === 消息 N === 结构化解析（发送者/文本/附件/图片缩略图）。
  8. @ 解析：mentions[]/msg_elements/<@openid>/<qqbot-at-user>/[CQ:at]，只 @ 人也显示 [@某人]。

全部离线，不联网、不起真实端口（HTTP 断言用本地临时 server）。
"""
import json
import os
import re
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
try:
    sys.stdout.reconfigure(encoding='utf-8')   # 与 verify_chess_gateway.py 一致，避免 GBK 控制台打不出 emoji
except Exception:
    pass
import web_panel as panel  # noqa: E402

FAILS = []
# 工作区内临时目录：系统 temp 在沙箱下可能不可写，统一放 data/_tmp_voice_check
TMP_ROOT = ROOT / 'data' / '_tmp_voice_check'


class WorkspaceTmp:
    """工作区内的临时目录上下文（沙箱只保证会话工作区可写）。"""

    def __init__(self, name):
        self.path = TMP_ROOT / name

    def __enter__(self):
        os.makedirs(self.path, exist_ok=True)
        return str(self.path)

    def __exit__(self, *a):
        return False


def check(cond, msg):
    if cond:
        print(f'PASS {msg}')
    else:
        FAILS.append(msg)
        print(f'FAIL {msg}')


def wav_bytes(seconds=0.4, rate=8000):
    buf = tempfile.SpooledTemporaryFile()
    with wave.open(buf, 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b'\x00\x00' * int(rate * seconds))
    buf.seek(0)
    return buf.read()


def _isolate_voice_dirs(tmp):
    """把语音缓存目录指向临时目录，避免污染仓库 static/voice 与 data/voice_raw。"""
    panel.VOICE_DIR = os.path.join(tmp, 'voice')
    panel.VOICE_RAW_DIR = os.path.join(tmp, 'voice_raw')
    panel.VOICE_INDEX_FILE = os.path.join(tmp, 'voice_index.json')


def test_voice_download_and_serve():
    """① 本地 wav 落地缓存 → voice_id；/api/voice/{id} 返回可播放音频。"""
    with WorkspaceTmp('t') as tmp:
        _isolate_voice_dirs(tmp)
        src = os.path.join(tmp, 'in.wav')
        with open(src, 'wb') as f:
            f.write(wav_bytes(0.4))
        vid = panel._download_voice_to_cache(src, msg_id='M_VOICE_1', seq=1, duration=0)
        check(bool(vid), '语音下载落地返回 voice_id')
        with panel._voice_index_lock:
            meta = dict(panel._voice_index.get(vid) or {})
        check(meta.get('file') and os.path.isfile(meta['file']), f'缓存文件存在: {meta.get("file")}')
        check(str(meta.get('ext')) == 'wav', f'扩展名为可播放 wav: {meta.get("ext")!r}')
        check(int(meta.get('duration') or 0) > 0, f'时长探测: {meta.get("duration")}')

        # 同名 source 再次调用 → 复用同一 voice_id（不重复下载）
        check(panel._download_voice_to_cache(src, msg_id='M_VOICE_1', seq=1) == vid,
              '同一来源复用 voice_id（不重复下载）')

        # /api/voice/{id} 真实 HTTP 断言
        srv = panel.ThreadingHTTPServer(('127.0.0.1', 0), panel.Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        sid = 'sid_voice_regression'
        panel._sessions.add(sid)
        try:
            import urllib.request
            url = f'http://127.0.0.1:{port}/api/voice/{vid}?sid={sid}'
            with urllib.request.urlopen(url, timeout=10) as resp:
                body = resp.read()
                ctype = resp.headers.get('Content-Type') or ''
            check(resp.status == 200 and len(body) > 0, '/api/voice/{id} 返回音频内容')
            check('audio/' in ctype, f'Content-Type 是音频: {ctype}')
            check(body[:4] == b'RIFF', '返回内容确实是 wav（RIFF 头）')

            # 不存在的 voice_id → 404，前端据此显示"语音不可用"
            try:
                urllib.request.urlopen(f'http://127.0.0.1:{port}/api/voice/NOPE_MISSING?sid={sid}', timeout=10)
                check(False, '不存在的语音应返回 404')
            except Exception as e:
                check('404' in str(e) or 'Not Found' in str(e), f'不存在的语音返回 404: {e}')
        finally:
            panel._sessions.discard(sid)
            srv.shutdown()
            srv.server_close()


def test_bot_voice_survives_temp_cleanup():
    """④ 机器人自己的语音：发送后临时文件被删，仍可从缓存回放。"""
    with WorkspaceTmp('t') as tmp:
        _isolate_voice_dirs(tmp)
        tmp_voice = os.path.join(tmp, 'bv_tmp.wav')
        with open(tmp_voice, 'wb') as f:
            f.write(wav_bytes(0.3))
        vid = panel._voice_id_for_source(f'file:///{tmp_voice}', msg_id='M_BOT_1', seq=1)
        staged = panel._stage_local_voice(f'file:///{tmp_voice}', vid)
        check(bool(staged) and os.path.isfile(staged), f'机器人语音已同步暂存: {staged}')
        # 模拟发送成功后主程序 finally 删除临时文件
        os.remove(tmp_voice)
        check(not os.path.exists(tmp_voice), '临时语音文件已被清理（模拟 finally）')
        got = panel._download_voice_to_cache(staged, msg_id='M_BOT_1', seq=1)
        check(bool(got), '临时文件被删后仍能从暂存缓存语音')
        with panel._voice_index_lock:
            meta = dict(panel._voice_index.get(got) or {})
        check(meta.get('file') and os.path.isfile(meta['file']), '机器人语音缓存文件存在（可回放）')


def test_restart_restores_history_voice():
    """⑤ 重启后 voice_index.json 恢复，历史语音仍可播放；文件被删显示不可用。"""
    with WorkspaceTmp('t') as tmp:
        _isolate_voice_dirs(tmp)
        # 用固定 voice_id 模拟"上次运行"已缓存过
        os.makedirs(panel.VOICE_DIR, exist_ok=True)
        fpath = os.path.join(panel.VOICE_DIR, 'fixedvid0001.wav')
        with open(fpath, 'wb') as f:
            f.write(wav_bytes(0.2))
        with open(panel.VOICE_INDEX_FILE, 'w', encoding='utf-8') as f:
            json.dump({'fixedvid0001': {'file': fpath, 'ext': 'wav', 'duration': 1, 'asr': '测试'}}, f)
        panel._voice_index.clear()
        loaded = panel._load_voice_index()
        check(loaded == 1, f'重启恢复语音索引条数: {loaded}')
        with panel._voice_index_lock:
            meta = dict(panel._voice_index.get('fixedvid0001') or {})
        check(meta.get('file') == fpath and os.path.isfile(fpath), '恢复后的语音文件可访问（重启后可播放）')

        # 文件不存在 → 索引丢弃（前端显示"语音不可用"，不裂图）
        with open(panel.VOICE_INDEX_FILE, 'w', encoding='utf-8') as f:
            json.dump({'gone0001': {'file': os.path.join(tmp, 'not_here.wav'), 'ext': 'wav'}}, f)
        panel._voice_index.clear()
        loaded2 = panel._load_voice_index()
        check(loaded2 == 0, f'文件已删除的语音不恢复（视为不可用）: {loaded2}')
        check('gone0001' not in panel._voice_index, '缺失文件不进入索引')


def test_at_parsing():
    """⑧/⑨ @ 解析：只 @、@+文字、多种标签形态、msg_elements。"""
    oid = 'ROBOT1.0_AT_ONLY_MEMBER_OPENID_0123456789=='
    oid2 = 'ROBOT1.0_SECOND_MEMBER_OPENID_ABCDEFGHIJ=='

    # ① 别人发"只 @ 机器人/某人"（正文只有 <@openid>）
    m = panel._extract_at_mentions({'message': f'<@{oid}>', 'raw_message': f'<@{oid}>'})
    check(len(m) == 1 and m[0]['member_openid'] == oid, '只 @ 某人也能提取出被 @ 用户')

    # ② @ + 文字
    m2 = panel._extract_at_mentions({'message': f'<@{oid}> 你好'})
    check(len(m2) == 1 and m2[0]['member_openid'] == oid, '@+文字 提取被 @ 用户')

    # ③ 新 <qqbot-at-user> 标签
    m3 = panel._extract_at_mentions({'message': f'<qqbot-at-user id="{oid}" /> hi'})
    check(m3 and m3[0]['member_openid'] == oid, '<qqbot-at-user> 标签提取')

    # ④ [CQ:at,qq=...] 形态
    m4 = panel._extract_at_mentions({'message': f'[CQ:at,qq={oid}] hi'})
    check(m4 and m4[0]['member_openid'] == oid, '[CQ:at] 形态提取')

    # ⑤ 官方 mentions[] / 顶层 d.mentions
    m5 = panel._extract_at_mentions({'message': 'hi', '_official_mentions': [{'member_openid': oid, 'nickname': '小红'}]})
    check(m5 and m5[0]['member_openid'] == oid and m5[0]['nickname'] == '小红', 'mentions[] 提取并保留昵称')

    # ⑥ msg_elements 里的 element_type=at（别人只 @ 的另一种到达形态）
    m6 = panel._extract_at_mentions({'message': '', '_msg_elements': [
        {'group_msg_elements': [{'element_type': 'at', 'element_content': {'member_openid': oid}}]}]})
    check(m6 and m6[0]['member_openid'] == oid, 'msg_elements 里的 @ 也被提取')

    # ⑦ 多个 @ 去重
    m7 = panel._extract_at_mentions({'message': f'<@{oid}> <@{oid}> <@{oid2}>'})
    check([x['member_openid'] for x in m7] == [oid, oid2], f'多个 @ 去重且顺序稳定: {[x["member_openid"] for x in m7]}')

    # ⑧ 普通文本不应被当成 @
    m8 = panel._extract_at_mentions({'message': '普通文本 hello@example'})
    check(m8 == [], '普通文本不误判为 @')

    # ⑨ 只 @ 的消息进缓存后正文不能空白
    panel._msgs.clear()
    panel._store_message({
        'post_type': 'message', 'message_type': 'group', 'group_id': 'G_AT',
        'group_openid': 'GOID_AT', 'user_id': 'U1', 'message': f'<@{oid}>', 'raw_message': f'<@{oid}>',
        'sender': {'nickname': '路人'},
        '_official_user_openid': oid, '_official_mentions': [{'member_openid': oid, 'nickname': '小红'}],
    })
    time.sleep(0.3)
    with panel._lock:
        ent = dict(panel._msgs[-1]) if panel._msgs else {}
    check(ent.get('mentions') and ent['mentions'][0]['member_openid'] == oid, '缓存记录里保留 mentioned 用户')
    check(oid in (ent.get('mentioned_openids') or []), 'mentioned_openids 含被 @ 用户')
    check(bool(str(ent.get('text') or '').strip()), f'只 @ 的消息正文不空白: {ent.get("text")!r}')


def test_merged_forward_parse():
    """⑦ 合并转发 [群聊的聊天记录] === 消息 N === 结构化解析。"""
    raw = (
        '[群聊的聊天记录]\n'
        '=== 消息 1 ===\n'
        '[消息内容] 大家好 <@\n'
        '[发送者] 小明\n'
        '[附件1] 类型:图片 文件名:a.jpg 尺寸:800x600 大小:120KB URL:https://example.com/a.jpg\n'
        '=== 消息 2 ===\n'
        '[消息内容] 看图\n'
        '[发送者] 小红\n'
        '[附件1] 类型:文件 文件名:r.pdf 大小:2MB URL:https://example.com/r.pdf\n'
    ).replace('<@\n', '<@ROBOT1.0_SOMEONE==>\n')
    fw = panel._parse_merged_forward(raw)
    check(len(fw) == 2, f'拆出 2 条消息: {len(fw)}')
    check(fw[0]['sender'] == '小明', f'发送者解析: {fw[0]["sender"]}')
    check(len(fw[0]['attachments']) == 1 and fw[0]['attachments'][0]['type'] == '图片',
          '附件类型解析为图片')
    check(fw[0]['attachments'][0]['url'].startswith('https://'), '附件 URL 解析')
    check(fw[0]['attachments'][0].get('dims') == '800x600', f'尺寸解析: {fw[0]["attachments"][0].get("dims")}')
    check('[CQ:at,qq=ROBOT1.0_SOMEONE==]' in fw[0]['text'] and '[发送者]' not in fw[0]['text'],
          f'@ 统一成 [CQ:at] 标记、文本不含原始 [发送者] 标签: {fw[0]["text"]!r}')
    check(fw[1]['attachments'][0]['file'] == 'r.pdf', '文件名解析')

    # 非合并转发文本不误判
    check(panel._parse_merged_forward('普通消息 hello') == [], '普通文本不误判为合并转发')

    # 合并转发消息进缓存 → type=forward + forwards 结构化（不再 raw text 直显）
    panel._msgs.clear()
    panel._store_message({
        'post_type': 'message', 'message_type': 'group', 'group_id': 'G_FWD', 'group_openid': 'GOID_FWD',
        'user_id': 'U9', 'message': raw, 'raw_message': raw, 'sender': {'nickname': '转发者'},
        '_official_user_openid': 'OID_FWD',
    })
    time.sleep(0.3)
    with panel._lock:
        ent = dict(panel._msgs[-1]) if panel._msgs else {}
    check(ent.get('type') == 'forward', f'合并转发消息 type=forward: {ent.get("type")}')
    check(len(ent.get('forwards') or []) == 2, '缓存里 forwards 已结构化')
    check(ent['forwards'][0]['sender'] == '小明', '缓存 forwards 发送者正确')
    check('=== 消息' not in str(ent.get('text') or ''), f'正文不再是原始标签串: {ent.get("text")!r}')


def test_text_image_file_unaffected():
    """⑥ 不影响图片/文件/文本消息。"""
    panel._msgs.clear()
    # 文本
    panel._store_message({'post_type': 'message', 'message_type': 'group', 'group_id': 'G_MIX',
                          'group_openid': 'GOID_MIX', 'user_id': 'U1', 'message': '普通文本',
                          'raw_message': '普通文本', 'sender': {'nickname': 'A'}})
    # 图片（本地路径）
    panel._store_message({'post_type': 'message', 'message_type': 'group', 'group_id': 'G_MIX',
                          'group_openid': 'GOID_MIX', 'user_id': 'U1', 'message': '[CQ:image,file=x.jpg]',
                          'raw_message': '[CQ:image,file=x.jpg]', 'sender': {'nickname': 'A'},
                          '_attachment_image_urls': ['C:/tmp/x.jpg'],
                          '_local_image_paths': ['C:/tmp/x.jpg']})
    # 文件
    panel._store_message({'post_type': 'message', 'message_type': 'group', 'group_id': 'G_MIX',
                          'group_openid': 'GOID_MIX', 'user_id': 'U1', 'message': '看文件',
                          'raw_message': '看文件', 'sender': {'nickname': 'A'},
                          '_attachments': [{'content_type': 'file', 'filename': 'doc.pdf', 'file_size': 2048,
                                           'url': 'https://example.com/doc.pdf'}]})
    time.sleep(0.4)
    with panel._lock:
        got = [dict(x) for x in panel._msgs if str(x.get('group_openid')) == 'GOID_MIX']
    kinds = [g.get('type') for g in got]
    check('text' in kinds, f'文本消息仍在且类型 text: {kinds}')
    # 图片消息：images 必须仍然填充（与 HEAD 行为一致；type 保持 text 是既有行为，不属本次改动）
    check(any(g.get('images') for g in got) and any(g.get('local_paths') for g in got),
          '图片消息仍渲染 images/local_paths（未退化）')
    check(any(g.get('type') == 'file' and g.get('files') for g in got), '文件消息仍渲染 files（未退化）')
    for g in got:
        if g.get('type') != 'voice':
            check(not g.get('voices'), f'非语音消息不带 voices: type={g.get("type")}')

    # 文本里 [CQ:at] 不能被当媒体清掉（@ 必须保留）
    panel._msgs.clear()
    panel._store_message({'post_type': 'message', 'message_type': 'group', 'group_id': 'G_AT2',
                          'group_openid': 'GOID_AT2', 'user_id': 'U2',
                          'message': '[CQ:at,qq=MEMBER_X] 你好', 'raw_message': '[CQ:at,qq=MEMBER_X] 你好',
                          'sender': {'nickname': 'B'}})
    time.sleep(0.3)
    with panel._lock:
        t = dict(panel._msgs[-1]) if panel._msgs else {}
    check('[CQ:at,qq=MEMBER_X]' in str(t.get('text') or ''), f'@ 标记在正文中保留: {t.get("text")!r}')
    check('MEMBER_X' in (t.get('mentioned_openids') or []), '@ 用户进入 mentioned_openids')


def test_frontend_rendering():
    """③ 前端存在 <audio controls> 渲染与"语音不可用"兜底，且不裂图。"""
    import ast
    src = (ROOT / 'web_panel.py').read_text(encoding='utf-8')
    tree = ast.parse(src)
    html = None
    for n in tree.body:
        if isinstance(n, ast.Assign):
            for tg in n.targets:
                if isinstance(tg, ast.Name) and tg.id == 'INDEX_HTML':
                    html = ast.literal_eval(n.value)
    check(html is not None, 'INDEX_HTML 可解析')
    check('<audio controls' in html, '前端渲染 <audio controls>（支持播放/暂停）')
    check('function voiceHtml(' in html, 'voiceHtml 渲染函数存在')
    check('/api/voice/' in html, '前端引用 /api/voice/ 接口')
    check('语音不可用' in html, '无法转码/缺失时显示"语音不可用"占位')
    check('voice-bad' in html and 'voice-item audio' in html, '语音占位与音频样式已定义')
    # 消息/转发/引用三处都要走 voiceHtml
    check('voiceHtml(a,{compact:true})' in html, '合并转发里的语音也走 voiceHtml')
    check(html.count('voiceHtml(') >= 4, f'voiceHtml 至少 4 处调用: {html.count("voiceHtml(")}')


def test_voice_patch_backfill():
    """消息先进缓存（立即可见）→ 后台缓存语音完成 → 就地回填 voice_id，前端轮询即可播放。"""
    with WorkspaceTmp('patch') as tmp:
        _isolate_voice_dirs(tmp)
        panel._msgs.clear()
        panel._voice_url_cache.clear()
        src = os.path.join(tmp, 'pg.wav')
        with open(src, 'wb') as f:
            f.write(wav_bytes(0.3))
        panel._store_message({
            'post_type': 'message', 'message_type': 'group', 'group_id': 'G_PATCH',
            'group_openid': 'GOID_PATCH', 'user_id': 'U7', 'message': '',
            'raw_message': '', 'sender': {'nickname': 'C'},
            '_official_user_openid': 'OID_PATCH', '_official_msg_id': 'M_PATCH_1',
            'attachments': [{'content_type': 'voice/amr', 'voice_wav_url': src}],
        })
        time.sleep(0.3)
        with panel._lock:
            ent = dict(panel._msgs[-1]) if panel._msgs else {}
        check(ent.get('type') == 'voice', f'语音消息 type=voice: {ent.get("type")}')
        check(bool(ent.get('voices')), '语音消息带 voices 列表')
        # 直接调用回填（等价后台 worker 完成后做的事）
        vid = panel._download_voice_to_cache(src, msg_id='M_PATCH_1', seq=1)
        check(bool(vid), '后台缓存语音成功')
        panel._patch_message_voice('M_PATCH_1', 'GOID_PATCH', src, vid)
        with panel._lock:
            ent2 = dict(panel._msgs[-1]) if panel._msgs else {}
        v0 = (ent2.get('voices') or [{}])[0]
        check(str(v0.get('voice_id')) == vid, f'消息 voice_id 已回填: {v0.get("voice_id")}')
        check(str(v0.get('ext')) in ('wav', 'mp3', 'ogg', 'm4a', 'aac', 'opus', 'flac'),
              f'回填的 ext 是浏览器可播放类型: {v0.get("ext")!r}')


def test_merged_forward_via_onebot_dict():
    """官方把聊天记录以 msg_elements 拍平/或 raw 文本到达时，缓存都必须结构化。"""
    raw = ('[群聊的聊天记录]\n=== 消息 1 ===\n[消息内容] 图\n[发送者] 甲\n'
           '[附件1] 类型:图片 文件名:i.jpg 尺寸:1x1 URL:https://example.com/i.jpg\n')
    panel._msgs.clear()
    panel._store_message({
        'post_type': 'message', 'message_type': 'group', 'group_id': 'G_FWD2', 'group_openid': 'GOID_FWD2',
        'user_id': 'U10', 'message': raw, 'raw_message': raw, 'sender': {'nickname': '转发者2'},
        '_official_user_openid': 'OID_FWD2', '_message_type': 103,
    })
    time.sleep(0.3)
    with panel._lock:
        ent = dict(panel._msgs[-1]) if panel._msgs else {}
    check(ent.get('type') == 'forward', f'103 合并转发 type=forward: {ent.get("type")}')
    check(len(ent.get('forwards') or []) == 1, 'from raw 文本仍结构化出 forwards')
    a = (ent['forwards'][0].get('attachments') or [{}])[0]
    check(a.get('type') == '图片' and a.get('url', '').startswith('https://'),
          f'图片附件结构化（前端可渲染缩略图）: {a}')


def test_history_log_voice_replay():
    """⑤ 重启后从 group_messages.log 恢复的语音消息，能反查缓存 voice_id 继续回放。"""
    with WorkspaceTmp('hist') as tmp:
        _isolate_voice_dirs(tmp)
        panel._msgs.clear()
        # 1) 本次运行先缓存一段语音（写入 voice_index.json）
        src = os.path.join(tmp, 'hv.wav')
        with open(src, 'wb') as f:
            f.write(wav_bytes(0.3))
        vid = panel._download_voice_to_cache(src, msg_id='M_HIST_1', seq=1)
        check(bool(vid), '历史语音已缓存')
        # 2) 模拟一条历史日志行（[语音] <原始URL/路径>），正文是日志格式
        line = ('2026-01-01 00:00:00 | 群=G_HIST | 群openid=GOID_HIST | 发送者=某人(123) '
                f'| 成员openid=OID_HIST | 消息id=M_HIST_1 | 头像= | 内容=[语音] {src}\n')
        # 只临时追加到真实日志，测试结束必须还原（绝不污染生产历史）
        _log_path = ROOT / 'data' / 'logs' / 'group_messages.log'
        _orig_log = _log_path.read_text(encoding='utf-8') if _log_path.exists() else None
        with open(_log_path, 'a', encoding='utf-8') as f:
            f.write(line)
        # 3) 模拟重启：清空内存索引后从磁盘恢复，并解析日志
        panel._voice_index.clear()
        panel._voice_url_cache.clear()
        panel._load_voice_index()
        ent = panel._parse_log_line(line.strip())
        check(bool(ent), '历史日志行可解析')
        check(ent.get('type') == 'voice', f'历史语音日志识别为 voice: {ent.get("type")}')
        panel._resolve_entry_voices(ent)
        v0 = (ent.get('voices') or [{}])[0]
        check(str(v0.get('voice_id')) == vid, f'重启后反查到缓存 voice_id: {v0.get("voice_id")}')
        check(str(v0.get('ext')) == 'wav', f'重启后 ext 可播放: {v0.get("ext")!r}')

        # 4) 缓存的语音文件被删 → 不反查 voice_id（前端显示"语音不可用"，不裂图）
        with open(panel.VOICE_INDEX_FILE, 'w', encoding='utf-8') as f:
            json.dump({}, f)
        panel._voice_index.clear()
        os.remove(src)
        ent2 = panel._parse_log_line(line.strip())
        panel._resolve_entry_voices(ent2)
        v1 = (ent2.get('voices') or [{}])[0]
        check(not v1.get('voice_id'), '缓存文件不存在时不给 voice_id（走"语音不可用"占位）')
        # 还原生产日志（测试绝不留下写入痕迹）
        try:
            if _orig_log is None:
                _log_path.unlink(missing_ok=True)
            else:
                _log_path.write_text(_orig_log, encoding='utf-8')
        except Exception as _e:
            print(f'WARN 还原 group_messages.log 失败: {_e}')


def main():
    test_voice_download_and_serve()
    test_bot_voice_survives_temp_cleanup()
    test_restart_restores_history_voice()
    test_history_log_voice_replay()
    test_voice_patch_backfill()
    test_at_parsing()
    test_merged_forward_parse()
    test_merged_forward_via_onebot_dict()
    test_text_image_file_unaffected()
    test_frontend_rendering()
    if FAILS:
        print(f'\n{len(FAILS)} CHECK(S) FAILED:')
        for f in FAILS:
            print('  - ' + f)
        raise SystemExit(1)
    print('\nVOICE + FORWARD + AT CONSOLE CHECKS PASSED')


if __name__ == '__main__':
    main()

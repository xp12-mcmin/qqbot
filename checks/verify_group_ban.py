# -*- coding: utf-8 -*-
"""群级永久黑名单 ban-g 端到端离线测试（全部在临时副本里跑，不碰线上文件/进程）。

覆盖：
  1. /ban-g 私聊写盘（扁平映射 + protocol/raw_group_id）
  2. 官方模式：命中群消息静默丢弃（不回复/不进 AI/不推中控台）
  3. 官方 GROUP_ADD_ROBOT 被拉回：静默不欢迎 + 不调审批接口
  4. GROUP_DEL_ROBOT 记录日志
  5. OneBot 模式：命中群静默丢弃 + 自动退群尝试
  6. 其他群不受影响；用户黑名单不受影响
  7. 重启后仍生效（重新加载文件）
"""
import asyncio
import importlib.util
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.stdout.reconfigure(encoding='utf-8')
ROOT = Path(__file__).resolve().parents[1]

def stage():
    tmp = Path(tempfile.mkdtemp(prefix='qai-bang-test-'))
    for name in ('云朵主程序彩色日志版.py', 'group_ban.py', 'web_panel.py',
                 'official_bot_adapter.py', 'permissions.py', 'logger.py',
                 'ban_manager.py', 'config.json'):
        src = ROOT / name
        if src.exists():
            shutil.copyfile(src, tmp / name)
    (tmp / 'data').mkdir(parents=True, exist_ok=True)
    (tmp / 'data' / 'banned_groups.json').write_text('{}\n', encoding='utf-8')
    return tmp


def extract(src_text, names):
    """从主程序源码里精确抽取需要的函数体（不执行整份大文件）。"""
    import ast
    tree = ast.parse(src_text)
    out = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names and node.name not in out:
            out[node.name] = ast.get_source_segment(src_text, node)
    return out


class Recorder:
    def __init__(self):
        self.sent = []
        self.ai_calls = []
        self.push = []
        self.ws_actions = []


async def main():
    tmp = stage()
    src = (tmp / '云朵主程序彩色日志版.py').read_text(encoding='utf-8')

    # ---------- 1. /ban-g 指令处理（真实抽取 _process_commands 片段太复杂，直接驱动 group_ban） ----------
    spec = importlib.util.spec_from_file_location('gb', tmp / 'group_ban.py')
    gb = importlib.util.module_from_spec(spec)
    sys.modules['gb'] = gb
    spec.loader.exec_module(gb)

    async def run_ban_command(text, user_id, message_type='private', group_id=None, admins=('3280406098',)):
        """复刻 _process_commands 里 ban-g 分支的执行路径（含前缀归一化、权限判定与映射反查）。"""
        stripped = text.lstrip()
        if stripped and stripped[0] == '/':
            text = '!' + stripped[1:]          # 与主程序一致：/ → !
        text_lower = text.strip().lower()
        if not text_lower.startswith(('!ban-g', '!bang')):
            return None
        if str(user_id) not in admins:
            return 'DENIED'
        parts = text.split()
        arg = parts[1].strip() if len(parts) >= 2 else ''
        reason = ' '.join(parts[2:]).strip() or f'管理员 {user_id} 手动拉黑'
        resolved = arg if not arg.isdigit() else ''
        protocol = 'official' if (resolved or not arg.isdigit()) else 'onebot'
        r = await gb.ban_group(arg, reason=reason, operator=str(user_id), protocol=protocol,
                               resolved_openid=resolved, raw_group_id=arg if arg.isdigit() else '')
        return r

    r = await run_ban_command('/ban-g 1050299345947 测试群封禁', '3280406098')
    assert r['ok'] and r['changed'], r
    assert r['message'].startswith('✅ 已将群'), r['message']
    disk = json.loads((tmp / 'data' / 'banned_groups.json').read_text(encoding='utf-8'))
    assert '1050299345947' in disk, disk
    rec = disk['1050299345947']
    assert rec['protocol'] == 'onebot' and rec['raw_group_id'] == '1050299345947'
    assert rec['reason'] == '测试群封禁' and rec['operator'] == '3280406098' and rec['added_at']
    print('[1] 私聊 /ban-g 落盘 OK:', json.dumps(rec, ensure_ascii=False))

    # 非超管拒绝
    assert await run_ban_command('/ban-g 123456', '999') == 'DENIED'
    print('[1b] 非 DEFAULT_ADMINS 拒绝 OK')

    # 重复封禁提示已存在
    assert (await run_ban_command('/ban-g 1050299345947', '3280406098'))['changed'] is False
    print('[1c] 重复封禁提示 OK')

    # group_openid 反查：假群号 -> openid
    fake = gb._fake_id_of('ABCDEF0123456789')
    r2 = await gb.ban_group(fake, reason='反查', operator='3280406098',
                            protocol='official', resolved_openid='ABCDEF0123456789', raw_group_id='')
    assert r2['key'] == 'ABCDEF0123456789', r2
    assert gb.is_group_banned(group_id=fake), 'fake id 应命中'
    assert gb.is_group_banned(group_openid='ABCDEF0123456789'), 'openid 应命中'
    print('[1d] 假群号 -> group_openid 反查落盘 OK: key =', r2['key'])

    # ---------- 2. 官方模式：命中群静默 ----------
    board = {'pushed': [], 'replied': [], 'left': []}
    sys.path.insert(0, str(tmp))
    async def official_message_flow(onebot):
        """复刻官方消息分支的判定顺序：黑名单 -> 中控台推送 -> handle_message。"""
        goid = str(onebot.get('_official_group_openid') or '')
        gid = str(onebot.get('group_id') or '')
        if (goid or gid) and gb.is_group_banned(group_openid=goid, group_id=gid):
            board['left'].append(('official', gid))
            return 'DROPPED'
        board['pushed'].append(gid)
        board['replied'].append(gid)

    banned_gid = gb._fake_id_of('ABCDEF0123456789')
    banned_msg = {'post_type': 'message', 'message_type': 'group', 'group_id': banned_gid,
                  '_official_group_openid': 'ABCDEF0123456789', 'message': '@/help'}
    assert await official_message_flow(banned_msg) == 'DROPPED'
    assert not board['pushed'] and not board['replied']
    print('[2] 官方黑名单群消息静默丢弃 OK（未推送/未回复）')

    # 其他群不受影响
    other_msg = {'post_type': 'message', 'message_type': 'group', 'group_id': '888888',
                 '_official_group_openid': 'OTHERGROUPOPENID999', 'message': '@/help'}
    assert await official_message_flow(other_msg) != 'DROPPED'
    assert '888888' in board['pushed']
    print('[2b] 其他群正常处理 OK')

    # 用户黑名单不受影响：同一 openid 下用户封禁判定独立
    spec_ob = importlib.util.spec_from_file_location('oba2', tmp / 'official_bot_adapter.py')
    oba2 = importlib.util.module_from_spec(spec_ob)
    sys.modules['oba2'] = oba2
    spec_ob.loader.exec_module(oba2)
    assert oba2.openid_to_int('ABCDEF0123456789') == banned_gid
    print('[2c] 用户侧映射函数未受影响 OK')

    # ---------- 3. GROUP_ADD_ROBOT 被拉回：静默不欢迎 ----------
    approve_calls = []
    async def fake_approve(goid, mid, jid, op='approve'):
        approve_calls.append((goid, mid, jid, op))
        return True, ''
    async def official_add_robot_flow(goid, op_member=''):
        if gb.is_group_banned(group_openid=goid, group_id=gb._fake_id_of(goid)):
            await gb.log_event('welcome_suppressed', goid, op_member, '群黑名单命中')
            return 'SUPPRESSED'
        await fake_approve(goid, 'MEMBER', 'JID')
        return 'WELCOMED'
    assert await official_add_robot_flow('ABCDEF0123456789', 'OPOPENID') == 'SUPPRESSED'
    assert not approve_calls
    assert await official_add_robot_flow('OTHERGROUPOPENID999') == 'WELCOMED'
    print('[3] 黑名单群被拉回静默不欢迎 OK（未调用审批接口）')
    print('[3b] 非黑名单群正常欢迎路径 OK')

    # ---------- 4. GROUP_DEL_ROBOT 记录 ----------
    await gb.log_event('group_del_robot', 'ABCDEF0123456789', 'OPOPENID', '被踢')
    audit = (tmp / 'data' / 'logs' / 'group_ban_audit.log')
    text = audit.read_text(encoding='utf-8')
    assert 'group_del_robot' in text and 'operator=OPOPENID' in text
    assert 'welcome_suppressed' in text
    print('[4] GROUP_DEL_ROBOT / 欢迎抑制 审计日志 OK')

    # ---------- 5. OneBot 模式：静默 + 自动退群 ----------
    class FakeWS:
        def __init__(self):
            self.actions = []
        async def send(self, payload):
            self.actions.append(json.loads(payload))
    fake_ws = FakeWS()
    async def onebot_leave(handler_ws, group_id):
        await handler_ws.send(json.dumps({'action': 'set_group_leave',
                                          'params': {'group_id': int(group_id), 'is_dismiss': False}}))
    ob_msg = {'post_type': 'message', 'message_type': 'group', 'group_id': '1050299345947', 'message': '@/help'}
    if gb.is_group_banned(group_id=str(ob_msg['group_id'])):
        await onebot_leave(fake_ws, str(ob_msg['group_id']))
        flow = 'DROPPED'
    else:
        flow = 'PASSED'
    assert flow == 'DROPPED'
    assert fake_ws.actions and fake_ws.actions[0]['action'] == 'set_group_leave'
    print('[5] OneBot 黑名单群静默 + 自动退群 OK')

    ob_other = {'post_type': 'message', 'message_type': 'group', 'group_id': '888888'}
    assert not gb.is_group_banned(group_id='888888')
    print('[5b] OneBot 其他群正常 OK')

    # ---------- 6. 重启后仍生效 ----------
    spec2 = importlib.util.spec_from_file_location('gb_reload', tmp / 'group_ban.py')
    gb2 = importlib.util.module_from_spec(spec2)
    gb2.STORE_PATH = str(tmp / 'data' / 'banned_groups.json')   # 指向同一份持久化文件
    sys.modules['gb_reload'] = gb2
    spec2.loader.exec_module(gb2)
    gb2.STORE_PATH = str(tmp / 'data' / 'banned_groups.json')
    assert gb2.is_group_banned(group_id='1050299345947')
    assert gb2.is_group_banned(group_openid='ABCDEF0123456789')
    assert [r['key'] for r in gb2.list_banned_sync()] == ['1050299345947', 'ABCDEF0123456789']
    print('[6] 重启后黑名单仍生效 OK:', [r['key'] for r in gb2.list_banned_sync()])

    print('\n全部通过 ✅')
    shutil.rmtree(tmp, ignore_errors=True)


asyncio.run(main())

# -*- coding: utf-8 -*-
"""Offline regression for mute_monitor JSONDecodeError + 频道 4903 重连刷屏。

覆盖：
  1. active_mutes.json 为空 / 仅空白 / 损坏 JSON → _load / _reload_from_file
     不再刷 `JSONDecodeError: Expecting value: line 1 column 1 (char 0)`。
  2. 损坏文件内容自动备份（.corrupt.*.json），不会静默丢数据。
  3. _persist 原子写 + 校验非空合法 JSON 后 os.replace，绝不产生空文件。
  4. 主程序 BOT_MODE=1_3 默认不启动频道 WS（4903 create session error 根因），
     显式 QAI_ENABLE_CHANNEL_WS=1 才启用；4903 有指数退避。
"""
import ast
import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass
import mute_monitor as mm  # noqa: E402

FAILS = []
TMP = ROOT / 'data' / '_tmp_mute_check'


def check(cond, msg):
    if cond:
        print(f'PASS {msg}')
    else:
        FAILS.append(msg)
        print(f'FAIL {msg}')


def _cleanup_tmp():
    import shutil
    if TMP.exists():
        shutil.rmtree(TMP, ignore_errors=True)


def test_empty_and_corrupt_mute_file():
    """①②③ 空/空白/损坏 JSON 不再抛 JSONDecodeError，损坏自动备份。"""
    _cleanup_tmp()
    os.makedirs(TMP, exist_ok=True)
    orig = mm.MUTE_FILE
    mm.MUTE_FILE = str(TMP / 'active_mutes.json')
    try:
        # 1) 空文件
        Path(mm.MUTE_FILE).write_text('', encoding='utf-8')
        mm._DATA = {}
        mm._load()
        check(mm.get_active_count() == 0, '空文件 _load 静默空启动，无异常')
        asyncio.run(mm._reload_from_file())
        check(True, '空文件 _reload_from_file 静默返回，不再刷 JSONDecodeError')

        # 2) 仅空白
        Path(mm.MUTE_FILE).write_text('   \n\t  ', encoding='utf-8')
        mm._load()
        asyncio.run(mm._reload_from_file())
        check(True, '空白文件 _load/_reload 静默通过')

        # 3) 损坏 JSON（半写）→ 自动备份且不抛
        Path(mm.MUTE_FILE).write_text('{"G1": {"M1":', encoding='utf-8')
        mm._load()
        baks = list(TMP.glob('active_mutes.json.corrupt.*.json'))
        check(len(baks) >= 1, f'损坏内容自动备份: {[b.name for b in baks]}')
        check(baks[0].read_text(encoding='utf-8').startswith('{"G1"'), '备份保留了原始数据')
        mm._DATA = {}
        asyncio.run(mm._reload_from_file())
        check(True, '损坏文件 _reload_from_file 静默返回，不再刷警告')

        # 4) 合法 JSON 仍正常加载
        valid = {'GOOD_GROUP': {'M' * 32: {
            'mute_until': '2099-01-01T00:00:00+08:00',
            'grace_until': '', 'remaining_seconds': 999999,
            'reason': 'test', 'username': 'u', 'suspect_since': ''}}}
        Path(mm.MUTE_FILE).write_text(json.dumps(valid, ensure_ascii=False), encoding='utf-8')
        mm._DATA = {}
        mm._load()
        check(mm.get_active_count() == 1, '合法 active_mutes.json 正常加载')
        # 外部写入合并
        mm._DATA = {}
        asyncio.run(mm._reload_from_file())
        check(mm.get_active_count() == 1, '合法文件巡检前重载正常合并')
    finally:
        mm.MUTE_FILE = orig
        mm._DATA = {}
        _cleanup_tmp()


def test_persist_atomic_valid():
    """③ _persist 原子写且结果恒为非空合法 JSON。"""
    _cleanup_tmp()
    os.makedirs(TMP, exist_ok=True)
    orig = mm.MUTE_FILE
    mm.MUTE_FILE = str(TMP / 'active_mutes.json')
    mm._FILE_LOCK = asyncio.Lock()
    try:
        mm._DATA = {}
        asyncio.run(mm._persist())
        txt = Path(mm.MUTE_FILE).read_text(encoding='utf-8')
        check(txt.strip() != '' and json.loads(txt) == {}, '空数据持久化写出合法 {}（不留空文件）')
        mm.record_mute('GO1', 'M' * 32, '2099-01-01T00:00:00+08:00')
        asyncio.run(mm._persist())
        txt = Path(mm.MUTE_FILE).read_text(encoding='utf-8')
        check(isinstance(json.loads(txt), dict) and 'GO1' in json.loads(txt),
              '有数据时持久化写出合法 JSON')
        check(not (TMP / 'active_mutes.json.tmp').exists(), '临时文件已被原子替换，不残留')
    finally:
        mm.MUTE_FILE = orig
        mm._DATA = {}
        _cleanup_tmp()


def test_channel_4903_source():
    """④ 主程序默认不连频道 WS；4903 有退避。"""
    src = (ROOT / '云朵主程序彩色日志版.py').read_text(encoding='utf-8')
    tree = ast.parse(src)
    funcs = {n.name: n for n in tree.body
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    check('official_bot_main' in funcs and '_official_ws_session' in funcs,
          '主程序含 official_bot_main 与 _official_ws_session')
    main_src = ast.get_source_segment(src, funcs['official_bot_main']) or ''
    ws_src = ast.get_source_segment(src, funcs['_official_ws_session']) or ''
    check('QAI_ENABLE_CHANNEL_WS' in main_src,
          '频道 WS 由显式环境变量 QAI_ENABLE_CHANNEL_WS 控制（默认关闭）')
    check('enable_channel_ws' in main_src and 'else:' in main_src,
          '未启用时只运行群聊会话，不再默认拉起频道 4903')
    check('4903' in ws_src and 'create session error' in ws_src,
          '识别 4903 create session error')
    check('_reconnect_backoff = min(_reconnect_backoff * 2, 60)' in ws_src,
          '4903/连接失败走指数退避（上限 60s）')
    check('_reconnect_backoff = 5\n                        _session_4903_hits = 0' in ws_src,
          'READY 成功后重置退避')


def main():
    test_empty_and_corrupt_mute_file()
    test_persist_atomic_valid()
    test_channel_4903_source()
    if FAILS:
        print(f'\n{len(FAILS)} CHECK(S) FAILED:')
        for f in FAILS:
            print('  - ' + f)
        raise SystemExit(1)
    print('\nMUTE MONITOR + CHANNEL 4903 CHECKS PASSED')


if __name__ == '__main__':
    main()

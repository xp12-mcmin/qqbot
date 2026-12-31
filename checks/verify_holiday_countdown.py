# -*- coding: utf-8 -*-
"""Offline regression for 签到/抽签「距离下一个法定节假日」倒计时不断线。

覆盖用户要求的 5 点：
  1. 2026-12-30 应显示"距离元旦还有 2 天"。
  2. 节日/倒计时数据来源本地字典 + 远程 API 容灾。
  3. 远程 API 失败时本地字典兜底（元旦/春节等固定节日）。
  4. 签到/抽签文本统一拼接：公历+星期+农历+距下一个法定节假日。
  5. 测 2026-12-30，确认显示元旦倒计时。

离线：用 AST 从主程序抽出本地节假日函数 + 春节表 + 拼装签到文本，单独跑，不联网。
"""
import ast
import asyncio
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = (ROOT / '云朵主程序彩色日志版.py').read_text(encoding='utf-8')
tree = ast.parse(SRC)

WANTED = {
    '_本地春节日期',
    '_本地查下一个法定节假日',
    '_取下一个法定节假日',
    '拼装签到文本',
    '_周名',
    '_农历月名',
    '_农历日名',
    'CHINESENEWYEAR',
    '_LOCAL_SOLAR_HOLIDAYS',
    '_LOCAL_LUNAR_OFFSET_HOLIDAYS',
    '_LOCAL_HOLIDAY_ORDER',
    'NATIONAL_MEMORIAL_DAYS',
    'MEMORIAL_DAY_NOTES',
    # 拼装签到文本 计算农历需要的本地算法
    'CHINESEYEARCODE',
    '_农历转文本',
    '本地计算农历',
}
funcs = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
assigned = set()
for n in tree.body:
    if isinstance(n, ast.Assign):
        for t in n.targets:
            if isinstance(t, ast.Name):
                assigned.add(t.id)

selected = []
for name in WANTED:
    if name in funcs:
        selected.append(funcs[name])
    elif name in assigned:
        # 找到对应赋值节点
        for n in tree.body:
            if isinstance(n, ast.Assign):
                for t in n.targets:
                    if isinstance(t, ast.Name) and t.id == name:
                        selected.append(n)
# 补上 拼装签到文本 里用到的 获取本地兜底时间（用真实 import 兜底见下）
body = list(selected)
mod = ast.Module(body=body, type_ignores=[])
code = compile(mod, 'holiday_extract', 'exec')

ns = {}
# 提供拼装签到文本 内引用的同步函数（避免依赖完整主程序 import 链）
import datetime as _dt

def _获取本地兜底时间():
    return _dt.datetime.now()
ns['datetime'] = _dt.datetime
ns['获取本地兜底时间'] = _获取本地兜底时间
ns['安全气囊拒绝话术'] = '你好，这个问题暂时无法回答，让我们换个话题聊聊吧。'
# cnlunar 不可用：拼装签到文本 里 try/except 会静默跳过，无需提供
# _异常详情 被 _本地查下一个法定节假日 的 print 用到 → 提供兜底
def _异常详情(e):
    return f'{type(e).__name__}: {e}'
ns['_异常详情'] = _异常详情
exec(code, ns)

_本地查 = ns['_本地查下一个法定节假日']
_取下一个 = ns['_取下一个法定节假日']
拼装 = ns['拼装签到文本']

FAILS = []

def check(cond, msg):
    if cond:
        print(f'PASS {msg}')
    else:
        FAILS.append(msg)
        print(f'FAIL {msg}')


def test_dec30_2026():
    """①⑤ 2026-12-30 → 距离元旦还有 2 天。"""
    out = _本地查(datetime(2026, 12, 30))
    check('元旦' in out and '2' in out, f'2026-12-30 本地兜底显示元旦倒计时: {out!r}')
    check(out == '元旦（还有2天）', f'精确文案 元旦（还有2天）: {out!r}')


def test_dec31_2026_today():
    """2026-12-31 → 距离 2027 元旦还有 1 天（元旦是"明天"不是"今天"）。"""
    out = _本地查(datetime(2026, 12, 31))
    check(out == '元旦（还有1天）', f'2026-12-31 元旦还有1天: {out!r}')
    # 元旦当天（2027-01-01）→ 就是今天
    out0 = _本地查(datetime(2027, 1, 1))
    check(out0 == '元旦（就是今天）', f'2027-01-01 元旦就是今天: {out0!r}')


def test_jan2_2027_next():
    """2027-01-02 → 下一个是 2027 年春节。"""
    out = _本地查(datetime(2027, 1, 2))
    check('春节' in out, f'2027-01-02 指向春节: {out!r}')
    # 2027 春节 2027-02-06 → 35 天（注意文案里无空格：还有35天）
    check('35天' in out.replace(' ', ''), f'春节倒计时天数正确: {out!r}')


def test_cross_year_national_day():
    """2026-09-01 → 下一个法定假期是 2026-10-01 国庆（约 30 天）。"""
    out = _本地查(datetime(2026, 9, 1))
    check('国庆节' in out, f'2026-09-01 指向国庆: {out!r}')


def test_sync_helper():
    """②③ 同步 _取下一个法定节假日 走本地兜底路径，不联网。"""
    out = _取下一个(datetime(2026, 12, 30))
    check(out == '元旦（还有2天）', f'同步兜底接口 2026-12-30: {out!r}')


def test_assembly_includes_countdown():
    """④ 签到文本拼接含公历+星期+农历+下一个节假日（日历为空时本地兜底）。"""
    out = 拼装('签到成功！', 0, datetime(2026, 12, 30), {})
    check('2026年12月30日' in out, f'含公历: {out!r}')
    check('星期三' in out, f'含星期: {out!r}')
    check('距离下一个法定节假日' in out and '元旦' in out, f'含下一个节假日倒计时: {out!r}')
    check('农历' in out, f'含农历（本地兜底）: {out!r}')


def test_assembly_uses_calendar_next():
    """④ 日历带 next_holiday（远程精确数据）时优先用远程。"""
    cal = {'next_holiday': '元旦（还有2天）'}
    out = 拼装('签到成功！', 0, datetime(2026, 12, 30), cal)
    check('距离下一个法定节假日元旦（还有2天）' in out, f'优先远程 next_holiday: {out!r}')


def test_fallback_when_both_empty():
    """③ 日历与本地都缺（极端）→ 仍不崩，只是不显示那一行。"""
    out = 拼装('签到成功！', 0, datetime(2026, 12, 30), {})
    check(isinstance(out, str) and out, '拼装始终返回字符串，不抛异常')


def test_e2e_query_holiday_info():
    """②③ 查询节假日信息：远程全挂（API 列表置空）时本地兜底仍给出倒计时 + 农历。"""
    import aiohttp as _aio
    import time as _time
    import datetime as _dtmod

    def _异常详情(e):
        return f'{type(e).__name__}: {e}'

    # 抽出 查询节假日信息 依赖的本地函数 + 数据表
    _funcs = {'_本地春节日期', '_本地查下一个法定节假日', '_取下一个法定节假日',
              '_查下一个法定节假日', '查询节假日信息', '_农历转文本', '本地计算农历'}
    _assigns = {'CHINESENEWYEAR', 'CHINESEYEARCODE', '_农历月名', '_农历日名', '_周名',
                '_LOCAL_SOLAR_HOLIDAYS', '_LOCAL_LUNAR_OFFSET_HOLIDAYS',
                '_LOCAL_HOLIDAY_ORDER', 'NATIONAL_MEMORIAL_DAYS', 'MEMORIAL_DAY_NOTES'}
    body = [n for n in tree.body
            if (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in _assigns
                                                   for t in n.targets))
            or (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in _funcs)]
    ns = {'datetime': _dtmod.datetime, 'asyncio': asyncio, 'time': _time,
          'aiohttp': _aio, 'holiday_cache': {}, '_异常详情': _异常详情,
          'HOLIDAY_API_LIST': [],
          '安全气囊拒绝话术': '你好，这个问题暂时无法回答，让我们换个话题聊聊吧。'}  # 置空 → 模拟远程全挂
    exec(compile(ast.Module(body=body, type_ignores=[]), 'holiday_e2e', 'exec'), ns)
    ns['获取可信当前时间'] = _dtmod.datetime

    async def _run():
        return await ns['查询节假日信息'](_dtmod.datetime(2026, 12, 30))

    r = asyncio.run(_run())
    check('元旦' in str(r.get('next_holiday') or ''), f'远程全挂时 next_holiday 本地兜底: {r.get("next_holiday")!r}')
    check(bool(r.get('lunar')), f'远程全挂时农历本地算法: {r.get("lunar")!r}')


def main():
    test_dec30_2026()
    test_dec31_2026_today()
    test_jan2_2027_next()
    test_cross_year_national_day()
    test_sync_helper()
    test_assembly_includes_countdown()
    test_assembly_uses_calendar_next()
    test_fallback_when_both_empty()
    test_e2e_query_holiday_info()
    if FAILS:
        print(f'\n{len(FAILS)} CHECK(S) FAILED:')
        for f in FAILS:
            print('  - ' + f)
        raise SystemExit(1)
    print('\nHOLIDAY COUNTDOWN CHECKS PASSED')


if __name__ == '__main__':
    main()

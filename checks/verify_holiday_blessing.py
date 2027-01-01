# -*- coding: utf-8 -*-
"""Offline regression for 签到节日祝福 (AG 实时生成 + 当天缓存 + 本地兜底 + 安全气囊 + 文本结构)."""
import ast
import asyncio
import io
import json
import os
import sys
import time
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from verify_bot_send_record import temp_dir

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import holiday_blessing as hb

SRC = (ROOT / '云朵主程序彩色日志版.py').read_text(encoding='utf-8')
tree = ast.parse(SRC)


def extract(names, extra_ns=None):
    funcs = {n.name: n for n in tree.body
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    body = []
    for name in names:
        if name in funcs:
            body.append(funcs[name])
        else:
            for n in tree.body:
                if isinstance(n, ast.Assign) and any(
                        isinstance(t, ast.Name) and t.id == name for t in n.targets):
                    body.append(n)
    ns = {
        'datetime': datetime, 'asyncio': asyncio, 'time': time,
        '_异常详情': lambda e: f'{type(e).__name__}: {e}',
        '获取本地兜底时间': lambda: datetime.now(),
        '安全气囊拒绝话术': '你好，这个问题暂时无法回答，让我们换个话题聊聊吧。',
        'HOLIDAY_API_LIST': [], 'holiday_cache': {},
        '获取可信当前时间': lambda: datetime(2027, 1, 1, 9, 0),
    }
    if extra_ns:
        ns.update(extra_ns)
    exec(compile(ast.Module(body=body, type_ignores=[]), 'festival_extract', 'exec'), ns)
    return ns


async def main():
    old_cache = hb.CACHE_FILE
    try:
        with temp_dir() as td:
            hb._MEM_CACHE.clear()
            hb.CACHE_FILE = os.path.join(td, 'holiday_blessing_cache.json')

            # 1. 当天缓存：同日只调一次 AG，全群复用
            calls = []

            async def fake_ag(festival, lunar=''):
                calls.append(festival)
                return '新年的第一缕阳光落下来啦，愿你把没来得及兑现的小愿望慢慢变成惊喜，云朵陪你轻轻启程～'

            with patch.object(hb, '_ag_generate', fake_ag):
                b1, s1 = await hb.get_blessing('2027-01-01', '元旦', md='01-01', lunar='冬月廿四')
                b2, s2 = await hb.get_blessing('2027-01-01', '元旦', md='01-01', lunar='冬月廿四')
            assert len(calls) == 1 and s1 == 'ag' and s2 == 'cache' and b1 == b2, (calls, s1, s2)
            print('PASS same-day blessing generated once (AG) and reused by all groups')

            # 2. AG 失败 / 超时 → 本地固定祝福
            hb.CACHE_FILE = os.path.join(td, 'fail1.json')
            hb._MEM_CACHE.clear()

            async def fail_ag(*a, **kw):
                raise RuntimeError('network down')

            with patch.object(hb, '_ag_generate', fail_ag):
                b, s = await hb.get_blessing('2027-01-02', '春节', md='01-02')
            assert s == 'local' and '新春' in b and len(b) >= 20, (s, b)
            print('PASS AG failure -> local fixed blessing')

            # 3. 安全气囊拦截 → 本地祝福（不输出拒绝话术）
            hb.CACHE_FILE = os.path.join(td, 'fail2.json')
            hb._MEM_CACHE.clear()

            async def bad_ag(*a, **kw):
                return '这是一句包含违禁词的坏祝福内容，测试安全气囊拦截是否生效呀'

            def safety(text):
                return hb.安全气囊拒绝话术 if '违禁词' in text else text

            hb.安全气囊拒绝话术 = '你好，这个问题暂时无法回答，让我们换个话题聊聊吧。'
            with patch.object(hb, '_ag_generate', bad_ag):
                b, s = await hb.get_blessing('2027-01-03', '元旦', md='01-01', safety_check=safety)
            assert s == 'local' and '拒绝话术' not in b and '无法回答' not in b, (s, b)
            print('PASS safety-airbag rejection -> local blessing, no refusal text')

            # 4. 庄重纪念日不烧 token
            hb.CACHE_FILE = os.path.join(td, 'solemn.json')
            hb._MEM_CACHE.clear()

            async def should_not_call(*a, **kw):
                raise AssertionError('should not call AG on solemn memorial day')

            with patch.object(hb, '_ag_generate', should_not_call):
                b, s = await hb.get_blessing('2027-12-13', '国家公祭日', md='12-13')
            assert s == 'local' and '铭记历史' in b, (s, b)
            print('PASS solemn memorial day -> local solemn blessing, zero AG token')

            # 5. 2027-01-01 端到端：查询节假日信息 + 祝福 + 拼装签到文本
            ns = extract({
                '_本地春节日期', '_本地查下一个法定节假日', '_取下一个法定节假日',
                '_查下一个法定节假日', '查询节假日信息', '_农历转文本', '本地计算农历',
                '拼装签到文本',
                'CHINESENEWYEAR', 'CHINESEYEARCODE', '_农历月名', '_农历日名', '_周名',
                '_LOCAL_SOLAR_HOLIDAYS', '_LOCAL_LUNAR_OFFSET_HOLIDAYS',
                '_LOCAL_HOLIDAY_ORDER', 'NATIONAL_MEMORIAL_DAYS', 'MEMORIAL_DAY_NOTES',
            })
            ns['获取可信当前时间'] = lambda: datetime(2027, 1, 1, 9, 0)
            day = datetime(2027, 1, 1, 9, 0)
            cal = await ns['查询节假日信息'](day)
            assert cal['today_festival'] == '元旦', cal
            hb.CACHE_FILE = os.path.join(td, 'e2e.json')
            hb._MEM_CACHE.clear()
            blessing, src = await hb.get_blessing('2027-01-01', cal['today_festival'],
                                                  md='01-01', lunar=cal.get('lunar', ''))
            out = ns['拼装签到文本']('签到成功！+1', 1, day, cal, 祝福=blessing, 节日名=cal['today_festival'])
            print('--- 2027-01-01 签到面板 ---')
            print(out)
            print('---------------------------')
            lines = out.splitlines()
            assert '今天是【元旦】' in lines[0], lines[0]
            assert '签到成功' in out and '2027年1月1日' in out and '农历' in out, out
            assert any(l.startswith('☁️ ') for l in lines), out
            assert '距离下一个法定节假日' not in out and '就是今天' not in out and '还有0天' not in out, out
            assert '⏳ 距离下一个法定节假日元旦（还有2天）' in ns['拼装签到文本'](
                '签到成功！', 1, datetime(2026, 12, 30),
                {'next_holiday': '元旦（还有2天）'}), '普通日仍应显示倒计时'
            print('PASS 2027-01-01: 元旦标识 → 签到成功 → 公历/农历 → 祝福 → 无机械0天倒计时')

            # 6. 模拟 AG 持续 500：重试耗尽 → 立刻回退本地祝福，签到仍成功
            hb.CACHE_FILE = os.path.join(td, 'ag500.json')
            hb._MEM_CACHE.clear()
            err_body = '{"error":{"code":"get_channel_failed","message":"模型暂时不可用","type":"AgnesAI_error"}}'

            class Resp500:
                status = 500
                def __init__(self, body):
                    self._body = body
                async def __aenter__(self):
                    return self
                async def __aexit__(self, *a):
                    return False
                async def text(self):
                    return self._body

            class Session500:
                def __init__(self, *a, **kw):
                    pass
                async def __aenter__(self):
                    return self
                async def __aexit__(self, *a):
                    return False
                def post(self, url, json=None, headers=None):
                    return Resp500(err_body)

            buf = io.StringIO()
            with patch.object(hb.aiohttp, 'ClientSession', Session500), \
                    patch.object(hb.asyncio, 'sleep', __import__('verify_send_image').nosleep):
                with redirect_stdout(buf):
                    blessing, src = await hb.get_blessing('2027-01-01', '元旦', md='01-01', lunar='冬月廿四')
            logs = buf.getvalue()
            assert src == 'local' and blessing == hb.local_blessing('元旦', '01-01'), (src, blessing)
            assert logs.count('HTTP 500') == 3 and err_body in logs, logs
            out = ns['拼装签到文本']('签到成功！+1', 1, datetime(2027, 1, 1, 9, 0),
                                    {'today_festival': '元旦', 'next_holiday': '元旦（就是今天）',
                                     'lunar': '冬月廿四'},
                                    祝福=blessing, 节日名='元旦')
            assert '今天是【元旦】' in out and '签到成功' in out and f'☁️ {blessing}' in out, out
            assert '就是今天' not in out and '距离下一个法定节假日' not in out, out
            print('PASS AG 持续 HTTP 500 -> 重试2次并记录完整错误体 -> 本地祝福，签到文本仍完整成功')

            # 7. 请求参数合法性检查
            url, payload, headers = hb.build_request('元旦', '冬月廿四')
            assert url.startswith('https://') and url.endswith('/chat/completions'), url
            assert payload['model'] in hb.AG_MODELS and 'reasoning_effort' not in payload, payload
            assert payload['messages'][0]['role'] == 'user' and payload['messages'][0]['content'].strip(), payload
            assert 0 < payload['max_tokens'] <= 4096, payload
            assert headers['Authorization'].startswith('Bearer sk-'), headers
            print('PASS AG 请求参数合法: model/base_url/max_tokens/prompt 非空，无非法 reasoning_effort')
    finally:
        hb.CACHE_FILE = old_cache
    print('HOLIDAY BLESSING CHECKS PASSED')


if __name__ == '__main__':
    asyncio.run(main())

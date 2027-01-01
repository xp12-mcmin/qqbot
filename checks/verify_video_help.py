# -*- coding: utf-8 -*-
"""离线回归：帮助菜单里必须有 !生成视频 指令（主菜单/完整帮助/文本帮助/详情页/序号路由）。"""
import re
import sys
import builtins
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
try:
    builtins.XP12_LICENSE_KEY = json.load(open(ROOT / 'data' / '.module_license', encoding='utf-8')).get('license_key', '')
except Exception:
    pass
from help_image import HelpImageGenerator

MAIN = ROOT / '云朵主程序彩色日志版.py'


def main():
    gen = HelpImageGenerator()
    menu = gen.create_main_menu(False)
    mapping = dict(getattr(gen, '_序号映射', {}) or {})
    nums = [k for k, v in mapping.items() if v == 'AI视频']
    assert nums, f'主菜单缺少 AI视频 分类: {mapping}'
    num = nums[0]
    print(f'PASS 图片主菜单含「AI视频」分类（序号 {num}）')

    full = gen.create_full_help(False)
    assert full is not None
    hi = (ROOT / 'help_image.py').read_text(encoding='utf-8')
    i = hi.find('def create_full_help')
    seg = hi[i:i + 6000]
    assert '!生成视频 <提示词>' in seg and '/生成视频 <提示词>' in seg, '!帮助 全部 缺少生成视频指令'
    print('PASS 完整帮助(!帮助 全部)含 !生成视频 / /生成视频')

    src = MAIN.read_text(encoding='utf-8')
    j = src.find('def _get_text_help')
    assert '"AI视频"' in src[j:j + 3000], '文本帮助分类缺少「AI视频」'
    print('PASS 文本帮助分类含「AI视频」')

    assert re.search(r'if category_str in \[[^\]]*"ai视频"', src), '缺少 AI视频 详情页路由'
    k = src.find('if category_str in ["15", "视频生成"')
    assert k > 0
    dseg = src[k:k + 1600]
    assert '!生成视频 <提示词>' in dseg and '/生成视频 <提示词>' in dseg, '详情页缺少生成视频指令'
    assert '每天最多3次' in dseg, '详情页缺少限速说明'
    print('PASS 主菜单序号 / 分类名 / AI视频 详情页均含生成视频指令与限速说明')

    assert re.search(r'if text_lower\.startswith\(\("!生成视频", "！生成视频", "/生成视频"\)\)', src), '缺少 !生成视频 群指令'
    print('PASS 群指令 !生成视频 / /生成视频 已注册')

    # 帮助路由可达性：14/15/17 详情页之间不能插裸 return，否则后续分类被跳过直接回落文字版
    k14 = src.find('# ========== 14. AI绘画 ==========')
    k17 = src.find('# ========== 17. B站视频 ==========')
    k15 = src.find('# ========== 15. AI视频生成 ==========')
    assert k14 > 0 and k15 > k14 and k17 > k15, '帮助详情页顺序异常'
    _seg14 = src[k14:k15]
    # 14 分支（if/else 块）结束后必须直接进入 15 注释，不允许 14 块尾跟裸 return 拦截后续分支
    # 15 注释必须紧跟在 14 分支的 return 语句之后（中间只有空白/空行），不允许出现裸 return
    # 14 分支末尾的 return 必须属于 "if filepath:" 块内部（带前导空白），不允许出现 14 块外的裸 return
    _tail = _seg14.rstrip()
    _last_lines = [l for l in _tail.splitlines() if l.strip()]
    # 最后一行有效代码必须是 14 分支的 return（带缩进），下一行是 15 注释
    _non_comment_tail = [l for l in _last_lines if not l.lstrip().startswith('#')]
    assert 'return self._get_text_help' in _non_comment_tail[-1], f'14 分支结尾异常: {_non_comment_tail[-1]!r}'
    # 关键：15 分支存在且位于 17 之前（可被序号 17 前的代码路径命中）
    assert 'if category_str in ["15"' in src[k15:k17], '15 AI视频 详情页路由缺失'
    assert 'if category_str in ["17"' in src[k17:k17+300], '17 B站视频 详情页路由缺失'
    print('PASS 帮助路由 14→15→17 无裸 return 拦截，17 详情页可正常命中')

    # 图片主菜单每个分类（含序号 15 AI视频）都必须能命中详情页，不能回落文字版主菜单
    i_help = src.find('async def _get_help_reply')
    j_help = src.find('async def _handle_ai_chat', i_help)
    body = src[i_help:j_help]
    route_tokens = ['基础', '打卡', '防撤回', '好感度', '性格', '阴阳库', '黑名单',
                    '联网搜索', '抽签', '入群欢迎', '婚姻', '改名', '点歌',
                    'ai绘画', 'ai视频', '管理', '其他', 'b站视频', 'b站解析', '网站', '培养']
    for token in route_tokens:
        assert token in body.lower(), f'主菜单分类「{token}」详情页路由缺失'
    print('PASS 主菜单全部分类名（含 AI视频 序号15）均有详情页路由')
    print('VIDEO HELP MENU CHECKS PASSED')


if __name__ == '__main__':
    main()

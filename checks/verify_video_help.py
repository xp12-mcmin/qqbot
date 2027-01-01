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
    print('VIDEO HELP MENU CHECKS PASSED')


if __name__ == '__main__':
    main()

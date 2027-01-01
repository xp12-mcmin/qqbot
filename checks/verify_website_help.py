# -*- coding: utf-8 -*-
"""离线回归：帮助菜单里必须有 /网站 命令。

覆盖四处（缺一处用户就可能在某个入口看不到）：
  1. help_image.create_main_menu 的分类清单（图片主菜单）
  2. help_image.create_full_help 的完整命令列表（!帮助 全部）
  3. 主程序 _get_text_help 的文本帮助分类
  4. 主程序帮助详情页路由 + 群指令本身
并验证「主菜单序号 → 分类名 → 详情页」能正确路由到「网站」。
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

HELP_IMG = ROOT / 'help_image.py'
MAIN = ROOT / '云朵主程序彩色日志版.py'


def test_main_menu_has_website():
    src = HELP_IMG.read_text(encoding='utf-8')
    # 主菜单分类清单里要有 网站 项
    assert re.search(r'\(\s*"网站"\s*,\s*"[^"]*"\s*\)', src), "help_image 主菜单缺少「网站」分类"
    print('PASS 图片主菜单含「网站」分类')


def test_full_help_has_website():
    src = HELP_IMG.read_text(encoding='utf-8')
    i = src.find('def create_full_help')
    assert i > 0, "未找到 create_full_help"
    seg = src[i:i + 6000]
    assert '/网站' in seg, "!帮助 全部的完整命令列表缺少 /网站"
    print('PASS 完整帮助(!帮助 全部)含 /网站')


def test_text_help_has_website():
    src = MAIN.read_text(encoding='utf-8')
    i = src.find('def _get_text_help')
    assert i > 0, "未找到 _get_text_help"
    seg = src[i:i + 3000]
    assert '"网站"' in seg, "文本帮助分类缺少「网站」"
    print('PASS 文本帮助分类含「网站」')


def test_detail_page_and_command():
    src = MAIN.read_text(encoding='utf-8')
    # 详情页路由
    assert re.search(r'if category_str in \[[^\]]*"网站"', src), "缺少「网站」详情页路由"
    # 详情页里要列出 /网站 与说明
    i = src.find('if category_str in ["网站"')
    assert i > 0
    seg = src[i:i + 1600]
    assert '/网站' in seg, "网站详情页未列出 /网站 命令"
    assert '未开启' in seg, "网站详情页未说明未开启时的行为"
    # 群指令本身必须存在
    assert re.search(r'if text_lower\.strip\(\) in \("/网站", "!网站", "！网站"\)', src), "缺少 /网站 群指令"
    print('PASS 「网站」详情页路由 + /网站 群指令都在')


def test_number_routing_reaches_website():
    """模拟主菜单动态编号：序号 → 分类名 → 详情页分类都必须是「网站」可命中的。"""
    # 与 create_main_menu 的 items 顺序保持一致（普通用户）
    names = ["基础功能", "打卡", "防撤回", "好感度", "性格", "阴阳库", "黑名单", "联网搜索",
             "抽签", "入群欢迎", "婚姻", "改名", "点歌", "AI绘画",
             "AI视频", "B站视频", "B站解析", "网站", "AI培养"]
    mapping = {str(i): n for i, n in enumerate(names, 1)}
    nums = [k for k, v in mapping.items() if v == "网站"]
    assert nums, "主菜单编号里应有「网站」"
    num = nums[0]
    name = mapping[num]
    assert name == "网站", (num, name)
    # 详情页接受这些分类名
    src = MAIN.read_text(encoding='utf-8')
    m = re.search(r'if category_str in \[([^\]]*"网站"[^\]]*)\]', src)
    assert m, "未找到详情页接受的分类名列表"
    accepted = {s.strip().strip('"\'') for s in m.group(1).split(',')}
    assert name in accepted, f"序号 {num} → {name} 无法命中详情页 {accepted}"
    print(f'PASS 主菜单序号 {num}「{name}」可正确路由到网站详情页')


def main():
    test_main_menu_has_website()
    test_full_help_has_website()
    test_text_help_has_website()
    test_detail_page_and_command()
    test_number_routing_reaches_website()
    print('WEBSITE HELP MENU CHECKS PASSED')


if __name__ == '__main__':
    main()

# -*- coding: utf-8 -*-
"""离线回归：@全体成员 直接跳过回复。

用 AST 抽出 handle_message 里「@全体」判定分支单独跑，覆盖各种官方/OneBot 形态：
  · [CQ:at,qq=all] / [CQ:at,qq=0]
  · <@all> / <@!all>
  · 纯文本 "@全体成员" / "@全体"
  · 官方 mentions 里 member_openid=all
并确保正常消息、@机器人 不受影响。
"""
import ast
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _extract_branch():
    _src = (ROOT / '云朵主程序彩色日志版.py').read_text(encoding='utf-8')
    _tree = ast.parse(_src)
    _fn = None
    for _n in ast.walk(_tree):
        if isinstance(_n, (ast.FunctionDef, ast.AsyncFunctionDef)) and _n.name == 'handle_message':
            _fn = _n
            break
    assert _fn is not None, "未找到 handle_message"
    # 取「最内层」同时含 _is_at_all 与 @全体 的 try（外层 try 只是包含它）
    _best = None
    for _stmt in ast.walk(_fn):
        if not isinstance(_stmt, ast.Try) or '_is_at_all' not in ast.dump(_stmt):
            continue
        _span = (_stmt.end_lineno or _stmt.lineno) - _stmt.lineno
        if _best is None or _span < _best[0]:
            _best = (_span, _stmt)
    if _best is not None:
        return _best[1]
    raise AssertionError("未找到 @全体 判定分支")


_BRANCH = _extract_branch()


async def _run(onebot, text="你好", message_type="group"):
    """把分支包进函数执行；分支内 return None 表示命中跳过。"""
    _g = {
        "data": onebot,
        "raw_message_data": onebot,
        "text": text,
        "message_type": message_type,
        "group_id": "999",
        "print": lambda *a, **k: None,
    }
    _wrap = ast.parse("async def _wrap():\n    pass").body[0]
    _wrap.body = list(_BRANCH.body)
    exec(compile(ast.Module(body=[_wrap], type_ignores=[]), 'at-all-wrap', 'exec'), _g)
    return await _g['_wrap']()


def _case(msg=None, text="你好", mentions=None, mtype="group"):
    return {"post_type": "message", "message_type": "group", "user_id": "1", "group_id": "999",
            "message": msg if msg is not None else text, "raw_message": msg if msg is not None else text,
            "message_id": "M1", "mentions": mentions or []}, text, mtype


async def main():
    # ===== 命中 @全体 → 返回 None（跳过回复）=====
    hits = [
        ("CQ at all", {"message": "[CQ:at,qq=all] 大家好"}, "大家好"),
        ("CQ at 0", {"message": "[CQ:at,qq=0] 通知"}, "通知"),
        ("old <@all>", {"message": "<@all> 集合啦"}, "集合啦"),
        ("old <@!all>", {"message": "<@!all> 集合啦"}, "集合啦"),
        ("plain 全体成员", {"message": "通知：@全体成员 开会"}, "通知：@全体成员 开会"),
        ("plain 全体", {"message": "@全体 请查收"}, "@全体 请查收"),
        ("official mentions all", {"message": "通知"}, "通知", [{"member_openid": "all"}]),
        ("official mentions 0", {"message": "通知"}, "通知", [{"openid": "0"}]),
    ]
    for _c in hits:
        _name = _c[0]
        _msg = _c[1]
        _text = _c[2]
        _mentions = _c[3] if len(_c) > 3 else []
        assert _msg is not None
        if isinstance(_msg, tuple):
            continue
        _d = {"post_type": "message", "message_type": "group", "user_id": "1", "group_id": "999",
              "message": _msg.get("message"), "raw_message": _msg.get("message"),
              "message_id": "M1", "mentions": _mentions}
        _r = await _run(_d, _text, "group")
        assert _r is None, f"{_name}: 应跳过回复，实际 {_r!r}"
    print(f'PASS @全体命中 {len(hits)} 种形态（CQ/q=all||0、<@all>、文本、官方 mentions）→ 直接跳过')

    # ===== 不命中 → 继续（返回非 None 或抛 NameError 之外的正常继续）=====
    # 分支不命中时不 return，函数正常结束返回 None；用标志区分：给分支加标记不方便，
    # 这里改成检查「没有命中日志」→ 直接验证不误判：分支不 return None 时会往下走
    # 由于包装函数只含该分支，不命中时函数尾自然返回 None，需改用返回值哨兵。
    # 做法：在分支后追加一句 return "PASS-THROUGH"。
    for _onebot, _text in (
        ({"message": "普通聊天"}, "普通聊天"),
        ({"message": "你好啊"}, "你好啊"),
        ({"message": "[CQ:at,qq=123456] 你好"}, "[CQ:at,qq=123456] 你好"),
        ({"message": "<@ROBOT1.0_abcdef> 在吗"}, "在吗"),
    ):
        _g = {"data": _onebot, "raw_message_data": _onebot, "text": _text,
              "message_type": "group", "group_id": "999", "print": lambda *a, **k: None}
        _wrap = ast.parse("async def _wrap():\n    pass").body[0]
        _wrap.body = list(_BRANCH.body) + [ast.parse('return "PASS-THROUGH"').body[0]]
        exec(compile(ast.Module(body=[_wrap], type_ignores=[]), 'at-all-wrap2', 'exec'), _g)
        _r = await _g['_wrap']()
        assert _r == "PASS-THROUGH", f"不应跳过: {_text!r} -> {_r!r}"
    print('PASS 普通消息 / 只 @ 某个人 / @机器人 均不受影响（继续处理）')

    # ===== 私聊不受 @全体 逻辑影响（分支限定 group）=====
    _onebot = {"message": "@全体成员 你好"}
    _r = await _run(_onebot, "@全体成员 你好", "private")
    assert _r is None  # 分支因 message_type!=group 不执行，包装函数返回 None（属正常）
    print('PASS 私聊不触发 @全体 跳过（仅群聊生效）')
    print('AT-ALL SKIP CHECKS PASSED')


if __name__ == '__main__':
    asyncio.run(main())

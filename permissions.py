# -*- coding: utf-8 -*-
"""
permissions.py —— 分级权限控制（全项目统一鉴权入口）

分级：
  L0 普通用户   → 无任何管理权限
  L1 群管       → 群主(owner)/管理员(admin)，可管理本群
  L2 高级群管   → 群主(owner)，可开关本群敏感功能
  L3 超级管理员 → DEFAULT_ADMINS（硬编码 ∪ config.json），全局最高权限

核心：
  · check_permission(author_data, require_owner=False)  统一鉴权
  · group_config / memory_approved_groups 异步锁读写
  · 防抢注：!获取管理权限
"""
import os
import json
import asyncio

try:
    from logger import 信息, 警告, 错误
except Exception:
    def 信息(m): print(m)
    def 警告(m): print(m)
    def 错误(m): print(m)

_基准目录 = os.path.dirname(os.path.abspath(__file__))
config路径 = os.path.join(_基准目录, "config.json")
群配置路径 = os.path.join(_基准目录, "data", "group_config.json")
记忆白名单路径 = os.path.join(_基准目录, "data", "memory_approved_groups.json")
申请表路径 = os.path.join(_基准目录, "data", "memory_apply.json")

# ==================== 全局异步锁 ====================
config_lock = asyncio.Lock()

# ==================== 硬编码超级管理员（最底层，不可从文件删）====================
硬编码超管 = {
    "2839325731",
    "3280406098",
    "119506158414",
    "572609394913",
    # 官方 OpenID 形式（同一批人的 openid，防止因 ID 形式不同被绕过）
    "F930604115B4C49111FBBD63F3F1807F",   # 119506158414
    "21F32CEEC9377895267C555CD533DB6E",   # 572609394913
}

# ==================== 运行期缓存 ====================
_超管集合 = set(硬编码超管)      # 硬编码 ∪ config.json 合并结果
_超管已加载 = False


# ==================== 内部 JSON 读写（同步，调用方持锁）====================
def _读json(路径, 默认):
    try:
        if os.path.exists(路径):
            with open(路径, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, 默认.__class__):
                return d
    except Exception as e:
        警告(f"[权限] 读取 {os.path.basename(路径)} 失败: {e}")
    return 默认


def _写json(路径, 数据):
    try:
        os.makedirs(os.path.dirname(路径), exist_ok=True)
        _tmp = 路径 + ".tmp"
        with open(_tmp, "w", encoding="utf-8") as f:
            json.dump(数据, f, ensure_ascii=False, indent=2)
        os.replace(_tmp, 路径)
        return True
    except Exception as e:
        错误(f"[权限] 写入 {os.path.basename(路径)} 失败: {e}")
        return False


# ==================== 超级管理员集合 ====================
def 加载超管():
    """读取 config.json 的 DEFAULT_ADMINS 并合并硬编码列表。"""
    global _超管集合, _超管已加载
    _集合 = set(硬编码超管)
    try:
        _cfg = _读json(config路径, {})
        _extra = _cfg.get("DEFAULT_ADMINS") or []
        if isinstance(_extra, (list, tuple, set)):
            for _x in _extra:
                _s = str(_x or "").strip()
                if _s:
                    _集合.add(_s)
    except Exception as e:
        警告(f"[权限] 读取 config.json DEFAULT_ADMINS 失败: {e}")
    _超管集合 = _集合
    _超管已加载 = True
    信息(f"[权限] 超级管理员 {len(_超管集合)} 位（含硬编码 {len(硬编码超管)} 位）")
    return _超管集合


def 取超管集合() -> set:
    if not _超管已加载:
        加载超管()
    return _超管集合


def 是超管(*候选) -> bool:
    """判断任意一个候选 ID 是否在超管集合中（支持 QQ 号 / 假QQ / openid 混用）。"""
    _集 = 取超管集合()
    for _c in 候选:
        _s = str(_c or "").strip()
        if _s and _s in _集:
            return True
    return False


# ==================== 核心鉴权 ====================
async def check_permission(author_data, require_owner: bool = False,
                           group_openid: str = None) -> bool:
    """全项目统一鉴权入口（分级权限控制）。

    author_data: 官方事件里的 d.author 字典（或内部等结构 dict）
                 需包含 member_openid / member_role
    require_owner: True=仅群主；False=群主或管理员
    group_openid: 目标群 openid（超级管理员全权，群主只能管本群）

    分级规则：
      · L3 超级管理员（DEFAULT_ADMINS）→ **全局最高权限**，任意群、任意模块一律 True
      · L2 群主(owner)                → 只能管理**自己所在群**，require_owner=True 才通过
      · L1 群管(admin)                → 只能管理**自己所在群**，require_owner=False 时通过
      · L0 普通用户(member)           → 一律 False
    """
    try:
        if not isinstance(author_data, dict):
            return False

        # ① 提取身份信息（兼容多种字段名）
        _openid = str(
            author_data.get("member_openid")
            or author_data.get("id")
            or author_data.get("user_openid")
            or ""
        ).strip()
        _role = str(
            author_data.get("member_role")
            or author_data.get("role")
            or ""
        ).strip().lower()
        _alien_id = str(author_data.get("user_id") or "").strip()

        # ② L3 超级管理员：全局最高权限，无条件放行（不受群限制）
        if 是超管(_openid, _alien_id):
            return True

        # ③ 群身份校验：群主/群管只能作用于本群
        #    调用方传入 group_openid 时，要求 author 确实来自该群
        if group_openid:
            _作者群 = str(author_data.get("group_openid") or
                          author_data.get("group_id") or "").strip()
            if _作者群 and _作者群 != str(group_openid).strip():
                # 群不匹配 → 越权，拒绝
                return False

        # ④ 空角色直接拒绝
        if not _role:
            return False

        # ⑤ L2/L1 判断
        if require_owner:
            return _role == "owner"      # 仅群主
        return _role in ("admin", "owner")   # 群主或群管
    except Exception as e:
        错误(f"[权限] check_permission 异常: {e}")
        return False


# ==================== 群配置（group_config.json，异步锁保护）====================
async def 取群配置(群openid: str) -> dict:
    """读取某群配置（welcome_enabled / anti_bot 等）。返回副本。"""
    _g = str(群openid or "").strip()
    默认 = {"welcome_enabled": True, "anti_bot": False, "welcome_message": ""}
    if not _g:
        return dict(默认)
    async with config_lock:
        _全部 = _读json(群配置路径, {})
        _单 = _全部.get(_g) or {}
        if not isinstance(_单, dict):
            _单 = {}
        _结果 = dict(默认)
        _结果.update(_单)
        return _结果


async def 写群配置(群openid: str, 键: str, 值) -> bool:
    """修改某群某项配置并落盘（持异步锁）。"""
    _g = str(群openid or "").strip()
    if not _g or not 键:
        return False
    async with config_lock:
        _全部 = _读json(群配置路径, {})
        _单 = _全部.get(_g)
        if not isinstance(_单, dict):
            _单 = {}
        _单[键] = 值
        _全部[_g] = _单
        _ok = _写json(群配置路径, _全部)
    if _ok:
        信息(f"[权限] 群配置已保存: group={_g} {键}={值}")
    return _ok


async def 群功能已开启(群openid: str, 键: str = "welcome_enabled") -> bool:
    """查询某群功能开关（welcome_enabled / anti_bot）。"""
    _c = await 取群配置(群openid)
    return bool(_c.get(键, False))


# ==================== 记忆白名单（memory_approved_groups.json，异步锁保护）====================
async def 取记忆白名单() -> list:
    async with config_lock:
        return _读json(记忆白名单路径, [])


async def 在白名单(群openid: str) -> bool:
    _g = str(群openid or "").strip()
    if not _g:
        return False
    return _g in await 取记忆白名单()


async def 加入白名单(群openid: str) -> bool:
    _g = str(群openid or "").strip()
    if not _g:
        return False
    async with config_lock:
        _名单 = _读json(记忆白名单路径, [])
        if _g in _名单:
            return True
        _名单.append(_g)
        _ok = _写json(记忆白名单路径, _名单)
    if _ok:
        信息(f"[权限] 已加入记忆白名单: group={_g}")
    return _ok


async def 移出白名单(群openid: str) -> bool:
    _g = str(群openid or "").strip()
    if not _g:
        return False
    async with config_lock:
        _名单 = _读json(记忆白名单路径, [])
        if _g not in _名单:
            return True
        _名单.remove(_g)
        _ok = _写json(记忆白名单路径, _名单)
    if _ok:
        信息(f"[权限] 已移出记忆白名单: group={_g}")
    return _ok


# ==================== 培养申请表（memory_apply.json）====================
状态_待审批 = "待审批"
状态_已通过 = "已通过"
状态_已拒绝 = "已拒绝"


async def 提交培养申请(群openid: str) -> str:
    _g = str(群openid or "").strip()
    if not _g:
        return "❌ 无法识别本群 openid"
    import time as _t
    async with config_lock:
        _表 = _读json(申请表路径, {})
        if _表.get(_g) == 状态_已通过:
            return "☁️ 本群已通过审批，无需重复申请"
        if _表.get(_g) == 状态_待审批:
            return "☁️ 申请已提交过了，正在等待开发者审批～"
        _表[_g] = 状态_待审批
        _表[f"{_g}__time"] = _t.strftime("%Y-%m-%d %H:%M:%S")
        _写json(申请表路径, _表)
    信息(f"[权限] 📩 收到培养申请: group={_g}")
    return "☁️ 申请已提交，等待开发者审批。"


async def 审批培养(群openid: str, 通过: bool) -> str:
    _g = str(群openid or "").strip()
    if not _g:
        return "❌ 缺少群 openid"
    import time as _t
    async with config_lock:
        _表 = _读json(申请表路径, {})
        _表[_g] = 状态_已通过 if 通过 else 状态_已拒绝
        _表[f"{_g}__time"] = _t.strftime("%Y-%m-%d %H:%M:%S")
        _写json(申请表路径, _表)
        _名单 = _读json(记忆白名单路径, [])
        if 通过:
            if _g not in _名单:
                _名单.append(_g)
                _写json(记忆白名单路径, _名单)
        else:
            if _g in _名单:
                _名单.remove(_g)
                _写json(记忆白名单路径, _名单)
    if 通过:
        信息(f"[权限] ✅ 审批通过并加入记忆白名单: group={_g}")
        return f"✅ 审批成功！本群已加入 AI 培养白名单。\n🔖 群openid：{_g}"
    信息(f"[权限] 🚫 审批拒绝: group={_g}")
    return f"🚫 已拒绝并移出培养白名单。\n🔖 群openid：{_g}"


async def 待审批列表() -> list:
    """返回 [(群openid, 时间)]，只含待审批项。"""
    async with config_lock:
        _表 = _读json(申请表路径, {})
    _结果 = []
    for _k, _v in _表.items():
        if _k.endswith("__time"):
            continue
        if _v == 状态_待审批:
            _结果.append((_k, _表.get(f"{_k}__time", "")))
    return _结果


# ==================== 【已废弃】自动提权相关（安全清理，绝不可恢复）====================
# 历史漏洞：曾允许用户发送指令把自己写入 DEFAULT_ADMINS，任何人都能夺权。
# 现所有自动提权逻辑已彻底删除；加管理员必须开发者手动改 config.json 并重启。

def 是否配置了自己的超管() -> bool:
    """检查 config.json 的 DEFAULT_ADMINS 里是否有「非硬编码」的管理员（即开发者自己配的）。"""
    try:
        _cfg = _读json(config路径, {})
        _extra = _cfg.get("DEFAULT_ADMINS") or []
        if not isinstance(_extra, (list, tuple, set)):
            return False
        for _x in _extra:
            _s = str(_x or "").strip()
            if _s and _s not in 硬编码超管:
                return True
        return False
    except Exception as e:
        警告(f"[权限] 检查超管配置失败: {e}")
        return False


def 是开发环境() -> bool:
    """判断是否为开发环境：有硬编码超管即视为开发者本人部署，无需提示配置。"""
    return len(硬编码超管) > 0


# ==================== 防呆启动机制 ====================
def _打印防呆提示():
    """打印红色防呆提示（同步）。仅在「无硬编码超管 且 未配置自定义管理员」时打印。"""
    try:
        _红 = "\033[91m"
        _粗 = "\033[1m"
        _重 = "\033[0m"
        print(f"{_红}{_粗}")
        print("=" * 64)
        print("⚠️  警告：未检测到管理员配置！")
        print("=" * 64)
        print("  👉 请先私聊机器人发送  /获取openid  查看您的 ID。")
        print("  👉 然后手动填入 config.json 的 DEFAULT_ADMINS 列表中，并重启。")
        print()
        print("  📄 config.json 示例：")
        print('     "DEFAULT_ADMINS": ["您的ID"]')
        print()
        print("  ⏳ 10 秒后程序将自动继续启动……")
        print("=" * 64)
        print(f"{_重}")
    except Exception as e:
        print(f"[防呆] 打印提示失败: {e}")


async def 启动防呆检查():
    """异步版防呆检查。

    判定顺序：
      1) 有硬编码超管（开发者本人部署）→ 直接跳过，不打扰
      2) 已配置自己的 DEFAULT_ADMINS      → 直接跳过
      3) 以上都没有（纯小白首次部署）     → 红色提示并阻塞 10 秒
    """
    if 是开发环境():
        信息("[权限] ✅ 检测到硬编码超级管理员（开发者环境），跳过防呆提示")
        return
    if 是否配置了自己的超管():
        信息("[权限] ✅ 已检测到自定义管理员配置，跳过防呆等待")
        return
    _打印防呆提示()
    try:
        await asyncio.sleep(10)
    except Exception:
        pass


# ==================== 启动时加载 ====================
try:
    加载超管()
except Exception as _e:
    print(f"[权限] 启动加载超管失败: {_e}")

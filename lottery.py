

import random
import sys
from PIL import Image, ImageDraw, ImageFont, ImageOps
import os
import json
import time
import builtins
from datetime import datetime
from typing import Dict, Optional, List
import asyncio
from typing import Optional
from typing import List


# ==================== 授权验证 ====================
def _verify_module():
    """验证模块授权（静默，仅失败时报错）"""
    module_name = "lottery"
    try:
        license_key = getattr(builtins, 'XP12_LICENSE_KEY', '')
        expected_key = ''
        if os.path.exists("data/.module_license"):
            with open("data/.module_license", "r") as f:
                expected_key = json.load(f).get("license_key", '')
        if license_key != expected_key or not expected_key:
            print(f"❌ 模块 [{module_name}] 授权失败！请通过主程序调用本模块")
            sys.exit(1)
    except SystemExit:
        raise
    except Exception:
        print(f"❌ 模块 [{module_name}] 授权校验异常，请通过主程序调用本模块")
        sys.exit(1)

_verify_module()
# ==================== 正常代码 ====================
"""
模块名：lottery
功能：待补充
"""

# ==================== 正常代码 ====================




class LotterySystem:
    """抽签系统 - 每日结果固定"""
    
    def __init__(self, data_dir: str = "data"):
        self.data_dir = data_dir
        self.font_dir = "fonts"
        self.temp_dir = os.path.join(data_dir, "temp_images")
        self.bg_dir = os.path.join(data_dir, "lottery_bg")  # 抽签背景文件夹
        self.records_file = os.path.join(data_dir, "lottery_records.json")
        
        # 确保目录存在
        os.makedirs(self.temp_dir, exist_ok=True)
        os.makedirs(self.bg_dir, exist_ok=True)
        
        # 加载每日记录
        self.daily_records = self._load_records()
        
        # 加载背景图片列表
        self.bg_images = self._load_bg_images()
        
        # 抽签类型配置
        self.lottery_types = {
            "daily": {
                "name": "每日运势",
                "items": [
                    {"name": "大吉", "color": "#ff4444", "desc": "万事如意，好运连连！", "score": 100},
                    {"name": "中吉", "color": "#ff8844", "desc": "心想事成，顺风顺水！", "score": 80},
                    {"name": "小吉", "color": "#ffaa44", "desc": "略有小成，继续努力！", "score": 60},
                    {"name": "半吉", "color": "#cccc44", "desc": "平平淡淡，稳中求进！", "score": 50},
                    {"name": "末吉", "color": "#88aa44", "desc": "稍有不顺，谨慎行事！", "score": 40},
                    {"name": "小凶", "color": "#44aa88", "desc": "注意小人，多加小心！", "score": 30},
                    {"name": "凶", "color": "#4488aa", "desc": "诸事不宜，静待时机！", "score": 20}
                ]
            },
            "fortune": {
                "name": "财运签",
                "items": [
                    {"name": "💰 暴富", "color": "#ffaa00", "desc": "财运亨通，财源滚滚！", "score": 100},
                    {"name": "💵 大财", "color": "#ffcc44", "desc": "收入可观，钱包鼓鼓！", "score": 80},
                    {"name": "💶 中财", "color": "#ddaa44", "desc": "小有收获，意外之财！", "score": 65},
                    {"name": "💷 小财", "color": "#aa8844", "desc": "略有盈余，积少成多！", "score": 50},
                    {"name": "💴 破财", "color": "#886644", "desc": "注意开销，避免损失！", "score": 30},
                    {"name": "💸 漏财", "color": "#664444", "desc": "谨慎投资，防止被骗！", "score": 15}
                ]
            },
            "love": {
                "name": "姻缘签",
                "items": [
                    {"name": "💕 天赐良缘", "color": "#ff6699", "desc": "真爱将至，把握机会！", "score": 100},
                    {"name": "💗 桃花运", "color": "#ff88aa", "desc": "魅力四射，人见人爱！", "score": 85},
                    {"name": "💖 有缘人", "color": "#ffaacc", "desc": "缘分将至，顺其自然！", "score": 70},
                    {"name": "💓 暗恋", "color": "#ddaacc", "desc": "默默喜欢，勇敢表白！", "score": 55},
                    {"name": "💔 无缘", "color": "#cc8899", "desc": "缘分未到，等待时机！", "score": 35},
                    {"name": "💢 情劫", "color": "#aa6677", "desc": "情路坎坷，多加沟通！", "score": 20}
                ]
            },
            "work": {
                "name": "事业签",
                "items": [
                    {"name": "🏆 飞黄腾达", "color": "#ff6644", "desc": "升职加薪，事业巅峰！", "score": 100},
                    {"name": "📈 步步高升", "color": "#ff8844", "desc": "稳步前进，前途光明！", "score": 85},
                    {"name": "💼 顺风顺水", "color": "#ffaa44", "desc": "工作顺利，得心应手！", "score": 70},
                    {"name": "📊 平平淡淡", "color": "#cccc44", "desc": "保持现状，稳中求进！", "score": 55},
                    {"name": "⚠️ 小人作祟", "color": "#88aa44", "desc": "注意同事，谨言慎行！", "score": 35},
                    {"name": "📉 事业低谷", "color": "#4488aa", "desc": "暂避锋芒，蓄势待发！", "score": 20}
                ]
            },
            "study": {
                "name": "学业签",
                "items": [
                    {"name": "🎓 金榜题名", "color": "#44ff44", "desc": "考试顺利，成绩优异！", "score": 100},
                    {"name": "📚 学有所成", "color": "#88ff44", "desc": "勤奋刻苦，收获满满！", "score": 85},
                    {"name": "✏️ 进步明显", "color": "#aaff44", "desc": "努力见效，继续加油！", "score": 70},
                    {"name": "📖 稳住心态", "color": "#cccc44", "desc": "保持状态，戒骄戒躁！", "score": 55},
                    {"name": "😴 注意力分散", "color": "#88aa44", "desc": "集中精力，提高效率！", "score": 35},
                    {"name": "💤 成绩下滑", "color": "#4488aa", "desc": "查漏补缺，迎头赶上！", "score": 20}
                ]
            }
        }
        
        self._load_font()
        print(f"[抽签系统] 初始化完成，类型: {list(self.lottery_types.keys())}")
        print(f"[抽签系统] 已加载 {len(self.daily_records)} 条抽签记录")
        print(f"[抽签系统] 已加载 {len(self.bg_images)} 张背景图片")
    
    def _load_bg_images(self) -> List[str]:
        """加载背景图片列表"""
        bg_images = []
        if os.path.exists(self.bg_dir):
            for file in os.listdir(self.bg_dir):
                if file.lower().endswith(('.png', '.jpg', '.jpeg', '.bmp', '.gif')):
                    bg_images.append(os.path.join(self.bg_dir, file))
        return bg_images
    
    def _get_random_bg(self) -> Optional[str]:
        """随机获取一张背景图片"""
        if self.bg_images:
            return random.choice(self.bg_images)
        return None
    
    def _load_records(self) -> Dict:
        """加载抽签记录"""
        if os.path.exists(self.records_file):
            try:
                with open(self.records_file, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except Exception as e:
                print(f"[抽签系统] 加载记录失败: {e}")
                return {}
        return {}
    
    def _save_records(self):
        """保存抽签记录"""
        try:
            with open(self.records_file, 'w', encoding='utf-8') as f:
                json.dump(self.daily_records, f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"[抽签系统] 保存记录失败: {e}")
    
    def _clean_old_records(self):
        """清理7天前的记录"""
        today = datetime.now().strftime("%Y-%m-%d")
        to_delete = []
        for key, record in self.daily_records.items():
            if record.get("date") != today:
                to_delete.append(key)
        for key in to_delete:
            del self.daily_records[key]
        if to_delete:
            print(f"[抽签系统] 清理了 {len(to_delete)} 条过期记录")
    
    def _get_or_create_result(self, lottery_type: str, user_id: str) -> Tuple[str, str, int]:
        """获取或创建今日抽签结果"""
        today = datetime.now().strftime("%Y-%m-%d")
        key = f"{user_id}_{lottery_type}"
        
        # 检查今天是否已经抽过
        if key in self.daily_records:
            record = self.daily_records[key]
            if record.get("date") == today:
                print(f"[抽签系统] 用户{user_id}今日已抽过{lottery_type}，返回相同结果: {record['result_name']}")
                return record["result_name"], record["result_desc"], record["score"]
        
        # ============================================================
        # 新抽签：最朴素的均匀随机，不设任何权重
        #   1. 等级：从签文列表等概率随机一个（random.choice 天然均匀）
        #   2. 运势值：独立 random.randint(0,100)，不与等级强行绑定，
        #      大吉也可能低分、凶也可能高分，分布最朴素
        # ============================================================
        config = self.lottery_types.get(lottery_type, self.lottery_types["daily"])
        items = config["items"]
        result = random.choice(items)                    # 等级等概率
        score = random.randint(0, 100)                   # 运势值独立均匀随机
        
        # 保存结果
        self.daily_records[key] = {
            "date": today,
            "lottery_type": lottery_type,
            "result_name": result["name"],
            "result_desc": result["desc"],
            "score": score
        }
        self._save_records()
        self._clean_old_records()
        
        print(f"[抽签系统] 用户{user_id}今日首次抽{lottery_type}，结果: {result['name']} (运势值{score})")
        return result["name"], result["desc"], score
    
    def _load_font(self):
        """加载字体（极度防呆：优先项目内置可爱字体，逐级降级，绝不抛异常）"""
        self._font_ok = False
        self.font_title = self.font_big = self.font_normal = self.font_small = None
        try:
            # ===== 优先：项目内置 Aa偷吃可爱长大的.ttf =====
            # 文件名含中文，必须走真实路径（os.path.join 天然支持，无需转义）
            _候选 = [
                os.path.join(self.font_dir, "Aa偷吃可爱长大的.ttf"),
                os.path.join(self.font_dir, "simhei.ttf"),
                os.path.join(self.font_dir, "msyh.ttc"),
            ]
            for _fp in _候选:
                try:
                    if not _fp or not os.path.exists(_fp):
                        continue
                    self.font_title = ImageFont.truetype(_fp, 36)
                    self.font_big = ImageFont.truetype(_fp, 52)
                    self.font_normal = ImageFont.truetype(_fp, 22)
                    self.font_small = ImageFont.truetype(_fp, 17)
                    self._font_ok = True
                    print(f"[抽签系统] ✅ 字体加载成功: {os.path.basename(_fp)}")
                    return
                except Exception as _e_fp:
                    print(f"[抽签系统] ⚠️ 字体不可用 {os.path.basename(_fp)}: {_e_fp}")
                    continue

            # ===== 兜底：系统默认字体（中文可能显示为方块，但不崩）=====
            self.font_title = ImageFont.load_default()
            self.font_big = ImageFont.load_default()
            self.font_normal = ImageFont.load_default()
            self.font_small = ImageFont.load_default()
            self._font_ok = False
            print("[抽签系统] ⚠️ 未找到中文字体，使用默认字体（中文可能显示异常）")
        except Exception as e:
            print(f"[抽签系统] ❌ 字体加载彻底失败: {e}")
            # 【关键】即使彻底失败也必须塞可用的默认字体，否则绘制时会二次抛错
            self._font_ok = False
            try:
                _d = ImageFont.load_default()
                self.font_title = self.font_big = self.font_normal = self.font_small = _d
            except Exception:
                self.font_title = self.font_big = self.font_normal = self.font_small = None

    def _安全字体(self, _attr: str):
        """安全取字体：属性为空时返回默认字体，默认字体也失败则返回 None（绘制时跳过文字）。"""
        try:
            _f = getattr(self, _attr, None)
            if _f is not None:
                return _f
        except Exception:
            pass
        try:
            return ImageFont.load_default()
        except Exception:
            return None

    def _取今日日历信息(self) -> dict:
        """取日期/农历/纪念日/下个节假日倒计时（与签到共用逻辑，失败返回空，绝不抛异常）"""
        _r = {"date": "", "lunar": "", "memorial": "", "note": "", "next_holiday": ""}
        try:
            import sys as _sys
            _main = _sys.modules.get("__main__")
            _now = datetime.now()
            _r["date"] = _now.strftime("%Y-%m-%d")
            # 农历：优先调用主程序的本地算法
            _fn = getattr(_main, "本地计算农历", None)
            if callable(_fn):
                _r["lunar"] = str(_fn(_now) or "")
            # 纪念日
            _dict = getattr(_main, "NATIONAL_MEMORIAL_DAYS", None)
            _notes = getattr(_main, "MEMORIAL_DAY_NOTES", None)
            if isinstance(_dict, dict):
                _md = _now.strftime("%m-%d")
                _r["memorial"] = str(_dict.get(_md) or "")
                if isinstance(_notes, dict):
                    _r["note"] = str(_notes.get(_md) or "")
            # 下一个法定节假日倒计时：本地兜底（主程序 _取下一个法定节假日），远程全挂也不断
            _next_fn = getattr(_main, "_取下一个法定节假日", None)
            if callable(_next_fn):
                _r["next_holiday"] = str(_next_fn(_now) or "")
        except Exception as _e:
            print(f"[抽签系统] ⚠️ 取日历信息失败（仅影响展示）: {_e}")
        return _r

    def draw_lottery_image(self, lottery_type: str, user_id: str, user_name: str) -> Tuple[str, str, str, int]:
        """生成抽签图片（极限防呆）——随机背景 → 纯黑兜底，文字白色，绝不画出边界。

        返回 (图片路径, 结果名, 签文, 分数)。
        图片生成彻底失败时抛异常，由调用方降级为纯文本。
        """
        import textwrap

        # ===== 结果（与图片是否生成成功无关，先拿到）=====
        result_name, result_desc, score = self._get_or_create_result(lottery_type, user_id)
        config = self.lottery_types.get(lottery_type, self.lottery_types["daily"])
        result_color = "#ffaa44"
        for item in config["items"]:
            if item["name"] == result_name:
                result_color = item.get("color") or "#ffaa44"
                break

        # ===== 尺寸 =====
        W, H = 800, 1000
        MARGIN = 40

        # ===== ① 背景：随机签底图，失败 → 纯黑底图（不报错）=====
        用黑底 = False
        img = None
        bg_path = None
        try:
            bg_path = self._get_random_bg()
        except Exception as _e_bg:
            print(f"[抽签系统] ⚠️ 取随机背景异常: {_e_bg}")
            bg_path = None

        if bg_path and os.path.exists(bg_path):
            try:
                with Image.open(bg_path) as _bg:
                    # 【等比例缩放 + 居中裁剪】等价 CSS object-fit: cover，绝不拉伸变形
                    _bg = _bg.convert("RGB")
                    _ow, _oh = _bg.size
                    if _ow <= 0 or _oh <= 0:
                        raise ValueError(f"背景图尺寸异常: {_ow}x{_oh}")
                    try:
                        img = ImageOps.fit(_bg, (W, H), method=Image.Resampling.LANCZOS,
                                           centering=(0.5, 0.5))
                    except Exception as _e_fit:
                        # 兜底：手算等比缩放后居中裁剪（不依赖 ImageOps）
                        print(f"[抽签系统] ⚠️ ImageOps.fit 失败，改用手工等比裁剪: {_e_fit}")
                        _scale = max(W / _ow, H / _oh)
                        _nw, _nh = max(1, int(_ow * _scale + 0.5)), max(1, int(_oh * _scale + 0.5))
                        _tmp = _bg.resize((_nw, _nh), Image.Resampling.LANCZOS)
                        _left = max(0, (_nw - W) // 2)
                        _top = max(0, (_nh - H) // 2)
                        img = _tmp.crop((_left, _top, _left + W, _top + H))
                    print(f"[抽签系统] 🖼️ 背景 {_ow}x{_oh} → 等比裁剪 {W}x{H}")
                # 半透明遮罩，保证白字可读
                _ov = Image.new("RGBA", (W, H), (0, 0, 0, 130))
                img = Image.alpha_composite(img.convert("RGBA"), _ov).convert("RGB")
                print(f"[抽签系统] 🖼️ 使用随机背景: {os.path.basename(bg_path)}")
            except Exception as _e_open:
                print(f"[抽签系统] ⚠️ 背景图打开失败，改用黑底: {_e_open}")
                img = None

        if img is None:
            # 【核心防呆】文件夹不存在 / 没图片 / 打开失败 → 纯黑底图
            用黑底 = True
            img = Image.new("RGB", (W, H), color="black")
            print("[抽签系统] ⬛ 未找到可用签底图，使用纯黑底图")

        draw = ImageDraw.Draw(img)

        def _写文字(xy, txt, fill, font, anchor=None):
            """统一安全绘制：字体为空则直接跳过，任何绘制异常都不中断整体。

            ⚠️ 内部必须调用 draw.text，绝不能调用 _写文字 自己（否则无限递归）。
            """
            if font is None or not txt:
                return
            try:
                if anchor:
                    draw.text(xy, txt, fill=fill, font=font, anchor=anchor)
                else:
                    draw.text(xy, txt, fill=fill, font=font)
            except Exception as _e_t:
                print(f"[抽签系统] ⚠️ 文字绘制失败（跳过）: {_e_t}")

        # ===== ② 黑底显眼提示（黄色）=====
        y = MARGIN
        if 用黑底:
            _tip = "⚠️ 未找到签底图，已使用默认黑底"
            _tf = self._安全字体("font_small")
            try:
                _写文字((W // 2, y), _tip, fill="yellow", font=_tf, anchor="ma")
            except Exception:
                _写文字((MARGIN, y), _tip, fill="yellow")
            y += 50

        # ===== ③ 金色外框 =====
        try:
            draw.rectangle([8, 8, W - 8, H - 8], outline="#ffaa44", width=3)
        except Exception:
            pass

        # ===== ④ 标题 =====
        _ft = self._安全字体("font_title")
        try:
            _写文字((W // 2, y), f"【{config['name']}】", fill="white", font=_ft, anchor="ma")
        except Exception:
            _写文字((MARGIN, y), f"【{config['name']}】", fill="white")
        y += 60

        # 分割线
        try:
            draw.line((W // 2 - 150, y, W // 2 + 150, y), fill="#ffaa44", width=2)
        except Exception:
            pass
        y += 40

        # ===== ⑤ 日期 + 农历 + 纪念日 =====
        _cal = self._取今日日历信息()
        _fs = self._安全字体("font_small")
        _fn = self._安全字体("font_normal")

        if _cal.get("date"):
            _line = f"📅 {_cal['date']}"
            if _cal.get("lunar"):
                _line += f"  农历 {_cal['lunar']}"
            try:
                _写文字((W // 2, y), _line, fill="white", font=_fs, anchor="ma")
            except Exception:
                _写文字((MARGIN, y), _line, fill="white")
            y += 40

        # ===== 5.5 二十四节气提示（cnlunar，失败静默）=====
        try:
            import cnlunar as _cnl_lot
            from datetime import datetime as _dt_lot
            _lunar_lot = _cnl_lot.Lunar(_dt_lot.now(), godType='8char')
            _term_lot = str(getattr(_lunar_lot, 'todaySolarTerms', '') or '')
            if _term_lot and _term_lot != "无":
                _写文字((W // 2, y), f"🌿 今日节气：{_term_lot}", fill="white", font=_fs, anchor="ma")
                y += 36
        except Exception:
            pass

        if _cal.get("memorial"):
            _ml = f"🚩 今天是【{_cal['memorial']}】"
            try:
                _写文字((W // 2, y), _ml, fill="yellow", font=_fn, anchor="ma")
            except Exception:
                _写文字((MARGIN, y), _ml, fill="yellow")
            y += 36
            if _cal.get("note"):
                try:
                    _写文字((W // 2, y), _cal["note"], fill="white", font=_fs, anchor="ma")
                except Exception:
                    _写文字((MARGIN, y), _cal["note"], fill="white")
                y += 36

        y += 30

        # ===== ⑤.1 距离下一个法定节假日倒计时（与签到统一：远程全挂时本地兜底，保证不断）=====
        _next_holiday = str(_cal.get("next_holiday") or "").strip()
        if _next_holiday:
            _nh = f"⏳ 距离下一个法定节假日{_next_holiday}"
            try:
                _写文字((W // 2, y), _nh, fill="#58a6ff", font=_fs, anchor="ma")
            except Exception:
                _写文字((MARGIN, y), _nh, fill="#58a6ff")
            y += 34
            y += 20

        # ===== ⑥ 抽签人（昵称为空或等于 ID 时显示「未知用户」）=====
        _nick = str(user_name or "").strip()
        if not _nick or _nick == str(user_id):
            _nick = "未知用户"
        _u = f"抽签人: {_nick} ({user_id})"
        try:
            _写文字((W // 2, y), _u, fill="#dddddd", font=_fs, anchor="ma")
        except Exception:
            _写文字((MARGIN, y), _u, fill="#dddddd")
        y += 60

        # ===== ⑦ 抽签结果（大号白色）=====
        _fb = self._安全字体("font_big")
        try:
            _写文字((W // 2, y), result_name, fill="white", font=_fb, anchor="ma")
        except Exception:
            _写文字((MARGIN, y), result_name, fill="white")
        y += 80

        # 结果下划线（保留原配色点缀）
        try:
            draw.line((W // 2 - 120, y, W // 2 + 120, y), fill=result_color, width=3)
        except Exception:
            pass
        y += 45

        # ===== ⑧ 签文（自动换行，防画出边界）=====
        # 用 textwrap 静态换行 + 行数/字符数双重上限，绝不进入循环递归
        try:
            _wrap_width = max(10, (W - MARGIN * 2) // 22)   # 按 22px 字宽估算
            _desc = str(result_desc or "").strip()
            _lines = textwrap.wrap(_desc, width=_wrap_width) or [""]
            _MAX_LINES = 8
            if len(_lines) > _MAX_LINES:
                _lines = _lines[:_MAX_LINES]
                _lines[-1] = _lines[-1][:max(0, _wrap_width - 1)] + "…"
                print("[抽签系统] ⚠️ 签文超过 8 行，已截断")
            # 硬保护：每行再截断一次，防 textwrap 在极端宽度下产出超长行
            _lines = [ln[:_wrap_width] for ln in _lines]
        except Exception as _e_wrap:
            print(f"[抽签系统] ⚠️ 签文换行失败，改用固定截断: {_e_wrap}")
            _lines = [str(result_desc or "")[:24]]

        for _ln in _lines:
            if y > H - 180:      # 超出安全区就截断，绝不画到边界外
                print("[抽签系统] ⚠️ 签文超出安全区，已截断")
                break
            _写文字((W // 2, y), _ln, fill="white", font=_fn, anchor="ma")
            y += 38

        y += 30

        # ===== ⑨ 运势值进度条 =====
        try:
            _bw, _bh = 560, 28
            _bx = (W - _bw) // 2
            _by = min(y, H - 200)
            draw.rectangle([_bx, _by, _bx + _bw, _by + _bh], fill="#333333")
            _fw = int(_bw * max(0, min(int(score), 100)) / 100)
            draw.rectangle([_bx, _by, _bx + _fw, _by + _bh], fill=result_color)
            _写文字((W // 2, _by + _bh + 30), f"运势值: {score}", fill="white", font=_fs, anchor="ma")
            y = _by + _bh + 80
        except Exception as _e_bar:
            print(f"[抽签系统] ⚠️ 进度条绘制失败（跳过）: {_e_bar}")

        # ===== ⑩ 底部时间 =====
        try:
            _写文字((W // 2, H - 70), f"抽签时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                      fill="#aaaaaa", font=_fs, anchor="ma")
            _写文字((W // 2, H - 40), "✨ 今日运势，次日重置 ✨",
                      fill="#888888", font=_fs, anchor="ma")
        except Exception:
            pass

        # ===== 保存 =====
        os.makedirs(self.temp_dir, exist_ok=True)
        filename = f"lottery_{lottery_type}_{user_id}_{int(time.time())}.png"
        filepath = os.path.join(self.temp_dir, filename)
        img.save(filepath, "PNG")
        print(f"[抽签系统] ✅ 图片已生成: {filepath}")

        return filepath, result_name, result_desc, score
    def get_lottery_types(self) -> str:
        """获取可用抽签类型"""
        lines = ["【🎋 抽签系统】", ""]
        for key, config in self.lottery_types.items():
            lines.append(f"  • {key}: {config['name']}")
        lines.append("")
        lines.append("📝 使用: !抽签 <类型>")
        lines.append("💡 示例: !抽签 daily")
        lines.append("")
        lines.append("✨ 每天每种签只能抽一次，结果当天固定")
        return "\n".join(lines)


# 全局实例
_lottery = None

def get_lottery():
    global _lottery
    if _lottery is None:
        _lottery = LotterySystem()
    return _lottery

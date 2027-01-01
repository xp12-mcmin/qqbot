import sys
import os
import json
import time
import builtins
import random
import asyncio
import aiohttp

# ==================== 授权验证 ====================
def _verify_module():
    """验证模块授权（静默，仅失败时报错）"""
    module_name = "ai_draw"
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
class AIDraw:
    def __init__(self):
        # 读取 Agnes 配置（config.json 的 api/api_url，兼容旧 zhipu 字段）
        _cfg = {}
        try:
            import os as _os
            _p = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "config.json")
            if _os.path.exists(_p):
                with open(_p, "r", encoding="utf-8") as _f:
                    _cfg = json.load(_f)
        except Exception:
            _cfg = {}
        # Agnes 密钥/地址（优先 api/api_url，兼容旧 zhipu 字段）
        self.api_key = str(_cfg.get("api") or os.environ.get("AGNES_API_KEY", "") or _cfg.get("zhipu_api") or "").strip()
        self.base_url = str(_cfg.get("api_url") or os.environ.get("AGNES_BASE_URL", "https://api.agnes-ai.cn/v1") or _cfg.get("zhipu_url") or "https://api.agnes-ai.cn/v1").strip().rstrip("/")
            
        self.draw_dir = "data/ai_images"
        os.makedirs(self.draw_dir, exist_ok=True)

        # 画图模型名：统一从 config.json（MODEL_DRAW）读取，缺失回退默认并打印 warning
        try:
            import model_config as _mc
            self.model = _mc.获取模型名("draw")
        except Exception:
            self.model = "agnes-image-2.5-flash"

    async def _do_draw(self, prompt: str) -> tuple:
        """执行单次绘画请求（调用智谱 API）"""
        if not self.api_key:
            return False, "未配置 Agnes API 密钥（config.json 的 api 字段）"

        try:
            url = f"{self.base_url}/images/generations"
            headers = {
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json"
            }
            payload = {
                "model": self.model,
                "prompt": prompt,  # 直接把传进来的（通常是英文）塞进去
                "size": "1024x1024"
            }
            
            timeout = aiohttp.ClientTimeout(total=180, connect=30)
            connector = aiohttp.TCPConnector(force_close=True)
            
            async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
                print(f"[AI绘画] 正在请求 Agnes Image 接口（{self.model}）...")
                async with session.post(url, json=payload, headers=headers) as resp:
                    if resp.status != 200:
                        text = await resp.text()
                        print(f"[AI绘画] 接口报错: HTTP {resp.status} - {text[:100]}")
                        return False, f"接口报错: {resp.status}"
                    
                    data = await resp.json()
                    img_data = data.get("data", [])
                    if not img_data or not img_data[0].get("url"):
                        return False, "未获取到图片 URL"
                    
                    img_url = img_data[0]["url"]
                    
                    async with session.get(img_url, timeout=aiohttp.ClientTimeout(total=60)) as img_resp:
                        if img_resp.status != 200:
                            return False, f"图片下载失败: HTTP {img_resp.status}"
                        
                        filename = f"ai_draw_{int(time.time())}_{random.randint(1000,9999)}.png"
                        filepath = os.path.join(self.draw_dir, filename)
                        
                        with open(filepath, 'wb') as f:
                            f.write(await img_resp.read())
                        
                        print(f"[AI绘画] ✅ 图片已保存: {filepath}")
                        return True, filepath
                        
        except asyncio.TimeoutError:
            print("[AI绘画] ❌ 请求超时：服务器排队太久")
            return False, "服务器排队超时，请稍后再试"
        except Exception as e:
            print(f"[AI绘画] ❌ 异常: {e}")
            return False, str(e)
    
    async def draw(self, prompt: str) -> tuple:
        """对外暴露的画图接口"""
        # 主程序已经用过 AI 优化了 Prompt，这里直接交给 _do_draw 即可
        return await self._do_draw(prompt)

_ai_draw = None

def get_ai_draw():
    global _ai_draw
    if _ai_draw is None:
        _ai_draw = AIDraw()
    return _ai_draw

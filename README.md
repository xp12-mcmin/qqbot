# ☁️ 云朵机器人 (YunDuo)

![GitHub stars](https://img.shields.io/github/stars/xp12-mcmin/qq-robot)
![GitHub license](https://img.shields.io/github/license/xp12-mcmin/qq-robot)
![Python](https://img.shields.io/badge/Python-3.10%2B-blue)
![Agnes](https://img.shields.io/badge/AI-Agnes%202.5%20Flash-green)
![Zhipu](https://img.shields.io/badge/AI-Zhipu%20CogView-orange)

**云朵（YunDuo）** 是一个功能极其丰富的轻量级 QQ 机器人，支持 **QQ 官方 API 模式**（群聊为主；频道 Guild 功能正在开发中）与 **OneBot 协议**（兼容保留）。双核 AI 对话（Agnes + 智谱）、自动联网搜索、点歌、防撤回（支持图/音）、婚姻系统等多种功能。

> ⚠️ **频道（Guild）功能正在开发中**，目前不可用属正常现象，完成时间未知，请耐心等待。

**🚫 该项目禁止使用 LLBot 链接！检测到 LLBot 进程将自动拒绝运行。**

---

## 📦 运行方式

> ⚠️ **重要更新**：SnowLuma (SL) 与 NapCat 均已停止维护（"跑路"），**本项目已全面切换到 QQ 官方 API 模式**。
> OneBot 协议（第三方框架）作为兼容保留仍可使用，但**不保证后续损坏会修复**。

| 方式 | 说明 | 状态 |
|------|------|------|
| **QQ 官方 API（推荐）** | 直接走腾讯官方接口（群聊为主；频道 Guild 开发中，暂不可用） | ✅ 主力，持续维护 |
| **OneBot / 第三方框架（兼容保留）** | 兼容 NapCat/SL 等 OneBot 协议，保留原有 WebSocket/HTTP 逻辑 | ⚠️ 仍可用，但不保证损坏后会修复 |

> ℹ️ **OneBot 模式**：若仍使用 OneBot 框架，请确保 WebSocket 端口为 `8765`，HTTP 端口为 `3000`，QQ 版本 `40768+`。
>
> ⚠️ **本项目内置 LLBot 进程检测**，若检测到原版 LLBot 运行会自动清理。

---

## 📋 核心功能列表

### 🧠 双核 AI 引擎 (Agnes + 智谱)
- **高智商聊天**：接入 Agnes 2.5 Flash，支持多轮对话记忆与上下文理解。
- **自动联网搜索**：AI 自动判断是否需要实时信息，若需要则调用智谱搜索并总结，告别 AI 胡说八道。
- **AI 内容审核（文字 + 图片，手动开关）**：`!AI审核 开启/关闭` 一键同时开关文字与图片审核。
  - **文字审核**：本地词库硬匹配 + AI 语义兜底双层分流（简体本地秒查，繁体/生僻/谐音黑话交 AI）。
  - **图片审核**：多模态视觉大模型判断违规。
  - 全程异步后台执行，**绝不卡主线程**；同用户 1s 防抖防刷 AI 接口。
- **性格系统**：支持多种性格切换，每个群可独立设置。
- **🪐 赛博养成系动态人格**：基于本地 `data/memory.json` 记忆，AI 会记住每个用户（互动次数、关系状态、记忆摘要），并随互动自动成长（陌生→友好→亲密），动态调整语气与称呼。每轮对话后台自动复盘更新记忆。
- **安全过滤**：本地词库拦截 + 视觉大模型审核双重防护。

### 🎨 AI 绘画 (智谱 CogView)
- 接入智谱 CogView 画图接口。
- 异步后台画图，**绝不卡死主线程**。
- 自动优化提示词，支持二次元/写实等风格。

### 🎵 点歌功能
- 直连 QQ 音乐官方底层接口，支持 320k 高音质解析。
- 直接让 QQ 服务器代劳转码，无需本地 FFmpeg 环境。（注：B 站视频下载功能建议保留本地 FFmpeg 环境以备合并流使用）
- 发送歌曲封面图和详情链接。
- 内置用户级与群聊级 30 秒双重冷却防刷机制。

### 🛡️ 防撤回系统 (媒体级)
- 消息撤回保护。
- **支持文字、图片、语音（点歌）的全方位缓存与反撤回重发**。
- 保护特定用户/群，自动重发被撤回的消息。

### 其他功能
- 💑 婚姻系统（今日老婆、结婚/离婚、夫妻榜）
- ❤️ 好感度系统（签到、商店、称号、排行榜）
- 📅 自动打卡（每日 00:00）
- 🎋 抽签系统（运势、财运、姻缘等）
- 🎉 入群欢迎（图文一条消息：本地图片经官方素材管理转为 `qqbot-media://` 引用，与欢迎语在**同一条 Markdown 消息**内发出，失败自动降级纯文本）
- 📝 改名功能、黑名单管理、阴阳库、群管理、刷屏检测等。

### 📡 官方 API 模式（群聊为主；频道 Guild 开发中）
- **底层协议**：直接走 QQ 官方 API（免第三方框架）。
- **官方事件**：群聊 @/全量消息、私聊、入群审批、群成员加入（欢迎）等。
- **官方接口**：撤回（DELETE 群消息）、禁言（`restrict_chat_setting` / `mute_expire_at`）。
- > ⚠️ **频道（Guild）功能正在开发中**，目前不可用属正常现象，完成时间未知。

### 🛡️ 官方模式防刷屏 & 处罚优化
- **防刷屏**：同一用户 10s 内 >5 条、连续 ≥3 条复读、20s 内 >3 条 @ 骚扰 → 首次警告、二次官方禁言 1 分钟；AI/默认管理员白名单跳过；退群/定时自动清理缓存。
- **后台化**：违禁词检测、撤回、禁言、警告、消息发送全部 `asyncio.create_task` 后台执行，网络慢/重试**绝不卡主线程**。
- **重试机制**：撤回/禁言官方接口最多重试 3 次（每次等 1 秒）；遇「无权限 / 参数错误 / 消息过期」等确定性错误**立即放弃，不空转重试**。

---

## 🚀 安装指南

### 环境要求
- Python 3.10+
- **QQ 官方 API 模式**（推荐）：需配置官方机器人的 AppID / Secret / Token（见 config.json）
- **OneBot 模式（可选）**：若用第三方框架，无需额外环境；但框架已停止维护，不保证兼容
- *无需安装 Ollama 或 FFmpeg*（AI 走云端 API，音频由 QQ 自动处理）

### 1. 克隆项目
```bash
git clone https://github.com/xp12-mcmin/qq-robot.git
cd qq-robot
```

### 2. 安装依赖
```bash
pip install -r requirements.txt
```
核心依赖：
```bash
pip install websockets aiohttp flask requests pillow psutil
```

### 3. 配置文件（极重要）
本项目所有密钥均从同目录下的 **`config.json`** 读取（已彻底废弃环境变量配置）。

首次启动会自动生成/读取 `config.json`。可手动创建的配置项如下（按需填写，缺失项用默认值/空值）：

| 配置键 | 说明 | 示例 |
|--------|------|------|
| `api` | Agnes API 密钥 | `sk-xxxxxxxx` |
| `api_url` | Agnes 接口地址 | `https://api.agnes-ai.cn/v1` |
| `zhipu_api` | 智谱 API 密钥（搜索 + 画图） | `6fd689xxxxxxxx` |
| `zhipu_url` | 智谱接口地址 | `https://open.bigmodel.cn/api/paas/v4` |
| `XP12_VISION_API_KEY` | 视觉审核大模型密钥（图片拦截） | `sk-xxxxxxxx` |
| `XP12_VISION_BASE_URL` | 视觉审核接口地址 | `https://api.openai.com/v1` |
| `XP12_VISION_MODEL` | 视觉审核模型名称 | `gpt-4o` |
| `QQ_OFFICIAL_APP_ID` | 官方机器人 AppID | `1906438893` |
| `QQ_OFFICIAL_APP_SECRET` | 官方机器人 AppSecret | `xxxxxxxx` |
| `QQ_OFFICIAL_BOT_QQ` | 官方机器人 QQ | `4010985066` |
| `BOT_MODE` | 运行方式（`1_1`群聊 / `1_2`频道(开发中) / `1_3`双端(开发中) / `2`OneBot） | `1_3` |
| `AUTO_MINIMIZE` | 启动后自动最小化窗口（true/false） | `false` |
| `AI_MODERATION_ENABLED` | AI 审核全局开关（true/false） | `false` |
| `GIT_UPDATE_URL` | （可选）自更新远端地址 | `https://github.com/.../xxx.git` |
| `GIT_UPDATE_BRANCH` | （可选）自更新拉取分支 | `main` |
| `DEV_MODE` | 开发者热重载模式（`1` 开启） | `1` |

> ⚠️ 旧版曾使用系统环境变量（`api` / `api_url` / `zhipu_api` / `XP12_VISION_*` 等）。现已全部改为读取 `config.json`；代码里保留了环境变量兜底（缺失配置时回退），但**以 config.json 为准**，建议统一放进配置文件。

### 4. 配置运行方式

**方式 A：QQ 官方 API（推荐）**
- 在 `config.json` 配置 `BOT_MODE`（如 `1_1` 群聊 / `1_2` 频道(开发中) / `1_3` 双端(开发中)）及官方机器人凭证。
- 首次启动会弹出终端向导，选择官方 API 模式即可。

**方式 B：OneBot / 第三方框架（兼容保留，不保证维护）**
| 配置项 | 值 |
|--------|-----|
| WebSocket 端口 | `8765` |
| HTTP API 端口 | `3000` |
| WebHook 地址 | `http://127.0.0.1:8766` |
| QQ 版本 | **建议锁定兼容版本（如 9.9.26）** |

### 5. 运行机器人
```bash
python 云朵主程序彩色日志版.py
```
> 💡 如果你的入口文件名为 `云朵主程序.py`，请将其重命名为 `云朵主程序彩色日志版.py`，或相应修改上方命令。

---

## 📝 常用命令

### 基础命令
| 命令 | 说明 |
|------|------|
| `@机器人 + 消息` | AI聊天（自动记忆） |
| `!记忆状态` | 查看AI记忆状态 |
| `!清除我的记忆` | 清除个人对话记忆 |
| `!搜索记忆 <关键词>` | 搜索历史对话 |
| `!上一句` | 查看自己刚才说的话 |
| `申请管理员` | 申请成为AI管理员 |

### 🤖 AI 审核（AI管理员）
| 命令 | 说明 |
|------|------|
| `!AI审核 开启` | 同时开启文字 + 图片 AI 审核（并保存到 config） |
| `!AI审核 关闭` | 同时关闭文字 + 图片 AI 审核 |
| `!AI审核` | 查看当前 AI 审核状态（文字/图片开关、模型、防抖） |
| `!违禁词 AI审核 开启/关闭` | 等效命令（并入违禁词体系） |

> 💡 AI 审核默认关闭（节省 Token）。开启后文字走「本地词库 → AI 语义兜底」分流，
> 图片走多模态视觉审核；全部异步后台执行不卡主线程，同用户 1s 防抖。

### 🎵 点歌命令
| 命令 | 说明 |
|------|------|
| `点歌 <歌曲名>` | 搜索并发送歌曲 |
| `!点歌 <歌曲名>` | 同上 |

### 🎬 B站视频搜索
| 命令 | 说明 |
|------|------|
| `搜视频 <关键词>` | 搜索 B 站视频，列出前 10 个结果供交互选择 |
| `回复数字 (1-10)` | 选择下载并发送视频（超过 10 分钟仅发送链接） |

### 💑 婚姻系统
| 命令 | 说明 |
|------|------|
| `今日老婆` | 随机抽取今日老婆（每天一次） |
| `结婚 @对方` | 和对方结婚（双方需单身） |
| `离婚` | 解除婚姻关系 |
| `配偶` | 查询自己的配偶 |
| `夫妻榜` | 查看本群夫妻排行榜 |

### ❤️ 好感度
| 命令 | 说明 |
|------|------|
| `!签到` | 每日签到 |
| `!好感度 (@用户)` | 查看好感度 |
| `!好感榜` | 查看本群排行榜 |
| `!商店` | 查看商店商品 |
| `!购买 <商品ID>` | 购买商品 |
| `!设置称号 <称号>` | 设置专属称号 |

### 🎋 抽签系统
| 命令 | 说明 |
|------|------|
| `!抽签` | 随机抽取每日运势签 |
| `!抽签 daily` | 每日运势签 |
| `!抽签 fortune` | 财运签 |
| `!抽签 love` | 姻缘签 |
| `!抽签 work` | 事业签 |
| `!抽签 study` | 学业签 |

### 🎉 入群欢迎（管理员）
| 命令 | 说明 |
|------|------|
| `!欢迎配置` | 查看欢迎配置 |
| `!开启欢迎` | 开启本群欢迎 |
| `!关闭欢迎` | 关闭本群欢迎 |
| `!设置欢迎 <消息>` | 设置本群欢迎语 |
| `!欢迎开关 开/关` | 全局开关（AI管理员） |

> 💡 官方 API 模式下，新成员入群会自动发送**图文一条消息**：默认图 `data/assets/ENDFIELD_SHARE_1792681693.png` + 欢迎语（含 @新人、进入时间、群规提示）。图片经官方「素材管理」上传换取 `qqbot-media://` 引用后内嵌进 Markdown，图片与文字在**同一条消息**里；任一步失败会自动降级为纯文字欢迎，不会崩溃。

### 🪐 AI 性格培养（申请 / 审批）
| 命令 | 说明 |
|------|------|
| `!申请ai性格培养` | 群管申请开启本群 AI 培养（**需群主/管理员**） |
| `!同意ai培养` | 开发者：通过本群申请并加入白名单 |
| `!拒绝ai培养` | 开发者：拒绝并清空本群申请 |
| `!培养申请列表` | 开发者：查看所有待审批申请 |

> 💡 **群管判定**：按官方 `author.member_role` 判断（`owner`=群主 / `admin`=管理员），非群管申请会直接拒绝；开发者本人不受限。
>
> 💡 **审批流程**：群管发送申请后写入 `data/memory_apply.json`（状态「待审批」），并**自动私聊推送**给所有开发者（`DEFAULT_ADMINS`），推送内容包含**群openid、群号、申请人、申请时间与可用指令**。开发者在目标群发送 `!同意ai培养` 即把该群 openid 加入白名单 `data/ai_memory_groups.json`。
>
> 💡 **记忆写入双校验**：每次写 `memory.json` 前会先校验①本群是否在培养白名单、②该消息是否命中违禁词。任一不通过则**不写入记忆**（命中违禁词直接拦截）。

### 🎭 AI性格
| 命令 | 说明 |
|------|------|
| `!本群性格` | 查看本群当前性格 |
| `!本群切换 猫娘/默认` | 切换本群性格 |
| `!本群恢复` | 恢复跟随全局 |
| `!全局切换 猫娘/默认` | 设置全局默认性格（管理员） |

### 📝 改名功能（管理员）
| 命令 | 说明 |
|------|------|
| `!改名 @对方 <新名字>` | 修改群成员名片 |
| `改我名 <新名字>` | 修改机器人自己的名字（AI管理员） |

### 🛡️ 防撤回（管理员）
| 命令 | 说明 |
|------|------|
| `!防撤回添加 <群号>` | 添加目标群 |
| `!防撤回移除 <群号>` | 移除目标群 |
| `!防撤回清空 <群号>` | 清空群缓存 |
| `!防撤回开关 开/关` | 开关防撤回 |
| `!保护账号 添加 <QQ>` | 添加保护账号 |
| `!保护账号 移除 <QQ>` | 移除保护账号 |

### 🔧 管理命令（管理员）
| 命令 | 说明 |
|------|------|
| `!禁言 <QQ> [分钟]` | 禁言成员 |
| `!解禁 <QQ>` | 解除禁言 |
| `!ban <QQ> [原因]` | 封禁用户 |
| `!unban <QQ>` | 解封用户 |
| `!ban-g <群号>` | 拉黑整个群 |
| `!unban-g <群号>` | 解禁整个群 |
| `!批准申请 <QQ>` | 批准管理员申请 |
| `!审核 防人机 开/关` | 防人机验证（**群主/群管/开发者**，新人点击按钮解禁） |
| `!申请ai性格培养` | 群管申请开启本群 AI 性格培养 |
| `!同意ai培养` / `!拒绝ai培养` | 开发者审批培养申请 |
| `!培养申请列表` | 开发者查看待审批申请 |
| `!状态` / `/状态` | 查看机器人运行状态（管理员显示完整面板） |

---

## 🛡️ 安全与封杀声明

**本项目永久拒绝 LLBot 框架！**

程序启动时会自动检测运行环境中是否存在 `llbot` 进程：
- ✅ 检测到 LLBot → **拒绝启动并清理**
- ✅ 未检测到 LLBot → 正常运行

> "申请你大爷" —— 来自本项目的态度声明

**安全机制：**
本项目内置双进程看门狗：
- 检测到 LLBot 进程 → 自动清除
- 看门狗A被关闭 → 看门狗B自动重启
- 窗口关闭按钮被禁用，无法手动退出

---

## 📝 更新日志

- **🪐 赛博养成系动态人格**：新增基于 JSON 记忆（`data/memory.json`）的动态情感养成。AI 会记住每个用户（互动次数、关系状态、记忆摘要），随互动次数自动成长（陌生→友好→亲密），动态调整语气与称呼；每轮对话后台自动复盘更新记忆。
- **🔧 配置改为 config.json 读取**：所有密钥/配置从 `config.json` 读取（废弃环境变量），保留旧 env 兜底；`config.json` / `memory.json` 等均被 `.gitignore` 忽略，不会上传到 Git。
- **⚙️ 稳定性加固**：获取 Token、群文本发送均改为 30s 超时 + 3 次重试，超时静默降级不再崩溃；`!unban`/`!ban` 支持任意长度纯数字 ID 与字母+数字混合 ID；修复 `DEFAULT_ADMINS` 作用域冲突。
- **🛡️ 辱骂防御仅 @ 机器人触发**：只对明确 @ 机器人的消息生效，全量普通消息不再误杀；非群管理员（HTTP 11703）时静默降级不拉黑。
- **🧹 移除 30 分钟定时重置**：彻底清理每 30 分钟强制重置 AI 记忆与模板的后台线程及回调，重启后不再出现「定时重置」日志。
- **📊 新增 /状态 指令（权限分级）**：普通用户仅显示运行时长；默认管理员显示完整面板（运行时长 / 内存 / 模型 / 记忆库用户数 / 连接状态）。
- **📜 彩色日志系统**：`logger.py` 基于 `RotatingFileHandler`（单文件 10MB、备份 5 份，`data/logs/bot_runtime.log`），控制台 INFO 绿 / WARNING 黄 / ERROR 红（ANSI 彩色，Windows 自动激活），全程非阻塞。
- **☁️ 更名为「云朵 YunDuo」**：日志器名称、状态面板标题、默认人设自称、帮助图标题等显示文案统一改为「云朵／YunDuo」；配置键（`config.json`）、文件路径、授权键名一律保持原样，不影响读取。
- **📄 主程序文件更名**：入口脚本 `qai主程序彩色日志版.py` → `云朵主程序彩色日志版.py`（无任何模块 import 它，改名安全），同步更新防篡改守护的保护清单与 README 运行命令。
- **🐛 修复违禁词重复处罚**：全量群消息的本地词库命中后不再重复走 AI 审核（`_bw_hit` 门控），并按 `message_id` 去重（`_penalized_msg_ids`），同一条消息只会被撤回/警告一次。
- **🔕 禁言容错与辱骂防御调整**：所有禁言统一走重试入口，遇 `11703`（机器人不是群管理员）等确定性错误**立即放弃、不自动重试**；辱骂防御恢复为**不禁言**，命中即撤回 + 直接拉黑 + 警告。
- **🐛 修复拉黑 API 崩溃**：`ai_personality` 与主程序统一改用 `SimpleBlacklist` 的 `ban_user`/`unban_user`（原 `add_user`/`remove_user` 不存在导致 `AttributeError`），并兼容多种黑名单 API 与文件回退。
- **🐛 修复 `/ban @用户` 失效**：@ 提及会在文本提取时被剥离，导致 `!ban` 只剩命令词而报「格式错误」；现改为先从原始消息提取 @ 目标再判断参数，`!ban @用户` / `!unban @用户` 直接生效。
- **🖼️ 图文入群欢迎（图片+文字同一条消息）**：新增 `发送图文入群欢迎(群openid, 新人openid)`，全程 aiohttp 异步。走官方 **素材管理** 链路：`POST /v2/media-images/prepare` → `PUT` 直传 → `POST /v2/media-images/complete` 拿到 `qqbot-media://image/v1/<token>` 引用，再用 **一条** `msg_type=2` Markdown 消息把图片和欢迎语一起发出（`![欢迎 #440px #220px](qqbot-media://...)` + 文字）。任一步失败依次降级：Markdown 纯文 → `msg_type=0` 纯文本，绝不崩溃。默认图 `data/assets/ENDFIELD_SHARE_1792681693.png`（2.14MB，已入库）。
- **🐛 修复 `!画图` 在官方模式崩溃**：删除残留的裸 `import subprocess`（违反异步要求），新增 `_发送群文本双模式` / `_发送群图片双模式`（官方 API / OneBot 通用，`websocket` 为 `None` 时不再崩），`!画图` 在官方模式可正常出图；同时给 `改我名`、成员角色查询补齐 `None` 防护。
- **🐛 修复入群欢迎 `NoneType can't be awaited`**：`_handle_group_increase` 是同步函数，事件处理处误加了 `await`，导致欢迎任务被打断；已移除该 `await`。
- **🐛 修复群 openid 带 `group_` 前缀导致 11321**：新增 `清洗群openid()` 自动去掉旧缓存遗留的 `group_` 前缀（官方真实 openid 无前缀，带前缀调用发送接口会返回 `11321 请求Query参数group_id无效`），已接入注册映射、文本/图片/Markdown 发送、图文欢迎等全部出口；顺带修复富媒体上传 `PUT` 未设超时导致的 `WinError 121`。
- **🪐 新增 AI 性格培养申请/审批体系**：`ai培养.py` 管理申请表（`data/memory_apply.json`）与白名单（`data/ai_memory_groups.json`）。群管 `!申请ai性格培养` → 写入待审批并**私聊推送开发者**（含群openid、群号、申请人、时间、可用指令）；开发者 `!同意ai培养` / `!拒绝ai培养` / `!培养申请列表`。群管权限按官方 `author.member_role`（owner/admin）判定，非群管拒绝。记忆写入前强制校验「本群在白名单」+「未命中违禁词」，任一不通过不写入。
- **📖 帮助补全**：新增 `!帮助 19`（AI性格培养）分类，主菜单同步；`!状态` 等此前遗漏的指令已补入帮助页。
- **🚦 指令按环境隔离**：`被踢通知` / `退群群发` 等依赖 OneBot 群成员减少(notice)事件与 WebSocket 私聊的指令，在官方 API 模式（`BOT_MODE=1_1/1_2/1_3`）下**不再出现在帮助菜单**，发送时直接回复「☁️ 抱歉，当前为官方 API 模式，该指令仅限 OneBot 框架使用。」；OneBot 模式（`BOT_MODE=2`）下功能完全保留。
- **🔐 防人机验证**：新增 `!审核 防人机 开/关`（仅群主/管理员/开发者可操作，非管理回复「❌ 无权操作」），状态按群 openid 持久化到 `data/group_audit_config.json` 的 `anti_bot` 字段。开启后新人进群自动发送《终末地》图文验证消息（含「**点击验证**」回调按钮），**延迟 1 秒**后调用 `restrict_chat_setting` 套 30 天禁言；新人**点一下按钮即验证**（无需发消息），或发送「验证」兜底，立即解禁（`mute_expire_at=0`）并回复「☁️ 验证通过，欢迎入驻。」。关闭时只发普通图文欢迎、不禁言。
  - 按钮遵循官方群聊 keyboard 规范：`keyboard.content.rows[].buttons[]`（`id` 与 `content` 互斥，只传 `content`；`click_limit` 已废弃；`enter`/`reply` 仅单聊生效均不传）。
  - 按钮为**回调按钮** `action.type=1`（点击直接回调后台，不往输入框塞字）；平台推送 `INTERACTION_CREATE` 事件（需订阅 `1<<26` intent），机器人 `PUT /interactions/{id}` 回传 `{"code": 0}` 完成 3 秒内响应。
  - 幂等保护：同一群+成员 30 秒内只处理一次，重复触发仅回传交互、不再重复解禁/重复发欢迎语。
- **🐛 修复记忆库 `name 'data' is not defined`**：`_memory_update_bg` 闭包内直接引用外层 `data`/`group_id` 导致 `NameError`，记忆写入一直失败；改为在创建任务前预先算好群 openid 并通过闭包局部变量传入。

---

## 📄 免责声明

1. 本程序仅供学习交流使用，请勿用于商业目的。
2. 本程序仅作为技术演示，不提供任何歌曲资源。
3. 歌曲搜索和下载来源为第三方 API，版权归原作者所有。
4. 用户应遵守相关法律法规，自行承担使用本程序带来的风险。
5. 开发者不对因使用本程序造成的任何损失或法律责任负责。
6. 请勿滥用本程序，合理使用各项功能。

**使用本程序即表示您已阅读并同意上述条款。**

---

## 📜 开源协议

本项目基于 **MIT License** 开源。

```
MIT License

Copyright (c) 2026 xp12-mcmin (云朵 YunDuo)

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

**简要说明：**

| 允许 ✅ | 要求 ⚠️ | 禁止免责 ❌ |
|--------|---------|------------|
| 自由使用、修改、分发 | 必须保留版权声明和许可声明 | 作者不承担任何担保责任 |
| 商业使用 | 修改后需注明改动 | 作者不对使用后果负责 |
| 私有/闭源衍生 | — | — |
| 再授权（sublicense） | — | — |

> 完整协议文本见仓库根目录 [LICENSE](LICENSE) 文件。

---

## 🙏 致谢

**QQ 接入方式：**
- **QQ 官方 API** - 当前主力接入方式（群聊为主；频道 Guild 功能开发中，暂不可用）
- [OneBot 协议（兼容保留）](https://onebot.dev/) - SnowLuma / NapCat 等第三方框架已停止维护，仅作兼容保留，不保证后续修复

**AI 模型支持：**
- [Agnes AI](https://www.agnes-ai.cn/) - 双核引擎主力，提供高智商多轮对话
- [智谱 AI](https://open.bigmodel.cn/) - 联网搜索与 AI 绘画
- 视觉大模型（OpenAI 兼容接口）- 图片内容安全审核

---

**⭐ 如果觉得有用，请给个 Star！**
```
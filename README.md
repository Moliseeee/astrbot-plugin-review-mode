# AstrBot 消息审核插件

让模型先拟回复，由你决定发送、修改还是跳过。插件会把待审消息按小时汇总到审核会话，适合想集中处理微信消息的人。

**先确认消息流向。** 审核模式开启后，插件会把进入待审队列的消息正文和来源信息发给配置的模型接口。消息与建议保存在本地队列，日志中也可能包含消息片段。请核对模型服务、审核会话和数据目录的访问权限。

## 第一次使用

1. 确认已安装 AstrBot 和 `aiohttp`，按下方步骤加载插件。对照[配置项](_conf_schema.json)填写入口平台、审核平台、管理员和模型接口。
2. 在测试会话发送一条无敏感内容的消息。到审核通道输入 `队列`，核对来源和建议。首次测试可以用 `跳过`，无需等到整点。
3. 有多条待审消息时，先查队列，再用 `发 编号` 选择具体消息。单独输入 `发` 或 `改：内容` 会操作当时最新的待审消息。

审核仅覆盖插件拦截到的消息。关闭 `review_enabled`、入口平台 ID 不匹配或消息未触发拦截时，后续处理由 AstrBot 和其他插件决定。详见[消息处理代码](main.py)。

## ✨ 功能特性

| 特性 | 说明 |
|---|---|
| 🛡️ 消息拦截审核 | 私聊消息、群聊 @bot 消息进入待审队列，生成 AI 建议回复 |
| 人工审核 | 待审消息按管理员指令处理，汇总发往配置的审核会话 |
| ⏰ 每小时汇总推送 | 审核通知不逐条实时弹送——**每小时整点**把该小时内所有待审消息拼成一条 📬 汇总推送 |
| 🔕 无消息不打扰 | 1 小时内没有新通知 → 不推送；推送过的消息打 `notified` 标记，**永不再推** |
| 🌙 夜间免打扰 | 23:00–07:00 消息进队列但不推送（可配置），早上统一查看 |
| 🔁 失败自动补推 | 汇总推送失败标记 `push_failed`，号主下次发消息时自动以汇总形态重推 |
| 🎓 学习打卡 | 记录每日学习时长（考研/备考场景） |
| 📋 群聊 AI 总结 | `总结 关键词` 自动拉取群消息并生成话题/待办总结 |
| 🔌 全部可配置 | 平台 ID、管理员 ID、LLM 地址/key、人设口吻均通过 `_conf_schema.json` 配置 |

## 🏗️ 架构

```
联系人/群聊 → 微信 → 消息平台(inbound) → AstrBot → 本插件拦截
                                                  │
                                                  ├─ 调用 LLM 生成建议回复
                                                  ├─ 存入待审队列 review_queue.json
                                                  └─ 每小时整点汇总推送 → 号主（审核平台会话）
                                                        │
                                                        ▼
                                        号主回复指令：「发」「改：xxx」「跳过」…
                                                        │
                                                        ▼
                                        bot 按号主决定发送回复（或忽略）
```

- **inbound 平台**：微信消息入口（如 aiocqhttp 桥接的 `wechat_bridge`）
- **审核平台**：号主与 bot 的会话所在平台（如微信 iLink 官方接口的 `weixin_personal_horh`）
- 两个平台可以是同一个，也可以是不同的（本项目实际部署就是微信消息走 bridge、审核走 iLink 官方 bot 会话）

## 安装与加载

1. 将本目录放入 AstrBot 的插件目录（Linux 默认 `/root/data/plugins/astrbot_plugin_review_mode/`）
2. 重启 AstrBot：`systemctl restart astrbot.service`
3. 验证加载：`GET /api/plugin/get` 应出现本插件；`GET /api/plugin/source/get-failed-plugins` 应为空
4. 在仪表盘插件配置页填写配置（见下表）

## ⚙️ 配置说明（_conf_schema.json）

| 配置项 | 必填 | 说明 |
|---|---|---|
| `inbound_platform` | ✅ | 消息入口平台实例 ID（如 `wechat_bridge`） |
| `review_platform` | ✅ | 审核通道平台实例 ID（如 `weixin_personal_horh`） |
| `admin_ids` | ✅ | 号主平台用户 ID，多个用逗号分隔（审核通知发往第一个） |
| `review_chat_id` | 可选 | 审核消息发送目标会话 ID，留空自动用 `admin_ids[0]` |
| `llm_api_base` | ✅ | 完整的聊天请求地址，包含 `/v1/chat/completions` 等实际接口路径 |
| `llm_api_key` | ✅ | LLM API Key |
| `llm_model` | ✅ | 模型名 |
| `owner_name` | 可选 | 号主称呼，AI 以号主口吻生成建议 |
| `bot_name` | 可选 | bot 昵称，用于指令文案 |
| `quiet_hours` | 可选 | 夜间免打扰时段，如 `23-7` |
| `review_enabled` | 可选 | 总开关，关闭后完全不拦截、正常自动回复 |

> 💡 平台实例 ID 不等于平台类型名！用 `event.get_platform_id()` 获取实际实例 ID（详见下方踩坑记录 #3）。

## 📖 号主指令（在审核通道会话中回复）

```
📬 审核相关：
「发」— 发送最新一条的建议回复
「发 编号」— 发送指定编号（如 发 a1b2c3d4）
「改：内容」— 直接向最新待审消息的原会话发送自定义内容（如 改：好的，晚上见）
「跳过」— 忽略最新一条
「跳过 编号」— 忽略指定编号
「队列」— 查看待审核列表
「清空」— 清空全部待审核

🎓 学习 & 效率：
「打卡」— 记录今日打卡
「打卡 3小时」— 记录学习时长
「总结 关键词」— AI 总结群聊（如 总结 麦当劳）
「状态」— 查看系统状态

💬 其他：
「指令」— 查看完整指令大全
直接发消息 = 和 bot 正常聊天
```

> 如果显示「发送失败」，请先检查原会话。当前实现会把这次发送操作对应的队列项标为已处理，即使发送未成功。

## 🔄 工作流程

1. 联系人给 bot 发消息（或群聊 @bot）→ 插件拦截，`event.stop_event()` 阻止 LLM 自动回复
2. 异步调用 LLM 生成建议回复，存入待审队列
3. **每小时整点**向号主推送一条汇总审核通知（该小时内所有待审消息拼在一起）：
   ```
   📬 审核汇总（2 条待审）
   ────────
   【私聊·张三】张三
   📩 在吗？周末出来吃饭吗
   💡 建议：在的！周末可以呀，你想吃啥
   ⏰ 08-28 18:00
   ────────
   【私聊·李四】李四
   📩 明天开会别忘了
   💡 建议：收到，明天几点？
   ⏰ 08-28 18:30
   ────────
   （已转给你，未代发。回复「跳过」忽略，回复「发 N」代发）
   ```
   - 1 小时内没有新消息 → 不推送
   - 推送成功后各消息打 `notified` 标记，之后整点不再重复推送
4. 号主回复「发」→ bot 将建议回复发给原联系人；「改：xxx」→ 发送修改版；「跳过」→ 忽略

## 📝 版本记录

| 版本 | 说明 |
|---|---|
| v1.1.0 | 审核通知改为**每小时汇总推送**：整点聚合待审消息为一条通知；无新消息不推；推送过的标记 `notified` 永不再推；补推同样走汇总形态 |
| v1.0.0 | 首个公开版本：消息拦截审核、AI 建议、待审队列、夜间免打扰、失败自动补推、学习打卡、群聊总结 |

## 🕳️ 踩坑记录（部署必看）

以下 Bug 都是本项目实战中踩过、已修复的真实坑：

### 1. `_conf_schema.json` 必须是扁平对象
错误写法 `{"schemaVersion": 1, "items": []}` 会在加载时报 `'int' object is not subscriptable`（AstrBot 对每个顶层 value 执行 `v["type"]`）。正确格式：
```json
{
  "review_enabled": {
    "description": "审核模式开关",
    "type": "bool",
    "default": true
  }
}
```

### 2. `__init__` 的 config 参数必须是可选
`def __init__(self, context, config=None)`——AstrBot 只在存在 `_conf_schema.json` 时才传入 config，缺省参数会报 `missing 1 required positional argument`。

### 3. `get_platform_name()` ≠ `get_platform_id()`（最隐蔽）
`event.get_platform_name()` 返回**平台类型名**（如 `weixin_oc`），不是**平台实例 ID**（如 `weixin_personal_horh`）。用类型名匹配实例 ID 永远不相等 → 监听器静默失效，消息从不被拦截。**必须用 `event.get_platform_id()` 做实例匹配。**

### 4. `send_by_session()` 的返回值陷阱
`send_by_session()` 成功时返回 `None`（不是 `True`），失败时抛异常。判断成功必须用 try/except（不抛异常 = 成功），**绝不能检查返回值**——把 `None` 当 `False` 会导致推送永远误报失败。

### 5. 汇总推送的 `notified` 标记是防重复推送的关键
队列项推送成功即写 `notified` 时间戳，小时汇总只选 `pending 且未 notified` 的项。若旧队列数据没有该字段，重启后首个整点会补推一次（属正常迁移行为）。

## 📁 文件结构

```
astrbot_plugin_review_mode/
├── main.py               # 插件主体
├── metadata.yaml         # 插件元信息（name/desc/version/repo）
├── _conf_schema.json     # 配置 schema（扁平格式！）
└── examples/
    └── finance-daily-prompt.md   # 定时财经早报 cron 示例（配合 Hermes cron）
```

运行时数据（`review_queue.json`、`checkins.json`、`review.log`）自动保存在 AstrBot 的 `plugin_data/` 目录。

## 🧩 依赖

- AstrBot v4.25+（`astrbot.api` / `astrbot.core` API）
- `aiohttp`（LLM 调用）
- 一个 OpenAI 兼容的 LLM API（任意供应商，如 DeepSeek / 本地 Hermes API Server / OpenAI）

## 📄 License

MIT © 2026 Molise

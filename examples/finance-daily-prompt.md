# 定时财经早报（cron）示例

配合 Hermes cron / 任意定时任务，每天早上通过 AstrBot OpenAPI 向号主微信推送财经早报。

## 用法（Hermes cron）

```bash
# 创建每日 08:00 任务（prompt 存文件，避免 shell 转义地狱）
hermes cron create '0 8 * * *' "$(cat finance-daily-prompt.txt)" --name finance-daily --deliver local

# 手动触发一次
hermes cron run <job-id>
```

## 前置条件

1. AstrBot 开启 OpenAPI，创建 API key（`POST /api/apikey/create`，scope 含 `im`）
2. 把 key 存到服务器安全位置（如 `/tmp/astr_api_key`，权限 600）
3. 从 `preferences` 表（scope=umo）查到号主的真实 umo，形如：
   `<平台实例ID>:FriendMessage:<用户ID>@im.wechat`

## Prompt 模板（finance-daily-prompt.txt）

```
每日财经资讯推送任务（发送给号主，通过微信 bot）：

1. 用 web_search 搜索今天的国内外重要财经资讯（A股、宏观经济、政策、行业动态），挑选 3-5 条最重要的。
2. 简要分析这些资讯可能利好哪些板块/行业，如有可能，点名 1-3 只相关个股（注明仅为资讯分析，不构成投资建议）。
3. 用以下命令把整理好的内容发送到用户的微信（curl 调用 AstrBot OpenAPI）：
   curl -s -X POST http://127.0.0.1:6185/api/v1/im/message \
     -H "Content-Type: application/json" \
     -H "Authorization: Bearer $(cat /tmp/astr_api_key)" \
     -d '{"umo":"<平台实例ID>:FriendMessage:<管理员用户ID>","message":"<整理好的内容>"}'
4. 消息格式建议：
   📊 今日财经早报（日期）
   【要闻1】...
   【利好方向】...（相关个股：xxx，仅为分析）
5. 发送成功后，简短总结发送结果。
```

## 踩坑备忘

- `message` 字段必须是**纯字符串**（或字符串数组），`{"type":"text","content":...}` 字典形式会报错 `message must be a string or list`
- OpenAPI 的 `abk_` key 与仪表盘 JWT 是两套认证，`/api/v1/im/*` 用 OpenAPI key
- cron 无人值守：prompt 里用简单的 `curl -s -X POST`，避免被安全层判定为危险命令而拦截
- 推送失败 ≠ 任务没跑：iLink 瞬时故障时重发备份内容即可（先测一条短消息确认通道恢复）

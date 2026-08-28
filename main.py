# -*- coding: utf-8 -*-
"""
消息审核模式插件（AstrBot Review Mode Plugin）
====================================================
拦截微信消息，调用 LLM 生成建议回复，**只转发给号主本人审核，绝不代发**。
号主在审核通道（如微信 iLink bot 会话）回复指令决定如何处理：
发 / 发 N / 改：内容 / 跳过 / 队列 / 打卡 / 总结 / 状态

功能：
  - 私聊/群聊 @bot 消息拦截审核，群聊未 @bot 放行
  - **每小时汇总推送（v1.1.0）**：审核通知不再逐条实时推送，每小时整点把队列里
    所有「待审且未推送过」的消息拼成一条 📬 汇总推送；1 小时内无新通知则不推送；
    推送成功的消息打 notified 标记，之后永不再推
  - 夜间免打扰：23:00-07:00 消息进队列但不推送（早上统一查看）
  - 失败自动补推：汇总推送失败标记 push_failed，号主下次发消息时自动以汇总形态重推
  - 通知压缩、学习打卡、群聊 AI 总结

⚠️ 所有环境相关配置（平台实例 ID、管理员 ID、LLM 地址/key）请通过
   `_conf_schema.json` 配置，不要修改本文件常量。
"""
import asyncio
import json
import time
import uuid
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.star.filter.event_message_type import EventMessageType
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.astr_message_event import MessageSession as MS
from astrbot.core.message.components import Plain

PLUGIN_NAME = "astrbot_plugin_review_mode"

# ===== 默认配置（可用 _conf_schema.json 覆盖）=====
DEFAULTS = {
    "inbound_platform": "wechat_bridge",           # 消息入口平台实例 ID（如 WeFlow bridge / aiocqhttp）
    "review_platform": "weixin_personal_horh",     # 审核通道平台实例 ID（号主与 bot 的会话）
    "admin_ids": "",                               # 号主（管理员）的平台用户 ID，多个用逗号分隔
    "review_chat_id": "",                          # 审核消息发送目标会话 ID，留空则用 admin_ids[0]
    "llm_api_base": "http://127.0.0.1:8642/v1/chat/completions",
    "llm_api_key": "sk-xxx",                       # 必须配置为你的 LLM API key
    "llm_model": "deepseek-v4-flash",
    "owner_name": "号主",                          # 号主称呼（用于建议回复的口吻）
    "bot_name": "小助手",                          # bot 昵称（用于指令文案）
    "quiet_hours": "23-7",                         # 夜间免打扰时段，格式 "开始-结束"
    "review_enabled": True,                        # 审核模式总开关（关闭后正常自动回复）
}

# 运行时日志目录（优先使用 AstrBot 的 data_dir，见 __init__）
LOG_DIR = ""


def _log(msg: str):
    """写文件日志，便于排查。"""
    import os
    try:
        log_dir = LOG_DIR or str(Path.home() / "data" / "plugin_data" / PLUGIN_NAME)
        os.makedirs(log_dir, exist_ok=True)
        with open(os.path.join(log_dir, "review.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%m-%d %H:%M:%S") + " | " + msg + "\n")
    except Exception:
        pass


def _parse_quiet_hours(spec: str):
    """解析 "23-7" 形式的免打扰时段为 (start, end)。"""
    try:
        parts = str(spec).replace("：", ":").split("-")
        if len(parts) == 2:
            return int(parts[0].strip()), int(parts[1].strip())
    except Exception:
        pass
    return 23, 7


def _truncate(text: str, limit: int) -> str:
    """截断文本，超长加省略号。"""
    text = text or ""
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


class ReviewModePlugin(Star):
    _plugin_name = PLUGIN_NAME

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config or {}
        self.context = context
        self.data_dir = Path(context.data_dir) if hasattr(context, "data_dir") else Path("plugin_data") / PLUGIN_NAME
        self.data_dir.mkdir(parents=True, exist_ok=True)
        global LOG_DIR
        LOG_DIR = str(self.data_dir)

        # ---- 读取配置（缺省用 DEFAULTS）----
        def cfg(key: str):
            try:
                v = self.config.get(key)
                return v if v not in (None, "") else DEFAULTS[key]
            except Exception:
                return DEFAULTS[key]

        self.inbound_platform = str(cfg("inbound_platform"))
        self.review_platform = str(cfg("review_platform"))
        self.admin_ids = [
            x.strip() for x in str(cfg("admin_ids")).split(",") if x.strip()
        ]
        self.review_chat_id = str(cfg("review_chat_id")).strip()
        self.llm_api_base = str(cfg("llm_api_base"))
        self.llm_api_key = str(cfg("llm_api_key"))
        self.llm_model = str(cfg("llm_model"))
        self.owner_name = str(cfg("owner_name"))
        self.bot_name = str(cfg("bot_name"))
        self.quiet_hours = _parse_quiet_hours(str(cfg("quiet_hours")))
        self.review_enabled = bool(cfg("review_enabled"))

        self.queue_file = self.data_dir / "review_queue.json"
        self.queue = self._load_queue()
        # 学习打卡记录
        self.checkin_file = self.data_dir / "checkins.json"
        self.checkins = self._load_checkins()
        self.admins = self.context.get_config().get("admins_id", [])
        # 小时汇总推送循环任务（惰性启动：第一条消息进来时创建）
        self._digest_task = None
        logger.info(f"[review_mode] 插件加载完成 (v1.1.0 小时汇总推送)，管理员: {self.admin_ids}")
        _log("插件加载完成 (v1.1.0 小时汇总推送)")

    def _load_queue(self):
        try:
            if self.queue_file.exists():
                return json.loads(self.queue_file.read_text(encoding="utf-8"))
        except Exception as e:
            logger.error(f"[review_mode] 读取队列失败: {e}")
        return []

    def _save_queue(self):
        try:
            self.queue_file.write_text(
                json.dumps(self.queue, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as e:
            logger.error(f"[review_mode] 保存队列失败: {e}")

    def _load_checkins(self):
        try:
            if self.checkin_file.exists():
                return json.loads(self.checkin_file.read_text(encoding="utf-8"))
        except Exception as e:
            logger.error(f"[review_mode] 读取打卡失败: {e}")
        return {}

    def _save_checkins(self):
        try:
            self.checkin_file.write_text(
                json.dumps(self.checkins, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as e:
            logger.error(f"[review_mode] 保存打卡失败: {e}")

    def _is_admin_msg(self, event: AstrMessageEvent) -> bool:
        """判断是否管理员（号主本人）发的消息。"""
        if event.is_admin():
            return True
        sender = str(event.get_sender_id() or "")
        return sender in self.admins or sender in self.admin_ids

    def _is_quiet_time(self) -> bool:
        """判断当前是否处于夜间免打扰时段。"""
        h = time.localtime().tm_hour
        start, end = self.quiet_hours
        return h >= start or h < end

    def _is_review_command(self, text: str) -> bool:
        t = text.strip()
        return (
            t in ("发", "跳过", "队列", "发全部", "清空", "打卡", "状态", "指令", "/指令", "/help", "帮助")
            or t.startswith("发 ")
            or t.startswith("发　")
            or t.startswith("跳过 ")
            or t.startswith("改：")
            or t.startswith("改:")
            or t.startswith("改： ")
            or t.startswith("打卡 ")
            or t.startswith("总结 ")
        )

    def _extract_target(self, event: AstrMessageEvent):
        """提取消息的目标会话信息（用于后续发送）。"""
        msg = event.message_obj
        platform_name = self.inbound_platform
        mt = event.get_message_type()
        message_type = mt
        if isinstance(mt, str) and "Group" in mt:
            message_type = MessageType.GROUP_MESSAGE
            session_id = str(event.get_group_id() or "")
        elif mt == MessageType.GROUP_MESSAGE:
            message_type = MessageType.GROUP_MESSAGE
            session_id = str(event.get_group_id() or "")
        else:
            message_type = MessageType.FRIEND_MESSAGE
            session_id = str(event.get_sender_id() or "")
        return platform_name, message_type, session_id

    def _get_sender_name(self, event: AstrMessageEvent) -> str:
        """获取发送者昵称（兼容多种属性路径）。"""
        try:
            sender = event.message_obj.sender
            if sender is not None:
                return sender.nickname or ""
        except Exception:
            pass
        try:
            return event.message_obj.sender_nickname or ""
        except Exception:
            pass
        return ""

    def _build_source_label(self, event: AstrMessageEvent) -> str:
        """构建来源标签（含发送者名字）。"""
        mt = event.get_message_type()
        is_group = (
            mt == MessageType.GROUP_MESSAGE
            or (isinstance(mt, str) and "Group" in mt)
            or (isinstance(mt, int) and mt == 1)
        )
        if is_group:
            gname = ""
            try:
                gname = event.message_obj.group.group_name or ""
            except Exception:
                pass
            sender_name = self._get_sender_name(event)
            return f"群聊[{gname}]·{sender_name}" if gname else f"群聊·{sender_name}"
        # 私聊：显示发送者微信名
        sender_name = self._get_sender_name(event)
        return f"私聊·{sender_name}" if sender_name else "私聊"

    async def _call_hermes(self, user_msg: str, context_info: str = "") -> str:
        """调用 LLM 生成建议回复。"""
        import aiohttp
        prompt = (
            f"请以微信用户本人（{self.owner_name}）的口吻，针对以下收到的对话内容生成建议。\n"
            f"要求：\n"
            f"1. 先用一两句话概括对方说了什么（如果只有一条消息则省略概括，直接给回复）\n"
            f"2. 再以{self.owner_name}本人的口吻给出回复草稿：简洁、正常、不肉麻、不用\"宝贝\"\"亲亲\"等亲密称呼\n"
            f"3. 对长辈（如妈妈）要礼貌、听话、家常；对朋友要随意自然\n"
            f"4. 回复一句话即可，别太长，别加括号说明，别加表情符号除非必要\n"
            f"5. 不要自称\"{self.bot_name}\"，不要代入AI或机器人身份\n\n"
            f"{context_info}\n收到的对话内容：\n{user_msg}"
        )
        payload = {
            "model": self.llm_model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 300,
        }
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.llm_api_key}"}
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(self.llm_api_base, json=payload, headers=headers, timeout=60) as resp:
                    data = await resp.json()
                    content = data["choices"][0]["message"]["content"].strip()
                    content = content.strip('"').strip("'").strip()
                    return content
        except Exception as e:
            logger.error(f"[review_mode] LLM 调用失败: {e}")
            return f"（AI 建议生成失败：{e}，请手动回复）"

    @filter.event_message_type(EventMessageType.ALL)
    async def on_all_message(self, event: AstrMessageEvent):
        """拦截所有消息。"""
        # 审核模式总开关：关闭则完全不拦截，消息走正常 LLM 自动回复
        if not self.review_enabled:
            return None
        try:
            platform = event.get_platform_id()
        except Exception:
            platform = event.get_platform_name()
        platform = str(platform or "")

        text = (event.message_str or "").strip()
        _log(f"[RECV] platform={platform} sender={event.get_sender_id()} text={text[:50]}")
        if not text:
            return None

        # ========== 管理员通道（审核平台会话）==========
        if platform == self.review_platform:
            is_admin = self._is_admin_msg(event)
            _log(f"[ILINK] is_admin={is_admin} is_cmd={self._is_review_command(text)}")
            if is_admin:
                # 管理员发消息 = context_token 已刷新 → 先补推积压的失败消息
                try:
                    await self._flush_failed_pushes()
                except Exception as e:
                    logger.error(f"[review_mode] 自动补推异常: {e}")
                if self._is_review_command(text):
                    _log(f"[CMD] 指令: {text[:40]}")
                    await self._handle_command(event, text)
                    event.stop_event()
                # 管理员的普通消息：放行（正常对话走 LLM）
                return None
            # 非管理员发到 iLink bot（理论上只有管理员能访问）：也拦截审核
            await self._handle_new_message(event)
            event.stop_event()
            return None

        # ========== 微信消息通道（inbound 平台）==========
        if platform != self.inbound_platform:
            _log(f"[SKIP] 非目标平台: {platform}")
            return None

        # 群聊：仅当有人 @bot 或唤醒时拦截
        mt = event.get_message_type()
        is_group = (
            mt == MessageType.GROUP_MESSAGE
            or (isinstance(mt, str) and "Group" in mt)
        )
        if is_group and not event.is_at_or_wake_command:
            _log("[GROUP] 群聊未@bot，放行")
            return None

        # 私聊或群聊@bot：进入审核队列（只通知管理员本人，不代发）
        _log(f"[WECHAT] 拦截审核: {text[:40]}")
        await self._handle_new_message(event)
        event.stop_event()
        return None

    async def _handle_new_message(self, event: AstrMessageEvent):
        """新消息进入审核队列。"""
        text = (event.message_str or "").strip()
        source_label = self._build_source_label(event)
        sender_name = self._get_sender_name(event)
        platform_name, message_type, session_id = self._extract_target(event)

        item = {
            "id": str(uuid.uuid4())[:8],
            "ts": time.time(),
            "time_str": time.strftime("%m-%d %H:%M"),
            "platform_name": platform_name,
            "message_type": message_type.value if hasattr(message_type, "value") else str(message_type),
            "session_id": session_id,
            "source_label": source_label,
            "sender_name": sender_name,
            "content": text,
            "suggested": "",
            "status": "pending",
        }
        self.queue.append(item)
        self._save_queue()

        # 异步生成建议回复（不阻塞）
        item["suggested"] = await self._call_hermes(text, context_info=source_label)
        self._save_queue()

        # v1.1.0：不再逐条立即推送——审核通知改为每小时汇总推送（_hourly_digest_loop）
        # 消息只入队+生成建议，等到整点由汇总任务统一推送；推送过的消息打 notified 标记永不再推
        _log(f"[QUEUED] #{item['id']} 已入队并生成建议，等待小时汇总推送")
        self._ensure_digest_loop()

    def _queue_text(self, item) -> str:
        return (
            f"【{item['source_label']}】{_truncate(item.get('sender_name', ''), 20)}\n"
            f"📩 {_truncate(item['content'], 150)}\n"
            f"💡 建议：{_truncate(item['suggested'], 200)}\n"
            f"⏰ {item['time_str']}"
        )

    def _review_target_id(self) -> str:
        """审核通知发送目标会话 ID：优先 review_chat_id，其次第一个管理员。"""
        if self.review_chat_id:
            return self.review_chat_id
        return self.admin_ids[0] if self.admin_ids else ""

    def _ensure_digest_loop(self):
        """惰性启动小时汇总循环（避免插件重载时重复创建）。"""
        if self._digest_task is None or self._digest_task.done():
            self._digest_task = asyncio.create_task(self._hourly_digest_loop())
            _log("[DIGEST] 小时汇总循环已启动")

    async def _hourly_digest_loop(self):
        """每小时整点触发一次汇总推送。无未推送消息则不推，推送过的消息不再推。"""
        while True:
            try:
                # 对齐下一个整点触发
                now = time.time()
                nxt = (now // 3600 + 1) * 3600
                await asyncio.sleep(nxt - now + 1)
                await self._hourly_digest()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[review_mode] 小时汇总循环异常: {e}")
                _log(f"[DIGEST_ERR] {e}")
                await asyncio.sleep(60)

    async def _hourly_digest(self, force: bool = False):
        """汇总推送：把队列里所有「pending 且未推送过(notified 为空)」的消息拼成一条推给号主。

        - 推送成功 → 全部打 notified 标记，之后永不再推（满足「推送过的消息不再推送」）
        - 推送失败 → 标记 push_failed，等待号主发消息时补推
        - 无待推消息 → 不推送（满足「1小时内没有通知则不推送」）
        - force=True（号主发消息补推时）忽略夜间免打扰
        """
        if self._is_quiet_time() and not force:
            _log("[DIGEST] 夜间免打扰时段，跳过汇总推送")
            return
        # 待推 = pending 且未 notified（推送过的消息不再推送）
        pending = [
            it for it in self.queue
            if it.get("status") == "pending" and not it.get("notified")
        ]
        if not pending:
            _log("[DIGEST] 无未推送的待审消息，跳过")
            return
        lines = [f"📬 审核汇总（{len(pending)} 条待审）"]
        for it in pending:
            lines.append("────────")
            lines.append(self._queue_text(it))
        lines.append("────────")
        lines.append("（已转给你，未代发。回复「跳过」忽略，回复「发 N」代发）")
        text = "\n".join(lines)
        chain = MessageChain([Plain(text)])
        target = self._review_target_id()
        if not target:
            _log("[PUSH_FAIL] 未配置 admin_ids / review_chat_id，无法推送")
            return
        session = MS(platform_name=self.review_platform, message_type=MessageType.FRIEND_MESSAGE, session_id=target)
        ok = False
        try:
            for p in self.context.platform_manager.platform_insts:
                if p.meta().id == self.review_platform:
                    # send_by_session 成功返回 None（不抛异常即成功），失败抛 RuntimeError
                    await p.send_by_session(session, chain)
                    ok = True
                    break
            else:
                await self.context.send_message(f"{self.review_platform}:FriendMessage:{target}", chain)
                ok = True
        except Exception as e:
            logger.error(f"[review_mode] 汇总推送失败: {e}")
            _log(f"[PUSH_ERR] 汇总推送异常: {str(e)[:200]}")
            ok = False
        if ok:
            for it in pending:
                it["notified"] = time.strftime("%m-%d %H:%M")
                it["push_failed"] = False
            self._save_queue()
            _log(f"[DIGEST] ✅ 已汇总推送 {len(pending)} 条并标记 notified")
        else:
            for it in pending:
                it["push_failed"] = True
            self._save_queue()
            _log(f"[PUSH_FAIL] 汇总推送失败（context_token 可能过期），{len(pending)} 条标记待补推")

    async def _flush_failed_pushes(self):
        """号主发消息（token 已刷新）时，补推积压消息（汇总形态一次推）。"""
        # 补推队列里失败/未推送的消息：统一走汇总（成功即打 notified 标记，不再逐条弹通知）
        try:
            await self._hourly_digest(force=True)
        except Exception as e:
            logger.error(f"[review_mode] 汇总补推异常: {e}")

    async def _send_reply(self, session_id, message_type, content):
        """真正发送回复到原会话（通过 inbound 平台）。"""
        chain = MessageChain([Plain(content)])
        if isinstance(message_type, str):
            mt = MessageType.GROUP_MESSAGE if "Group" in message_type else MessageType.FRIEND_MESSAGE
        else:
            mt = MessageType.GROUP_MESSAGE if message_type == MessageType.GROUP_MESSAGE else MessageType.FRIEND_MESSAGE
        session = MS(platform_name=self.inbound_platform, message_type=mt, session_id=session_id)
        try:
            for p in self.context.platform_manager.platform_insts:
                if p.meta().id == self.inbound_platform:
                    await p.send_by_session(session, chain)
                    return True
            await self.context.send_message(f"{self.inbound_platform}:{'GroupMessage' if mt == MessageType.GROUP_MESSAGE else 'FriendMessage'}:{session_id}", chain)
            return True
        except Exception as e:
            logger.error(f"[review_mode] 发送回复失败: {e}")
            return False

    async def _summarize_group(self, keyword: str) -> str:
        """按关键词找群，拉最近消息并生成总结（通过 bridge 的 weflow_fetch API）。"""
        import aiohttp

        async def weflow_get(path: str, params: dict | None = None) -> dict:
            """通过 aiocqhttp 平台的 get_client 调 bridge 的 weflow_fetch 自定义 API。"""
            qs = "&".join(f"{k}={v}" for k, v in (params or {}).items())
            full_path = f"{path}?{qs}" if qs else path
            for p in self.context.platform_manager.platform_insts:
                if p.meta().id == self.inbound_platform:
                    try:
                        client = p.get_client()
                        result = await client.call_action("weflow_fetch", path=full_path)
                        # aiocqhttp call_action 已解包 data 字段，result 即 WeFlow 返回的 JSON
                        if isinstance(result, dict) and "error" in result:
                            return result
                        return result if isinstance(result, dict) else {"error": f"unexpected result: {result}"}
                    except Exception as e:
                        return {"error": f"call_action failed: {e}"}
            return {"error": "inbound 平台未找到"}

        # 1. 找群
        try:
            data = await weflow_get("/api/v1/sessions")
            if "error" in data:
                return f"❌ 无法访问本机 WeFlow（bridge 代理失败）：{data['error']}"
            sessions = data.get("sessions", [])
            groups = [s for s in sessions if s.get("sessionType") == "group" and keyword in s.get("displayName", "")]
            if not groups:
                return f"❌ 没找到包含「{keyword}」的群。试试：总结 老刘 / 总结 麦当劳"
            group = groups[0]
            group_name = group.get("displayName", "")
            talker = group.get("username", "")

            # 2. 拉最近 30 条消息
            data = await weflow_get("/api/v1/messages", {"talker": talker, "limit": "30"})
            if "error" in data:
                return f"❌ 拉取群消息失败：{data['error']}"
            msgs = data.get("messages", data if isinstance(data, list) else [])
            if isinstance(data, dict) and "data" in data:
                msgs = data["data"]
            if not msgs:
                return f"❌ 群「{group_name}」暂无消息"

            # 3. 组装消息文本
            lines = []
            for m in msgs:
                ts = m.get("timestamp", m.get("createTime", 0))
                content = str(m.get("content", "")).strip()
                if not content or content in ("[图片]", "[表情]", "[动画表情]"):
                    continue
                t = time.strftime("%H:%M", time.localtime(ts)) if ts else ""
                lines.append(f"[{t}] {content[:80]}")
            if not lines:
                return f"群「{group_name}」最近只有图片/表情，无法总结"

            chat_text = "\n".join(lines[-25:])

            # 4. LLM 生成总结
            prompt = (
                f"以下是微信群「{group_name}」最近的聊天记录，请总结：\n"
                f"1. 大家在聊什么话题（最多 3 个）\n"
                f"2. 有没有重要信息/决定/约定（如约时间、活动安排）\n"
                f"3. 如果有需要回复的事情，提醒用户\n"
                f"用简洁的中文，分点列出。\n\n"
                f"聊天记录：\n{chat_text}"
            )
            payload = {
                "model": self.llm_model,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": 400,
            }
            headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.llm_api_key}"}
            async with aiohttp.ClientSession() as session:
                async with session.post(self.llm_api_base, json=payload, headers=headers, timeout=60) as resp:
                    data = await resp.json()
                    content = data["choices"][0]["message"]["content"].strip()
            return f"📋 群总结「{group_name}」（最近 {len(lines)} 条有效消息）：\n\n{content}"
        except Exception as e:
            logger.error(f"[review_mode] 群总结失败: {e}")
            return f"❌ 群总结失败：{e}"

    async def _handle_command(self, event: AstrMessageEvent, text: str):
        """处理管理员的指令。"""
        t = text.strip()
        my_session = str(event.get_sender_id() or "")

        # ===== 指令大全 =====
        if t in ("指令", "/指令", "/help", "帮助"):
            help_text = (
                f"📖 {self.bot_name}指令大全\n"
                f"──────────────\n"
                f"📬 审核相关：\n"
                f"「发」— 发送最新一条的建议回复\n"
                f"「发 编号」— 发送指定编号（如 发 a1b2c3d4）\n"
                f"「改：内容」— 自定义内容后发送（如 改：好的，晚上见）\n"
                f"「跳过」— 忽略最新一条\n"
                f"「跳过 编号」— 忽略指定编号\n"
                f"「队列」— 查看待审核列表\n"
                f"「清空」— 清空全部待审核\n"
                f"──────────────\n"
                f"🎓 学习 & 效率：\n"
                f"「打卡」— 记录今日打卡\n"
                f"「打卡 3小时」— 记录学习时长\n"
                f"「总结 关键词」— AI 总结群聊（如 总结 麦当劳）\n"
                f"「状态」— 查看系统状态\n"
                f"──────────────\n"
                f"💬 其他：\n"
                f"「指令」/「/指令」— 本帮助\n"
                f"直接发消息 = 和{self.bot_name}正常聊天\n"
                f"──────────────\n"
                f"⏰ 自动推送：早报 08:00（财经+考研倒计时+天气）｜每日一题 15:00"
            )
            await self._reply_to_admin(my_session, help_text)
            return

        # ===== 群聊总结 =====
        if t.startswith("总结 "):
            keyword = t.replace("总结 ", "", 1).strip()
            if not keyword:
                await self._reply_to_admin(my_session, "❌ 用法：总结 群名关键词（如「总结 麦当劳」）")
                return
            await self._reply_to_admin(my_session, f"🔍 正在总结「{keyword}」群最近消息，稍等...")
            summary = await self._summarize_group(keyword)
            await self._reply_to_admin(my_session, summary)
            return

        # ===== 学习打卡 =====
        if t == "打卡" or t.startswith("打卡 "):
            today = time.strftime("%Y-%m-%d")
            if t == "打卡":
                self.checkins[today] = self.checkins.get(today, 0)
                record = self.checkins[today]
                total = sum(self.checkins.values())
                await self._reply_to_admin(
                    my_session,
                    f"✅ 今日已打卡！连续/累计记录：今天 {record} 次，总打卡 {len(self.checkins)} 天，累计学习 {total} 小时（如打卡时长请发「打卡 3小时」）"
                )
            else:
                # 打卡 X小时 / Xh
                hours_str = t.replace("打卡", "").strip()
                hours_str = hours_str.replace("小时", "").replace("h", "").replace("H", "").strip()
                try:
                    hours = float(hours_str)
                    self.checkins[today] = hours
                    self._save_checkins()
                    total = sum(self.checkins.values())
                    await self._reply_to_admin(
                        my_session,
                        f"📚 已记录今日学习 {hours} 小时！累计学习 {total:.1f} 小时，坚持 {len(self.checkins)} 天，考研加油！💪"
                    )
                except ValueError:
                    await self._reply_to_admin(my_session, "❌ 格式不对，试试「打卡 3小时」")
            return

        # ===== 系统状态 =====
        if t == "状态":
            pending = [x for x in self.queue if x["status"] == "pending"]
            done = [x for x in self.queue if x["status"] == "done"]
            quiet = "开" if self._is_quiet_time() else "关"
            today = time.strftime("%Y-%m-%d")
            today_hours = self.checkins.get(today, 0)
            lines = [
                "🖥️ 系统状态：",
                f"  待审核: {len(pending)} 条",
                f"  已处理: {len(done)} 条",
                f"  夜间免打扰: {quiet}",
                f"  今日学习: {today_hours} 小时",
                f"  WeFlow: 由 bridge 连接中",
            ]
            await self._reply_to_admin(my_session, "\n".join(lines))
            return

        if t == "队列":
            if not self.queue:
                await self._reply_to_admin(my_session, "📭 队列是空的")
                return
            lines = ["📋 待审队列（按时间排序）："]
            for i, item in enumerate(self.queue):
                status = "✅" if item["status"] == "done" else "⏳"
                lines.append(f"{status} #{item['id']} [{item['source_label']}] {_truncate(item['content'], 30)}")
            await self._reply_to_admin(my_session, "\n".join(lines))
            return

        if t == "清空":
            self.queue = []
            self._save_queue()
            await self._reply_to_admin(my_session, "🗑️ 队列已清空")
            return

        # 找目标待审项
        target = None
        if t.startswith("发 ") or t.startswith("发　"):
            num = t.split(" ", 1)[1].strip()
            target = next((x for x in self.queue if x["id"] == num or x["id"].startswith(num)), None)
            if not target:
                await self._reply_to_admin(my_session, f"❌ 没找到 #{num}")
                return
        elif t.startswith("跳过 "):
            num = t.split(" ", 1)[1].strip()
            target = next((x for x in self.queue if x["id"] == num or x["id"].startswith(num)), None)
            if not target:
                await self._reply_to_admin(my_session, f"❌ 没找到 #{num}")
                return
            target["status"] = "done"
            self._save_queue()
            await self._reply_to_admin(my_session, f"⏭️ 已跳过 #{num}")
            return
        else:
            # 发 / 跳过 / 改： 操作最新 pending 项
            pending = [x for x in self.queue if x["status"] == "pending"]
            if not pending:
                await self._reply_to_admin(my_session, "📭 没有待审核的消息")
                return
            target = pending[-1]

        if t in ("发", "发全部") or t.startswith("发 "):
            if target["status"] == "done":
                await self._reply_to_admin(my_session, "⏭️ 这条已经处理过了")
                return
            ok = await self._send_reply(target["session_id"], target["message_type"], target["suggested"])
            target["status"] = "done"
            self._save_queue()
            if ok:
                await self._reply_to_admin(my_session, f"✅ 已发送：{_truncate(target['suggested'], 60)}")
            else:
                await self._reply_to_admin(my_session, "❌ 发送失败")
            return

        if t.startswith("改：") or t.startswith("改:"):
            new_text = t.split("：", 1)[1].strip() if "：" in t else t.split(":", 1)[1].strip()
            ok = await self._send_reply(target["session_id"], target["message_type"], new_text)
            target["status"] = "done"
            self._save_queue()
            if ok:
                await self._reply_to_admin(my_session, f"✅ 已发送修改版：{_truncate(new_text, 60)}")
            else:
                await self._reply_to_admin(my_session, "❌ 发送失败")
            return

        if t == "跳过":
            if target["status"] == "done":
                await self._reply_to_admin(my_session, "⏭️ 这条已经处理过了")
                return
            target["status"] = "done"
            self._save_queue()
            await self._reply_to_admin(my_session, "⏭️ 已跳过")
            return

    async def _reply_to_admin(self, session_id, text):
        chain = MessageChain([Plain(text)])
        target = self._review_target_id()
        if not target:
            _log("[CMD] 未配置 admin_ids / review_chat_id，无法回复")
            return
        session = MS(platform_name=self.review_platform, message_type=MessageType.FRIEND_MESSAGE, session_id=target)
        try:
            for p in self.context.platform_manager.platform_insts:
                if p.meta().id == self.review_platform:
                    await p.send_by_session(session, chain)
                    return
            await self.context.send_message(f"{self.review_platform}:FriendMessage:{target}", chain)
        except Exception as e:
            logger.error(f"[review_mode] 回复管理员失败: {e}")

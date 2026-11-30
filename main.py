"""AstrBot 群组游戏开黑预约插件入口。"""

from __future__ import annotations

import asyncio
import shlex
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, MessageEventResult, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, StarTools

from .models import PluginConfig
from .renderer import BookingRenderer, RenderedPayload
from .scheduler import BookingScheduler
from .service import BookingError, BookingService
from .storage import BookingStorage
from .web_api import WebAPIMixin


class GameBookingPlugin(WebAPIMixin, Star):
    """群聊氛围 + 私聊零打扰的游戏开黑预约插件。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.raw_config = config or {}
        self._config_cache = PluginConfig.from_mapping(dict(self.raw_config))

        try:
            data_dir = Path(StarTools.get_data_dir("astrbot_plugin_game_booking"))
        except TypeError:
            data_dir = Path(StarTools.get_data_dir())
        data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = data_dir / "booking.db"

        self.storage = BookingStorage(self.db_path)
        self.service = BookingService(self.storage, self._get_config)
        self.renderer = BookingRenderer(self._get_config)
        self.scheduler = BookingScheduler(
            storage=self.storage,
            service=self.service,
            config_getter=self._get_config,
            send_fn=self._send_text_to_umo,
            log_error=lambda msg: logger.error(msg),
        )

        self._init_lock = asyncio.Lock()
        self._initialized = False
        self._startup_task: asyncio.Task[None] | None = None
        try:
            loop = asyncio.get_running_loop()
            self._startup_task = loop.create_task(self._ensure_initialized())
        except RuntimeError:
            pass

    def _get_config(self) -> PluginConfig:
        self._config_cache = PluginConfig.from_mapping(dict(self.raw_config))
        return self._config_cache

    async def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        async with self._init_lock:
            if self._initialized:
                return
            await self.storage.initialize()
            self.scheduler.start()
            self._register_web_api()
            self._initialized = True
            logger.info(f"astrbot_plugin_game_booking 已初始化，数据库路径: {self.db_path}")

    async def terminate(self) -> None:
        """插件卸载或禁用时优雅释放后台任务与数据库连接。"""
        if self._startup_task and not self._startup_task.done():
            self._startup_task.cancel()
        await self.scheduler.stop()
        await self.storage.close()
        logger.info("astrbot_plugin_game_booking 已停止并关闭数据库连接")

    async def _send_text_to_umo(self, umo: str, text: str) -> None:
        if not umo:
            return
        chain = MessageChain().message(text)
        await self.context.send_message(umo, chain)

    async def _dispatch_notices(self, notices: list) -> None:
        for notice in notices:
            try:
                await self._send_text_to_umo(notice.umo, notice.text)
            except Exception as exc:
                logger.warning(f"主动推送通知失败 (umo={notice.umo}): {exc!r}")

    @staticmethod
    def _extract_args(event: AstrMessageEvent) -> list[str]:
        raw = (event.message_str or "").strip()
        if not raw:
            return []
        try:
            tokens = shlex.split(raw)
        except ValueError:
            tokens = raw.split()
        if not tokens:
            return []
        # 去掉第一个指令 token（例如 /发车、约、!上车 等）
        return tokens[1:]

    async def _resolve_context(self, event: AstrMessageEvent) -> tuple[str, str, str, str, str]:
        """提取用户、会话并解析目标群号，返回 (group_id, group_umo, user_id, user_name, user_umo)。"""
        user_id = str(event.get_sender_id())
        user_name = str(event.get_sender_name() or user_id)
        umo = str(event.unified_msg_origin or "")
        is_private = bool(event.is_private_chat())
        raw_group_id = None if is_private else (event.get_group_id() or None)

        if raw_group_id:
            # 群内交互自动记录/更新绑定群，但私聊 UMO 仅在私聊时更新
            await self.service.record_group_interaction(
                user_id=user_id,
                group_id=str(raw_group_id),
                user_umo="",
                group_umo=umo,
            )
            return str(raw_group_id), umo, user_id, user_name, ""

        # 私聊场景：记录/更新私聊 UMO，并解析绑定群
        group_id = await self.service.resolve_group_id(user_id=user_id, event_group_id=None)
        await self.service.record_group_interaction(user_id=user_id, group_id=group_id, user_umo=umo)
        return group_id, "", user_id, user_name, umo

    @staticmethod
    def _reply(event: AstrMessageEvent, payload: RenderedPayload) -> MessageEventResult:
        # 当平台未启用或不支持 QQ 按钮模板时，统一降级输出纯文本编号卡片
        return event.plain_result(payload.text)

    # ==================== 确定性文本指令 ====================

    @filter.command("今晚", alias={"预约", "约局", "看板"})
    async def cmd_board(self, event: AstrMessageEvent):
        """查看指定业务日（默认今晚）的开黑看板。"""
        await self._ensure_initialized()
        args = self._extract_args(event)
        date_token = args[0] if args else None
        try:
            group_id, _, _, _, _ = await self._resolve_context(event)
            board = await self.service.get_board(group_id=group_id, date_token=date_token)
            yield self._reply(event, self.renderer.render_board(board))
        except BookingError as exc:
            yield event.plain_result(f"⚠️ {exc}")

    @filter.command("发车", alias={"约", "开黑"})
    async def cmd_create_team(self, event: AstrMessageEvent):
        """发起开黑车队：/发车 <游戏> <时间> [人数] [备注] [摇人/不提醒]"""
        await self._ensure_initialized()
        args = self._extract_args(event)
        try:
            group_id, group_umo, user_id, user_name, user_umo = await self._resolve_context(event)
            game_raw, time_token, max_players, remark, ping_flag, _ = self.service.parse_create_args(args)
            res = await self.service.create_team(
                group_id=group_id,
                group_umo=group_umo,
                creator_id=user_id,
                creator_name=user_name,
                creator_umo=user_umo,
                game_raw=game_raw,
                time_token=time_token,
                max_players=max_players,
                remark=remark,
                ping_idle=ping_flag,
            )
            await self._dispatch_notices(res.notices)
            yield self._reply(event, self.renderer.render_create_result(res))
        except BookingError as exc:
            yield event.plain_result(f"⚠️ {exc}")

    @filter.command("上车", alias={"加入"})
    async def cmd_join_team(self, event: AstrMessageEvent):
        """加入车队或进入候补：/上车 <编号> [日期]"""
        await self._ensure_initialized()
        args = self._extract_args(event)
        if not args:
            yield event.plain_result("⚠️ 请提供车队编号，例如：`/上车 1`")
            return
        try:
            short_id = self.service.parse_short_id(args[0])
            date_token = args[1] if len(args) > 1 else None
            group_id, _, user_id, user_name, user_umo = await self._resolve_context(event)
            res = await self.service.join_team(
                group_id=group_id,
                short_id=short_id,
                user_id=user_id,
                user_name=user_name,
                user_umo=user_umo,
                date_token=date_token,
            )
            yield self._reply(event, self.renderer.render_join_result(res))
        except BookingError as exc:
            yield event.plain_result(f"⚠️ {exc}")

    @filter.command("下车", alias={"跳车", "退出"})
    async def cmd_leave_team(self, event: AstrMessageEvent):
        """退出车队或取消候补：/下车 <编号> [日期]"""
        await self._ensure_initialized()
        args = self._extract_args(event)
        if not args:
            yield event.plain_result("⚠️ 请提供车队编号，例如：`/下车 1`")
            return
        try:
            short_id = self.service.parse_short_id(args[0])
            date_token = args[1] if len(args) > 1 else None
            group_id, _, user_id, _, _ = await self._resolve_context(event)
            res = await self.service.leave_team(
                group_id=group_id,
                short_id=short_id,
                user_id=user_id,
                date_token=date_token,
            )
            await self._dispatch_notices(res.notices)
            yield self._reply(event, self.renderer.render_leave_result(res))
        except BookingError as exc:
            yield event.plain_result(f"⚠️ {exc}")

    @filter.command("散车", alias={"取消约局"})
    async def cmd_disband_team(self, event: AstrMessageEvent):
        """解散车队（仅发起人或管理员可用）：/散车 <编号> [日期]"""
        await self._ensure_initialized()
        args = self._extract_args(event)
        if not args:
            yield event.plain_result("⚠️ 请提供车队编号，例如：`/散车 1`")
            return
        try:
            short_id = self.service.parse_short_id(args[0])
            date_token = args[1] if len(args) > 1 else None
            group_id, _, user_id, _, _ = await self._resolve_context(event)
            is_admin = bool(getattr(event, "is_admin", lambda: False)())
            res = await self.service.disband_team(
                group_id=group_id,
                short_id=short_id,
                operator_id=user_id,
                is_admin=is_admin,
                date_token=date_token,
            )
            await self._dispatch_notices(res.notices)
            yield self._reply(event, self.renderer.render_disband_result(res))
        except BookingError as exc:
            yield event.plain_result(f"⚠️ {exc}")

    @filter.command("摇人", alias={"叫人"})
    async def cmd_ping_idle(self, event: AstrMessageEvent):
        """通知散人池中匹配该车队游戏的群友：/摇人 <编号> [日期]"""
        await self._ensure_initialized()
        args = self._extract_args(event)
        if not args:
            yield event.plain_result("⚠️ 请提供车队编号，例如：`/摇人 1`")
            return
        try:
            short_id = self.service.parse_short_id(args[0])
            date_token = args[1] if len(args) > 1 else None
            group_id, _, user_id, _, _ = await self._resolve_context(event)
            res = await self.service.ping_idle_for_team(
                group_id=group_id,
                short_id=short_id,
                operator_id=user_id,
                date_token=date_token,
            )
            await self._dispatch_notices(res.notices)
            yield self._reply(event, self.renderer.render_ping_result(res))
        except BookingError as exc:
            yield event.plain_result(f"⚠️ {exc}")

    @filter.command("有空", alias={"散人", "蹲车"})
    async def cmd_set_idle(self, event: AstrMessageEvent):
        """登记或更新散人有空意向：/有空 [时间] <游戏1,游戏2...>"""
        await self._ensure_initialized()
        args = self._extract_args(event)
        try:
            group_id, _, user_id, user_name, user_umo = await self._resolve_context(event)
            available_after, games = self.service.parse_idle_args(args)
            entry = await self.service.set_idle(
                group_id=group_id,
                user_id=user_id,
                user_name=user_name,
                user_umo=user_umo,
                available_after=available_after,
                games=games,
            )
            yield self._reply(event, self.renderer.render_idle_set(entry))
        except BookingError as exc:
            yield event.plain_result(f"⚠️ {exc}")

    @filter.command("取消有空", alias={"下线"})
    async def cmd_cancel_idle(self, event: AstrMessageEvent):
        """从当日散人池移除自己。"""
        await self._ensure_initialized()
        try:
            group_id, _, user_id, _, _ = await self._resolve_context(event)
            removed = await self.service.cancel_idle(group_id=group_id, user_id=user_id)
            if removed:
                yield event.plain_result("👋 已将你从今晚散人有空池移出。")
            else:
                yield event.plain_result("ℹ️ 你当前不在今晚散人有空池中。")
        except BookingError as exc:
            yield event.plain_result(f"⚠️ {exc}")

    @filter.command("我的", alias={"我的预约"})
    async def cmd_my_bookings(self, event: AstrMessageEvent):
        """查看自己当前已上车、候补中的车队及散人状态。"""
        await self._ensure_initialized()
        args = self._extract_args(event)
        date_token = args[0] if args else None
        try:
            group_id, _, user_id, _, _ = await self._resolve_context(event)
            data = await self.service.get_my_bookings(group_id=group_id, user_id=user_id, date_token=date_token)
            yield self._reply(event, self.renderer.render_my_bookings(data))
        except BookingError as exc:
            yield event.plain_result(f"⚠️ {exc}")

    @filter.command("绑定群", alias={"切换群"})
    async def cmd_bind_group(self, event: AstrMessageEvent):
        """私聊绑定或切换默认查询的群号：/绑定群 <群号>"""
        await self._ensure_initialized()
        if not event.is_private_chat():
            yield event.plain_result("ℹ️ 该指令仅需在私聊中使用；你在群内发送任意预约指令时会自动绑定当前群。")
            return
        args = self._extract_args(event)
        if not args:
            yield event.plain_result("⚠️ 请提供群号，例如：`/绑定群 123456789`")
            return
        try:
            gid = await self.service.bind_user_group(
                user_id=str(event.get_sender_id()),
                group_id=args[0],
                user_umo=str(event.unified_msg_origin or ""),
            )
            yield event.plain_result(f"✅ 已将你的私聊默认群组切换为：{gid}")
        except BookingError as exc:
            yield event.plain_result(f"⚠️ {exc}")

    # ==================== LLM Tool 自然语言约局 ====================

    _LLM_TOOL_NAMES = (
        "booking_get_board",
        "booking_create_team",
        "booking_join_team",
        "booking_leave_team",
        "booking_set_idle",
        "booking_my_status",
    )

    @filter.on_llm_request()
    async def _guard_llm_tools(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        """当关闭 enable_llm_tool 时，从本次 LLM 请求的工具集中移除约局工具。"""
        if self._get_config().enable_llm_tool:
            return
        func_tool = getattr(req, "func_tool", None)
        if func_tool is None:
            return
        for tool_name in self._LLM_TOOL_NAMES:
            if hasattr(func_tool, "remove_func"):
                func_tool.remove_func(tool_name)
            elif hasattr(func_tool, "func_list") and isinstance(func_tool.func_list, list):
                func_tool.func_list = [t for t in func_tool.func_list if getattr(t, "name", None) != tool_name]

    def _check_llm_enabled(self) -> str | None:
        if not self._get_config().enable_llm_tool:
            return "当前未启用自然语言约局工具，请使用 `/今晚`、`/发车` 等标准指令。"
        return None

    @filter.llm_tool(name="booking_get_board")
    async def tool_get_board(self, event: AstrMessageEvent, date_str: str = "") -> str:
        """查看群组当前或指定日期的游戏开黑预约看板（包含车队列表和散人有空池）。

        Args:
            date_str(string): 可选日期，如 今天、明天、后天、周五、12-01，留空表示今晚
        """
        if msg := self._check_llm_enabled():
            return msg
        await self._ensure_initialized()
        try:
            group_id, _, _, _, _ = await self._resolve_context(event)
            board = await self.service.get_board(group_id=group_id, date_token=date_str or None)
            return self.renderer.render_board(board).text
        except BookingError as exc:
            return f"查询失败：{exc}"

    @filter.llm_tool(name="booking_create_team")
    async def tool_create_team(
        self,
        event: AstrMessageEvent,
        game: str,
        start_time: str,
        max_players: int = 0,
        remark: str = "",
        ping_idle: bool = False,
    ) -> str:
        """发起一个新的游戏开黑车队预约。

        Args:
            game(string): 游戏名称，如 CS2、无畏契约、英雄联盟
            start_time(string): 发车时间，如 21:00、21点半、明晚9点
            max_players(int): 人数上限，0 表示不限人数
            remark(string): 车队备注信息，可选
            ping_idle(boolean): 是否立即摇人通知匹配的散人，默认 false
        """
        if msg := self._check_llm_enabled():
            return msg
        await self._ensure_initialized()
        try:
            group_id, group_umo, user_id, user_name, user_umo = await self._resolve_context(event)
            res = await self.service.create_team(
                group_id=group_id,
                group_umo=group_umo,
                creator_id=user_id,
                creator_name=user_name,
                creator_umo=user_umo,
                game_raw=game,
                time_token=start_time,
                max_players=max_players,
                remark=remark,
                ping_idle=True if ping_idle else None,
            )
            await self._dispatch_notices(res.notices)
            return self.renderer.render_create_result(res).text
        except BookingError as exc:
            return f"发车失败：{exc}"

    @filter.llm_tool(name="booking_join_team")
    async def tool_join_team(self, event: AstrMessageEvent, team_short_id: int) -> str:
        """加入指定编号的游戏开黑车队（满员自动进入候补）。

        Args:
            team_short_id(int): 车队短编号，例如 1
        """
        if msg := self._check_llm_enabled():
            return msg
        await self._ensure_initialized()
        try:
            group_id, _, user_id, user_name, user_umo = await self._resolve_context(event)
            res = await self.service.join_team(
                group_id=group_id,
                short_id=team_short_id,
                user_id=user_id,
                user_name=user_name,
                user_umo=user_umo,
            )
            return self.renderer.render_join_result(res).text
        except BookingError as exc:
            return f"上车失败：{exc}"

    @filter.llm_tool(name="booking_leave_team")
    async def tool_leave_team(self, event: AstrMessageEvent, team_short_id: int) -> str:
        """退出指定编号的车队或取消候补。

        Args:
            team_short_id(int): 车队短编号，例如 1
        """
        if msg := self._check_llm_enabled():
            return msg
        await self._ensure_initialized()
        try:
            group_id, _, user_id, _, _ = await self._resolve_context(event)
            res = await self.service.leave_team(group_id=group_id, short_id=team_short_id, user_id=user_id)
            await self._dispatch_notices(res.notices)
            return self.renderer.render_leave_result(res).text
        except BookingError as exc:
            return f"下车失败：{exc}"

    @filter.llm_tool(name="booking_set_idle")
    async def tool_set_idle(
        self,
        event: AstrMessageEvent,
        games: str,
        available_after: str = "随时",
    ) -> str:
        """登记或更新个人在散人有空池的开黑意向。

        Args:
            games(string): 想玩的游戏，多个用逗号分隔，如 CS2,瓦
            available_after(string): 空闲起始时间，如 20:30 或 随时
        """
        if msg := self._check_llm_enabled():
            return msg
        await self._ensure_initialized()
        try:
            group_id, _, user_id, user_name, user_umo = await self._resolve_context(event)
            parsed_time, parsed_games = self.service.parse_idle_args([available_after, games])
            entry = await self.service.set_idle(
                group_id=group_id,
                user_id=user_id,
                user_name=user_name,
                user_umo=user_umo,
                available_after=parsed_time,
                games=parsed_games,
            )
            return self.renderer.render_idle_set(entry).text
        except BookingError as exc:
            return f"登记失败：{exc}"

    @filter.llm_tool(name="booking_my_status")
    async def tool_my_status(self, event: AstrMessageEvent) -> str:
        """查询当前用户自己已加入、候补中的车队及散人状态。"""
        if msg := self._check_llm_enabled():
            return msg
        await self._ensure_initialized()
        try:
            group_id, _, user_id, _, _ = await self._resolve_context(event)
            data = await self.service.get_my_bookings(group_id=group_id, user_id=user_id)
            return self.renderer.render_my_bookings(data).text
        except BookingError as exc:
            return f"查询失败：{exc}"

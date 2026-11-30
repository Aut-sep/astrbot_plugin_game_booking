"""核心业务逻辑：业务日切分、时间/指令解析、别名归一化、并发锁与状态机。"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import ClassVar

from .models import (
    BoardData,
    CreateTeamResult,
    DisbandTeamResult,
    IdleEntry,
    JoinTeamResult,
    LeaveTeamResult,
    MemberRoleStatus,
    MyBookingData,
    OutboundNotice,
    PingIdleResult,
    PluginConfig,
    TeamWithMembers,
)
from .storage import BookingStorage


class BookingError(Exception):
    """业务校验失败时抛出的可读错误。"""


class BookingService:
    """开黑预约核心业务服务。"""

    _WEEKDAY_MAP: ClassVar[dict[str, int]] = {
        "一": 0,
        "二": 1,
        "三": 2,
        "四": 3,
        "五": 4,
        "六": 5,
        "日": 6,
        "天": 6,
    }

    _PING_KEYWORDS: ClassVar[set[str]] = {"摇人", "叫人", "通知", "喊人"}
    _SILENT_KEYWORDS: ClassVar[set[str]] = {"不提醒", "不摇人", "静默", "勿扰"}

    def __init__(
        self,
        storage: BookingStorage,
        config_getter: Callable[[], PluginConfig],
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.storage = storage
        self._get_config = config_getter
        self._now_fn = now_fn or datetime.now
        self._group_locks: dict[str, asyncio.Lock] = {}

    def _lock_for(self, group_id: str) -> asyncio.Lock:
        lock = self._group_locks.get(group_id)
        if lock is None:
            lock = asyncio.Lock()
            self._group_locks[group_id] = lock
        return lock

    def now(self) -> datetime:
        return self._now_fn()

    # ==================== 业务日与时间解析 ====================

    def get_biz_date(self, dt: datetime | None = None) -> str:
        """根据 day_rollover_hour 计算归属业务日 (YYYY-MM-DD)。"""
        target = dt or self.now()
        rollover = self._get_config().day_rollover_hour
        biz_day = (target - timedelta(days=1)).date() if target.hour < rollover else target.date()
        return biz_day.isoformat()

    def parse_target_biz_date(self, date_token: str | None) -> str:
        """解析日期参数（今天/明天/后天/周五/MM-DD/YYYY-MM-DD），受 allow_future_days 约束。"""
        cfg = self._get_config()
        current_biz_str = self.get_biz_date()
        current_biz = date.fromisoformat(current_biz_str)

        if not date_token or not date_token.strip():
            return current_biz_str

        token = date_token.strip()
        target_date: date | None = None

        if token in {"今天", "今晚", "今日"}:
            target_date = current_biz
        elif token in {"明天", "明晚", "明日"}:
            target_date = current_biz + timedelta(days=1)
        elif token in {"后天", "后晚"}:
            target_date = current_biz + timedelta(days=2)
        elif re.fullmatch(r"(?:周|星期)[一二三四五六日天]", token):
            wd = self._WEEKDAY_MAP[token[-1]]
            delta = (wd - current_biz.weekday()) % 7
            target_date = current_biz + timedelta(days=delta)
        elif re.fullmatch(r"\d{1,2}[-/]\d{1,2}", token):
            sep = "-" if "-" in token else "/"
            m_str, d_str = token.split(sep)
            month, day = int(m_str), int(d_str)
            try:
                candidate = date(current_biz.year, month, day)
            except ValueError as exc:
                raise BookingError(f"无效日期：{token}") from exc
            if candidate < current_biz - timedelta(days=30):
                try:
                    candidate = date(current_biz.year + 1, month, day)
                except ValueError as exc:
                    raise BookingError(f"无效日期：{token}") from exc
            target_date = candidate
        elif re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", token):
            y_str, m_str, d_str = token.split("-")
            try:
                target_date = date(int(y_str), int(m_str), int(d_str))
            except ValueError as exc:
                raise BookingError(f"无效日期：{token}") from exc
        else:
            raise BookingError(f"无法识别日期「{token}」，支持：今天、明天、后天、周五、MM-DD")

        diff_days = (target_date - current_biz).days
        if diff_days < 0:
            raise BookingError(f"不能查询或预约已过去的业务日（{target_date.isoformat()}）")
        if diff_days > cfg.allow_future_days:
            if cfg.allow_future_days == 0:
                raise BookingError("当前仅开放今晚（当前业务日）预约，暂不支持远期日期")
            raise BookingError(f"最多仅支持提前 {cfg.allow_future_days} 天预约（超出范围：{target_date.isoformat()}）")

        return target_date.isoformat()

    def parse_start_time(self, time_token: str, biz_date_str: str | None = None) -> tuple[str, datetime]:
        """解析时间字符串并返回 (归属业务日 YYYY-MM-DD, 实际本地 datetime)。"""
        token = time_token.strip()
        if not token:
            raise BookingError("请提供发车时间，例如：21:00、21点半、今晚9点")

        # 检查是否带日期前缀（如 明晚9点、明天21:00）
        extracted_date: str | None = None
        for prefix, day_label in (
            ("今天", "今天"),
            ("今晚", "今天"),
            ("明天", "明天"),
            ("明晚", "明天"),
            ("后天", "后天"),
            ("后晚", "后天"),
        ):
            if token.startswith(prefix):
                extracted_date = self.parse_target_biz_date(day_label)
                token = token[len(prefix) :].strip()
                break

        target_biz = biz_date_str or extracted_date or self.get_biz_date()
        is_evening_hint = False
        is_early_morning_hint = False
        is_morning_hint = False
        for hint in ("晚上", "晚", "夜里", "夜间"):
            if token.startswith(hint):
                is_evening_hint = True
                token = token[len(hint) :].strip()
                break
        for hint in ("凌晨", "半夜"):
            if token.startswith(hint):
                is_early_morning_hint = True
                token = token[len(hint) :].strip()
                break
        for hint in ("上午", "早上", "清晨", "早"):
            if token.startswith(hint):
                is_morning_hint = True
                token = token[len(hint) :].strip()
                break

        hour: int
        minute: int = 0

        m_colon = re.fullmatch(r"(\d{1,2})[:：](\d{1,2})", token)
        m_cn = re.fullmatch(r"(\d{1,2})\s*[点时](?:(\d{1,2})分?|半)?", token)
        if m_colon:
            hour = int(m_colon.group(1))
            minute = int(m_colon.group(2))
        elif m_cn:
            hour = int(m_cn.group(1))
            if "半" in token:
                minute = 30
            elif m_cn.group(2) is not None:
                minute = int(m_cn.group(2))
        else:
            raise BookingError(f"无法识别时间「{time_token}」，示例：21:00、21点半、今晚9点")

        if (is_evening_hint and 1 <= hour <= 11) or (
            not is_early_morning_hint and not is_morning_hint and not m_colon and 6 <= hour <= 11
        ):
            hour += 12

        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise BookingError(f"时间超出合法范围：{time_token}")

        cfg = self._get_config()
        biz_day = date.fromisoformat(target_biz)
        actual_day = biz_day + timedelta(days=1) if hour < cfg.day_rollover_hour else biz_day
        dt = datetime(actual_day.year, actual_day.month, actual_day.day, hour, minute)
        return target_biz, dt

    # ==================== 游戏别名归一化 ====================

    def normalize_game_name(self, raw_name: str) -> str:
        """将用户输入的游戏名通过词典归一化，未命中保留原样（去首尾空白）。"""
        cleaned = raw_name.strip()
        if not cleaned:
            return ""
        aliases = self._get_config().game_aliases
        return aliases.get(cleaned.lower(), cleaned)

    def normalize_game_list(self, raw_games_text: str) -> list[str]:
        """解析逗号/顿号/斜杠分隔的多个游戏名并去重归一化。"""
        parts = re.split(r"[,，、/]+", raw_games_text.strip())
        result: list[str] = []
        seen: set[str] = set()
        for part in parts:
            norm = self.normalize_game_name(part)
            if norm and norm not in seen:
                seen.add(norm)
                result.append(norm)
        return result

    # ==================== 群组上下文解析 ====================

    async def record_group_interaction(self, user_id: str, group_id: str, user_umo: str, group_umo: str = "") -> None:
        """群内交互时自动更新用户的最近活跃绑定群及群组 UMO。"""
        if not group_id:
            return
        now_iso = self.now().isoformat(timespec="seconds")
        await self.storage.upsert_user_group_bind(
            user_id=user_id,
            group_id=group_id,
            user_umo=user_umo,
            updated_at=now_iso,
        )
        if group_umo:
            await self.storage.upsert_group_info(group_id=group_id, group_umo=group_umo, updated_at=now_iso)

    async def resolve_group_id(self, *, user_id: str, event_group_id: str | None) -> str:
        """根据群聊/私聊上下文解析目标群号。"""
        if event_group_id:
            return event_group_id

        bind = await self.storage.get_user_group_bind(user_id)
        if bind and bind.group_id:
            return bind.group_id

        default_gid = self._get_config().default_group_id
        if default_gid:
            return default_gid

        raise BookingError("你还未绑定默认群组：请先在目标群发送一次 `/今晚`，或在私聊执行 `/绑定群 <群号>`。")

    async def bind_user_group(self, *, user_id: str, group_id: str, user_umo: str) -> str:
        """私聊绑定或切换用户默认群（需校验交互记录或为默认群）。"""
        gid = group_id.strip()
        if not gid:
            raise BookingError("请提供要绑定的群号，例如：`/绑定群 123456789`")

        default_gid = self._get_config().default_group_id
        interacted = await self.storage.has_user_interacted_in_group(user_id, gid)
        if not interacted and gid != default_gid:
            raise BookingError(f"未检测到你在群 {gid} 的交互记录，请先在该群发送一次 `/今晚` 后再切换。")

        await self.storage.upsert_user_group_bind(
            user_id=user_id,
            group_id=gid,
            user_umo=user_umo,
            updated_at=self.now().isoformat(timespec="seconds"),
        )
        return gid

    # ==================== 指令参数解析 ====================

    def parse_short_id(self, raw_id: str) -> int:
        cleaned = raw_id.strip().lstrip("#")
        if not cleaned.isdigit() or int(cleaned) <= 0:
            raise BookingError(f"无效的车队编号「{raw_id}」，请输入正整数编号，例如：1 或 #1")
        return int(cleaned)

    def parse_create_args(self, args: list[str]) -> tuple[str, str, int, str, bool | None, str]:
        """解析 /发车 参数：<游戏> <时间> [人数] [备注] [摇人/不提醒]。

        返回: (game_raw, time_token, max_players, remark, ping_flag, biz_date)
        """
        tokens = [t.strip() for t in args if t.strip()]
        if len(tokens) < 2:
            raise BookingError(
                "格式：/发车 <游戏> <时间> [人数] [备注] [摇人/不提醒]\n示例：/约 CS2 21:00 5 官匹来枪男"
            )

        ping_flag: bool | None = None
        if tokens[-1] in self._PING_KEYWORDS:
            ping_flag = True
            tokens.pop()
        elif tokens[-1] in self._SILENT_KEYWORDS:
            ping_flag = False
            tokens.pop()

        if len(tokens) < 2:
            raise BookingError("请提供游戏名称与发车时间，示例：/约 CS2 21:00 5")

        game_raw = tokens[0]
        time_token = tokens[1]
        biz_date, _ = self.parse_start_time(time_token)

        max_players = 0
        remark_tokens = tokens[2:]
        if remark_tokens:
            m_num = re.fullmatch(r"(\d+)人?", remark_tokens[0])
            if m_num:
                max_players = int(m_num.group(1))
                remark_tokens = remark_tokens[1:]

        remark = " ".join(remark_tokens).strip()
        return game_raw, time_token, max_players, remark, ping_flag, biz_date

    def parse_idle_args(self, args: list[str]) -> tuple[str, list[str]]:
        """解析 /有空 参数：[时间] <游戏1,游戏2...>。"""
        tokens = [t.strip() for t in args if t.strip()]
        if not tokens:
            raise BookingError("格式：/有空 [时间] <想玩的游戏>\n示例：/有空 20:30 CS2,瓦 或 /有空 都行")

        available_after = "随时"
        game_tokens = tokens

        # 若第一个参数像时间，则解析为 available_after
        first = tokens[0]
        if len(tokens) >= 2 and (re.search(r"[:：点时]", first) or first in {"随时", "现在", "立刻", "马上"}):
            if first in {"随时", "现在", "立刻", "马上"}:
                available_after = first
            else:
                _, dt = self.parse_start_time(first)
                available_after = f"{dt.strftime('%H:%M')}后"
            game_tokens = tokens[1:]

        games = self.normalize_game_list(",".join(game_tokens))
        if not games:
            raise BookingError("请至少填写一个想玩的游戏，例如：/有空 20:30 CS2,瓦")
        return available_after, games

    # ==================== 核心业务操作 ====================

    async def get_board(self, *, group_id: str, date_token: str | None = None) -> BoardData:
        biz_date = self.parse_target_biz_date(date_token)
        teams = await self.storage.list_open_teams(group_id, biz_date)
        idle_entries = await self.storage.list_active_idle_entries(group_id, biz_date)
        future_counts = await self.storage.count_future_open_teams(group_id, biz_date)
        return BoardData(
            group_id=group_id,
            biz_date=biz_date,
            teams=teams,
            idle_entries=idle_entries,
            future_team_counts=future_counts,
        )

    def _match_idle_entries(self, game_name: str, entries: list[IdleEntry], exclude_user_id: str) -> list[IdleEntry]:
        matched: list[IdleEntry] = []
        for entry in entries:
            if entry.user_id == exclude_user_id:
                continue
            if "都行" in entry.games or game_name in entry.games:
                matched.append(entry)
        return matched

    async def create_team(
        self,
        *,
        group_id: str,
        group_umo: str,
        creator_id: str,
        creator_name: str,
        creator_umo: str,
        game_raw: str,
        time_token: str,
        max_players: int = 0,
        remark: str = "",
        ping_idle: bool | None = None,
    ) -> CreateTeamResult:
        if max_players < 0 or max_players > 100:
            raise BookingError("人数上限应在 0~100 之间（0 表示不限人数）")

        game_name = self.normalize_game_name(game_raw)
        if not game_name:
            raise BookingError("游戏名称不能为空")

        biz_date, start_dt = self.parse_start_time(time_token)
        now_iso = self.now().isoformat(timespec="seconds")

        async with self._lock_for(group_id):
            team_info = await self.storage.create_team_with_creator(
                group_id=group_id,
                biz_date=biz_date,
                game_raw=game_raw.strip(),
                game_name=game_name,
                start_time=start_dt.isoformat(timespec="seconds"),
                max_players=max_players,
                remark=remark.strip(),
                creator_id=creator_id,
                creator_name=creator_name,
                creator_umo=creator_umo,
                group_umo=group_umo,
                created_at=now_iso,
            )

            if self._get_config().auto_remove_idle_on_join:
                await self.storage.remove_idle_entry(group_id, biz_date, creator_id)

            idle_entries = await self.storage.list_active_idle_entries(group_id, biz_date)
            matched = self._match_idle_entries(game_name, idle_entries, exclude_user_id=creator_id)

            pinged_users: list[IdleEntry] = []
            unreached_users: list[IdleEntry] = []
            notices: list[OutboundNotice] = []
            if ping_idle is True and matched:
                await self.storage.mark_team_pinged_idle(team_info.team.id)
                team_info.team.pinged_idle = True
                time_hhmm = start_dt.strftime("%H:%M")
                for entry in matched:
                    if entry.user_umo:
                        pinged_users.append(entry)
                        notices.append(
                            OutboundNotice(
                                umo=entry.user_umo,
                                text=(
                                    f"📣 摇人通知：{creator_name} 发起了「{game_name}」车队 "
                                    f"#{team_info.team.short_id}（{time_hhmm} 发车），"
                                    f"正好匹配你的散人意向！发送「/上车 {team_info.team.short_id}」即可加入。"
                                ),
                            )
                        )
                    else:
                        unreached_users.append(entry)

        return CreateTeamResult(
            team_info=team_info,
            matched_idle_count=len(matched),
            pinged_idle_users=pinged_users,
            unreached_idle_users=unreached_users,
            notices=notices,
        )

    async def join_team(
        self,
        *,
        group_id: str,
        short_id: int,
        user_id: str,
        user_name: str,
        user_umo: str,
        date_token: str | None = None,
    ) -> JoinTeamResult:
        biz_date = self.parse_target_biz_date(date_token)
        now_iso = self.now().isoformat(timespec="seconds")

        async with self._lock_for(group_id):
            existing = await self.storage.get_open_team_by_short_id(group_id, biz_date, short_id)
            if not existing:
                raise BookingError(f"未找到 {biz_date} 业务日的 #{short_id} 开放车队")

            updated, role, waitlist_pos, already_in = await self.storage.join_team(
                team_id=existing.team.id,
                user_id=user_id,
                user_name=user_name,
                user_umo=user_umo,
                joined_at=now_iso,
            )

            if not already_in and role == MemberRoleStatus.JOINED and self._get_config().auto_remove_idle_on_join:
                await self.storage.remove_idle_entry(group_id, biz_date, user_id)

        return JoinTeamResult(
            team_info=updated,
            role_status=role,
            waitlist_position=waitlist_pos,
            already_in_team=already_in,
        )

    async def leave_team(
        self,
        *,
        group_id: str,
        short_id: int,
        user_id: str,
        date_token: str | None = None,
    ) -> LeaveTeamResult:
        biz_date = self.parse_target_biz_date(date_token)

        async with self._lock_for(group_id):
            existing = await self.storage.get_open_team_by_short_id(group_id, biz_date, short_id)
            if not existing:
                raise BookingError(f"未找到 {biz_date} 业务日的 #{short_id} 开放车队")

            try:
                updated, was_waitlist, promoted, new_captain, cancelled = await self.storage.leave_team(
                    team_id=existing.team.id,
                    user_id=user_id,
                )
            except LookupError as exc:
                raise BookingError(f"你不在 #{short_id} 车队（含候补队列）中") from exc

        notices: list[OutboundNotice] = []
        time_hhmm = datetime.fromisoformat(updated.team.start_time).strftime("%H:%M")
        if promoted and promoted.user_umo:
            notices.append(
                OutboundNotice(
                    umo=promoted.user_umo,
                    text=(
                        f"🎉 候补转正通知：车队 #{updated.team.short_id} [{updated.team.game_name}]"
                        f"（{time_hhmm}）空出位置，你已自动递补为正式成员！"
                    ),
                )
            )
        if new_captain and new_captain.user_umo and (not promoted or new_captain.user_id != promoted.user_id):
            notices.append(
                OutboundNotice(
                    umo=new_captain.user_umo,
                    text=(
                        f"👑 队长顺延通知：车队 #{updated.team.short_id} [{updated.team.game_name}]"
                        f" 原发起人已退车，你已自动接任队长。"
                    ),
                )
            )

        return LeaveTeamResult(
            team_info=updated,
            was_waitlist=was_waitlist,
            promoted_member=promoted,
            new_captain=new_captain,
            team_cancelled=cancelled,
            notices=notices,
        )

    async def disband_team(
        self,
        *,
        group_id: str,
        short_id: int,
        operator_id: str,
        is_admin: bool = False,
        date_token: str | None = None,
    ) -> DisbandTeamResult:
        biz_date = self.parse_target_biz_date(date_token)

        async with self._lock_for(group_id):
            existing = await self.storage.get_open_team_by_short_id(group_id, biz_date, short_id)
            if not existing:
                raise BookingError(f"未找到 {biz_date} 业务日的 #{short_id} 开放车队")

            if existing.team.creator_id != operator_id and not is_admin:
                raise BookingError("仅车队发起人或管理员可以解散该车队")

            cancelled = await self.storage.cancel_team(existing.team.id)

        notices: list[OutboundNotice] = []
        time_hhmm = datetime.fromisoformat(cancelled.team.start_time).strftime("%H:%M")
        for member in [*cancelled.joined, *cancelled.waitlist]:
            if member.user_id != operator_id and member.user_umo:
                notices.append(
                    OutboundNotice(
                        umo=member.user_umo,
                        text=(
                            f"❌ 车队解散通知：你报名的 #{cancelled.team.short_id} "
                            f"[{cancelled.team.game_name}]（{time_hhmm}）已被解散。"
                        ),
                    )
                )

        return DisbandTeamResult(team_info=cancelled, notices=notices)

    async def ping_idle_for_team(
        self,
        *,
        group_id: str,
        short_id: int,
        operator_id: str,
        date_token: str | None = None,
    ) -> PingIdleResult:
        biz_date = self.parse_target_biz_date(date_token)

        async with self._lock_for(group_id):
            existing = await self.storage.get_open_team_by_short_id(group_id, biz_date, short_id)
            if not existing:
                raise BookingError(f"未找到 {biz_date} 业务日的 #{short_id} 开放车队")

            if existing.team.creator_id != operator_id:
                raise BookingError("仅车队发起人可以使用 `/摇人` 通知散人池")

            if existing.team.pinged_idle:
                raise BookingError(f"车队 #{short_id} 已经触发过摇人通知，避免重复打扰群友")

            idle_entries = await self.storage.list_active_idle_entries(group_id, biz_date)
            member_ids = {m.user_id for m in [*existing.joined, *existing.waitlist]}
            matched = [
                e
                for e in self._match_idle_entries(existing.team.game_name, idle_entries, exclude_user_id=operator_id)
                if e.user_id not in member_ids
            ]

            await self.storage.mark_team_pinged_idle(existing.team.id)
            existing.team.pinged_idle = True

        notified_users: list[IdleEntry] = []
        unreached_users: list[IdleEntry] = []
        notices: list[OutboundNotice] = []
        time_hhmm = datetime.fromisoformat(existing.team.start_time).strftime("%H:%M")
        for entry in matched:
            if entry.user_umo:
                notified_users.append(entry)
                notices.append(
                    OutboundNotice(
                        umo=entry.user_umo,
                        text=(
                            f"📣 摇人通知：{existing.team.creator_name} 邀请你加入「{existing.team.game_name}」"
                            f"车队 #{existing.team.short_id}（{time_hhmm} 发车），"
                            f"发送「/上车 {existing.team.short_id}」即可加入！"
                        ),
                    )
                )
            else:
                unreached_users.append(entry)

        return PingIdleResult(
            team_info=existing,
            notified_users=notified_users,
            unreached_users=unreached_users,
            notices=notices,
        )

    async def set_idle(
        self,
        *,
        group_id: str,
        user_id: str,
        user_name: str,
        user_umo: str,
        available_after: str,
        games: list[str],
        date_token: str | None = None,
    ) -> IdleEntry:
        biz_date = self.parse_target_biz_date(date_token)
        now_iso = self.now().isoformat(timespec="seconds")
        async with self._lock_for(group_id):
            return await self.storage.upsert_idle_entry(
                group_id=group_id,
                biz_date=biz_date,
                user_id=user_id,
                user_name=user_name,
                user_umo=user_umo,
                available_after=available_after,
                games=games,
                updated_at=now_iso,
            )

    async def cancel_idle(self, *, group_id: str, user_id: str, date_token: str | None = None) -> bool:
        biz_date = self.parse_target_biz_date(date_token)
        async with self._lock_for(group_id):
            return await self.storage.remove_idle_entry(group_id, biz_date, user_id)

    async def get_my_bookings(self, *, group_id: str, user_id: str, date_token: str | None = None) -> MyBookingData:
        biz_date = self.parse_target_biz_date(date_token)
        teams = await self.storage.list_user_teams(group_id, biz_date, user_id)
        joined_teams: list[TeamWithMembers] = []
        waitlist_teams: list[tuple[TeamWithMembers, int]] = []
        for t in teams:
            if any(m.user_id == user_id for m in t.joined):
                joined_teams.append(t)
            else:
                for idx, m in enumerate(t.waitlist, start=1):
                    if m.user_id == user_id:
                        waitlist_teams.append((t, idx))
                        break
        idle = await self.storage.get_idle_entry(group_id, biz_date, user_id)
        return MyBookingData(
            group_id=group_id,
            biz_date=biz_date,
            joined_teams=joined_teams,
            waitlist_teams=waitlist_teams,
            idle_entry=idle,
        )

"""数据模型、枚举与服务层返回结构定义。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class TeamStatus(StrEnum):
    """车队状态枚举。"""

    OPEN = "open"
    CANCELLED = "cancelled"
    ARCHIVED = "archived"


class MemberRoleStatus(StrEnum):
    """车队成员占位状态枚举。"""

    JOINED = "joined"
    WAITLIST = "waitlist"


class IdleStatus(StrEnum):
    """散人意向状态枚举。"""

    ACTIVE = "active"
    ARCHIVED = "archived"


class NotifyMode(StrEnum):
    """开局前提醒方式枚举。"""

    NONE = "none"
    GROUP = "group"
    PRIVATE = "private"
    BOTH = "both"


DEFAULT_GAME_ALIASES: dict[str, str] = {
    "cs": "CS2",
    "csgo": "CS2",
    "go": "CS2",
    "cs2": "CS2",
    "val": "无畏契约",
    "瓦": "无畏契约",
    "瓦罗兰特": "无畏契约",
    "valorant": "无畏契约",
    "lol": "英雄联盟",
    "大乱斗": "英雄联盟",
    "联盟": "英雄联盟",
    "apex": "APEX",
    "派": "APEX",
    "pubg": "PUBG",
    "吃鸡": "PUBG",
    "绝地求生": "PUBG",
    "ow": "守望先锋",
    "守望": "守望先锋",
    "dota": "DOTA2",
    "dota2": "DOTA2",
    "刀塔": "DOTA2",
    "mc": "我的世界",
    "永劫": "永劫无间",
    "naraka": "永劫无间",
    "三角洲": "三角洲行动",
    "怪猎": "怪物猎人",
    "mh": "怪物猎人",
    "随便": "都行",
    "都行": "都行",
    "任意": "都行",
}


@dataclass(slots=True)
class PluginConfig:
    """插件运行时配置。"""

    default_group_id: str = ""
    day_rollover_hour: int = 4
    allow_future_days: int = 7
    notify_mode: NotifyMode = NotifyMode.PRIVATE
    notify_before_minutes: int = 15
    auto_remove_idle_on_join: bool = True
    enable_llm_tool: bool = True
    enable_qq_buttons: bool = False
    qq_button_template_id: str = ""
    game_aliases: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_GAME_ALIASES))

    @classmethod
    def from_mapping(cls, raw: dict[str, Any] | None) -> PluginConfig:
        """从 AstrBotConfig 或普通字典安全构建配置对象。"""
        data = raw or {}
        rollover = int(data.get("day_rollover_hour", 4))
        rollover = max(0, min(12, rollover))

        future_days = max(0, int(data.get("allow_future_days", 7)))
        notify_minutes = max(1, int(data.get("notify_before_minutes", 15)))

        raw_mode = str(data.get("notify_mode", NotifyMode.PRIVATE.value)).strip().lower()
        try:
            notify_mode = NotifyMode(raw_mode)
        except ValueError:
            notify_mode = NotifyMode.PRIVATE

        raw_aliases = data.get("game_aliases")
        aliases = dict(DEFAULT_GAME_ALIASES)
        if isinstance(raw_aliases, dict):
            for k, v in raw_aliases.items():
                key = str(k).strip().lower()
                val = str(v).strip()
                if key and val:
                    aliases[key] = val

        return cls(
            default_group_id=str(data.get("default_group_id", "") or "").strip(),
            day_rollover_hour=rollover,
            allow_future_days=future_days,
            notify_mode=notify_mode,
            notify_before_minutes=notify_minutes,
            auto_remove_idle_on_join=bool(data.get("auto_remove_idle_on_join", True)),
            enable_llm_tool=bool(data.get("enable_llm_tool", True)),
            enable_qq_buttons=bool(data.get("enable_qq_buttons", False)),
            qq_button_template_id=str(data.get("qq_button_template_id", "") or "").strip(),
            game_aliases=aliases,
        )


@dataclass(slots=True)
class Team:
    """车队主表记录。"""

    id: int
    group_id: str
    biz_date: str
    short_id: int
    game_raw: str
    game_name: str
    start_time: str
    max_players: int
    remark: str
    creator_id: str
    creator_name: str
    creator_umo: str
    group_umo: str
    status: TeamStatus
    reminded: bool
    pinged_idle: bool
    created_at: str


@dataclass(slots=True)
class TeamMember:
    """车队成员/候补记录。"""

    id: int
    team_id: int
    user_id: str
    user_name: str
    user_umo: str
    role_status: MemberRoleStatus
    joined_at: str


@dataclass(slots=True)
class TeamWithMembers:
    """聚合车队及其正式成员、候补队列。"""

    team: Team
    joined: list[TeamMember] = field(default_factory=list)
    waitlist: list[TeamMember] = field(default_factory=list)


@dataclass(slots=True)
class IdleEntry:
    """散人意向记录。"""

    id: int
    group_id: str
    biz_date: str
    user_id: str
    user_name: str
    user_umo: str
    available_after: str
    games: list[str]
    status: IdleStatus
    updated_at: str


@dataclass(slots=True)
class UserGroupBind:
    """用户默认群绑定记录。"""

    user_id: str
    group_id: str
    user_umo: str
    updated_at: str


@dataclass(slots=True)
class OutboundNotice:
    """需要主动推送的站内/跨端通知。"""

    umo: str
    text: str


@dataclass(slots=True)
class BoardData:
    """统一看板数据。"""

    group_id: str
    biz_date: str
    teams: list[TeamWithMembers]
    idle_entries: list[IdleEntry]
    future_team_counts: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class CreateTeamResult:
    """发车结果。"""

    team_info: TeamWithMembers
    matched_idle_count: int
    pinged_idle_users: list[IdleEntry] = field(default_factory=list)
    unreached_idle_users: list[IdleEntry] = field(default_factory=list)
    notices: list[OutboundNotice] = field(default_factory=list)


@dataclass(slots=True)
class JoinTeamResult:
    """上车结果。"""

    team_info: TeamWithMembers
    role_status: MemberRoleStatus
    waitlist_position: int | None = None
    already_in_team: bool = False


@dataclass(slots=True)
class LeaveTeamResult:
    """下车结果。"""

    team_info: TeamWithMembers
    was_waitlist: bool
    promoted_member: TeamMember | None = None
    new_captain: TeamMember | None = None
    team_cancelled: bool = False
    notices: list[OutboundNotice] = field(default_factory=list)


@dataclass(slots=True)
class DisbandTeamResult:
    """散车结果。"""

    team_info: TeamWithMembers
    notices: list[OutboundNotice] = field(default_factory=list)


@dataclass(slots=True)
class PingIdleResult:
    """摇人结果。"""

    team_info: TeamWithMembers
    notified_users: list[IdleEntry] = field(default_factory=list)
    unreached_users: list[IdleEntry] = field(default_factory=list)
    notices: list[OutboundNotice] = field(default_factory=list)


@dataclass(slots=True)
class MyBookingData:
    """我的预约汇总数据。"""

    group_id: str
    biz_date: str
    joined_teams: list[TeamWithMembers] = field(default_factory=list)
    waitlist_teams: list[tuple[TeamWithMembers, int]] = field(default_factory=list)
    idle_entry: IdleEntry | None = None

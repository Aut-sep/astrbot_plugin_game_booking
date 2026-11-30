"""移动端纯文本看板渲染与 QQ 官方按钮适配层。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .models import (
    BoardData,
    CreateTeamResult,
    DisbandTeamResult,
    IdleEntry,
    JoinTeamResult,
    LeaveTeamResult,
    MemberRoleStatus,
    MyBookingData,
    PingIdleResult,
    PluginConfig,
    TeamWithMembers,
)


@dataclass(slots=True)
class RenderedPayload:
    """渲染后的响应载荷（纯文本 + 可选 QQ 按钮元数据）。"""

    text: str
    qq_buttons: list[dict[str, Any]] | None = None
    qq_template_id: str = ""


class BookingRenderer:
    """移动端友好的紧凑多行卡片渲染器。"""

    _DIVIDER = "━━━━━━━━━━━━━━"

    def __init__(self, config_getter) -> None:
        self._get_config = config_getter

    @staticmethod
    def _short_date(biz_date: str) -> str:
        # YYYY-MM-DD -> MM-DD
        return biz_date[5:] if len(biz_date) == 10 else biz_date

    @staticmethod
    def _format_hhmm(iso_ts: str) -> str:
        try:
            return datetime.fromisoformat(iso_ts).strftime("%H:%M")
        except ValueError:
            return iso_ts

    def _build_qq_buttons(self, teams: list[TeamWithMembers]) -> list[dict[str, Any]] | None:
        cfg: PluginConfig = self._get_config()
        if not cfg.enable_qq_buttons:
            return None

        rows: list[dict[str, Any]] = []
        # 第一行：通用刷新与发车引导
        rows.append(
            {
                "buttons": [
                    {
                        "id": "refresh_board",
                        "render_data": {"label": "刷新看板", "style": 1},
                        "action": {"type": 2, "data": "/今晚"},
                    },
                    {
                        "id": "my_booking",
                        "render_data": {"label": "我的预约", "style": 0},
                        "action": {"type": 2, "data": "/我的"},
                    },
                ]
            }
        )
        # 为前 3 个车队生成快捷上车按钮（受 QQ 官方每行最多按钮限制）
        team_btns: list[dict[str, Any]] = []
        for item in teams[:3]:
            sid = item.team.short_id
            team_btns.append(
                {
                    "id": f"join_{sid}",
                    "render_data": {"label": f"上车 #{sid}", "style": 1},
                    "action": {"type": 2, "data": f"/上车 {sid}"},
                }
            )
        if team_btns:
            rows.append({"buttons": team_btns})
        return rows

    def _wrap(self, text: str, teams: list[TeamWithMembers] | None = None) -> RenderedPayload:
        cfg: PluginConfig = self._get_config()
        buttons = self._build_qq_buttons(teams or []) if cfg.enable_qq_buttons else None
        return RenderedPayload(
            text=text,
            qq_buttons=buttons,
            qq_template_id=cfg.qq_button_template_id if buttons else "",
        )

    def format_team_card(self, item: TeamWithMembers) -> str:
        t = item.team
        hhmm = self._format_hhmm(t.start_time)
        joined_cnt = len(item.joined)
        wait_cnt = len(item.waitlist)

        if t.max_players == 0:
            cap_str = f"{joined_cnt}人 (不限)"
        elif joined_cnt < t.max_players:
            cap_str = f"{joined_cnt}/{t.max_players}人 (缺{t.max_players - joined_cnt})"
        elif wait_cnt > 0:
            cap_str = f"{joined_cnt}/{t.max_players}人 (满员/候补{wait_cnt})"
        else:
            cap_str = f"{joined_cnt}/{t.max_players}人 (满员)"

        lines = [f"#{t.short_id} [{t.game_name}] {hhmm} | {cap_str}"]
        meta = f"发起：{t.creator_name}"
        if t.remark:
            meta += f" | 备注：{t.remark}"
        lines.append(meta)

        member_names = ", ".join(m.user_name for m in item.joined) or "暂无"
        lines.append(f"成员：{member_names}")
        if wait_cnt > 0:
            wait_names = ", ".join(m.user_name for m in item.waitlist)
            lines.append(f"候补：{wait_names}")
        return "\n".join(lines)

    def render_board(self, board: BoardData) -> RenderedPayload:
        short_d = self._short_date(board.biz_date)
        lines: list[str] = [
            f"📅 开黑看板（{short_d} 业务日）",
            self._DIVIDER,
            "🚗 车队列表：",
        ]
        if board.teams:
            for idx, item in enumerate(board.teams):
                if idx > 0:
                    lines.append("")
                lines.append(self.format_team_card(item))
        else:
            lines.append("暂无车队，发送「/约 游戏 时间 人数」立即发车！")

        lines.append(self._DIVIDER)
        lines.append("🪑 散人有空池：")
        if board.idle_entries:
            for entry in board.idle_entries:
                games_str = ", ".join(entry.games)
                lines.append(f"• {entry.user_name}：{entry.available_after} | 想玩：{games_str}")
        else:
            lines.append("暂无散人登记，发送「/有空 时间 游戏」蹲车！")

        if board.future_team_counts:
            summary = "、".join(f"{self._short_date(d)}({c}车)" for d, c in board.future_team_counts.items())
            lines.append(self._DIVIDER)
            lines.append(f"📆 未来预约：{summary}（发送「/今晚 MM-DD」查看）")

        lines.append(self._DIVIDER)
        lines.append("💡 发送「/上车 编号」加入，「/约 游戏 时间 人数」发车")
        return self._wrap("\n".join(lines), board.teams)

    def render_create_result(self, res: CreateTeamResult) -> RenderedPayload:
        t = res.team_info.team
        lines = [
            f"🚗 发车成功！车队 #{t.short_id}（{self._short_date(t.biz_date)} 业务日）",
            self.format_team_card(res.team_info),
        ]
        if res.pinged_idle_users:
            names = ", ".join(u.user_name for u in res.pinged_idle_users)
            lines.append(f"📣 已向匹配散人私聊发送通知（{len(res.pinged_idle_users)}人）：{names}")
        if res.unreached_idle_users:
            unreached_names = ", ".join(u.user_name for u in res.unreached_idle_users)
            lines.append(f"⚠️ 以下散人尚未私聊过机器人，无法私信通知（请在群内 @ 他们）：{unreached_names}")
        if (
            not res.pinged_idle_users
            and not res.unreached_idle_users
            and res.matched_idle_count > 0
            and not t.pinged_idle
        ):
            lines.append(
                f"💡 当前散人池有 {res.matched_idle_count} 位群友想玩「{t.game_name}」，"
                f"回复「/摇人 {t.short_id}」可通知他们。"
            )
        return self._wrap("\n".join(lines), [res.team_info])

    def render_join_result(self, res: JoinTeamResult) -> RenderedPayload:
        t = res.team_info.team
        if res.already_in_team:
            if res.role_status == MemberRoleStatus.JOINED:
                text = f"ℹ️ 你已经在 #{t.short_id} [{t.game_name}] 车队中了。"
            else:
                text = f"ℹ️ 你已在 #{t.short_id} [{t.game_name}] 候补队列第 {res.waitlist_position} 位。"
            return self._wrap(text, [res.team_info])

        if res.role_status == MemberRoleStatus.JOINED:
            header = f"✅ 上车成功！已加入 #{t.short_id} [{t.game_name}]"
        else:
            header = f"⏳ 车队已满，你已进入 #{t.short_id} [{t.game_name}] 候补第 {res.waitlist_position} 位"
        return self._wrap(f"{header}\n{self.format_team_card(res.team_info)}", [res.team_info])

    def render_leave_result(self, res: LeaveTeamResult) -> RenderedPayload:
        t = res.team_info.team
        if res.team_cancelled:
            return self._wrap(f"💨 你已退出 #{t.short_id} [{t.game_name}]，车队已无成员，自动解散。")
        action = "取消候补" if res.was_waitlist else "下车"
        lines = [f"👋 已{action}：#{t.short_id} [{t.game_name}]"]
        if res.promoted_member:
            lines.append(f"🔄 候补第 1 位「{res.promoted_member.user_name}」已自动递补上车！")
        if res.new_captain:
            lines.append(f"👑 队长权限已顺延给「{res.new_captain.user_name}」。")
        return self._wrap("\n".join(lines), [res.team_info])

    def render_disband_result(self, res: DisbandTeamResult) -> RenderedPayload:
        t = res.team_info.team
        return self._wrap(f"❌ 已解散车队 #{t.short_id} [{t.game_name}]（{self._format_hhmm(t.start_time)}）。")

    def render_ping_result(self, res: PingIdleResult) -> RenderedPayload:
        t = res.team_info.team
        if not res.notified_users and not res.unreached_users:
            return self._wrap(f"🔍 当前散人池暂无匹配「{t.game_name}」且未上车的群友。")
        lines: list[str] = []
        if res.notified_users:
            names = ", ".join(u.user_name for u in res.notified_users)
            lines.append(f"📣 已向 {len(res.notified_users)} 位散人私聊发送摇人通知：{names}")
        if res.unreached_users:
            unreached_names = ", ".join(u.user_name for u in res.unreached_users)
            lines.append(f"⚠️ 以下散人尚未私聊过机器人，无法私信通知（请在群内 @ 他们）：{unreached_names}")
        return self._wrap("\n".join(lines))

    def render_idle_set(self, entry: IdleEntry) -> RenderedPayload:
        games_str = ", ".join(entry.games)
        return self._wrap(
            f"🪑 已登记散人意向（{self._short_date(entry.biz_date)} 业务日）：\n"
            f"• {entry.user_name}：{entry.available_after} | 想玩：{games_str}"
        )

    def render_my_bookings(self, data: MyBookingData) -> RenderedPayload:
        short_d = self._short_date(data.biz_date)
        lines = [f"🎫 我的开黑预约（{short_d} 业务日）", self._DIVIDER]
        if data.joined_teams:
            lines.append("✅ 已上车：")
            for item in data.joined_teams:
                lines.append(self.format_team_card(item))
                lines.append("")
        if data.waitlist_teams:
            lines.append("⏳ 候补中：")
            for item, pos in data.waitlist_teams:
                t = item.team
                lines.append(f"#{t.short_id} [{t.game_name}] {self._format_hhmm(t.start_time)} | 候补第 {pos} 位")
            lines.append("")
        if data.idle_entry:
            games_str = ", ".join(data.idle_entry.games)
            lines.append(f"🪑 散人意向：{data.idle_entry.available_after} | 想玩：{games_str}")

        if not data.joined_teams and not data.waitlist_teams and not data.idle_entry:
            lines.append("当前暂无已报名车队或散人意向。")
            lines.append("发送「/今晚」查看当前看板，「/约 游戏 时间」发车。")

        return self._wrap("\n".join(lines).strip(), data.joined_teams)

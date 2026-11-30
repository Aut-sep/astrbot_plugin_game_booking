"""核心业务逻辑与并发、跨零点、多群隔离单元测试。"""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path

import pytest
import pytest_asyncio
from astrbot_plugin_game_booking.models import MemberRoleStatus, PluginConfig, TeamStatus
from astrbot_plugin_game_booking.service import BookingError, BookingService
from astrbot_plugin_game_booking.storage import BookingStorage


@pytest_asyncio.fixture
async def booking_env(tmp_path: Path):
    db_path = tmp_path / "booking.db"
    storage = BookingStorage(db_path)
    await storage.initialize()

    current_time = [datetime(2026, 11, 30, 20, 0, 0)]
    cfg = PluginConfig()

    service = BookingService(
        storage=storage,
        config_getter=lambda: cfg,
        now_fn=lambda: current_time[0],
    )
    yield storage, service, cfg, current_time
    await storage.close()


@pytest.mark.asyncio
async def test_waitlist_promote_and_captain_handover(booking_env) -> None:
    _, service, _, _ = booking_env

    # 1. 创建 5 人车队（发起人自动占 1 坑）
    created = await service.create_team(
        group_id="g1",
        group_umo="group:g1",
        creator_id="u1",
        creator_name="张三",
        creator_umo="private:u1",
        game_raw="cs",
        time_token="21:00",
        max_players=5,
        remark="官匹",
    )
    assert created.team_info.team.game_name == "CS2"
    assert created.team_info.team.short_id == 1
    assert len(created.team_info.joined) == 1

    # 2. 第 2~5 人加入为正式成员，第 6~7 人进入候补
    for idx in range(2, 6):
        res = await service.join_team(
            group_id="g1",
            short_id=1,
            user_id=f"u{idx}",
            user_name=f"玩家{idx}",
            user_umo=f"private:u{idx}",
        )
        assert res.role_status == MemberRoleStatus.JOINED

    res6 = await service.join_team(group_id="g1", short_id=1, user_id="u6", user_name="候补甲", user_umo="private:u6")
    assert res6.role_status == MemberRoleStatus.WAITLIST
    assert res6.waitlist_position == 1

    res7 = await service.join_team(group_id="g1", short_id=1, user_id="u7", user_name="候补乙", user_umo="private:u7")
    assert res7.role_status == MemberRoleStatus.WAITLIST
    assert res7.waitlist_position == 2

    # 3. 第 2 人下车，候补第 1 人自动转正并收到通知
    leave_res = await service.leave_team(group_id="g1", short_id=1, user_id="u2")
    assert leave_res.promoted_member is not None
    assert leave_res.promoted_member.user_id == "u6"
    assert len(leave_res.team_info.joined) == 5
    assert len(leave_res.team_info.waitlist) == 1
    assert any(n.umo == "private:u6" and "递补" in n.text for n in leave_res.notices)

    # 4. 发起人 u1 退车，候补 u7 转正，且队长顺延给最早加入的 u3
    cap_leave = await service.leave_team(group_id="g1", short_id=1, user_id="u1")
    assert cap_leave.promoted_member is not None
    assert cap_leave.promoted_member.user_id == "u7"
    assert cap_leave.new_captain is not None
    assert cap_leave.new_captain.user_id == "u3"
    assert cap_leave.team_info.team.creator_id == "u3"


@pytest.mark.asyncio
async def test_concurrent_join_no_oversell(booking_env) -> None:
    _, service, _, _ = booking_env

    await service.create_team(
        group_id="g1",
        group_umo="group:g1",
        creator_id="u1",
        creator_name="队长",
        creator_umo="private:u1",
        game_raw="lol",
        time_token="22:00",
        max_players=3,
    )

    results = await asyncio.gather(
        *[
            service.join_team(
                group_id="g1",
                short_id=1,
                user_id=f"u{i}",
                user_name=f"P{i}",
                user_umo=f"private:u{i}",
            )
            for i in range(2, 10)
        ]
    )

    joined_res = [r for r in results if r.role_status == MemberRoleStatus.JOINED]
    wait_res = [r for r in results if r.role_status == MemberRoleStatus.WAITLIST]
    assert len(joined_res) == 2  # 加上队长共 3 人，绝不超员
    assert len(wait_res) == 6


@pytest.mark.asyncio
async def test_cross_midnight_biz_date(booking_env) -> None:
    _, service, _, current_time = booking_env

    # 2026-12-01 凌晨 01:00（早于 04:00），业务日仍归属 2026-11-30
    current_time[0] = datetime(2026, 12, 1, 1, 0, 0)
    assert service.get_biz_date() == "2026-11-30"

    res = await service.create_team(
        group_id="g1",
        group_umo="group:g1",
        creator_id="u1",
        creator_name="夜猫子",
        creator_umo="private:u1",
        game_raw="val",
        time_token="02:00",
        max_players=5,
    )
    assert res.team_info.team.biz_date == "2026-11-30"
    assert res.team_info.team.start_time == "2026-12-01T02:00:00"

    board = await service.get_board(group_id="g1")
    assert board.biz_date == "2026-11-30"
    assert len(board.teams) == 1

    # 过了凌晨 04:00 后，业务日切换为 2026-12-01
    current_time[0] = datetime(2026, 12, 1, 4, 5, 0)
    assert service.get_biz_date() == "2026-12-01"


@pytest.mark.asyncio
async def test_idle_pool_controlled_ping(booking_env) -> None:
    _, service, _, _ = booking_env

    # 两位散人登记，其中一人想玩 瓦，另一人 随便
    await service.set_idle(
        group_id="g1",
        user_id="idle1",
        user_name="散人甲",
        user_umo="private:idle1",
        available_after="20:30后",
        games=["CS2", "无畏契约"],
    )
    await service.set_idle(
        group_id="g1",
        user_id="idle2",
        user_name="散人乙",
        user_umo="private:idle2",
        available_after="随时",
        games=["都行"],
    )

    # 未带摇人参数发车：不主动推送通知，仅返回 matched_idle_count=2
    c1 = await service.create_team(
        group_id="g1",
        group_umo="group:g1",
        creator_id="u1",
        creator_name="发车人",
        creator_umo="private:u1",
        game_raw="瓦",
        time_token="21:30",
        max_players=5,
        ping_idle=None,
    )
    assert c1.matched_idle_count == 2
    assert c1.notices == []
    assert c1.team_info.team.pinged_idle is False

    # 非发起人摇人应报错
    with pytest.raises(BookingError, match="仅车队发起人"):
        await service.ping_idle_for_team(group_id="g1", short_id=1, operator_id="other")

    # 发起人调用 /摇人：成功通知 2 位散人
    ping_res = await service.ping_idle_for_team(group_id="g1", short_id=1, operator_id="u1")
    assert len(ping_res.notified_users) == 2
    assert len(ping_res.notices) == 2

    # 再次摇人应拒绝，防止重复轰炸
    with pytest.raises(BookingError, match="已经触发过摇人"):
        await service.ping_idle_for_team(group_id="g1", short_id=1, operator_id="u1")


@pytest.mark.asyncio
async def test_multi_group_isolation_and_bind(booking_env) -> None:
    _, service, cfg, _ = booking_env

    await service.create_team(
        group_id="group_A",
        group_umo="group:A",
        creator_id="u1",
        creator_name="A队长",
        creator_umo="private:u1",
        game_raw="cs2",
        time_token="21:00",
        max_players=5,
    )
    await service.create_team(
        group_id="group_B",
        group_umo="group:B",
        creator_id="u2",
        creator_name="B队长",
        creator_umo="private:u2",
        game_raw="apex",
        time_token="21:00",
        max_players=3,
    )

    board_a = await service.get_board(group_id="group_A")
    board_b = await service.get_board(group_id="group_B")
    assert len(board_a.teams) == 1
    assert board_a.teams[0].team.game_name == "CS2"
    assert board_a.teams[0].team.short_id == 1
    assert len(board_b.teams) == 1
    assert board_b.teams[0].team.game_name == "APEX"
    assert board_b.teams[0].team.short_id == 1

    # 未绑定且无 default_group_id 时报错
    with pytest.raises(BookingError, match="还未绑定默认群组"):
        await service.resolve_group_id(user_id="new_user", event_group_id=None)

    # 配置 default_group_id 后自动回落
    cfg.default_group_id = "group_A"
    assert await service.resolve_group_id(user_id="new_user", event_group_id=None) == "group_A"

    # 群内交互后自动绑定到 group_B
    await service.record_group_interaction(user_id="new_user", group_id="group_B", user_umo="private:new_user")
    assert await service.resolve_group_id(user_id="new_user", event_group_id=None) == "group_B"

    # 散车后状态为 cancelled
    disband = await service.disband_team(group_id="group_A", short_id=1, operator_id="u1")
    assert disband.team_info.team.status == TeamStatus.CANCELLED


@pytest.mark.asyncio
async def test_umo_fallback_backfill_and_unreached_ping(booking_env) -> None:
    storage, service, _, _ = booking_env

    # 1. 群内有人交互过，记录群 UMO；玩家 u1 曾在私聊绑定过，拥有私聊 UMO
    await service.record_group_interaction(user_id="u0", group_id="g1", user_umo="", group_umo="group:g1")
    await service.record_group_interaction(user_id="u1", group_id="g1", user_umo="private:u1")

    # 2. u1 在私聊发车（group_umo 为空），应自动补全 group_umo="group:g1"
    created = await service.create_team(
        group_id="g1",
        group_umo="",
        creator_id="u1",
        creator_name="私聊发车人",
        creator_umo="private:u1",
        game_raw="cs2",
        time_token="21:00",
        max_players=5,
    )
    assert created.team_info.team.group_umo == "group:g1"

    # 3. u2 仅在群里登记散人（user_umo 为空），摇人时应归入 unreached_users 而非静默失败
    await service.set_idle(
        group_id="g1",
        user_id="u2",
        user_name="纯群散人",
        user_umo="",
        available_after="20:30后",
        games=["CS2"],
    )
    ping_res = await service.ping_idle_for_team(group_id="g1", short_id=1, operator_id="u1")
    assert ping_res.notified_users == []
    assert len(ping_res.unreached_users) == 1
    assert ping_res.unreached_users[0].user_id == "u2"

    # 4. u2 在群里上车（user_umo=""），随后私聊过一次机器人，应自动回填 team_members.user_umo
    await service.join_team(group_id="g1", short_id=1, user_id="u2", user_name="纯群散人", user_umo="")
    await service.record_group_interaction(user_id="u2", group_id="g1", user_umo="private:u2")
    team_after = await storage.get_open_team_by_short_id("g1", created.team_info.team.biz_date, 1)
    assert team_after is not None
    u2_member = next(m for m in team_after.joined if m.user_id == "u2")
    assert u2_member.user_umo == "private:u2"


@pytest.mark.asyncio
async def test_chinese_time_default_evening(booking_env) -> None:
    _, service, _, _ = booking_env

    _, dt_8 = service.parse_start_time("8点")
    assert dt_8.hour == 20 and dt_8.minute == 0

    _, dt_930 = service.parse_start_time("9点半")
    assert dt_930.hour == 21 and dt_930.minute == 30

    _, dt_am = service.parse_start_time("上午9点")
    assert dt_am.hour == 9 and dt_am.minute == 0

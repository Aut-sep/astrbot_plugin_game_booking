"""定时任务与移动端渲染器单元测试。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
from astrbot_plugin_game_booking.models import NotifyMode, PluginConfig
from astrbot_plugin_game_booking.renderer import BookingRenderer
from astrbot_plugin_game_booking.scheduler import BookingScheduler
from astrbot_plugin_game_booking.service import BookingService
from astrbot_plugin_game_booking.storage import BookingStorage


@pytest.mark.asyncio
async def test_scheduler_reminder_and_archive(tmp_path: Path) -> None:
    storage = BookingStorage(tmp_path / "sched.db")
    await storage.initialize()

    current_time = [datetime(2026, 11, 30, 20, 40, 0)]
    cfg = PluginConfig(notify_mode=NotifyMode.BOTH, notify_before_minutes=15)
    service = BookingService(storage, lambda: cfg, now_fn=lambda: current_time[0])

    sent: list[tuple[str, str]] = []

    async def fake_send(umo: str, text: str) -> None:
        sent.append((umo, text))

    scheduler = BookingScheduler(
        storage=storage,
        service=service,
        config_getter=lambda: cfg,
        send_fn=fake_send,
    )

    try:
        # 创建 21:00 发车的车队（距离 20:40 还有 20 分钟，尚未进入 15 分钟窗口）
        await service.create_team(
            group_id="g1",
            group_umo="group:g1",
            creator_id="u1",
            creator_name="队长",
            creator_umo="private:u1",
            game_raw="cs2",
            time_token="21:00",
            max_players=5,
        )
        await service.join_team(
            group_id="g1",
            short_id=1,
            user_id="u2",
            user_name="队员",
            user_umo="private:u2",
        )

        _, _, reminded = await scheduler.run_once()
        assert reminded == 0
        assert sent == []

        # 推进到 20:50（进入 15 分钟窗口），触发群 + 私聊提醒
        current_time[0] = datetime(2026, 11, 30, 20, 50, 0)
        _, _, reminded = await scheduler.run_once()
        assert reminded == 1
        umos = {u for u, _ in sent}
        assert umos == {"group:g1", "private:u1", "private:u2"}

        # 再次执行不会重复提醒
        sent.clear()
        _, _, reminded2 = await scheduler.run_once()
        assert reminded2 == 0
        assert sent == []

        # 推进到次日 04:01，自动归档上一业务日车队
        current_time[0] = datetime(2026, 12, 1, 4, 1, 0)
        archived_t, _, _ = await scheduler.run_once()
        assert archived_t == 1
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_renderer_mobile_card_and_qq_buttons(tmp_path: Path) -> None:
    storage = BookingStorage(tmp_path / "render.db")
    await storage.initialize()
    cfg = PluginConfig(enable_qq_buttons=False)
    service = BookingService(storage, lambda: cfg, now_fn=lambda: datetime(2026, 11, 30, 20, 0, 0))
    renderer = BookingRenderer(lambda: cfg)

    try:
        await service.create_team(
            group_id="g1",
            group_umo="group:g1",
            creator_id="u1",
            creator_name="张三",
            creator_umo="private:u1",
            game_raw="cs2",
            time_token="21:00",
            max_players=5,
            remark="官匹来枪男",
        )
        await service.set_idle(
            group_id="g1",
            user_id="u2",
            user_name="小明",
            user_umo="private:u2",
            available_after="20:30后",
            games=["CS2", "英雄联盟"],
        )

        board = await service.get_board(group_id="g1")
        payload_plain = renderer.render_board(board)
        assert "📅 开黑看板（11-30 业务日）" in payload_plain.text
        assert "#1 [CS2] 21:00 | 1/5人 (缺4)" in payload_plain.text
        assert "• 小明：20:30后 | 想玩：CS2, 英雄联盟" in payload_plain.text
        assert payload_plain.qq_buttons is None

        # 开启 QQ 按钮后生成快捷按钮结构
        cfg.enable_qq_buttons = True
        cfg.qq_button_template_id = "tpl_123"
        payload_btn = renderer.render_board(board)
        assert payload_btn.qq_buttons is not None
        assert payload_btn.qq_template_id == "tpl_123"
    finally:
        await storage.close()

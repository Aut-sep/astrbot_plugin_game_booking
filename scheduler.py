"""后台定时任务：开黑前提醒与跨业务日自动归档。"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from .models import NotifyMode, PluginConfig, TeamWithMembers
from .service import BookingService
from .storage import BookingStorage

SendNoticeFn = Callable[[str, str], Awaitable[None]]
LogFn = Callable[[str], None]


class BookingScheduler:
    """异步定时任务调度器。"""

    def __init__(
        self,
        *,
        storage: BookingStorage,
        service: BookingService,
        config_getter: Callable[[], PluginConfig],
        send_fn: SendNoticeFn,
        log_error: LogFn | None = None,
        interval_seconds: float = 30.0,
    ) -> None:
        self.storage = storage
        self.service = service
        self._get_config = config_getter
        self._send_fn = send_fn
        self._log_error = log_error or (lambda msg: None)
        self._interval = max(1.0, interval_seconds)
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    def start(self) -> None:
        """启动后台调度循环。"""
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="game_booking_scheduler")

    async def stop(self) -> None:
        """优雅停止后台调度循环。"""
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover
                self._log_error(f"game_booking scheduler tick error: {exc!r}")

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._interval)
            except TimeoutError:
                continue

    async def run_once(self) -> tuple[int, int, int]:
        """执行单次检查：跨业务日归档 + 开局前提醒。

        返回: (归档车队数, 归档散人数, 发送提醒车队数)
        """
        now = self.service.now()
        current_biz_date = self.service.get_biz_date(now)
        archived_teams, archived_idle = await self.storage.archive_before_biz_date(current_biz_date)

        cfg = self._get_config()
        if cfg.notify_mode == NotifyMode.NONE:
            return archived_teams, archived_idle, 0

        window_end = now + timedelta(minutes=cfg.notify_before_minutes)
        due_teams = await self.storage.list_teams_due_for_reminder(
            window_end_iso=window_end.isoformat(timespec="seconds"),
            now_iso=now.isoformat(timespec="seconds"),
        )

        reminded_count = 0
        for item in due_teams:
            await self.storage.mark_team_reminded(item.team.id)
            await self._dispatch_reminder(item, cfg)
            reminded_count += 1

        return archived_teams, archived_idle, reminded_count

    async def _dispatch_reminder(self, item: TeamWithMembers, cfg: PluginConfig) -> None:
        t = item.team
        try:
            hhmm = datetime.fromisoformat(t.start_time).strftime("%H:%M")
        except ValueError:
            hhmm = t.start_time

        member_names = ", ".join(m.user_name for m in item.joined) or "暂无"

        if cfg.notify_mode in {NotifyMode.GROUP, NotifyMode.BOTH} and t.group_umo:
            group_msg = (
                f"⏰ 开黑提醒：车队 #{t.short_id} [{t.game_name}] 将于 {hhmm} 发车！\n"
                f"成员（{len(item.joined)}人）：{member_names}"
            )
            await self._safe_send(t.group_umo, group_msg)

        if cfg.notify_mode in {NotifyMode.PRIVATE, NotifyMode.BOTH}:
            private_msg = (
                f"⏰ 开黑提醒：你报名的 #{t.short_id} [{t.game_name}] 将于 {hhmm} 发车，"
                f"请准时上线！（当前成员：{member_names}）"
            )
            for member in item.joined:
                if member.user_umo:
                    await self._safe_send(member.user_umo, private_msg)

    async def _safe_send(self, umo: str, text: str) -> None:
        try:
            await self._send_fn(umo, text)
        except Exception as exc:
            self._log_error(f"推送提醒失败 (umo={umo}): {exc!r}")

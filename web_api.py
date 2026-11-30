"""AstrBot 插件自带 WebUI 页面的后端 API 路由注册与处理器。"""

from __future__ import annotations

from typing import Any

from astrbot.api import logger

from .models import MemberRoleStatus
from .service import BookingError

try:
    from quart import jsonify, request
except ImportError:  # pragma: no cover - 仅在无 quart 的本地单元测试环境兜底
    jsonify = None  # type: ignore[assignment]
    request = None  # type: ignore[assignment]


class WebAPIMixin:
    """为 GameBookingPlugin 提供 AstrBot WebUI Pages API 能力。"""

    def _register_web_api(self) -> None:
        register_web_api = getattr(self.context, "register_web_api", None)
        if not callable(register_web_api):
            logger.warning("astrbot_plugin_game_booking: context.register_web_api 不可用，跳过 WebUI API 注册")
            return

        plugin_id = "astrbot_plugin_game_booking"
        routes = [
            ("board", self._api_get_board, ["GET"], "获取开黑预约看板"),
            ("create_team", self._api_create_team, ["POST"], "发起开黑车队"),
            ("join_team", self._api_join_team, ["POST"], "加入车队或候补"),
            ("leave_team", self._api_leave_team, ["POST"], "退出车队或取消候补"),
            ("disband_team", self._api_disband_team, ["POST"], "解散车队"),
            ("set_idle", self._api_set_idle, ["POST"], "登记散人意向"),
            ("cancel_idle", self._api_cancel_idle, ["POST"], "移出散人意向"),
        ]
        for name, handler, methods, desc in routes:
            register_web_api(f"/{plugin_id}/{name}", handler, methods, desc)

    @staticmethod
    def _api_error(message: str, status: int = 400):
        return jsonify({"success": False, "error": message}), status

    @staticmethod
    def _team_to_dict(item: Any) -> dict[str, Any]:
        t = item.team
        return {
            "id": t.id,
            "short_id": t.short_id,
            "group_id": t.group_id,
            "biz_date": t.biz_date,
            "game_name": t.game_name,
            "start_time": t.start_time,
            "max_players": t.max_players,
            "remark": t.remark,
            "creator_id": t.creator_id,
            "creator_name": t.creator_name,
            "status": t.status.value,
            "joined": [{"user_id": m.user_id, "user_name": m.user_name, "joined_at": m.joined_at} for m in item.joined],
            "waitlist": [
                {"user_id": m.user_id, "user_name": m.user_name, "joined_at": m.joined_at} for m in item.waitlist
            ],
        }

    async def _read_json(self) -> dict[str, Any]:
        data = await request.get_json(silent=True)
        return data if isinstance(data, dict) else {}

    def _resolve_web_group(self, raw_group: str | None) -> str:
        gid = (raw_group or "").strip()
        if gid:
            return gid
        return self._get_config().default_group_id or "default"

    async def _api_get_board(self):
        await self._ensure_initialized()
        gid = self._resolve_web_group(request.args.get("group_id"))
        date_token = (request.args.get("date") or "").strip() or None
        try:
            board = await self.service.get_board(group_id=gid, date_token=date_token)
            return jsonify(
                {
                    "success": True,
                    "data": {
                        "group_id": board.group_id,
                        "biz_date": board.biz_date,
                        "current_biz_date": self.service.get_biz_date(),
                        "teams": [self._team_to_dict(t) for t in board.teams],
                        "idle_entries": [
                            {
                                "user_id": e.user_id,
                                "user_name": e.user_name,
                                "available_after": e.available_after,
                                "games": e.games,
                                "updated_at": e.updated_at,
                            }
                            for e in board.idle_entries
                        ],
                        "future_team_counts": board.future_team_counts,
                    },
                }
            )
        except BookingError as exc:
            return self._api_error(str(exc))

    async def _api_create_team(self):
        await self._ensure_initialized()
        body = await self._read_json()
        gid = self._resolve_web_group(body.get("group_id"))
        user_id = str(body.get("user_id") or "").strip()
        user_name = str(body.get("user_name") or "").strip()
        game = str(body.get("game") or "").strip()
        time_token = str(body.get("time") or "").strip()
        remark = str(body.get("remark") or "").strip()
        try:
            max_players = int(body.get("max_players") or 0)
        except (TypeError, ValueError):
            return self._api_error("人数上限必须为整数")

        if not user_id or not user_name:
            return self._api_error("请先填写你的昵称")

        try:
            res = await self.service.create_team(
                group_id=gid,
                group_umo="",
                creator_id=user_id,
                creator_name=user_name,
                creator_umo="",
                game_raw=game,
                time_token=time_token,
                max_players=max_players,
                remark=remark,
                ping_idle=None,
            )
            return jsonify({"success": True, "team": self._team_to_dict(res.team_info)})
        except BookingError as exc:
            return self._api_error(str(exc))

    async def _api_join_team(self):
        await self._ensure_initialized()
        body = await self._read_json()
        gid = self._resolve_web_group(body.get("group_id"))
        date_token = str(body.get("date") or "").strip() or None
        user_id = str(body.get("user_id") or "").strip()
        user_name = str(body.get("user_name") or "").strip()
        try:
            short_id = int(body.get("short_id") or 0)
        except (TypeError, ValueError):
            return self._api_error("无效的车队编号")

        if not user_id or not user_name:
            return self._api_error("请先填写你的昵称")

        try:
            res = await self.service.join_team(
                group_id=gid,
                short_id=short_id,
                user_id=user_id,
                user_name=user_name,
                user_umo="",
                date_token=date_token,
            )
            msg = (
                "你已在该车队中"
                if res.already_in_team
                else (
                    "上车成功！"
                    if res.role_status == MemberRoleStatus.JOINED
                    else f"车队已满，已进入候补第 {res.waitlist_position} 位"
                )
            )
            return jsonify({"success": True, "message": msg, "team": self._team_to_dict(res.team_info)})
        except BookingError as exc:
            return self._api_error(str(exc))

    async def _api_leave_team(self):
        await self._ensure_initialized()
        body = await self._read_json()
        gid = self._resolve_web_group(body.get("group_id"))
        date_token = str(body.get("date") or "").strip() or None
        user_id = str(body.get("user_id") or "").strip()
        try:
            short_id = int(body.get("short_id") or 0)
        except (TypeError, ValueError):
            return self._api_error("无效的车队编号")

        if not user_id:
            return self._api_error("缺少用户标识")

        try:
            res = await self.service.leave_team(
                group_id=gid,
                short_id=short_id,
                user_id=user_id,
                date_token=date_token,
            )
            await self._dispatch_notices(res.notices)
            msg = "车队已无成员，自动解散" if res.team_cancelled else ("已取消候补" if res.was_waitlist else "已下车")
            return jsonify({"success": True, "message": msg})
        except BookingError as exc:
            return self._api_error(str(exc))

    async def _api_disband_team(self):
        await self._ensure_initialized()
        body = await self._read_json()
        gid = self._resolve_web_group(body.get("group_id"))
        date_token = str(body.get("date") or "").strip() or None
        user_id = str(body.get("user_id") or "").strip()
        try:
            short_id = int(body.get("short_id") or 0)
        except (TypeError, ValueError):
            return self._api_error("无效的车队编号")

        if not user_id:
            return self._api_error("缺少用户标识")

        try:
            res = await self.service.disband_team(
                group_id=gid,
                short_id=short_id,
                operator_id=user_id,
                is_admin=False,
                date_token=date_token,
            )
            await self._dispatch_notices(res.notices)
            return jsonify({"success": True, "message": f"已解散车队 #{short_id}"})
        except BookingError as exc:
            return self._api_error(str(exc))

    async def _api_set_idle(self):
        await self._ensure_initialized()
        body = await self._read_json()
        gid = self._resolve_web_group(body.get("group_id"))
        user_id = str(body.get("user_id") or "").strip()
        user_name = str(body.get("user_name") or "").strip()
        available_after = str(body.get("available_after") or "随时").strip()
        games_raw = str(body.get("games") or "").strip()

        if not user_id or not user_name:
            return self._api_error("请先填写你的昵称")
        if not games_raw:
            return self._api_error("请填写想玩的游戏")

        try:
            parsed_time, parsed_games = self.service.parse_idle_args([available_after, games_raw])
            entry = await self.service.set_idle(
                group_id=gid,
                user_id=user_id,
                user_name=user_name,
                user_umo="",
                available_after=parsed_time,
                games=parsed_games,
            )
            return jsonify({"success": True, "message": f"已登记：{entry.available_after} · {', '.join(entry.games)}"})
        except BookingError as exc:
            return self._api_error(str(exc))

    async def _api_cancel_idle(self):
        await self._ensure_initialized()
        body = await self._read_json()
        gid = self._resolve_web_group(body.get("group_id"))
        user_id = str(body.get("user_id") or "").strip()
        if not user_id:
            return self._api_error("缺少用户标识")
        try:
            removed = await self.service.cancel_idle(group_id=gid, user_id=user_id)
            return jsonify({"success": True, "message": "已从散人池下线" if removed else "你当前不在散人池中"})
        except BookingError as exc:
            return self._api_error(str(exc))

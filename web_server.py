"""轻量级开黑预约 Web 看板服务（基于 Python 标准库，零外部依赖）。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

BASE_DIR = Path(__file__).resolve().parent
INDEX_HTML_PATH = BASE_DIR / "web" / "index.html"
_PKG_NAME = "astrbot_plugin_game_booking"

if _PKG_NAME not in sys.modules:
    _spec = importlib.util.spec_from_file_location(
        _PKG_NAME,
        location=str(BASE_DIR / "__init__.py"),
        submodule_search_locations=[str(BASE_DIR)],
    )
    assert _spec is not None
    _pkg = importlib.util.module_from_spec(_spec)
    _pkg.__path__ = [str(BASE_DIR)]
    sys.modules[_PKG_NAME] = _pkg

from astrbot_plugin_game_booking.models import MemberRoleStatus, PluginConfig  # noqa: E402
from astrbot_plugin_game_booking.service import BookingError, BookingService  # noqa: E402
from astrbot_plugin_game_booking.storage import BookingStorage  # noqa: E402


class WebBookingApp:
    """封装异步 BookingService 供同步 HTTP 处理器安全调用。"""

    def __init__(self, db_path: Path, default_group_id: str = "default") -> None:
        self.db_path = db_path
        self.config = PluginConfig(default_group_id=default_group_id)
        self.storage = BookingStorage(db_path)
        self.service = BookingService(self.storage, lambda: self.config)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name="booking-web-loop", daemon=True)
        self._thread.start()
        self.run(self.storage.initialize())

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def run(self, coro: Any) -> Any:
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result(timeout=15)

    def close(self) -> None:
        self.run(self.storage.close())
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=3)

    def _team_to_dict(self, item: Any) -> dict[str, Any]:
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

    def get_board(self, group_id: str, date_token: str | None = None) -> dict[str, Any]:
        gid = group_id.strip() or self.config.default_group_id or "default"
        board = self.run(self.service.get_board(group_id=gid, date_token=date_token or None))
        return {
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
        }

    def create_team(self, payload: dict[str, Any]) -> dict[str, Any]:
        gid = str(payload.get("group_id") or self.config.default_group_id or "default").strip()
        user_id = str(payload.get("user_id") or "").strip()
        user_name = str(payload.get("user_name") or "").strip()
        game = str(payload.get("game") or "").strip()
        time_token = str(payload.get("time") or "").strip()
        max_players = int(payload.get("max_players") or 0)
        remark = str(payload.get("remark") or "").strip()

        if not user_id or not user_name:
            raise BookingError("请先设置你的昵称")
        res = self.run(
            self.service.create_team(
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
        )
        return {"team": self._team_to_dict(res.team_info)}

    def join_team(self, payload: dict[str, Any]) -> dict[str, Any]:
        gid = str(payload.get("group_id") or self.config.default_group_id or "default").strip()
        short_id = int(payload.get("short_id") or 0)
        date_token = str(payload.get("date") or "").strip() or None
        user_id = str(payload.get("user_id") or "").strip()
        user_name = str(payload.get("user_name") or "").strip()
        if not user_id or not user_name:
            raise BookingError("请先设置你的昵称")
        res = self.run(
            self.service.join_team(
                group_id=gid,
                short_id=short_id,
                user_id=user_id,
                user_name=user_name,
                user_umo="",
                date_token=date_token,
            )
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
        return {"message": msg, "team": self._team_to_dict(res.team_info)}

    def leave_team(self, payload: dict[str, Any]) -> dict[str, Any]:
        gid = str(payload.get("group_id") or self.config.default_group_id or "default").strip()
        short_id = int(payload.get("short_id") or 0)
        date_token = str(payload.get("date") or "").strip() or None
        user_id = str(payload.get("user_id") or "").strip()
        if not user_id:
            raise BookingError("缺少用户标识")
        res = self.run(
            self.service.leave_team(
                group_id=gid,
                short_id=short_id,
                user_id=user_id,
                date_token=date_token,
            )
        )
        msg = "车队已无成员，自动解散" if res.team_cancelled else ("已取消候补" if res.was_waitlist else "已下车")
        return {"message": msg}

    def disband_team(self, payload: dict[str, Any]) -> dict[str, Any]:
        gid = str(payload.get("group_id") or self.config.default_group_id or "default").strip()
        short_id = int(payload.get("short_id") or 0)
        date_token = str(payload.get("date") or "").strip() or None
        user_id = str(payload.get("user_id") or "").strip()
        if not user_id:
            raise BookingError("缺少用户标识")
        self.run(
            self.service.disband_team(
                group_id=gid,
                short_id=short_id,
                operator_id=user_id,
                is_admin=False,
                date_token=date_token,
            )
        )
        return {"message": f"已解散车队 #{short_id}"}

    def set_idle(self, payload: dict[str, Any]) -> dict[str, Any]:
        gid = str(payload.get("group_id") or self.config.default_group_id or "default").strip()
        user_id = str(payload.get("user_id") or "").strip()
        user_name = str(payload.get("user_name") or "").strip()
        available_after = str(payload.get("available_after") or "随时").strip()
        games_raw = str(payload.get("games") or "").strip()
        if not user_id or not user_name:
            raise BookingError("请先设置你的昵称")
        if not games_raw:
            raise BookingError("请填写想玩的游戏")
        parsed_time, parsed_games = self.service.parse_idle_args([available_after, games_raw])
        entry = self.run(
            self.service.set_idle(
                group_id=gid,
                user_id=user_id,
                user_name=user_name,
                user_umo="",
                available_after=parsed_time,
                games=parsed_games,
            )
        )
        return {"message": f"已登记：{entry.available_after} · {', '.join(entry.games)}"}

    def cancel_idle(self, payload: dict[str, Any]) -> dict[str, Any]:
        gid = str(payload.get("group_id") or self.config.default_group_id or "default").strip()
        user_id = str(payload.get("user_id") or "").strip()
        if not user_id:
            raise BookingError("缺少用户标识")
        removed = self.run(self.service.cancel_idle(group_id=gid, user_id=user_id))
        return {"message": "已从散人池下线" if removed else "你当前不在散人池中"}


def make_handler(app: WebBookingApp) -> type[BaseHTTPRequestHandler]:
    class BookingHTTPHandler(BaseHTTPRequestHandler):
        server_version = "GameBookingWeb/1.0"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, data: dict[str, Any], status: HTTPStatus = HTTPStatus.OK) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, html_bytes: bytes) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html_bytes)))
            self.end_headers()
            self.wfile.write(html_bytes)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                parsed = json.loads(raw.decode("utf-8"))
                return parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError as exc:
                raise BookingError("请求 JSON 格式无效") from exc

        @staticmethod
        def _normalize_path(raw_path: str) -> str:
            path = raw_path
            if path.startswith("/booking"):
                path = path[len("/booking") :] or "/"
            return path

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = self._normalize_path(parsed.path)

            if path in {"/", "/index.html"}:
                if not INDEX_HTML_PATH.exists():
                    self._send_json({"error": "index.html not found"}, HTTPStatus.NOT_FOUND)
                    return
                self._send_html(INDEX_HTML_PATH.read_bytes())
                return

            if path == "/api/health":
                self._send_json({"ok": True, "db": str(app.db_path)})
                return

            if path == "/api/board":
                qs = parse_qs(parsed.query)
                group_id = (qs.get("group_id") or [""])[0]
                date_token = (qs.get("date") or [""])[0]
                try:
                    data = app.get_board(group_id=group_id, date_token=date_token or None)
                    self._send_json({"ok": True, "data": data})
                except BookingError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return

            self._send_json({"ok": False, "error": "Not Found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = self._normalize_path(parsed.path)
            try:
                body = self._read_json_body()
                if path == "/api/teams":
                    res = app.create_team(body)
                elif path == "/api/teams/join":
                    res = app.join_team(body)
                elif path == "/api/teams/leave":
                    res = app.leave_team(body)
                elif path == "/api/teams/disband":
                    res = app.disband_team(body)
                elif path == "/api/idle":
                    res = app.set_idle(body)
                elif path == "/api/idle/cancel":
                    res = app.cancel_idle(body)
                else:
                    self._send_json({"ok": False, "error": "Not Found"}, HTTPStatus.NOT_FOUND)
                    return
                self._send_json({"ok": True, **res})
            except BookingError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except ValueError as exc:
                self._send_json({"ok": False, "error": f"参数错误：{exc}"}, HTTPStatus.BAD_REQUEST)

    return BookingHTTPHandler


def main() -> None:
    host = os.environ.get("BOOKING_WEB_HOST", "127.0.0.1")
    port = int(os.environ.get("BOOKING_WEB_PORT", "8780"))
    db_path = Path(os.environ.get("BOOKING_DB_PATH", str(BASE_DIR / "data" / "booking.db")))
    default_group = os.environ.get("BOOKING_DEFAULT_GROUP", "default")

    app = WebBookingApp(db_path=db_path, default_group_id=default_group)
    server = ThreadingHTTPServer((host, port), make_handler(app))
    print(f"Game Booking Web listening on http://{host}:{port} (db={db_path})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        app.close()


if __name__ == "__main__":
    main()

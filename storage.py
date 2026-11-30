"""SQLite 异步持久化封装（基于标准库 sqlite3 + asyncio.to_thread）。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from pathlib import Path

from .models import (
    IdleEntry,
    IdleStatus,
    MemberRoleStatus,
    Team,
    TeamMember,
    TeamStatus,
    TeamWithMembers,
    UserGroupBind,
)


class BookingStorage:
    """开黑预约系统 SQLite 存储层。"""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    async def initialize(self) -> None:
        """初始化数据库连接并建表。"""
        await asyncio.to_thread(self._init_sync)

    async def close(self) -> None:
        """关闭数据库连接。"""
        await asyncio.to_thread(self._close_sync)

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("BookingStorage 尚未初始化，请先调用 initialize()")
        return self._conn

    def _init_sync(self) -> None:
        with self._lock:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS teams (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id TEXT NOT NULL,
                    biz_date TEXT NOT NULL,
                    short_id INTEGER NOT NULL,
                    game_raw TEXT NOT NULL,
                    game_name TEXT NOT NULL,
                    start_time TEXT NOT NULL,
                    max_players INTEGER NOT NULL DEFAULT 0,
                    remark TEXT NOT NULL DEFAULT '',
                    creator_id TEXT NOT NULL,
                    creator_name TEXT NOT NULL,
                    creator_umo TEXT NOT NULL DEFAULT '',
                    group_umo TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'open',
                    reminded INTEGER NOT NULL DEFAULT 0,
                    pinged_idle INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_teams_group_date
                    ON teams (group_id, biz_date, status);
                CREATE UNIQUE INDEX IF NOT EXISTS uq_teams_group_date_short
                    ON teams (group_id, biz_date, short_id);

                CREATE TABLE IF NOT EXISTS team_members (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    team_id INTEGER NOT NULL,
                    user_id TEXT NOT NULL,
                    user_name TEXT NOT NULL,
                    user_umo TEXT NOT NULL DEFAULT '',
                    role_status TEXT NOT NULL,
                    joined_at TEXT NOT NULL,
                    FOREIGN KEY (team_id) REFERENCES teams(id) ON DELETE CASCADE,
                    UNIQUE (team_id, user_id)
                );
                CREATE INDEX IF NOT EXISTS idx_team_members_team_role
                    ON team_members (team_id, role_status, joined_at);

                CREATE TABLE IF NOT EXISTS idle_pool (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id TEXT NOT NULL,
                    biz_date TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    user_name TEXT NOT NULL,
                    user_umo TEXT NOT NULL DEFAULT '',
                    available_after TEXT NOT NULL,
                    games_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    updated_at TEXT NOT NULL,
                    UNIQUE (group_id, biz_date, user_id)
                );
                CREATE INDEX IF NOT EXISTS idx_idle_group_date_status
                    ON idle_pool (group_id, biz_date, status);

                CREATE TABLE IF NOT EXISTS user_group_bind (
                    user_id TEXT PRIMARY KEY,
                    group_id TEXT NOT NULL,
                    user_umo TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS group_info (
                    group_id TEXT PRIMARY KEY,
                    group_umo TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.commit()
            self._conn = conn

    def _close_sync(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @staticmethod
    def _row_to_team(row: sqlite3.Row) -> Team:
        return Team(
            id=int(row["id"]),
            group_id=str(row["group_id"]),
            biz_date=str(row["biz_date"]),
            short_id=int(row["short_id"]),
            game_raw=str(row["game_raw"]),
            game_name=str(row["game_name"]),
            start_time=str(row["start_time"]),
            max_players=int(row["max_players"]),
            remark=str(row["remark"]),
            creator_id=str(row["creator_id"]),
            creator_name=str(row["creator_name"]),
            creator_umo=str(row["creator_umo"]),
            group_umo=str(row["group_umo"]),
            status=TeamStatus(str(row["status"])),
            reminded=bool(row["reminded"]),
            pinged_idle=bool(row["pinged_idle"]),
            created_at=str(row["created_at"]),
        )

    @staticmethod
    def _row_to_member(row: sqlite3.Row) -> TeamMember:
        return TeamMember(
            id=int(row["id"]),
            team_id=int(row["team_id"]),
            user_id=str(row["user_id"]),
            user_name=str(row["user_name"]),
            user_umo=str(row["user_umo"]),
            role_status=MemberRoleStatus(str(row["role_status"])),
            joined_at=str(row["joined_at"]),
        )

    @staticmethod
    def _row_to_idle(row: sqlite3.Row) -> IdleEntry:
        try:
            games_raw = json.loads(str(row["games_json"]))
            games = [str(x) for x in games_raw] if isinstance(games_raw, list) else []
        except json.JSONDecodeError:
            games = []
        return IdleEntry(
            id=int(row["id"]),
            group_id=str(row["group_id"]),
            biz_date=str(row["biz_date"]),
            user_id=str(row["user_id"]),
            user_name=str(row["user_name"]),
            user_umo=str(row["user_umo"]),
            available_after=str(row["available_after"]),
            games=games,
            status=IdleStatus(str(row["status"])),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _row_to_bind(row: sqlite3.Row) -> UserGroupBind:
        return UserGroupBind(
            user_id=str(row["user_id"]),
            group_id=str(row["group_id"]),
            user_umo=str(row["user_umo"]),
            updated_at=str(row["updated_at"]),
        )

    def _load_team_members_sync(
        self, conn: sqlite3.Connection, team_id: int
    ) -> tuple[list[TeamMember], list[TeamMember]]:
        rows = conn.execute(
            """
            SELECT * FROM team_members
            WHERE team_id = ?
            ORDER BY joined_at ASC, id ASC
            """,
            (team_id,),
        ).fetchall()
        joined: list[TeamMember] = []
        waitlist: list[TeamMember] = []
        for row in rows:
            member = self._row_to_member(row)
            if member.role_status == MemberRoleStatus.JOINED:
                joined.append(member)
            else:
                waitlist.append(member)
        return joined, waitlist

    # ==================== 群绑定 ====================

    async def upsert_user_group_bind(self, user_id: str, group_id: str, user_umo: str, updated_at: str) -> None:
        await asyncio.to_thread(self._upsert_user_group_bind_sync, user_id, group_id, user_umo, updated_at)

    def _upsert_user_group_bind_sync(self, user_id: str, group_id: str, user_umo: str, updated_at: str) -> None:
        with self._lock:
            conn = self._get_conn()
            conn.execute(
                """
                INSERT INTO user_group_bind (user_id, group_id, user_umo, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    group_id = excluded.group_id,
                    user_umo = CASE
                        WHEN excluded.user_umo != '' THEN excluded.user_umo
                        ELSE user_group_bind.user_umo
                    END,
                    updated_at = excluded.updated_at
                """,
                (user_id, group_id, user_umo, updated_at),
            )
            if user_umo:
                conn.execute(
                    "UPDATE team_members SET user_umo = ? WHERE user_id = ? AND user_umo = ''",
                    (user_umo, user_id),
                )
                conn.execute(
                    "UPDATE teams SET creator_umo = ? WHERE creator_id = ? AND creator_umo = ''",
                    (user_umo, user_id),
                )
                conn.execute(
                    "UPDATE idle_pool SET user_umo = ? WHERE user_id = ? AND user_umo = ''",
                    (user_umo, user_id),
                )
            conn.commit()

    async def upsert_group_info(self, group_id: str, group_umo: str, updated_at: str) -> None:
        await asyncio.to_thread(self._upsert_group_info_sync, group_id, group_umo, updated_at)

    def _upsert_group_info_sync(self, group_id: str, group_umo: str, updated_at: str) -> None:
        if not group_id or not group_umo:
            return
        with self._lock:
            conn = self._get_conn()
            conn.execute(
                """
                INSERT INTO group_info (group_id, group_umo, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    group_umo = excluded.group_umo,
                    updated_at = excluded.updated_at
                """,
                (group_id, group_umo, updated_at),
            )
            conn.execute(
                "UPDATE teams SET group_umo = ? WHERE group_id = ? AND group_umo = '' AND status = 'open'",
                (group_umo, group_id),
            )
            conn.commit()

    async def get_group_umo(self, group_id: str) -> str:
        return await asyncio.to_thread(self._get_group_umo_sync, group_id)

    def _get_group_umo_sync(self, group_id: str) -> str:
        with self._lock:
            conn = self._get_conn()
            row = conn.execute("SELECT group_umo FROM group_info WHERE group_id = ?", (group_id,)).fetchone()
            return str(row["group_umo"]) if row and row["group_umo"] else ""

    def _resolve_known_user_umo_sync(self, conn: sqlite3.Connection, user_id: str) -> str:
        row = conn.execute("SELECT user_umo FROM user_group_bind WHERE user_id = ?", (user_id,)).fetchone()
        return str(row["user_umo"]) if row and row["user_umo"] else ""

    async def get_user_group_bind(self, user_id: str) -> UserGroupBind | None:
        return await asyncio.to_thread(self._get_user_group_bind_sync, user_id)

    def _get_user_group_bind_sync(self, user_id: str) -> UserGroupBind | None:
        with self._lock:
            conn = self._get_conn()
            row = conn.execute("SELECT * FROM user_group_bind WHERE user_id = ?", (user_id,)).fetchone()
            return self._row_to_bind(row) if row else None

    async def has_user_interacted_in_group(self, user_id: str, group_id: str) -> bool:
        return await asyncio.to_thread(self._has_user_interacted_in_group_sync, user_id, group_id)

    def _has_user_interacted_in_group_sync(self, user_id: str, group_id: str) -> bool:
        with self._lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT 1 FROM user_group_bind WHERE user_id = ? AND group_id = ? LIMIT 1",
                (user_id, group_id),
            ).fetchone()
            if row:
                return True
            row = conn.execute(
                """
                SELECT 1 FROM team_members tm
                JOIN teams t ON tm.team_id = t.id
                WHERE tm.user_id = ? AND t.group_id = ?
                LIMIT 1
                """,
                (user_id, group_id),
            ).fetchone()
            if row:
                return True
            row = conn.execute(
                "SELECT 1 FROM idle_pool WHERE user_id = ? AND group_id = ? LIMIT 1",
                (user_id, group_id),
            ).fetchone()
            return row is not None

    # ==================== 车队操作 ====================

    async def create_team_with_creator(
        self,
        *,
        group_id: str,
        biz_date: str,
        game_raw: str,
        game_name: str,
        start_time: str,
        max_players: int,
        remark: str,
        creator_id: str,
        creator_name: str,
        creator_umo: str,
        group_umo: str,
        created_at: str,
    ) -> TeamWithMembers:
        return await asyncio.to_thread(
            self._create_team_with_creator_sync,
            group_id=group_id,
            biz_date=biz_date,
            game_raw=game_raw,
            game_name=game_name,
            start_time=start_time,
            max_players=max_players,
            remark=remark,
            creator_id=creator_id,
            creator_name=creator_name,
            creator_umo=creator_umo,
            group_umo=group_umo,
            created_at=created_at,
        )

    def _create_team_with_creator_sync(
        self,
        *,
        group_id: str,
        biz_date: str,
        game_raw: str,
        game_name: str,
        start_time: str,
        max_players: int,
        remark: str,
        creator_id: str,
        creator_name: str,
        creator_umo: str,
        group_umo: str,
        created_at: str,
    ) -> TeamWithMembers:
        with self._lock:
            conn = self._get_conn()
            if not creator_umo:
                creator_umo = self._resolve_known_user_umo_sync(conn, creator_id)
            if not group_umo:
                g_row = conn.execute("SELECT group_umo FROM group_info WHERE group_id = ?", (group_id,)).fetchone()
                if g_row and g_row["group_umo"]:
                    group_umo = str(g_row["group_umo"])
            row = conn.execute(
                "SELECT COALESCE(MAX(short_id), 0) + 1 AS next_id FROM teams WHERE group_id = ? AND biz_date = ?",
                (group_id, biz_date),
            ).fetchone()
            short_id = int(row["next_id"]) if row else 1
            cur = conn.execute(
                """
                INSERT INTO teams (
                    group_id, biz_date, short_id, game_raw, game_name, start_time,
                    max_players, remark, creator_id, creator_name, creator_umo,
                    group_umo, status, reminded, pinged_idle, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', 0, 0, ?)
                """,
                (
                    group_id,
                    biz_date,
                    short_id,
                    game_raw,
                    game_name,
                    start_time,
                    max_players,
                    remark,
                    creator_id,
                    creator_name,
                    creator_umo,
                    group_umo,
                    created_at,
                ),
            )
            team_id = int(cur.lastrowid)
            conn.execute(
                """
                INSERT INTO team_members (team_id, user_id, user_name, user_umo, role_status, joined_at)
                VALUES (?, ?, ?, ?, 'joined', ?)
                """,
                (team_id, creator_id, creator_name, creator_umo, created_at),
            )
            conn.commit()
            team_row = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
            assert team_row is not None
            joined, waitlist = self._load_team_members_sync(conn, team_id)
            return TeamWithMembers(team=self._row_to_team(team_row), joined=joined, waitlist=waitlist)

    async def get_open_team_by_short_id(self, group_id: str, biz_date: str, short_id: int) -> TeamWithMembers | None:
        return await asyncio.to_thread(self._get_open_team_by_short_id_sync, group_id, biz_date, short_id)

    def _get_open_team_by_short_id_sync(self, group_id: str, biz_date: str, short_id: int) -> TeamWithMembers | None:
        with self._lock:
            conn = self._get_conn()
            row = conn.execute(
                """
                SELECT * FROM teams
                WHERE group_id = ? AND biz_date = ? AND short_id = ? AND status = 'open'
                """,
                (group_id, biz_date, short_id),
            ).fetchone()
            if not row:
                return None
            team = self._row_to_team(row)
            joined, waitlist = self._load_team_members_sync(conn, team.id)
            return TeamWithMembers(team=team, joined=joined, waitlist=waitlist)

    async def list_open_teams(self, group_id: str, biz_date: str) -> list[TeamWithMembers]:
        return await asyncio.to_thread(self._list_open_teams_sync, group_id, biz_date)

    def _list_open_teams_sync(self, group_id: str, biz_date: str) -> list[TeamWithMembers]:
        with self._lock:
            conn = self._get_conn()
            rows = conn.execute(
                """
                SELECT * FROM teams
                WHERE group_id = ? AND biz_date = ? AND status = 'open'
                ORDER BY start_time ASC, short_id ASC
                """,
                (group_id, biz_date),
            ).fetchall()
            result: list[TeamWithMembers] = []
            for row in rows:
                team = self._row_to_team(row)
                joined, waitlist = self._load_team_members_sync(conn, team.id)
                result.append(TeamWithMembers(team=team, joined=joined, waitlist=waitlist))
            return result

    async def count_future_open_teams(self, group_id: str, current_biz_date: str) -> dict[str, int]:
        return await asyncio.to_thread(self._count_future_open_teams_sync, group_id, current_biz_date)

    def _count_future_open_teams_sync(self, group_id: str, current_biz_date: str) -> dict[str, int]:
        with self._lock:
            conn = self._get_conn()
            rows = conn.execute(
                """
                SELECT biz_date, COUNT(*) AS cnt FROM teams
                WHERE group_id = ? AND biz_date > ? AND status = 'open'
                GROUP BY biz_date
                ORDER BY biz_date ASC
                """,
                (group_id, current_biz_date),
            ).fetchall()
            return {str(row["biz_date"]): int(row["cnt"]) for row in rows}

    async def join_team(
        self,
        *,
        team_id: int,
        user_id: str,
        user_name: str,
        user_umo: str,
        joined_at: str,
    ) -> tuple[TeamWithMembers, MemberRoleStatus, int | None, bool]:
        """加入车队（原子事务，返回更新后车队、状态、候补位次、是否原本已在车队内）。"""
        return await asyncio.to_thread(
            self._join_team_sync,
            team_id=team_id,
            user_id=user_id,
            user_name=user_name,
            user_umo=user_umo,
            joined_at=joined_at,
        )

    def _join_team_sync(
        self,
        *,
        team_id: int,
        user_id: str,
        user_name: str,
        user_umo: str,
        joined_at: str,
    ) -> tuple[TeamWithMembers, MemberRoleStatus, int | None, bool]:
        with self._lock:
            conn = self._get_conn()
            team_row = conn.execute("SELECT * FROM teams WHERE id = ? AND status = 'open'", (team_id,)).fetchone()
            if not team_row:
                raise ValueError("车队不存在或已关闭")
            team = self._row_to_team(team_row)
            joined, waitlist = self._load_team_members_sync(conn, team_id)

            for m in joined:
                if m.user_id == user_id:
                    return (
                        TeamWithMembers(team=team, joined=joined, waitlist=waitlist),
                        MemberRoleStatus.JOINED,
                        None,
                        True,
                    )
            for idx, m in enumerate(waitlist, start=1):
                if m.user_id == user_id:
                    return (
                        TeamWithMembers(team=team, joined=joined, waitlist=waitlist),
                        MemberRoleStatus.WAITLIST,
                        idx,
                        True,
                    )

            if team.max_players == 0 or len(joined) < team.max_players:
                role = MemberRoleStatus.JOINED
                waitlist_pos = None
            else:
                role = MemberRoleStatus.WAITLIST
                waitlist_pos = len(waitlist) + 1

            if not user_umo:
                user_umo = self._resolve_known_user_umo_sync(conn, user_id)
            conn.execute(
                """
                INSERT INTO team_members (team_id, user_id, user_name, user_umo, role_status, joined_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (team_id, user_id, user_name, user_umo, role.value, joined_at),
            )
            conn.commit()
            joined, waitlist = self._load_team_members_sync(conn, team_id)
            return TeamWithMembers(team=team, joined=joined, waitlist=waitlist), role, waitlist_pos, False

    async def leave_team(
        self,
        *,
        team_id: int,
        user_id: str,
    ) -> tuple[TeamWithMembers, bool, TeamMember | None, TeamMember | None, bool]:
        """退出车队（原子事务：自动递补候补、顺延队长或自动取消）。"""
        return await asyncio.to_thread(self._leave_team_sync, team_id=team_id, user_id=user_id)

    def _leave_team_sync(
        self,
        *,
        team_id: int,
        user_id: str,
    ) -> tuple[TeamWithMembers, bool, TeamMember | None, TeamMember | None, bool]:
        with self._lock:
            conn = self._get_conn()
            team_row = conn.execute("SELECT * FROM teams WHERE id = ? AND status = 'open'", (team_id,)).fetchone()
            if not team_row:
                raise ValueError("车队不存在或已关闭")
            team = self._row_to_team(team_row)

            member_row = conn.execute(
                "SELECT * FROM team_members WHERE team_id = ? AND user_id = ?",
                (team_id, user_id),
            ).fetchone()
            if not member_row:
                raise LookupError("你不在该车队中")
            leaving = self._row_to_member(member_row)
            was_waitlist = leaving.role_status == MemberRoleStatus.WAITLIST

            conn.execute("DELETE FROM team_members WHERE id = ?", (leaving.id,))

            promoted_member: TeamMember | None = None
            new_captain: TeamMember | None = None
            team_cancelled = False

            if not was_waitlist:
                # 若存在候补，将第 1 位候补自动升为 joined
                first_wait = conn.execute(
                    """
                    SELECT * FROM team_members
                    WHERE team_id = ? AND role_status = 'waitlist'
                    ORDER BY joined_at ASC, id ASC
                    LIMIT 1
                    """,
                    (team_id,),
                ).fetchone()
                if first_wait:
                    conn.execute(
                        "UPDATE team_members SET role_status = 'joined' WHERE id = ?",
                        (first_wait["id"],),
                    )
                    promoted_row = conn.execute(
                        "SELECT * FROM team_members WHERE id = ?",
                        (first_wait["id"],),
                    ).fetchone()
                    if promoted_row:
                        promoted_member = self._row_to_member(promoted_row)

                # 检查剩余正式成员
                remaining_joined = conn.execute(
                    """
                    SELECT * FROM team_members
                    WHERE team_id = ? AND role_status = 'joined'
                    ORDER BY joined_at ASC, id ASC
                    """,
                    (team_id,),
                ).fetchall()

                if not remaining_joined:
                    conn.execute("UPDATE teams SET status = 'cancelled' WHERE id = ?", (team_id,))
                    team_cancelled = True
                elif team.creator_id == user_id:
                    next_cap = self._row_to_member(remaining_joined[0])
                    conn.execute(
                        """
                        UPDATE teams
                        SET creator_id = ?, creator_name = ?, creator_umo = ?
                        WHERE id = ?
                        """,
                        (next_cap.user_id, next_cap.user_name, next_cap.user_umo, team_id),
                    )
                    new_captain = next_cap

            conn.commit()
            updated_row = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
            assert updated_row is not None
            joined, waitlist = self._load_team_members_sync(conn, team_id)
            return (
                TeamWithMembers(team=self._row_to_team(updated_row), joined=joined, waitlist=waitlist),
                was_waitlist,
                promoted_member,
                new_captain,
                team_cancelled,
            )

    async def cancel_team(self, team_id: int) -> TeamWithMembers:
        return await asyncio.to_thread(self._cancel_team_sync, team_id)

    def _cancel_team_sync(self, team_id: int) -> TeamWithMembers:
        with self._lock:
            conn = self._get_conn()
            conn.execute("UPDATE teams SET status = 'cancelled' WHERE id = ?", (team_id,))
            conn.commit()
            row = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
            assert row is not None
            joined, waitlist = self._load_team_members_sync(conn, team_id)
            return TeamWithMembers(team=self._row_to_team(row), joined=joined, waitlist=waitlist)

    async def mark_team_pinged_idle(self, team_id: int) -> None:
        await asyncio.to_thread(self._mark_flag_sync, team_id, "pinged_idle")

    async def mark_team_reminded(self, team_id: int) -> None:
        await asyncio.to_thread(self._mark_flag_sync, team_id, "reminded")

    def _mark_flag_sync(self, team_id: int, column: str) -> None:
        if column not in {"pinged_idle", "reminded"}:
            raise ValueError(f"非法列名: {column}")
        with self._lock:
            conn = self._get_conn()
            conn.execute(f"UPDATE teams SET {column} = 1 WHERE id = ?", (team_id,))
            conn.commit()

    # ==================== 散人意向池 ====================

    async def upsert_idle_entry(
        self,
        *,
        group_id: str,
        biz_date: str,
        user_id: str,
        user_name: str,
        user_umo: str,
        available_after: str,
        games: list[str],
        updated_at: str,
    ) -> IdleEntry:
        return await asyncio.to_thread(
            self._upsert_idle_entry_sync,
            group_id=group_id,
            biz_date=biz_date,
            user_id=user_id,
            user_name=user_name,
            user_umo=user_umo,
            available_after=available_after,
            games=games,
            updated_at=updated_at,
        )

    def _upsert_idle_entry_sync(
        self,
        *,
        group_id: str,
        biz_date: str,
        user_id: str,
        user_name: str,
        user_umo: str,
        available_after: str,
        games: list[str],
        updated_at: str,
    ) -> IdleEntry:
        games_json = json.dumps(games, ensure_ascii=False)
        with self._lock:
            conn = self._get_conn()
            if not user_umo:
                user_umo = self._resolve_known_user_umo_sync(conn, user_id)
            conn.execute(
                """
                INSERT INTO idle_pool (
                    group_id, biz_date, user_id, user_name, user_umo,
                    available_after, games_json, status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)
                ON CONFLICT(group_id, biz_date, user_id) DO UPDATE SET
                    user_name = excluded.user_name,
                    user_umo = CASE WHEN excluded.user_umo != '' THEN excluded.user_umo ELSE idle_pool.user_umo END,
                    available_after = excluded.available_after,
                    games_json = excluded.games_json,
                    status = 'active',
                    updated_at = excluded.updated_at
                """,
                (group_id, biz_date, user_id, user_name, user_umo, available_after, games_json, updated_at),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM idle_pool WHERE group_id = ? AND biz_date = ? AND user_id = ?",
                (group_id, biz_date, user_id),
            ).fetchone()
            assert row is not None
            return self._row_to_idle(row)

    async def remove_idle_entry(self, group_id: str, biz_date: str, user_id: str) -> bool:
        return await asyncio.to_thread(self._remove_idle_entry_sync, group_id, biz_date, user_id)

    def _remove_idle_entry_sync(self, group_id: str, biz_date: str, user_id: str) -> bool:
        with self._lock:
            conn = self._get_conn()
            cur = conn.execute(
                "DELETE FROM idle_pool WHERE group_id = ? AND biz_date = ? AND user_id = ? AND status = 'active'",
                (group_id, biz_date, user_id),
            )
            conn.commit()
            return cur.rowcount > 0

    async def get_idle_entry(self, group_id: str, biz_date: str, user_id: str) -> IdleEntry | None:
        return await asyncio.to_thread(self._get_idle_entry_sync, group_id, biz_date, user_id)

    def _get_idle_entry_sync(self, group_id: str, biz_date: str, user_id: str) -> IdleEntry | None:
        with self._lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT * FROM idle_pool WHERE group_id = ? AND biz_date = ? AND user_id = ? AND status = 'active'",
                (group_id, biz_date, user_id),
            ).fetchone()
            return self._row_to_idle(row) if row else None

    async def list_active_idle_entries(self, group_id: str, biz_date: str) -> list[IdleEntry]:
        return await asyncio.to_thread(self._list_active_idle_entries_sync, group_id, biz_date)

    def _list_active_idle_entries_sync(self, group_id: str, biz_date: str) -> list[IdleEntry]:
        with self._lock:
            conn = self._get_conn()
            rows = conn.execute(
                """
                SELECT * FROM idle_pool
                WHERE group_id = ? AND biz_date = ? AND status = 'active'
                ORDER BY updated_at ASC, id ASC
                """,
                (group_id, biz_date),
            ).fetchall()
            return [self._row_to_idle(row) for row in rows]

    # ==================== 定时任务查询与归档 ====================

    async def list_teams_due_for_reminder(self, window_end_iso: str, now_iso: str) -> list[TeamWithMembers]:
        """查询已到提醒窗口且尚未提醒的开放车队（不提醒已超过发车时间太久的过期车队）。"""
        return await asyncio.to_thread(self._list_teams_due_for_reminder_sync, window_end_iso, now_iso)

    def _list_teams_due_for_reminder_sync(self, window_end_iso: str, now_iso: str) -> list[TeamWithMembers]:
        with self._lock:
            conn = self._get_conn()
            rows = conn.execute(
                """
                SELECT * FROM teams
                WHERE status = 'open'
                  AND reminded = 0
                  AND start_time <= ?
                  AND start_time >= ?
                ORDER BY start_time ASC
                """,
                (window_end_iso, now_iso),
            ).fetchall()
            result: list[TeamWithMembers] = []
            for row in rows:
                team = self._row_to_team(row)
                joined, waitlist = self._load_team_members_sync(conn, team.id)
                result.append(TeamWithMembers(team=team, joined=joined, waitlist=waitlist))
            return result

    async def archive_before_biz_date(self, current_biz_date: str) -> tuple[int, int]:
        """归档所有早于当前业务日的车队和散人记录，返回 (归档车队数, 归档散人数)。"""
        return await asyncio.to_thread(self._archive_before_biz_date_sync, current_biz_date)

    def _archive_before_biz_date_sync(self, current_biz_date: str) -> tuple[int, int]:
        with self._lock:
            conn = self._get_conn()
            cur1 = conn.execute(
                "UPDATE teams SET status = 'archived' WHERE biz_date < ? AND status = 'open'",
                (current_biz_date,),
            )
            cur2 = conn.execute(
                "UPDATE idle_pool SET status = 'archived' WHERE biz_date < ? AND status = 'active'",
                (current_biz_date,),
            )
            conn.commit()
            return cur1.rowcount, cur2.rowcount

    async def list_user_teams(self, group_id: str, biz_date: str, user_id: str) -> list[TeamWithMembers]:
        """查询用户在指定群与业务日参与（joined/waitlist）的开放车队。"""
        return await asyncio.to_thread(self._list_user_teams_sync, group_id, biz_date, user_id)

    def _list_user_teams_sync(self, group_id: str, biz_date: str, user_id: str) -> list[TeamWithMembers]:
        with self._lock:
            conn = self._get_conn()
            rows = conn.execute(
                """
                SELECT t.* FROM teams t
                JOIN team_members tm ON t.id = tm.team_id
                WHERE t.group_id = ? AND t.biz_date = ? AND t.status = 'open' AND tm.user_id = ?
                ORDER BY t.start_time ASC, t.short_id ASC
                """,
                (group_id, biz_date, user_id),
            ).fetchall()
            result: list[TeamWithMembers] = []
            for row in rows:
                team = self._row_to_team(row)
                joined, waitlist = self._load_team_members_sync(conn, team.id)
                result.append(TeamWithMembers(team=team, joined=joined, waitlist=waitlist))
            return result

    def close_sync_for_test(self) -> None:
        """供测试清理使用的同步关闭方法。"""
        self._close_sync()

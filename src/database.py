"""SQLite persistence layer for teachers, timetable, exam sessions, allocations, logs, and blue books."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from src.config import (
    CONFIRMATION_LEAD_MINUTES,
    EXAM_DURATION_MINUTES,
    LATE_RETURN_WAIT_MINUTES,
    get_settings,
)

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS teachers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    email TEXT NOT NULL,
    short_code TEXT DEFAULT '',
    department TEXT NOT NULL DEFAULT 'CSE (Cyber Security)',
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS timetable_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    semester TEXT NOT NULL DEFAULT '5th Sem',
    academic_term TEXT NOT NULL DEFAULT '2026-27 Odd Sem',
    effective_from TEXT NOT NULL DEFAULT '2026-08-24',
    day_of_week TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    subject TEXT NOT NULL,
    teacher_name TEXT NOT NULL,
    teacher_id INTEGER REFERENCES teachers(id) ON DELETE SET NULL,
    room TEXT DEFAULT '',
    synced_to_calendar INTEGER NOT NULL DEFAULT 0,
    calendar_event_id TEXT DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS exam_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exam_date TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    room_number TEXT NOT NULL,
    sem_5_students INTEGER NOT NULL DEFAULT 0,
    sem_3_students INTEGER NOT NULL DEFAULT 0,
    other_sem_students INTEGER NOT NULL DEFAULT 0,
    semester_breakdown_json TEXT NOT NULL DEFAULT '{}',
    total_students INTEGER NOT NULL,
    source_file TEXT DEFAULT '',
    confirmed_by_user INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    UNIQUE(exam_date, start_time, room_number)
);

CREATE TABLE IF NOT EXISTS invigilator_allocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES exam_sessions(id) ON DELETE CASCADE,
    teacher_id INTEGER NOT NULL REFERENCES teachers(id) ON DELETE RESTRICT,
    status TEXT NOT NULL DEFAULT 'Pending'
        CHECK(status IN ('Pending', 'Confirmed', 'Declined', 'TimedOut', 'Replaced', 'Cancelled')),
    confirmation_token TEXT NOT NULL UNIQUE,
    assigned_at TEXT NOT NULL,
    confirmation_deadline TEXT NOT NULL,
    responded_at TEXT,
    gmail_message_id TEXT DEFAULT '',
    gmail_thread_id TEXT DEFAULT '',
    calendar_event_id TEXT DEFAULT '',
    replaced_by_allocation_id INTEGER REFERENCES invigilator_allocations(id) ON DELETE SET NULL,
    notes TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS allocation_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES exam_sessions(id) ON DELETE CASCADE,
    allocation_id INTEGER REFERENCES invigilator_allocations(id) ON DELETE SET NULL,
    teacher_id INTEGER REFERENCES teachers(id) ON DELETE SET NULL,
    replaced_teacher_id INTEGER REFERENCES teachers(id) ON DELETE SET NULL,
    action TEXT NOT NULL,
    details TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS blue_book_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL UNIQUE REFERENCES exam_sessions(id) ON DELETE CASCADE,
    blue_books_issued INTEGER NOT NULL,
    blue_books_received INTEGER,
    status TEXT NOT NULL DEFAULT 'Pending'
        CHECK(status IN ('Pending', 'Received', 'Late', 'Mismatch')),
    late_deadline TEXT NOT NULL,
    late_alert_sent INTEGER NOT NULL DEFAULT 0,
    late_alert_sent_at TEXT,
    received_at TEXT,
    remarks TEXT DEFAULT '',
    updated_at TEXT NOT NULL
);
"""


def now_iso(tz=None) -> str:
    tz = tz or get_settings().tz
    return datetime.now(tz).isoformat(timespec="seconds")


def compute_exam_window(exam_date: str, start_time: str, tz=None) -> tuple[datetime, datetime]:
    """Return timezone-aware (start_dt, end_dt) where end_dt = start_dt + 1.5 hours."""
    tz = tz or get_settings().tz
    start_dt = datetime.strptime(f"{exam_date} {start_time}", "%Y-%m-%d %H:%M").replace(tzinfo=tz)
    end_dt = start_dt + timedelta(minutes=EXAM_DURATION_MINUTES)
    return start_dt, end_dt


def compute_confirmation_deadline(exam_date: str, start_time: str, tz=None) -> datetime:
    """Return 2 hours before exam start."""
    start_dt, _ = compute_exam_window(exam_date, start_time, tz=tz)
    return start_dt - timedelta(minutes=CONFIRMATION_LEAD_MINUTES)


def compute_late_deadline(exam_date: str, start_time: str, tz=None) -> datetime:
    """Return 2 hours after exam ends (start + 1.5h + 2h = start + 3.5h)."""
    _, end_dt = compute_exam_window(exam_date, start_time, tz=tz)
    return end_dt + timedelta(minutes=LATE_RETURN_WAIT_MINUTES)


class Database:
    """Lightweight SQLite wrapper with explicit connection management."""

    def __init__(self, db_path: Path | str | None = None):
        settings = get_settings()
        self.db_path = Path(db_path) if db_path is not None else settings.database_path
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), detect_types=sqlite3.PARSE_DECLTYPES)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='teachers'"
            ).fetchone()
            if row and "UNIQUE" in (row["sql"] or "").upper():
                conn.execute("PRAGMA foreign_keys = OFF;")
                conn.executescript(
                    """
                    CREATE TABLE teachers_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL,
                        email TEXT NOT NULL,
                        short_code TEXT DEFAULT '',
                        department TEXT NOT NULL DEFAULT 'CSE (Cyber Security)',
                        active INTEGER NOT NULL DEFAULT 1,
                        created_at TEXT NOT NULL
                    );
                    INSERT INTO teachers_new SELECT id, name, email, short_code, department, active, created_at FROM teachers;
                    DROP TABLE teachers;
                    ALTER TABLE teachers_new RENAME TO teachers;
                    """
                )
                conn.execute("PRAGMA foreign_keys = ON;")

    # ---- Teachers ----
    def upsert_teacher(
        self,
        name: str,
        email: str,
        short_code: str = "",
        department: str = "CSE (Cyber Security)",
        active: bool = True,
    ) -> int:
        clean_name = name.strip()
        clean_email = email.strip().lower()
        clean_code = short_code.strip()
        if not clean_name or not clean_email or "@" not in clean_email:
            raise ValueError(f"Invalid teacher record: name={name!r}, email={email!r}")
        with self.connect() as conn:
            existing = None
            if clean_code:
                existing = conn.execute(
                    "SELECT id FROM teachers WHERE lower(short_code) = lower(?)",
                    (clean_code,),
                ).fetchone()
            if not existing:
                existing = conn.execute(
                    "SELECT id FROM teachers WHERE lower(name) = lower(?)",
                    (clean_name,),
                ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE teachers
                    SET name = ?, email = ?, short_code = ?, department = ?, active = ?
                    WHERE id = ?
                    """,
                    (clean_name, clean_email, clean_code, department.strip(), int(active), existing["id"]),
                )
                return int(existing["id"])
            cur = conn.execute(
                """
                INSERT INTO teachers (name, email, short_code, department, active, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (clean_name, clean_email, clean_code, department.strip(), int(active), now_iso()),
            )
            return int(cur.lastrowid)

    def list_teachers(self, active_only: bool = True) -> list[dict[str, Any]]:
        query = "SELECT * FROM teachers"
        if active_only:
            query += " WHERE active = 1"
        query += " ORDER BY name COLLATE NOCASE"
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(query).fetchall()]

    def get_teacher(self, teacher_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM teachers WHERE id = ?", (teacher_id,)).fetchone()
            return dict(row) if row else None

    def get_teacher_calendar_event_ids(self, teacher_id: int) -> list[str]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT calendar_event_id FROM invigilator_allocations
                WHERE teacher_id = ? AND calendar_event_id IS NOT NULL AND calendar_event_id != ''
                """,
                (teacher_id,),
            ).fetchall()
            return [str(r["calendar_event_id"]) for r in rows]

    def delete_teacher(self, teacher_id: int, hard_delete: bool = False) -> None:
        with self.connect() as conn:
            if hard_delete:
                alloc_rows = conn.execute(
                    "SELECT id FROM invigilator_allocations WHERE teacher_id = ?",
                    (teacher_id,),
                ).fetchall()
                alloc_ids = [int(r["id"]) for r in alloc_rows]
                for aid in alloc_ids:
                    conn.execute(
                        "UPDATE invigilator_allocations SET replaced_by_allocation_id = NULL WHERE replaced_by_allocation_id = ?",
                        (aid,),
                    )
                conn.execute(
                    "DELETE FROM allocation_logs WHERE teacher_id = ? OR replaced_teacher_id = ?",
                    (teacher_id, teacher_id),
                )
                conn.execute("DELETE FROM invigilator_allocations WHERE teacher_id = ?", (teacher_id,))
                conn.execute("UPDATE timetable_entries SET teacher_id = NULL WHERE teacher_id = ?", (teacher_id,))
                conn.execute("DELETE FROM teachers WHERE id = ?", (teacher_id,))
            else:
                conn.execute("UPDATE teachers SET active = 0 WHERE id = ?", (teacher_id,))
                conn.execute(
                    "UPDATE invigilator_allocations SET status = 'Cancelled' WHERE teacher_id = ? AND status IN ('Pending', 'Confirmed')",
                    (teacher_id,),
                )

    # ---- Timetable ----
    def add_timetable_entry(
        self,
        day_of_week: str,
        start_time: str,
        end_time: str,
        subject: str,
        teacher_name: str,
        room: str = "",
        semester: str = "5th Sem",
        academic_term: str = "2026-27 Odd Sem",
        effective_from: str = "2026-08-24",
    ) -> int:
        with self.connect() as conn:
            teacher = conn.execute(
                "SELECT id FROM teachers WHERE lower(name) = lower(?) OR lower(short_code) = lower(?)",
                (teacher_name.strip(), teacher_name.strip()),
            ).fetchone()
            teacher_id = int(teacher["id"]) if teacher else None
            cur = conn.execute(
                """
                INSERT INTO timetable_entries (
                    semester, academic_term, effective_from, day_of_week,
                    start_time, end_time, subject, teacher_name, teacher_id, room, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    semester.strip(),
                    academic_term.strip(),
                    effective_from.strip(),
                    day_of_week.strip(),
                    start_time.strip(),
                    end_time.strip(),
                    subject.strip(),
                    teacher_name.strip(),
                    teacher_id,
                    room.strip(),
                    now_iso(),
                ),
            )
            return int(cur.lastrowid)

    def list_timetable_entries(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM timetable_entries ORDER BY day_of_week, start_time, subject"
                ).fetchall()
            ]

    def mark_timetable_synced(self, entry_id: int, calendar_event_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE timetable_entries SET synced_to_calendar = 1, calendar_event_id = ? WHERE id = ?",
                (calendar_event_id, entry_id),
            )

    def clear_timetable_entries(self) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM timetable_entries")

    # ---- Exam Sessions ----
    def upsert_exam_session(
        self,
        exam_date: str,
        start_time: str,
        room_number: str,
        sem_5_students: int,
        sem_3_students: int,
        total_students: int,
        semester_breakdown: dict[str, int] | None = None,
        source_file: str = "",
        confirmed_by_user: bool = True,
    ) -> int:
        _, end_dt = compute_exam_window(exam_date, start_time)
        end_time = end_dt.strftime("%H:%M")
        breakdown = semester_breakdown or {}
        other_count = max(0, total_students - (sem_5_students + sem_3_students))
        with self.connect() as conn:
            existing = conn.execute(
                """
                SELECT id FROM exam_sessions
                WHERE exam_date = ? AND start_time = ? AND upper(room_number) = upper(?)
                """,
                (exam_date, start_time, room_number.strip()),
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE exam_sessions
                    SET end_time = ?, room_number = ?, sem_5_students = ?, sem_3_students = ?,
                        other_sem_students = ?, semester_breakdown_json = ?, total_students = ?,
                        source_file = ?, confirmed_by_user = ?
                    WHERE id = ?
                    """,
                    (
                        end_time,
                        room_number.strip(),
                        int(sem_5_students),
                        int(sem_3_students),
                        int(other_count),
                        json.dumps(breakdown),
                        int(total_students),
                        source_file,
                        int(confirmed_by_user),
                        existing["id"],
                    ),
                )
                return int(existing["id"])

            cur = conn.execute(
                """
                INSERT INTO exam_sessions (
                    exam_date, start_time, end_time, room_number,
                    sem_5_students, sem_3_students, other_sem_students,
                    semester_breakdown_json, total_students, source_file,
                    confirmed_by_user, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    exam_date,
                    start_time,
                    end_time,
                    room_number.strip(),
                    int(sem_5_students),
                    int(sem_3_students),
                    int(other_count),
                    json.dumps(breakdown),
                    int(total_students),
                    source_file,
                    int(confirmed_by_user),
                    now_iso(),
                ),
            )
            return int(cur.lastrowid)

    def get_exam_session(self, session_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM exam_sessions WHERE id = ?", (session_id,)).fetchone()
            return dict(row) if row else None

    def list_exam_sessions(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM exam_sessions ORDER BY exam_date, start_time, room_number"
                ).fetchall()
            ]

    # ---- Logs ----
    def add_allocation_log(
        self,
        session_id: int,
        action: str,
        details: str,
        allocation_id: int | None = None,
        teacher_id: int | None = None,
        replaced_teacher_id: int | None = None,
    ) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO allocation_logs (
                    session_id, allocation_id, teacher_id, replaced_teacher_id, action, details, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (session_id, allocation_id, teacher_id, replaced_teacher_id, action, details, now_iso()),
            )
            return int(cur.lastrowid)

    def list_allocation_logs(self, session_id: int | None = None) -> list[dict[str, Any]]:
        sql = """
            SELECT l.*, s.exam_date, s.start_time, s.room_number,
                   t.name AS teacher_name, t.email AS teacher_email,
                   rt.name AS replaced_teacher_name
            FROM allocation_logs l
            JOIN exam_sessions s ON s.id = l.session_id
            LEFT JOIN teachers t ON t.id = l.teacher_id
            LEFT JOIN teachers rt ON rt.id = l.replaced_teacher_id
        """
        params: tuple[Any, ...] = ()
        if session_id is not None:
            sql += " WHERE l.session_id = ?"
            params = (session_id,)
        sql += " ORDER BY l.id DESC"
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    # ---- Invigilator Allocations ----
    def create_allocation(
        self,
        session_id: int,
        teacher_id: int,
        confirmation_token: str,
        confirmation_deadline: str,
        assigned_at: str | None = None,
        notes: str = "",
    ) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO invigilator_allocations (
                    session_id, teacher_id, status, confirmation_token,
                    assigned_at, confirmation_deadline, notes
                )
                VALUES (?, ?, 'Pending', ?, ?, ?, ?)
                """,
                (
                    session_id,
                    teacher_id,
                    confirmation_token,
                    assigned_at or now_iso(),
                    confirmation_deadline,
                    notes,
                ),
            )
            return int(cur.lastrowid)

    def get_allocation(self, allocation_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT a.*, t.name AS teacher_name, t.email AS teacher_email, t.short_code,
                       s.exam_date, s.start_time, s.end_time, s.room_number,
                       s.sem_5_students, s.sem_3_students, s.total_students
                FROM invigilator_allocations a
                JOIN teachers t ON t.id = a.teacher_id
                JOIN exam_sessions s ON s.id = a.session_id
                WHERE a.id = ?
                """,
                (allocation_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_allocation_by_token(self, token: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT a.*, t.name AS teacher_name, t.email AS teacher_email,
                       s.exam_date, s.start_time, s.end_time, s.room_number
                FROM invigilator_allocations a
                JOIN teachers t ON t.id = a.teacher_id
                JOIN exam_sessions s ON s.id = a.session_id
                WHERE a.confirmation_token = ?
                """,
                (token,),
            ).fetchone()
            return dict(row) if row else None

    def update_allocation_email_ids(
        self, allocation_id: int, message_id: str, thread_id: str
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE invigilator_allocations
                SET gmail_message_id = ?, gmail_thread_id = ?
                WHERE id = ?
                """,
                (message_id, thread_id, allocation_id),
            )

    def update_allocation_calendar_id(self, allocation_id: int, event_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE invigilator_allocations SET calendar_event_id = ? WHERE id = ?",
                (event_id, allocation_id),
            )

    def update_allocation_status(
        self,
        allocation_id: int,
        status: str,
        responded_at: str | None = None,
        replaced_by_allocation_id: int | None = None,
        notes: str | None = None,
    ) -> None:
        with self.connect() as conn:
            fields = ["status = ?"]
            params: list[Any] = [status]
            if responded_at is not None:
                fields.append("responded_at = ?")
                params.append(responded_at)
            if replaced_by_allocation_id is not None:
                fields.append("replaced_by_allocation_id = ?")
                params.append(replaced_by_allocation_id)
            if notes is not None:
                fields.append("notes = ?")
                params.append(notes)
            params.append(allocation_id)
            conn.execute(
                f"UPDATE invigilator_allocations SET {', '.join(fields)} WHERE id = ?",
                tuple(params),
            )

    def list_allocations(
        self,
        status: str | None = None,
        session_id: int | None = None,
        active_only: bool = False,
    ) -> list[dict[str, Any]]:
        sql = """
            SELECT a.*, t.name AS teacher_name, t.email AS teacher_email,
                   s.exam_date, s.start_time, s.end_time, s.room_number,
                   s.sem_5_students, s.sem_3_students, s.total_students
            FROM invigilator_allocations a
            JOIN teachers t ON t.id = a.teacher_id
            JOIN exam_sessions s ON s.id = a.session_id
            WHERE 1=1
        """
        params: list[Any] = []
        if status:
            sql += " AND a.status = ?"
            params.append(status)
        if session_id is not None:
            sql += " AND a.session_id = ?"
            params.append(session_id)
        if active_only:
            sql += " AND a.status IN ('Pending', 'Confirmed')"
        sql += " ORDER BY s.exam_date, s.start_time, s.room_number, a.id DESC"
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]

    def get_active_teacher_duty_counts(self) -> dict[int, int]:
        """Return count of active (Pending/Confirmed) duties per teacher_id for load balancing."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT teacher_id, COUNT(*) AS cnt
                FROM invigilator_allocations
                WHERE status IN ('Pending', 'Confirmed')
                GROUP BY teacher_id
                """
            ).fetchall()
            return {int(r["teacher_id"]): int(r["cnt"]) for r in rows}

    def get_teacher_ids_busy_in_window(self, exam_date: str, start_time: str, end_time: str) -> set[int]:
        """Return teacher IDs already assigned (Pending/Confirmed) to any overlapping slot on exam_date."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT a.teacher_id
                FROM invigilator_allocations a
                JOIN exam_sessions s ON s.id = a.session_id
                WHERE a.status IN ('Pending', 'Confirmed')
                  AND s.exam_date = ?
                  AND NOT (s.end_time <= ? OR s.start_time >= ?)
                """,
                (exam_date, start_time, end_time),
            ).fetchall()
            return {int(r["teacher_id"]) for r in rows}

    def get_excluded_teacher_ids_for_session(self, session_id: int) -> set[int]:
        """Return teacher IDs already tried/assigned/declined/timed out for this session."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT teacher_id FROM invigilator_allocations WHERE session_id = ?",
                (session_id,),
            ).fetchall()
            return {int(r["teacher_id"]) for r in rows}

    # ---- Blue Book Records ----
    def upsert_blue_book_record(
        self,
        session_id: int,
        blue_books_issued: int,
        late_deadline: str,
    ) -> int:
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT id FROM blue_book_records WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE blue_book_records
                    SET blue_books_issued = ?, late_deadline = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (int(blue_books_issued), late_deadline, now_iso(), existing["id"]),
                )
                return int(existing["id"])
            cur = conn.execute(
                """
                INSERT INTO blue_book_records (
                    session_id, blue_books_issued, status, late_deadline, updated_at
                )
                VALUES (?, ?, 'Pending', ?, ?)
                """,
                (session_id, int(blue_books_issued), late_deadline, now_iso()),
            )
            return int(cur.lastrowid)

    def record_blue_books_received(
        self,
        session_id: int,
        blue_books_received: int,
        remarks: str = "",
        received_at: str | None = None,
    ) -> dict[str, Any]:
        with self.connect() as conn:
            rec = conn.execute(
                "SELECT * FROM blue_book_records WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if not rec:
                raise ValueError(f"No blue book record exists for session_id={session_id}.")
            issued = int(rec["blue_books_issued"])
            received = int(blue_books_received)
            status = "Received" if received == issued else "Mismatch"
            ts = received_at or now_iso()
            conn.execute(
                """
                UPDATE blue_book_records
                SET blue_books_received = ?, status = ?, received_at = ?, remarks = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (received, status, ts, remarks, ts, session_id),
            )
            updated = conn.execute(
                "SELECT * FROM blue_book_records WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return dict(updated)

    def mark_blue_book_late(self, record_id: int, sent_at: str | None = None) -> None:
        ts = sent_at or now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE blue_book_records
                SET status = 'Late', late_alert_sent = 1, late_alert_sent_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (ts, ts, record_id),
            )

    def list_blue_book_records(self) -> list[dict[str, Any]]:
        """Return one row per room and session joined with active invigilator."""
        sql = """
            SELECT b.*,
                   s.exam_date, s.start_time, s.end_time, s.room_number,
                   s.sem_5_students, s.sem_3_students, s.other_sem_students, s.total_students,
                   (
                       SELECT t.name
                       FROM invigilator_allocations a
                       JOIN teachers t ON t.id = a.teacher_id
                       WHERE a.session_id = s.id AND a.status IN ('Confirmed', 'Pending')
                       ORDER BY CASE a.status WHEN 'Confirmed' THEN 0 ELSE 1 END, a.id DESC
                       LIMIT 1
                   ) AS invigilator_name,
                   (
                       SELECT t.email
                       FROM invigilator_allocations a
                       JOIN teachers t ON t.id = a.teacher_id
                       WHERE a.session_id = s.id AND a.status IN ('Confirmed', 'Pending')
                       ORDER BY CASE a.status WHEN 'Confirmed' THEN 0 ELSE 1 END, a.id DESC
                       LIMIT 1
                   ) AS invigilator_email
            FROM blue_book_records b
            JOIN exam_sessions s ON s.id = b.session_id
            ORDER BY s.exam_date, s.start_time, s.room_number
        """
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql).fetchall()]

    def all_blue_books_returned(self) -> bool:
        """Return True when at least one blue book record exists and every room has status 'Received'."""
        with self.connect() as conn:
            total = conn.execute("SELECT COUNT(*) AS cnt FROM blue_book_records").fetchone()["cnt"]
            if total == 0:
                return False
            unreturned = conn.execute(
                "SELECT COUNT(*) AS cnt FROM blue_book_records WHERE status != 'Received'"
            ).fetchone()["cnt"]
            return int(unreturned) == 0

    def reset_exam_data_for_next_exam(self) -> dict[str, int]:
        """Clear current exam sessions, allocations, audit logs, and blue book records for the next exam.
        Preserves loaded teachers and timetable entries.
        """
        with self.connect() as conn:
            logs_cnt = conn.execute("SELECT COUNT(*) FROM allocation_logs").fetchone()[0]
            allocs_cnt = conn.execute("SELECT COUNT(*) FROM invigilator_allocations").fetchone()[0]
            bb_cnt = conn.execute("SELECT COUNT(*) FROM blue_book_records").fetchone()[0]
            sess_cnt = conn.execute("SELECT COUNT(*) FROM exam_sessions").fetchone()[0]

            conn.execute("DELETE FROM allocation_logs")
            conn.execute("DELETE FROM invigilator_allocations")
            conn.execute("DELETE FROM blue_book_records")
            conn.execute("DELETE FROM exam_sessions")
            return {
                "cleared_sessions": int(sess_cnt),
                "cleared_allocations": int(allocs_cnt),
                "cleared_blue_books": int(bb_cnt),
                "cleared_logs": int(logs_cnt),
            }

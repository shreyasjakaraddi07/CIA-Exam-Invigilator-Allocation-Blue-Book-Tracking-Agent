"""Unit tests covering parsing, shared calendar availability, 2-hour confirmation & replacement, blue books, and exports."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from reportlab.lib.pagesizes import A4
from reportlab.platypus import SimpleDocTemplate, Spacer, Table

from src.config import Settings
from src.database import Database
from src.exporters import (
    export_allocations_docx,
    export_allocations_pdf,
    export_blue_books_docx,
    export_blue_books_pdf,
)
from src.parsers import SeatingParseError, parse_seating_file, parse_seating_text
from src.services import InvigilationService, NoFreeTeacherError

TZ = ZoneInfo("Asia/Kolkata")


class StubCalendarClient:
    """Test double for the single shared Google Calendar API."""

    def __init__(self, events: list[dict[str, Any]] | None = None):
        self.events = events or []
        self.created_events: list[dict[str, Any]] = []
        self.deleted_event_ids: list[str] = []

    def list_events_in_window(self, start_dt: datetime, end_dt: datetime, calendar_id: str | None = None):
        return list(self.events)

    def create_or_update_duty_event(
        self,
        room_number: str,
        exam_date: str,
        start_time: str,
        end_time: str,
        teacher_name: str,
        teacher_email: str,
        existing_event_id: str | None = None,
        calendar_id: str | None = None,
    ) -> dict[str, Any]:
        ev_id = existing_event_id or f"cal-ev-{len(self.created_events) + 1}"
        ev = {
            "id": ev_id,
            "summary": f"CIA Invigilation Duty - {room_number} ({teacher_name})",
            "room": room_number,
            "email": teacher_email,
        }
        self.created_events.append(ev)
        return ev

    def delete_event(self, event_id: str, calendar_id: str | None = None) -> None:
        self.deleted_event_ids.append(event_id)


class StubGmailClient:
    """Test double for Gmail API recording every outbound message and simulating replies."""

    def __init__(self):
        self.sent_emails: list[dict[str, Any]] = []
        self.thread_replies: dict[str, str] = {}

    def send_email(
        self,
        to_email: str,
        subject: str,
        text_body: str,
        html_body: str | None = None,
        cc_emails: list[str] | None = None,
        thread_id: str | None = None,
    ) -> dict[str, str]:
        idx = len(self.sent_emails) + 1
        msg_id = f"msg-{idx}"
        th_id = thread_id or f"thread-{idx}"
        self.sent_emails.append(
            {
                "to": to_email,
                "cc": cc_emails or [],
                "subject": subject,
                "text_body": text_body,
                "html_body": html_body,
                "message_id": msg_id,
                "thread_id": th_id,
            }
        )
        return {"message_id": msg_id, "thread_id": th_id}

    def check_thread_reply(self, thread_id: str, teacher_email: str, sent_message_id: str = "") -> str | None:
        return self.thread_replies.get(thread_id)


def _make_service(
    tmp_path: Path,
    events: list[dict[str, Any]] | None = None,
) -> tuple[InvigilationService, StubCalendarClient, StubGmailClient]:
    db = Database(tmp_path / "test.db")
    settings = Settings(
        database_path=tmp_path / "test.db",
        coordinator_email="coord.cscy@dsce.edu.in",
        exam_office_email="examoffice@dsce.edu.in",
        app_base_url="http://localhost:8501",
    )
    cal = StubCalendarClient(events=events)
    gmail = StubGmailClient()
    svc = InvigilationService(db=db, calendar_client=cal, gmail_client=gmail, settings=settings)
    return svc, cal, gmail


# ------------------------------------------------------------------
# 1. PARSING TESTS (Text, PDF table, Word, Error handling, End Time)
# ------------------------------------------------------------------
def test_parse_seating_text_counts_filled_seats_and_end_time():
    sample = """
    DSCE Bengaluru - CIA Seating Arrangement
    Date: 24-11-2026
    Time: 09:30 AM

    Room No: CDS 104
    CSCY 5th Sem          CSCY 3rd Sem
    1DS23CY001            1DS24CY001
    1DS23CY002            1DS24CY002
    1DS23CY003            ---

    Room No: CDS 105
    5th Sem: 18
    3rd Sem: 20
    """
    res = parse_seating_text(sample, source_file="seating.txt")
    assert len(res.sessions) == 2

    r104 = res.sessions[0]
    assert r104.room_number == "CDS 104"
    assert r104.exam_date == "2026-11-24"
    assert r104.start_time == "09:30"
    assert r104.end_time == "11:00"  # +1.5 hours
    assert r104.sem_5_students == 3
    assert r104.sem_3_students == 2  # "---" empty cell ignored
    assert r104.total_students == 5

    r105 = res.sessions[1]
    assert r105.room_number == "CDS 105"
    assert r105.sem_5_students == 18
    assert r105.sem_3_students == 20
    assert r105.total_students == 38


def test_parse_seating_supports_lab_rooms_and_more_than_two_rooms():
    sample = """
    Date: 28-09-2026
    Time: 09:30 AM

    Room No: CDS 104
    5th Sem: 24
    3rd Sem: 24

    Room No: CDS 105
    5th Sem: 20
    3rd Sem: 20

    Room No: CDS lab 003&004
    5th Sem: 15
    3rd Sem: 15
    """
    res = parse_seating_text(sample, source_file="3_rooms.txt")
    assert len(res.sessions) == 3
    assert [s.room_number for s in res.sessions] == ["CDS 104", "CDS 105", "CDS LAB 003&004"]
    assert res.sessions[2].total_students == 30


def test_parse_digital_pdf_and_docx_tables(tmp_path: Path):
    # Create a real digital PDF with a room table
    pdf_path = tmp_path / "cia_seating.pdf"
    doc = SimpleDocTemplate(str(pdf_path), pagesize=A4)
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph

    styles = getSampleStyleSheet()
    tbl_data = [
        ["Bench", "CSCY 5th Sem", "CSCY 3rd Sem"],
        ["1", "1DS23CY010", "1DS24CY010"],
        ["2", "1DS23CY011", "1DS24CY011"],
        ["3", "1DS23CY012", ""],
    ]
    doc.build(
        [
            Paragraph("Date: 2026-12-10  Start Time: 14:00", styles["Normal"]),
            Paragraph("Room No: CDS 201", styles["Normal"]),
            Table(tbl_data),
        ]
    )

    pdf_res = parse_seating_file(pdf_path)
    assert not pdf_res.is_scanned
    assert len(pdf_res.sessions) == 1
    assert pdf_res.sessions[0].room_number == "CDS 201"
    assert pdf_res.sessions[0].start_time == "14:00"
    assert pdf_res.sessions[0].end_time == "15:30"
    assert pdf_res.sessions[0].sem_5_students == 3
    assert pdf_res.sessions[0].sem_3_students == 2
    assert pdf_res.sessions[0].total_students == 5

    # Create a real Word (.docx) seating export via pure stdlib fallback-safe helper
    from src.exporters import _minimal_docx_bytes

    docx_path = tmp_path / "cia_seating.docx"
    docx_bytes = _minimal_docx_bytes(
        ["Date: 11/12/2026  Time: 09:30 AM", "Room No: CDS 104"],
        ["5th Sem", "3rd Sem"],
        [["1DS23CY001", "1DS24CY001"], ["1DS23CY002", "Empty"]],
    )
    docx_path.write_bytes(docx_bytes)

    docx_res = parse_seating_file(docx_path)
    assert docx_res.sessions[0].exam_date == "2026-12-11"
    assert docx_res.sessions[0].sem_5_students == 2
    assert docx_res.sessions[0].sem_3_students == 1
    assert docx_res.sessions[0].total_students == 3


def test_parse_seating_raises_clear_error_on_missing_fields():
    with pytest.raises(SeatingParseError, match="Room No"):
        parse_seating_text("Date: 2026-12-01 Time: 09:30 AM\n1DS23CY001")

    with pytest.raises(SeatingParseError, match="Missing exam date"):
        parse_seating_text("Room No: CDS 104\nTime: 09:30 AM\n5th Sem: 10")


# ------------------------------------------------------------------
# 2. FREE-TEACHER DETECTION, LOAD BALANCING, NO DOUBLE-BOOKING
# ------------------------------------------------------------------
def test_free_teacher_detection_shared_calendar_and_load_balancing(tmp_path: Path):
    # Alice has a class on the shared Google Calendar during the exam window
    events = [
        {
            "id": "class-1",
            "summary": "[5th Sem] Cryptography - Dr. Alice",
            "description": "Regular class",
            "attendees": [{"email": "alice@dsce.edu.in", "responseStatus": "accepted"}],
        }
    ]
    svc, _, _ = _make_service(tmp_path, events=events)
    alice_id = svc.db.upsert_teacher("Dr. Alice", "alice@dsce.edu.in", short_code="DA")
    bob_id = svc.db.upsert_teacher("Prof. Bob", "bob@dsce.edu.in", short_code="PB")
    carol_id = svc.db.upsert_teacher("Prof. Carol", "carol@dsce.edu.in", short_code="PC")

    s1 = svc.db.upsert_exam_session("2026-12-15", "09:30", "CDS 104", 20, 20, 40)
    s2 = svc.db.upsert_exam_session("2026-12-15", "09:30", "CDS 105", 15, 15, 30)
    s3 = svc.db.upsert_exam_session("2026-12-16", "09:30", "CDS 104", 18, 18, 36)

    # Default DB-only mode skips calendar check and returns all 3 teachers from DB
    free_db_only = svc.get_free_teachers("2026-12-15", "09:30")
    assert {t["id"] for t in free_db_only} == {alice_id, bob_id, carol_id}

    # Optional check_calendar=True filters out Dr. Alice due to shared Google Calendar event
    free_cal = svc.get_free_teachers("2026-12-15", "09:30", check_calendar=True)
    free_ids = {t["id"] for t in free_cal}
    assert alice_id not in free_ids
    assert free_ids == {bob_id, carol_id}

    # Assign s1 with check_calendar=True -> picks Bob (alphabetical tie-breaker at load=0)
    a1 = svc.assign_invigilator(s1, send_email=True, check_calendar=True)
    assert a1["teacher_id"] == bob_id

    # Assign s2 in SAME slot -> Bob must NOT be double-booked, picks Carol
    a2 = svc.assign_invigilator(s2, send_email=True, check_calendar=True)
    assert a2["teacher_id"] == carol_id

    # With check_calendar=True, Alice is busy so Dave (0 duties) is picked for load balancing
    dave_id = svc.db.upsert_teacher("Prof. Dave", "dave@dsce.edu.in")
    a3 = svc.assign_invigilator(s3, send_email=True, check_calendar=True)
    assert a3["teacher_id"] == dave_id

    # With default check_calendar=False (DB + Email only), Alice (0 duties) IS picked without blocking on calendar
    s4 = svc.db.upsert_exam_session("2026-12-17", "09:30", "CDS 104", 18, 18, 36)
    a4 = svc.assign_invigilator(s4, send_email=True)
    assert a4["teacher_id"] == alice_id

    # Remove teacher cleanly deletes teacher + their allocations
    svc.remove_teacher(dave_id, hard_delete=True)
    assert svc.db.get_teacher(dave_id) is None


def test_no_free_teacher_raises_clear_error(tmp_path: Path):
    events = [{"summary": "All Hands", "attendees": [{"email": "only@dsce.edu.in"}]}]
    svc, _, _ = _make_service(tmp_path, events=events)
    svc.db.upsert_teacher("Prof. Only", "only@dsce.edu.in")
    s1 = svc.db.upsert_exam_session("2026-12-15", "09:30", "CDS 104", 10, 10, 20)

    with pytest.raises(NoFreeTeacherError, match="No free teacher is available"):
        svc.assign_invigilator(s1, check_calendar=True)


# ------------------------------------------------------------------
# 3 & 4. 2-HOUR CONFIRMATION RULE & AUTOMATIC REPLACEMENT LOGIC
# ------------------------------------------------------------------
def test_two_hour_confirmation_rule_and_replacement(tmp_path: Path):
    svc, cal, gmail = _make_service(tmp_path)
    t1 = svc.db.upsert_teacher("Prof. Alpha", "alpha@dsce.edu.in")
    t2 = svc.db.upsert_teacher("Prof. Beta", "beta@dsce.edu.in")
    t3 = svc.db.upsert_teacher("Prof. Gamma", "gamma@dsce.edu.in")

    # Exam starts at 10:00 -> confirmation deadline is 08:00 (2 hours prior)
    s1 = svc.db.upsert_exam_session("2026-12-20", "10:00", "CDS 104", 20, 20, 40)
    a1 = svc.assign_invigilator(s1, send_email=True, now=datetime(2026, 12, 19, 10, 0, tzinfo=TZ))
    assert a1["teacher_id"] == t1
    assert len(gmail.sent_emails) == 1
    assert "CDS 104" in gmail.sent_emails[0]["text_body"]
    assert "CONFIRM" in gmail.sent_emails[0]["text_body"]

    # Check at 07:30 (2.5 hours before exam) -> still before deadline, should remain Pending
    res_early = svc.check_confirmation(now=datetime(2026, 12, 20, 7, 30, tzinfo=TZ))
    assert res_early["timed_out_and_replaced"] == []
    assert svc.db.get_allocation(a1["id"])["status"] == "Pending"

    # Check at 08:01 (past the 2-hour-before-exam deadline) -> TimedOut & replaced by Beta!
    res_late = svc.check_confirmation(now=datetime(2026, 12, 20, 8, 1, tzinfo=TZ))
    assert len(res_late["timed_out_and_replaced"]) == 1
    old_a1 = svc.db.get_allocation(a1["id"])
    assert old_a1["status"] == "TimedOut"
    new_id = res_late["timed_out_and_replaced"][0]["new_id"]
    a2 = svc.db.get_allocation(new_id)
    assert a2["teacher_id"] == t2
    assert old_a1["replaced_by_allocation_id"] == new_id

    # Beta replies DECLINE via Gmail thread -> Declined & replaced by Gamma (Alpha excluded too!)
    gmail.thread_replies[a2["gmail_thread_id"]] = "Declined"
    res_decline = svc.check_confirmation(now=datetime(2026, 12, 20, 8, 10, tzinfo=TZ))
    assert len(res_decline["declined_and_replaced"]) == 1
    a3_id = res_decline["declined_and_replaced"][0]["new_id"]
    a3 = svc.db.get_allocation(a3_id)
    assert a3["teacher_id"] == t3

    # Gamma confirms via link token -> Confirmed + Google Calendar event created!
    conf_res = svc.handle_confirmation_token(a3["confirmation_token"], "confirm")
    assert conf_res["allocation"]["status"] == "Confirmed"
    assert len(cal.created_events) == 1

    # Audit log has full history: ASKED, TIMED_OUT, REPLACED, DECLINED, CONFIRMED, CALENDAR_CREATED
    actions = [log["action"] for log in svc.db.list_allocation_logs(session_id=s1)]
    for expected in ("ASKED", "TIMED_OUT", "REPLACED", "DECLINED", "CONFIRMED", "CALENDAR_CREATED"):
        assert expected in actions


# ------------------------------------------------------------------
# 5, 6, 7. BLUE BOOK COUNT, MISMATCH DETECTION, LATE ALERT TIMING
# ------------------------------------------------------------------
def test_blue_book_count_mismatch_and_late_alert_timing(tmp_path: Path):
    svc, _, gmail = _make_service(tmp_path)
    svc.db.upsert_teacher("Prof. Priya", "priya@dsce.edu.in")

    # Session 1: 09:30 - 11:00 (1.5h). Late deadline = 11:00 + 2:00 = 13:00
    s1 = svc.db.upsert_exam_session("2026-12-22", "09:30", "CDS 104", 24, 20, 44)
    svc.create_blue_book_record(s1)
    a1 = svc.assign_invigilator(s1, send_email=True)
    svc.process_teacher_response(a1["id"], "Confirmed")

    # Session 2: same day 09:30 - 11:00 in CDS 105
    s2 = svc.db.upsert_exam_session("2026-12-22", "09:30", "CDS 105", 15, 15, 30)
    svc.create_blue_book_record(s2)

    records = svc.db.list_blue_book_records()
    rec_104 = next(r for r in records if r["room_number"] == "CDS 104")
    assert rec_104["blue_books_issued"] == 44
    assert rec_104["status"] == "Pending"

    # Exact return count on CDS 105 -> Received
    updated_105 = svc.update_blue_book_received(s2, 30)
    assert updated_105["status"] == "Received"

    # Before 13:00 (e.g., 12:55) -> CDS 104 is NOT late yet
    early_check = svc.check_late_blue_books(now=datetime(2026, 12, 22, 12, 55, tzinfo=TZ))
    assert early_check["marked_late"] == []

    # At 13:05 (more than 2 hours after 11:00 end) -> CDS 104 marked Late, email sent to Priya + CC coordinator
    late_check = svc.check_late_blue_books(now=datetime(2026, 12, 22, 13, 5, tzinfo=TZ))
    assert len(late_check["marked_late"]) == 1
    assert late_check["marked_late"][0]["emailed"] == "priya@dsce.edu.in"
    assert "coord.cscy@dsce.edu.in" in late_check["marked_late"][0]["cc"]

    rec_104_after = next(r for r in svc.db.list_blue_book_records() if r["room_number"] == "CDS 104")
    assert rec_104_after["status"] == "Late"

    # Re-running check_late_blue_books does not send duplicate alert
    second_check = svc.check_late_blue_books(now=datetime(2026, 12, 22, 13, 15, tzinfo=TZ))
    assert second_check["marked_late"] == []

    # Recording fewer returned books than issued flags Mismatch
    mismatch_res = svc.update_blue_book_received(s1, 42, remarks="2 missing")
    assert mismatch_res["status"] == "Mismatch"

    # Verify Word and PDF exports produce valid non-empty documents
    allocs = svc.db.list_allocations()
    bb_rows = svc.db.list_blue_book_records()
    assert export_allocations_docx(allocs)[:2] == b"PK"
    assert export_allocations_pdf(allocs).startswith(b"%PDF")
    assert export_blue_books_docx(bb_rows)[:2] == b"PK"
    assert export_blue_books_pdf(bb_rows).startswith(b"%PDF")


def test_scanned_pdf_triggers_vision_and_requires_confirmation(tmp_path: Path, monkeypatch):
    # Create an image-only / non-text PDF with zero extractable text
    scanned_pdf = tmp_path / "scanned_seating.pdf"
    SimpleDocTemplate(str(scanned_pdf), pagesize=A4).build([Spacer(1, 200)])

    # Without GEMINI_API_KEY or OPENROUTER_API_KEY, scanned PDF raises a clear error instead of guessing
    with pytest.raises(SeatingParseError, match="scanned image PDF"):
        parse_seating_file(
            scanned_pdf,
            settings=Settings(gemini_api_key="", openrouter_api_key="", llm_provider="auto"),
        )

    # With Vision OCR handler returning parsed data, needs_user_confirmation MUST be True
    from src.models import ParseResult, ParsedRoomSession
    import src.parsers as parsers_mod

    def fake_vision(path: Path, settings=None) -> ParseResult:
        return ParseResult(
            source_file=path.name,
            is_scanned=True,
            needs_user_confirmation=True,
            sessions=[
                ParsedRoomSession(
                    exam_date="2026-12-24",
                    start_time="09:30",
                    end_time="11:00",
                    room_number="CDS 104",
                    sem_5_students=22,
                    sem_3_students=18,
                    semester_breakdown={"5th sem": 22, "3rd sem": 18},
                    total_students=40,
                )
            ],
            warnings=["Scanned PDF processed via Vision OCR."],
        )

    monkeypatch.setattr(parsers_mod, "_parse_scanned_pdf_with_vision", fake_vision)
    res = parse_seating_file(scanned_pdf, settings=Settings(gemini_api_key="test-key"))
    assert res.is_scanned is True
    assert res.needs_user_confirmation is True
    assert res.sessions[0].total_students == 40


def test_agent_exposes_all_required_tools(tmp_path: Path):
    from src.agent import InvigilationAgent

    svc, _, _ = _make_service(tmp_path)
    agent = InvigilationAgent(service=svc, settings=svc.settings)
    required_tools = {
        "parse_pdf",
        "get_free_teachers",
        "assign_invigilator",
        "send_gmail",
        "check_confirmation",
        "replace_invigilator",
        "create_calendar_event",
        "create_blue_book_record",
        "update_blue_book_received",
        "check_late_blue_books",
    }
    assert required_tools.issubset(set(agent.tool_registry.keys()))


def test_parse_teachers_and_timetable_files_and_app_import(tmp_path: Path):
    from src.parsers import parse_teachers_file, parse_timetable_file

    teachers_csv = tmp_path / "teachers.csv"
    teachers_csv.write_text(
        "name,email,short_code\nDr. Asha,asha@dsce.edu.in,DA\nProf. Kiran,kiran@dsce.edu.in,PK\n",
        encoding="utf-8",
    )
    loaded_teachers = parse_teachers_file(teachers_csv)
    assert len(loaded_teachers) == 2
    assert loaded_teachers[0]["email"] == "asha@dsce.edu.in"

    tt_csv = tmp_path / "timetable.csv"
    tt_csv.write_text(
        "day_of_week,start_time,end_time,subject,teacher_name,room,effective_from\n"
        "Monday,09:30,10:30,Network Security,Dr. Asha,CDS 104,2026-08-24\n",
        encoding="utf-8",
    )
    loaded_tt = parse_timetable_file(tt_csv)
    assert len(loaded_tt) == 1
    assert loaded_tt[0]["effective_from"] == "2026-08-24"

    # Verify app.py imports cleanly without pandas DLL failures and uses pure-HTML tables
    import app as dashboard_app

    assert hasattr(dashboard_app, "main")
    assert hasattr(dashboard_app, "render_html_table")
    app_src = Path("app.py").read_text(encoding="utf-8")
    for forbidden in ("st.dataframe", "st.data_editor", "st.table", "import pandas"):
        assert forbidden not in app_src

    # Verify shared test emails can belong to multiple distinct teachers and initials/activity timetable parses
    db_shared = Database(tmp_path / "shared_email.db")
    t1 = db_shared.upsert_teacher("Mangala L", "test@dsce.edu.in", short_code="ML")
    t2 = db_shared.upsert_teacher("Dr. Pallavi Kulkarni", "test@dsce.edu.in", short_code="PB")
    assert t1 != t2
    assert len(db_shared.list_teachers()) == 2

    tt_alt = tmp_path / "timetable_alt.csv"
    tt_alt.write_text(
        "initials,day,start,end,activity\nDVS,TUE,14:00,15:00,ACS Lab A1\n",
        encoding="utf-8",
    )
    alt_entries = parse_timetable_file(tt_alt)
    assert len(alt_entries) == 1
    assert alt_entries[0]["teacher_name"] == "DVS"
    assert alt_entries[0]["subject"] == "ACS Lab A1"


def test_auto_reset_for_next_exam_when_all_blue_books_returned(tmp_path: Path):
    svc, _, _ = _make_service(tmp_path)
    svc.db.upsert_teacher("Prof. Asha", "asha@dsce.edu.in", short_code="PA")
    svc.db.upsert_teacher("Prof. Bala", "bala@dsce.edu.in", short_code="PB")
    svc.db.add_timetable_entry("MON", "10:00", "11:00", "SE", "PA")

    s1 = svc.db.upsert_exam_session("2026-12-28", "10:00", "CDS 104", 20, 20, 40)
    s2 = svc.db.upsert_exam_session("2026-12-28", "10:00", "CDS 105", 15, 15, 30)
    svc.create_blue_book_record(s1)
    svc.create_blue_book_record(s2)
    svc.assign_invigilator(s1, send_email=True)
    svc.assign_invigilator(s2, send_email=True)

    # First room returns exact count, second room still Pending -> must NOT reset yet
    r1 = svc.update_blue_book_received(s1, 40, auto_reset_when_all_returned=True)
    assert r1["status"] == "Received"
    assert r1["auto_reset"] is False
    assert len(svc.db.list_exam_sessions()) == 2

    # Second room returns Mismatch -> must NOT reset
    r2_bad = svc.update_blue_book_received(s2, 28, auto_reset_when_all_returned=True)
    assert r2_bad["status"] == "Mismatch"
    assert r2_bad["auto_reset"] is False
    assert len(svc.db.list_exam_sessions()) == 2

    # Second room corrected to exact count -> all rooms Received -> resets exam data, keeps faculty & timetable
    r2_ok = svc.update_blue_book_received(s2, 30, auto_reset_when_all_returned=True)
    assert r2_ok["status"] == "Received"
    assert r2_ok["auto_reset"] is True
    assert svc.db.list_exam_sessions() == []
    assert svc.db.list_allocations() == []
    assert svc.db.list_blue_book_records() == []
    assert svc.db.list_allocation_logs() == []
    assert len(svc.db.list_teachers()) == 2
    assert len(svc.db.list_timetable_entries()) == 1


def test_openrouter_agent_tool_calling_loop(tmp_path: Path, monkeypatch):
    import requests
    from src.agent import InvigilationAgent

    svc, _, _ = _make_service(tmp_path)
    svc.db.upsert_teacher("Dr. Rakshita K P", "rkp@dsce.edu.in", short_code="RKP")
    s1 = svc.db.upsert_exam_session("2026-12-09", "10:00", "CDS 104", 25, 25, 50)
    svc.assign_invigilator(s1, send_email=False)

    settings = Settings(
        database_path=tmp_path / "test.db",
        openrouter_api_key="sk-or-test-key",
        openrouter_model="openai/gpt-4o-mini",
        llm_provider="openrouter",
    )
    agent = InvigilationAgent(service=svc, settings=settings)

    class FakeResp:
        def __init__(self, payload: dict[str, Any]):
            self.status_code = 200
            self._payload = payload
            self.text = ""

        def json(self) -> dict[str, Any]:
            return self._payload

    calls = iter(
        [
            FakeResp(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "tc-1",
                                        "type": "function",
                                        "function": {
                                            "name": "query_allocations",
                                            "arguments": '{"room_number": "CDS 104"}',
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }
            ),
            FakeResp(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "Dr. Rakshita K P is invigilating room CDS 104.",
                            }
                        }
                    ]
                }
            ),
        ]
    )

    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: next(calls))
    res = agent.run("Who is invigilating room CDS 104?")
    assert "Dr. Rakshita K P" in res.reply
    assert len(res.tool_trace) == 1
    assert res.tool_trace[0]["tool"] == "query_allocations"
    assert res.tool_trace[0]["result"]["count"] == 1


def test_resend_pending_invites(tmp_path: Path):
    svc, _, gmail = _make_service(tmp_path)
    svc.db.upsert_teacher("Prof. Asha", "asha@dsce.edu.in", short_code="PA")
    s1 = svc.db.upsert_exam_session("2026-12-09", "09:00", "CDS 104", 20, 20, 40)
    svc.assign_invigilator(s1, send_email=True)
    assert len(gmail.sent_emails) == 1

    res = svc.resend_pending_invites()
    assert res["resent_count"] == 1
    assert res["errors"] == []
    assert len(gmail.sent_emails) == 2


def test_staff_duty_allotment_pdf_format(tmp_path: Path):
    import pdfplumber
    from src.exporters import _build_staff_duty_matrix

    allocs = [
        {
            "exam_date": "2026-09-28",
            "start_time": "09:30",
            "end_time": "11:00",
            "room_number": "CDS 104",
            "teacher_name": "Dr. Pallavi Kulkarni",
            "status": "Confirmed",
        },
        {
            "exam_date": "2026-09-28",
            "start_time": "14:00",
            "end_time": "15:30",
            "room_number": "CDS 104",
            "teacher_name": "Dr. Rakshitha Kiran P",
            "status": "Confirmed",
        },
        {
            "exam_date": "2026-09-28",
            "start_time": "14:00",
            "end_time": "15:30",
            "room_number": "CDS 104",
            "teacher_name": "Mathews Kuruvila",
            "status": "Pending",
        },
        {
            "exam_date": "2026-09-28",
            "start_time": "09:30",
            "end_time": "11:00",
            "room_number": "CDS 105",
            "teacher_name": "Mangala L",
            "status": "Confirmed",
        },
    ]

    headers, rows, spans = _build_staff_duty_matrix(allocs)
    assert headers[0] == "Date"
    assert headers[1] == "Room No."
    assert "Morning Session" in headers[2]
    assert "Afternoon Session" in headers[3]
    assert len(rows) == 2
    assert spans == [(0, 1)]
    assert "Dr. Rakshitha Kiran P" in rows[0][3]
    assert "Mathews Kuruvila" in rows[0][3]

    pdf_bytes = export_allocations_pdf(allocs)
    out_pdf = tmp_path / "allotment.pdf"
    out_pdf.write_bytes(pdf_bytes)
    with pdfplumber.open(str(out_pdf)) as pdf:
        assert len(pdf.pages) == 1
        assert len(pdf.pages[0].images) >= 1
        text = "\n".join(page.extract_text() or "" for page in pdf.pages)
    assert "DAYANANDA SAGAR COLLEGE OF ENGINEERING" in text
    assert "Staff Duty Allotment" in text
    assert "28-09-2026" in text
    assert "Test Coordinator" in text
    assert "HOD" in text
    assert "Mathews Kuruvila" in text
    assert "Detailed Invigilator Allocation & Confirmation Record" not in text
    assert export_allocations_docx(allocs)[:2] == b"PK"


def test_google_credentials_loaded_from_env_json(tmp_path: Path):
    import json
    from src.config import GOOGLE_SCOPES
    from src.google_services import get_google_credentials, has_google_token_configured

    token_payload = json.dumps(
        {
            "token": "ya29.test-access-token",
            "refresh_token": "1//test-refresh-token",
            "token_uri": "https://oauth2.googleapis.com/token",
            "client_id": "test-client-id",
            "client_secret": "test-client-secret",
            "scopes": GOOGLE_SCOPES,
            "expiry": "2099-01-01T00:00:00Z",
        }
    )
    cfg = Settings(
        google_credentials_path=tmp_path / "missing_creds.json",
        google_token_path=tmp_path / "missing_token.json",
        google_token_json=token_payload,
    )
    assert has_google_token_configured(cfg) is True
    creds = get_google_credentials(cfg)
    assert creds.valid is True
    assert creds.token == "ya29.test-access-token"


def test_fastapi_end_to_end_and_confirmation_callback(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    import api as backend_api

    db = Database(tmp_path / "api_test.db")
    settings = Settings(
        database_path=tmp_path / "api_test.db",
        coordinator_email="coord@dsce.edu.in",
        app_base_url="https://dsce-cia.netlify.app",
    )
    cal = StubCalendarClient()
    gmail = StubGmailClient()
    svc = InvigilationService(db=db, calendar_client=cal, gmail_client=gmail, settings=settings)

    backend_api.app.state.service_factory = lambda: svc
    try:
        with TestClient(backend_api.app) as client:
            h = client.get("/api/health")
            assert h.status_code == 200
            assert h.json()["app_base_url"] == "https://dsce-cia.netlify.app"

            r_t = client.post(
                "/api/teachers",
                json={"name": "Dr. Asha", "email": "asha@dsce.edu.in", "short_code": "DA"},
            )
            assert r_t.status_code == 200

            seating_txt = b"Date: 2026-12-12\nTime: 09:30 AM\nRoom No: CDS 104\n5th Sem: 20\n3rd Sem: 15\n"
            r_parse = client.post(
                "/api/seating/parse",
                files={"files": ("seating.txt", seating_txt, "text/plain")},
            )
            assert r_parse.status_code == 200
            parsed = r_parse.json()
            assert len(parsed["sessions"]) == 1

            r_conf = client.post(
                "/api/seating/confirm",
                json={"source_file": parsed["source_file"], "sessions": parsed["sessions"]},
            )
            assert r_conf.status_code == 200
            session_id = r_conf.json()["session_ids"][0]

            r_alloc = client.post("/api/allocations/auto", json={"check_calendar": False})
            assert r_alloc.status_code == 200
            assert r_alloc.json()["assigned_count"] == 1
            alloc = r_alloc.json()["assigned"][0]

            # Email link must point to public APP_BASE_URL (Netlify), not localhost
            assert "https://dsce-cia.netlify.app/?action=confirm&token=" in gmail.sent_emails[0]["text_body"]

            # Teacher clicks Confirm link -> hits /api/respond -> confirms + creates calendar event
            r_resp = client.get(
                "/api/respond",
                params={"action": "confirm", "token": alloc["confirmation_token"]},
            )
            assert r_resp.status_code == 200
            assert r_resp.json()["allocation"]["status"] == "Confirmed"
            assert len(cal.created_events) == 1

            r_pdf = client.get("/api/allocations/export/pdf")
            assert r_pdf.status_code == 200
            assert r_pdf.content.startswith(b"%PDF")

            r_bb = client.post(
                f"/api/blue-books/{session_id}/received",
                json={"blue_books_received": 35, "remarks": "all ok", "auto_reset_when_all_returned": True},
            )
            assert r_bb.status_code == 200
            assert r_bb.json()["status"] == "Received"
            assert r_bb.json()["auto_reset"] is True
    finally:
        backend_api.app.state.service_factory = None

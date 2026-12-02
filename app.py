"""Streamlit Dashboard & Agentic Chatbot for DSCE CSE (Cyber Security) CIA Invigilation & Blue Book Agent."""

from __future__ import annotations

import html
import os
import tempfile
from pathlib import Path
from typing import Any

from dotenv import set_key
import streamlit as st

from src.agent import InvigilationAgent
from src.config import DEPARTMENT_NAME, INSTITUTION_NAME, TIMETABLE_METADATA, get_settings
from src.database import Database, compute_exam_window
from src.exporters import (
    export_allocations_docx,
    export_allocations_pdf,
    export_blue_books_docx,
    export_blue_books_pdf,
)
from src.google_services import (
    GoogleAPIError,
    GoogleAuthError,
    clear_google_token,
    get_authorized_sender_email,
    run_oauth_flow,
)
from src.models import ParseResult, ParsedRoomSession
from src.parsers import SeatingParseError, parse_teachers_file, parse_timetable_file
from src.scheduler_runner import MonitoringScheduler, run_monitoring_cycle
from src.services import InvigilationService, NoFreeTeacherError

st.set_page_config(
    page_title="DSCE Cyber Security - Invigilation & Blue Book Agent",
    page_icon="🛡️",
    layout="wide",
)


@st.cache_resource
def get_scheduler() -> MonitoringScheduler:
    sched = MonitoringScheduler()
    sched.start()
    return sched


def get_service() -> InvigilationService:
    settings = get_settings()
    db = Database(settings.database_path)
    return InvigilationService(db=db, settings=settings)


def save_env_config(
    openrouter_api_key: str = "",
    openrouter_model: str = "openrouter/free",
    gemini_api_key: str = "",
    gemini_model: str = "gemini-2.5-flash",
    llm_provider: str = "auto",
    calendar_id: str = "primary",
    coordinator_email: str = "",
    exam_office_email: str = "",
    app_base_url: str = "",
) -> None:
    """Persist API & department settings into .env and update current process env."""
    env_path = Path(".env")
    if not env_path.exists():
        env_path.write_text("", encoding="utf-8")
    updates = {
        "LLM_PROVIDER": llm_provider.strip() or "auto",
        "OPENROUTER_API_KEY": openrouter_api_key.strip(),
        "OPENROUTER_MODEL": openrouter_model.strip() or "openrouter/free",
        "GEMINI_API_KEY": gemini_api_key.strip(),
        "GEMINI_MODEL": gemini_model.strip() or "gemini-2.5-flash",
        "GOOGLE_CALENDAR_ID": calendar_id.strip() or "primary",
        "COORDINATOR_EMAIL": coordinator_email.strip(),
        "EXAM_OFFICE_EMAIL": exam_office_email.strip(),
    }
    if app_base_url.strip():
        updates["APP_BASE_URL"] = app_base_url.strip().rstrip("/")
    for k, v in updates.items():
        set_key(str(env_path), k, v)
        os.environ[k] = v


_STATUS_BADGE_COLORS = {
    "Confirmed": ("#dcfce7", "#166534"),
    "Received": ("#dcfce7", "#166534"),
    "Pending": ("#fef9c3", "#854d0e"),
    "Declined": ("#fee2e2", "#991b1b"),
    "TimedOut": ("#ffedd5", "#9a3412"),
    "Replaced": ("#e0e7ff", "#3730a3"),
    "Late": ("#fee2e2", "#991b1b"),
    "Mismatch": ("#fce7f3", "#9d174d"),
}


def render_html_table(
    rows: list[dict[str, Any]],
    columns: list[str],
    headers: dict[str, str] | None = None,
) -> None:
    """Render a clean HTML table without importing pandas or pyarrow."""
    if not rows:
        return
    header_map = headers or {}
    th_cells = "".join(
        f"<th style='text-align:left;padding:8px 10px;background:#1e3a8a;color:#fff;font-size:13px;white-space:nowrap;'>"
        f"{html.escape(header_map.get(col, col.replace('_', ' ').title()))}</th>"
        for col in columns
    )
    body_rows: list[str] = []
    for idx, row in enumerate(rows):
        bg = "#ffffff" if idx % 2 == 0 else "#f8fafc"
        tds: list[str] = []
        for col in columns:
            raw_val = row.get(col)
            text_val = "-" if raw_val is None or raw_val == "" else str(raw_val)
            if col.lower() == "status" and text_val in _STATUS_BADGE_COLORS:
                badge_bg, badge_fg = _STATUS_BADGE_COLORS[text_val]
                cell_html = (
                    f"<span style='background:{badge_bg};color:{badge_fg};padding:2px 8px;"
                    f"border-radius:10px;font-weight:600;font-size:12px;'>{html.escape(text_val)}</span>"
                )
            else:
                cell_html = html.escape(text_val)
            tds.append(
                f"<td style='padding:7px 10px;border-bottom:1px solid #e2e8f0;font-size:13px;color:#0f172a;'>{cell_html}</td>"
            )
        body_rows.append(f"<tr style='background:{bg};'>{''.join(tds)}</tr>")

    table_html = (
        "<div style='overflow-x:auto;border:1px solid #cbd5e1;border-radius:6px;margin:8px 0;'>"
        "<table style='width:100%;border-collapse:collapse;font-family:sans-serif;'>"
        f"<thead><tr>{th_cells}</tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody>"
        "</table></div>"
    )
    st.markdown(table_html, unsafe_allow_html=True)


def handle_email_confirmation_links(service: InvigilationService) -> None:
    """Handle ?action=confirm|decline&token=... links clicked from Gmail invites."""
    params = st.query_params
    action = params.get("action")
    token = params.get("token")
    if not action or not token:
        return

    try:
        res = service.handle_confirmation_token(str(token), str(action))
        alloc = res.get("allocation", {})
        if str(action).lower() == "confirm":
            st.success(
                f"Duty CONFIRMED by {alloc.get('teacher_name')} for Room {alloc.get('room_number')} "
                f"on {alloc.get('exam_date')} ({alloc.get('start_time')}-{alloc.get('end_time')}). "
                "Google Calendar event has been created."
            )
        else:
            rep = res.get("replacement")
            rep_msg = (
                f" Replacement assigned to {rep.get('teacher_name')}."
                if rep
                else ""
            )
            st.warning(
                f"Duty DECLINED by {alloc.get('teacher_name')} for Room {alloc.get('room_number')}.{rep_msg}"
            )
    except Exception as exc:
        st.error(f"Could not process confirmation link: {exc}")


def main() -> None:
    settings = get_settings()
    service = get_service()
    db = service.db
    scheduler = get_scheduler()

    st.title("CIA Exam Invigilator Allocation & Blue Book Tracking Agent")
    st.caption(f"{DEPARTMENT_NAME} | {INSTITUTION_NAME}")

    handle_email_confirmation_links(service)

    # Sidebar: Live Status & Scheduler Controls
    with st.sidebar:
        st.header("System Status")
        active_llm = settings.active_llm_provider
        llm_status = (
            f"OpenRouter ({settings.openrouter_model})"
            if active_llm == "openrouter"
            else (f"Gemini ({settings.gemini_model})" if active_llm == "gemini" else "Not configured")
        )
        st.write(f"**AI Agent LLM:** {llm_status}")
        st.write(f"**Google OAuth JSON:** {'Found' if settings.google_credentials_path.exists() else 'Missing credentials.json'}")
        st.write(f"**Google Token:** {'Authorized' if settings.google_token_path.exists() else 'Not authorized'}")
        st.write(f"**Shared Calendar ID:** `{settings.google_calendar_id}`")
        st.write(f"**Coordinator Email:** `{settings.coordinator_email or 'Not set'}`")
        st.write(f"**Scheduler:** {'Running' if scheduler.running else 'Stopped'} ({scheduler.interval_seconds}s)")

        if st.button("Run Monitoring Check Now", use_container_width=True):
            try:
                res = run_monitoring_cycle(service)
                st.success("Monitoring cycle completed.")
                st.json(res)
            except Exception as exc:
                st.error(f"Monitoring check error: {exc}")

        st.divider()
        sessions = db.list_exam_sessions()
        teachers = db.list_teachers()
        allocs = db.list_allocations(active_only=True)
        blue_books = db.list_blue_book_records()
        st.metric("Faculty Loaded", len(teachers))
        st.metric("Exam Room Sessions", len(sessions))
        st.metric("Active Allocations", len(allocs))
        st.metric("Blue Book Records", len(blue_books))

    tabs = st.tabs(
        [
            "1. Seating Upload & Confirm",
            "2. Invigilator Allocation",
            "3. Blue Book Record",
            "4. AI Agent Chatbot",
            "5. Faculty, Timetable & Setup",
        ]
    )

    # ------------------------------------------------------------------
    # TAB 1: Seating Upload & Confirm
    # ------------------------------------------------------------------
    with tabs[0]:
        st.subheader("Upload College Seating Sheet (PDF, Word, or Text)")
        st.info(
            "Scope Note: The college provides the seating arrangement. This system parses room numbers, "
            "dates, start times (+1.5h end time), and filled student counts per semester without generating or altering seating."
        )

        uploaded_files = st.file_uploader(
            "Upload college seating PDF / DOCX / TXT (one or multiple files)",
            type=["pdf", "docx", "txt"],
            accept_multiple_files=True,
            key="seating_uploader",
        )
        if uploaded_files and st.button("Parse Seating File(s)", type="primary"):
            combined_sessions: list[ParsedRoomSession] = []
            combined_warnings: list[str] = []
            any_scanned = False
            source_names: list[str] = []
            parse_errors: list[str] = []

            for up_file in uploaded_files:
                with tempfile.NamedTemporaryFile(delete=False, suffix=Path(up_file.name).suffix) as tmp:
                    tmp.write(up_file.getvalue())
                    tmp_path = Path(tmp.name)
                try:
                    res = service.parse_pdf(tmp_path)
                    source_names.append(up_file.name)
                    combined_sessions.extend(res.sessions)
                    combined_warnings.extend(res.warnings)
                    if res.is_scanned:
                        any_scanned = True
                except SeatingParseError as exc:
                    parse_errors.append(f"{up_file.name}: {exc}")
                except Exception as exc:
                    parse_errors.append(f"{up_file.name}: Unexpected error: {exc}")
                finally:
                    tmp_path.unlink(missing_ok=True)

            for err in parse_errors:
                st.error(f"Parsing failed: {err}")

            if combined_sessions:
                batch_id = int(st.session_state.get("parse_batch_id", 0)) + 1
                st.session_state["parse_batch_id"] = batch_id
                st.session_state["pending_parse_result"] = ParseResult(
                    source_file=", ".join(source_names),
                    is_scanned=any_scanned,
                    needs_user_confirmation=any_scanned or bool(combined_warnings),
                    sessions=combined_sessions,
                    warnings=combined_warnings,
                )
                st.session_state["pending_edit_rows"] = [
                    {
                        "exam_date": s.exam_date,
                        "start_time": s.start_time,
                        "room_number": s.room_number,
                        "sem_5_students": int(s.sem_5_students),
                        "sem_3_students": int(s.sem_3_students),
                        "total_students": int(s.total_students),
                    }
                    for s in combined_sessions
                ]

        pending_res: ParseResult | None = st.session_state.get("pending_parse_result")
        if pending_res is not None:
            batch_id = int(st.session_state.get("parse_batch_id", 0))
            if pending_res.is_scanned:
                st.warning(
                    "Scanned PDF detected (Vision OCR used). Please inspect, correct if needed, and confirm below before saving."
                )
            for w in pending_res.warnings:
                st.warning(w)

            edit_rows: list[dict[str, Any]] = st.session_state.get("pending_edit_rows", [])
            st.markdown("#### Review & Confirm Parsed Room Sessions")
            h_cols = st.columns([1.4, 1.1, 1.3, 1.0, 1.0, 1.1, 0.7])
            for h_col, title in zip(
                h_cols,
                ["Date (YYYY-MM-DD)", "Start (HH:MM)", "Room No", "5th Sem", "3rd Sem", "Total", "Remove"],
            ):
                h_col.markdown(f"**{title}**")

            updated_rows: list[dict[str, Any]] = []
            remove_idx: int | None = None
            for idx, r in enumerate(edit_rows):
                c1, c2, c3, c4, c5, c6, c7 = st.columns([1.4, 1.1, 1.3, 1.0, 1.0, 1.1, 0.7])
                e_date = c1.text_input("Date", value=str(r["exam_date"]), key=f"ed_date_{batch_id}_{idx}", label_visibility="collapsed")
                s_time = c2.text_input("Start", value=str(r["start_time"]), key=f"ed_time_{batch_id}_{idx}", label_visibility="collapsed")
                room_no = c3.text_input("Room", value=str(r["room_number"]), key=f"ed_room_{batch_id}_{idx}", label_visibility="collapsed")
                sem5 = int(c4.number_input("5th", min_value=0, max_value=500, value=int(r["sem_5_students"]), key=f"ed_s5_{batch_id}_{idx}", label_visibility="collapsed"))
                sem3 = int(c5.number_input("3rd", min_value=0, max_value=500, value=int(r["sem_3_students"]), key=f"ed_s3_{batch_id}_{idx}", label_visibility="collapsed"))
                total = int(c6.number_input("Total", min_value=0, max_value=1000, value=int(r["total_students"]), key=f"ed_tot_{batch_id}_{idx}", label_visibility="collapsed"))
                if c7.button("✕", key=f"ed_del_{batch_id}_{idx}", help="Remove row"):
                    remove_idx = idx
                updated_rows.append(
                    {
                        "exam_date": e_date,
                        "start_time": s_time,
                        "room_number": room_no,
                        "sem_5_students": sem5,
                        "sem_3_students": sem3,
                        "total_students": total,
                    }
                )

            if remove_idx is not None:
                updated_rows.pop(remove_idx)
                st.session_state["pending_edit_rows"] = updated_rows
                st.rerun()

            st.session_state["pending_edit_rows"] = updated_rows

            col1, col2, col3 = st.columns([1.2, 1.5, 2.5])
            with col1:
                if st.button("+ Add Room Row"):
                    updated_rows.append(
                        {
                            "exam_date": updated_rows[-1]["exam_date"] if updated_rows else "2026-12-05",
                            "start_time": updated_rows[-1]["start_time"] if updated_rows else "09:30",
                            "room_number": "",
                            "sem_5_students": 0,
                            "sem_3_students": 0,
                            "total_students": 0,
                        }
                    )
                    st.session_state["pending_edit_rows"] = updated_rows
                    st.rerun()
            with col2:
                if st.button("Confirm & Save Sessions", type="primary"):
                    try:
                        confirmed_sessions: list[ParsedRoomSession] = []
                        for row in updated_rows:
                            e_date = str(row["exam_date"]).strip()
                            s_time = str(row["start_time"]).strip()
                            _, end_dt = compute_exam_window(e_date, s_time, tz=settings.tz)
                            sem5 = int(row["sem_5_students"])
                            sem3 = int(row["sem_3_students"])
                            total = int(row["total_students"])
                            confirmed_sessions.append(
                                ParsedRoomSession(
                                    exam_date=e_date,
                                    start_time=s_time,
                                    end_time=end_dt.strftime("%H:%M"),
                                    room_number=str(row["room_number"]).strip().upper(),
                                    sem_5_students=sem5,
                                    sem_3_students=sem3,
                                    semester_breakdown={"5th sem": sem5, "3rd sem": sem3},
                                    total_students=total,
                                )
                            )
                        pending_res.sessions = confirmed_sessions
                        saved_ids = service.save_confirmed_sessions(pending_res)
                        st.session_state.pop("pending_parse_result", None)
                        st.session_state.pop("pending_edit_rows", None)
                        st.success(f"Saved {len(saved_ids)} room sessions and initialized blue book records.")
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Could not save sessions: {exc}")
            with col3:
                if st.button("Discard Parsed Preview"):
                    st.session_state.pop("pending_parse_result", None)
                    st.session_state.pop("pending_edit_rows", None)
                    st.rerun()

        st.divider()
        st.markdown("#### Saved Exam Room Sessions")
        saved_sessions = db.list_exam_sessions()
        if saved_sessions:
            sess_cols = ["id", "exam_date", "start_time", "end_time", "room_number", "sem_5_students", "sem_3_students", "total_students", "source_file"]
            render_html_table(saved_sessions, sess_cols)
        else:
            st.caption("No exam sessions saved yet.")

    # ------------------------------------------------------------------
    # TAB 2: Invigilator Allocation
    # ------------------------------------------------------------------
    with tabs[1]:
        st.subheader("Invigilator Allocation & Audit Log")

        if st.session_state.get("alloc_run_success"):
            st.success(st.session_state.pop("alloc_run_success"))
        if st.session_state.get("alloc_run_info"):
            st.info(st.session_state.pop("alloc_run_info"))
        for err_msg in st.session_state.pop("alloc_run_errors", []):
            st.error(err_msg)

        check_cal = st.checkbox(
            "Check Shared Google Calendar for class conflicts (unchecked = treat all DB teachers as free, never double-booking the same slot)",
            value=False,
        )
        col_a, col_b, col_c = st.columns([1.2, 1.2, 1.2])
        with col_a:
            if st.button("Auto-Allocate Invigilators & Email Them", type="primary"):
                all_sessions = db.list_exam_sessions()
                active_allocs = db.list_allocations(active_only=True)
                assigned_session_ids = {int(a["session_id"]) for a in active_allocs}
                unassigned = [s for s in all_sessions if int(s["id"]) not in assigned_session_ids]

                if not unassigned:
                    st.session_state["alloc_run_info"] = (
                        "All saved exam sessions already have an active (Pending/Confirmed) invigilator. "
                        "Use 'Resend Pending Invites' to email from the new sender, or reset in Tab 3."
                    )
                    st.rerun()
                else:
                    assigned_count = 0
                    errors: list[str] = []
                    for sess in unassigned:
                        try:
                            service.assign_invigilator(
                                int(sess["id"]),
                                send_email=True,
                                check_calendar=check_cal,
                            )
                            assigned_count += 1
                        except (NoFreeTeacherError, GoogleAuthError, GoogleAPIError) as exc:
                            errors.append(
                                f"Room {sess['room_number']} ({sess['exam_date']} {sess['start_time']}): {exc}"
                            )
                    if errors:
                        st.session_state["alloc_run_errors"] = errors
                    if assigned_count:
                        st.session_state["alloc_run_success"] = (
                            f"Allocated and emailed {assigned_count} invigilator(s)."
                        )
                    st.rerun()

        with col_b:
            if st.button("Resend Pending Invites (Current Sender)"):
                res = service.resend_pending_invites()
                if res["errors"]:
                    st.session_state["alloc_run_errors"] = res["errors"]
                if res["resent_count"]:
                    st.session_state["alloc_run_success"] = (
                        f"Re-sent {res['resent_count']} pending invitation email(s) using the current Gmail sender."
                    )
                elif not res["errors"]:
                    st.session_state["alloc_run_info"] = "There are no Pending allocations to resend."
                st.rerun()

        with col_c:
            if st.button("Check Confirmations (Gmail Replies & 2-Hour Rule)"):
                try:
                    res = service.check_confirmation()
                    st.success("Confirmation check finished.")
                    st.json(res)
                except Exception as exc:
                    st.error(f"Confirmation check failed: {exc}")

        allocations = db.list_allocations()
        if allocations:
            alloc_cols = [
                "id",
                "exam_date",
                "start_time",
                "end_time",
                "room_number",
                "total_students",
                "teacher_name",
                "teacher_email",
                "status",
                "confirmation_deadline",
                "responded_at",
            ]
            render_html_table(allocations, alloc_cols)

            export_title = st.text_input(
                "Staff Duty Allotment Heading",
                value="3rd and 5th sem Continuous Internal Assessment Test-I",
                key="staff_duty_exam_title",
            )
            exp1, exp2, _ = st.columns([1, 1, 3])
            with exp1:
                st.download_button(
                    "Export Staff Duty Allotment (Word)",
                    data=export_allocations_docx(allocations, exam_title=export_title),
                    file_name="staff_duty_allotment.docx",
                    mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
            with exp2:
                st.download_button(
                    "Export Staff Duty Allotment (PDF)",
                    data=export_allocations_pdf(allocations, exam_title=export_title),
                    file_name="staff_duty_allotment.pdf",
                    mime="application/pdf",
                )

            st.markdown("#### Manual Action / Override on Pending Allocation")
            pending_list = [a for a in allocations if a["status"] == "Pending"]
            if pending_list:
                options = {
                    f"#{a['id']} | {a['exam_date']} {a['start_time']} | {a['room_number']} | {a['teacher_name']}": int(a["id"])
                    for a in pending_list
                }
                chosen_label = st.selectbox("Select Pending Allocation", list(options.keys()))
                chosen_id = options[chosen_label]
                b1, b2, b3 = st.columns(3)
                with b1:
                    if st.button("Mark Confirmed + Sync Calendar"):
                        try:
                            service.process_teacher_response(chosen_id, "Confirmed")
                            st.success("Confirmed and synced to shared Google Calendar.")
                            st.rerun()
                        except Exception as exc:
                            st.error(f"Failed: {exc}")
                with b2:
                    if st.button("Mark Declined + Auto-Replace"):
                        try:
                            service.process_teacher_response(chosen_id, "Declined")
                            st.warning("Marked declined and replaced with next free teacher.")
                            st.rerun()
                        except Exception as exc:
                            st.error(f"Replacement failed: {exc}")
                with b3:
                    if st.button("Force Replace Now"):
                        try:
                            service.replace_invigilator(chosen_id, reason="Coordinator manual replacement")
                            st.info("Replaced invigilator.")
                            st.rerun()
                        except Exception as exc:
                            st.error(f"Replacement failed: {exc}")
        else:
            st.caption("No invigilator allocations created yet.")

        st.divider()
        st.markdown("#### Full Allocation & Replacement Audit Log")
        logs = db.list_allocation_logs()
        if logs:
            log_cols = ["created_at", "exam_date", "start_time", "room_number", "action", "teacher_name", "replaced_teacher_name", "details"]
            render_html_table(logs, log_cols)
        else:
            st.caption("No audit log entries yet.")

    # ------------------------------------------------------------------
    # TAB 3: Blue Book Record
    # ------------------------------------------------------------------
    with tabs[2]:
        st.subheader("Blue Book Allocation Record & Return Tracking")
        bb_banner = st.session_state.pop("bb_banner", None)
        if bb_banner:
            level, msg = bb_banner
            if level == "error":
                st.error(msg)
            else:
                st.success(msg)

        bb_records = db.list_blue_book_records()

        if bb_records:
            display_rows = []
            for r in bb_records:
                display_rows.append(
                    {
                        "Date": r["exam_date"],
                        "Time": f"{r['start_time']} - {r['end_time']}",
                        "Room": r["room_number"],
                        "5th sem students": r["sem_5_students"],
                        "3rd sem students": r["sem_3_students"],
                        "Total students": r["total_students"],
                        "Blue books issued": r["blue_books_issued"],
                        "Invigilator": r["invigilator_name"] or "Unassigned",
                        "Blue books received": "-" if r["blue_books_received"] is None else r["blue_books_received"],
                        "Status": r["status"],
                    }
                )
            render_html_table(
                display_rows,
                [
                    "Date",
                    "Time",
                    "Room",
                    "5th sem students",
                    "3rd sem students",
                    "Total students",
                    "Blue books issued",
                    "Invigilator",
                    "Blue books received",
                    "Status",
                ],
            )

            e1, e2, e3, e4 = st.columns([1, 1, 1.5, 1.5])
            with e1:
                st.download_button(
                    "Export Blue Books (Word)",
                    data=export_blue_books_docx(bb_records),
                    file_name="blue_book_records.docx",
                    mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
            with e2:
                st.download_button(
                    "Export Blue Books (PDF)",
                    data=export_blue_books_pdf(bb_records),
                    file_name="blue_book_records.pdf",
                    mime="application/pdf",
                )
            with e3:
                if st.button("Check Late Blue Books Now (2h Post-Exam Rule)"):
                    try:
                        res = service.check_late_blue_books()
                        st.success("Late blue book check completed.")
                        st.json(res)
                    except Exception as exc:
                        st.error(f"Late check failed: {exc}")
            with e4:
                all_done = db.all_blue_books_returned()
                btn_label = (
                    "All Returned — Reset for Next Exam"
                    if all_done
                    else "Reset Exam Data for Next Exam"
                )
                if st.button(btn_label, type="primary" if all_done else "secondary"):
                    counts = service.reset_for_next_exam()
                    st.session_state.pop("pending_parse_result", None)
                    st.session_state.pop("pending_edit_rows", None)
                    st.session_state["bb_banner"] = (
                        "success",
                        f"Reset completed for next exam (cleared {counts['cleared_sessions']} sessions, "
                        f"{counts['cleared_allocations']} allocations, {counts['cleared_blue_books']} blue book records). "
                        "Faculty and timetable were preserved.",
                    )
                    st.rerun()

            st.divider()
            st.markdown("#### Record Blue Books Received")
            rec_options = {
                f"{r['exam_date']} {r['start_time']} | Room {r['room_number']} (Issued: {r['blue_books_issued']}, Status: {r['status']})": int(r["session_id"])
                for r in bb_records
            }
            sel_rec = st.selectbox("Select Room Session", list(rec_options.keys()))
            sel_session_id = rec_options[sel_rec]
            sel_row = next(r for r in bb_records if int(r["session_id"]) == sel_session_id)

            with st.form("record_blue_books_form"):
                received_count = st.number_input(
                    "Blue Books Received",
                    min_value=0,
                    max_value=500,
                    value=int(sel_row["blue_books_received"] if sel_row["blue_books_received"] is not None else sel_row["blue_books_issued"]),
                )
                remarks = st.text_input("Remarks (optional)", value=sel_row.get("remarks") or "")
                auto_reset = st.checkbox(
                    "Auto-reset exam data for next exam once all rooms are Received",
                    value=True,
                )
                submitted = st.form_submit_button("Save Return Count", type="primary")
                if submitted:
                    updated = service.update_blue_book_received(
                        session_id=sel_session_id,
                        blue_books_received=int(received_count),
                        remarks=remarks,
                        auto_reset_when_all_returned=auto_reset,
                    )
                    if updated.get("auto_reset"):
                        st.session_state.pop("pending_parse_result", None)
                        st.session_state.pop("pending_edit_rows", None)
                        st.session_state["bb_banner"] = (
                            "success",
                            "All blue books returned! Exam sessions, allocations, logs, and blue book records "
                            "have been reset for the next exam (faculty and timetable preserved).",
                        )
                    elif updated["status"] == "Mismatch":
                        st.session_state["bb_banner"] = (
                            "error",
                            f"MISMATCH flagged! Issued {updated['blue_books_issued']} vs Received {updated['blue_books_received']}.",
                        )
                    else:
                        st.session_state["bb_banner"] = (
                            "success",
                            "Blue books marked as Received (count matches issued).",
                        )
                    st.rerun()
        else:
            st.caption("No blue book records yet. Upload and confirm a seating file in Tab 1.")

    # ------------------------------------------------------------------
    # TAB 4: AI Agent Chatbot
    # ------------------------------------------------------------------
    with tabs[3]:
        st.subheader("Agentic AI Coordinator Assistant")
        active_llm = settings.active_llm_provider
        st.caption(
            f"Active LLM Provider: **{active_llm.upper() if active_llm else 'None'}** "
            "(autonomous tool-calling across allocations, blue books, Gmail & Calendar). "
            "Ask e.g. 'Who is invigilating room CDS 104?' or 'Which rooms have not returned blue books?'."
        )

        if not active_llm:
            st.warning("No LLM API key set yet. Enter an OpenRouter or Gemini API key below to activate the chatbot.")
            with st.form("quick_llm_key_form"):
                or_key_input = st.text_input("OpenRouter API Key (sk-or-v1-...)", type="password")
                or_model_input = st.text_input("OpenRouter Model", value=settings.openrouter_model or "openrouter/free")
                gem_key_input = st.text_input("Or Gemini API Key (optional)", type="password")
                if st.form_submit_button("Save API Key", type="primary"):
                    if not or_key_input.strip() and not gem_key_input.strip():
                        st.error("Please enter either an OpenRouter API key or a Gemini API key.")
                    else:
                        save_env_config(
                            openrouter_api_key=or_key_input,
                            openrouter_model=or_model_input,
                            gemini_api_key=gem_key_input,
                            gemini_model=settings.gemini_model,
                            calendar_id=settings.google_calendar_id,
                            coordinator_email=settings.coordinator_email,
                            exam_office_email=settings.exam_office_email,
                        )
                        st.success("Saved LLM API key to .env! Chatbot is ready.")
                        st.rerun()

        if "chat_history" not in st.session_state:
            st.session_state["chat_history"] = []

        if st.session_state["chat_history"]:
            if st.button("Clear Chat History"):
                st.session_state["chat_history"] = []
                st.rerun()

        for msg in st.session_state["chat_history"]:
            with st.chat_message(msg["role"]):
                st.markdown(msg["content"])
                if msg.get("trace"):
                    with st.expander("Agent Tool Trace"):
                        st.json(msg["trace"])

        prompt = st.chat_input("Ask the Invigilation & Blue Book Agent...")
        if prompt:
            st.session_state["chat_history"].append({"role": "user", "content": prompt})
            with st.chat_message("user"):
                st.markdown(prompt)

            with st.chat_message("assistant"):
                with st.spinner("Planning and executing tools..."):
                    try:
                        agent = InvigilationAgent(service=service, settings=settings)
                        history_for_llm = [
                            {"role": m["role"], "content": m["content"]}
                            for m in st.session_state["chat_history"][:-1]
                        ]
                        result = agent.run(prompt, history=history_for_llm)
                        st.markdown(result.reply)
                        if result.tool_trace:
                            with st.expander("Agent Tool Trace"):
                                st.json(result.tool_trace)
                        st.session_state["chat_history"].append(
                            {"role": "assistant", "content": result.reply, "trace": result.tool_trace}
                        )
                    except Exception as exc:
                        err = f"Agent error: {exc}"
                        st.error(err)
                        st.session_state["chat_history"].append({"role": "assistant", "content": err})

    # ------------------------------------------------------------------
    # TAB 5: Faculty, Timetable & Google Setup
    # ------------------------------------------------------------------
    with tabs[4]:
        st.subheader("Teachers List, Timetable & Google Workspace Credentials")

        c1, c2 = st.columns(2)
        with c1:
            st.markdown("#### 1. Faculty List (No Dummy Data)")
            t_file = st.file_uploader("Upload Teachers CSV / Excel / JSON", type=["csv", "xlsx", "xls", "json"])
            if t_file and st.button("Import Teachers"):
                with tempfile.NamedTemporaryFile(delete=False, suffix=Path(t_file.name).suffix) as tmp:
                    tmp.write(t_file.getvalue())
                    t_path = Path(tmp.name)
                try:
                    loaded = parse_teachers_file(t_path)
                    for item in loaded:
                        db.upsert_teacher(**item)
                    st.success(f"Imported/updated {len(loaded)} teachers.")
                    st.rerun()
                except Exception as exc:
                    st.error(f"Teacher import failed: {exc}")
                finally:
                    t_path.unlink(missing_ok=True)

            with st.form("add_teacher_form"):
                t_name = st.text_input("Teacher Name")
                t_email = st.text_input("Teacher Email")
                t_code = st.text_input("Short Code / Initials (optional, for calendar matching)")
                if st.form_submit_button("Add / Update Teacher"):
                    try:
                        db.upsert_teacher(name=t_name, email=t_email, short_code=t_code)
                        st.success(f"Saved {t_name}.")
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Invalid teacher: {exc}")

            t_rows = db.list_teachers()
            if t_rows:
                render_html_table(t_rows, ["id", "name", "email", "short_code"])
                rem_options = {f"{t['name']} ({t['email']})": int(t["id"]) for t in t_rows}
                rem_label = st.selectbox("Select Teacher to Remove", list(rem_options.keys()))
                if st.button("Remove Selected Teacher"):
                    service.remove_teacher(rem_options[rem_label], hard_delete=True)
                    st.success(f"Removed teacher: {rem_label}")
                    st.rerun()

        with c2:
            st.markdown(f"#### 2. Class Timetable ({TIMETABLE_METADATA})")
            tt_file = st.file_uploader(
                "Upload Timetable (CSV / Excel / JSON / Word)",
                type=["csv", "xlsx", "xls", "json", "docx"],
            )
            if tt_file and st.button("Load Timetable"):
                with tempfile.NamedTemporaryFile(delete=False, suffix=Path(tt_file.name).suffix) as tmp:
                    tmp.write(tt_file.getvalue())
                    tt_path = Path(tmp.name)
                try:
                    entries = parse_timetable_file(tt_path)
                    db.clear_timetable_entries()
                    for e in entries:
                        db.add_timetable_entry(**e)
                    st.success(f"Loaded {len(entries)} timetable entries.")
                    st.rerun()
                except Exception as exc:
                    st.error(f"Timetable load failed: {exc}")
                finally:
                    tt_path.unlink(missing_ok=True)

            tt_rows = db.list_timetable_entries()
            if tt_rows:
                tt_cols = ["day_of_week", "start_time", "end_time", "subject", "teacher_name", "room", "synced_to_calendar"]
                render_html_table(tt_rows, tt_cols)
                if st.button("Sync Unsynced Timetable Classes to Shared Google Calendar"):
                    try:
                        teachers_by_id = {int(t["id"]): t for t in db.list_teachers()}
                        synced = 0
                        for row in tt_rows:
                            if int(row["synced_to_calendar"]) == 1:
                                continue
                            t_obj = teachers_by_id.get(row["teacher_id"]) if row.get("teacher_id") else None
                            ev = service.calendar_client.sync_timetable_entry(
                                day_of_week=row["day_of_week"],
                                start_time=row["start_time"],
                                end_time=row["end_time"],
                                subject=row["subject"],
                                teacher_name=row["teacher_name"],
                                teacher_email=t_obj["email"] if t_obj else "",
                                room=row.get("room", ""),
                                effective_from=row.get("effective_from", "2026-08-24"),
                                semester=row.get("semester", "5th Sem"),
                                academic_term=row.get("academic_term", "2026-27 Odd Sem"),
                            )
                            db.mark_timetable_synced(int(row["id"]), str(ev.get("id", "")))
                            synced += 1
                        st.success(f"Synced {synced} timetable classes to Google Calendar '{settings.google_calendar_id}'.")
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Google Calendar sync failed: {exc}")

        st.divider()
        st.markdown("#### 3. Google OAuth2 Authorization (Gmail Sender + Shared Google Calendar)")
        current_sender = get_authorized_sender_email(settings)
        if current_sender:
            st.info(f"Currently authorized Gmail sender: **{current_sender}**")
        else:
            st.warning("No Google account is currently authorized (`token.json` missing or expired).")

        auth_c1, auth_c2 = st.columns([1.5, 1])
        with auth_c1:
            if st.button("Authorize / Switch Google Sender Account", type="primary"):
                try:
                    clear_google_token(settings)
                    run_oauth_flow(settings, select_account=True)
                    new_sender = get_authorized_sender_email(settings)
                    st.success(
                        f"Authorized Gmail sender: {new_sender or 'Success'} (token.json updated)!"
                    )
                    st.rerun()
                except Exception as exc:
                    st.error(f"OAuth failed: {exc}")
        with auth_c2:
            if st.button("Disconnect Current Gmail Sender"):
                clear_google_token(settings)
                st.info("Disconnected current Google account (removed token.json).")
                st.rerun()

        st.divider()
        st.markdown("#### 4. AI API (OpenRouter / Gemini) & Department Settings (.env)")
        with st.form("env_settings_form"):
            s_provider = st.selectbox(
                "LLM_PROVIDER",
                ["auto", "openrouter", "gemini"],
                index=["auto", "openrouter", "gemini"].index(
                    settings.llm_provider if settings.llm_provider in {"auto", "openrouter", "gemini"} else "auto"
                ),
            )
            s_or_key = st.text_input("OPENROUTER_API_KEY", value=settings.openrouter_api_key, type="password")
            s_or_model = st.text_input("OPENROUTER_MODEL", value=settings.openrouter_model)
            s_gemini_key = st.text_input("GEMINI_API_KEY (optional)", value=settings.gemini_api_key, type="password")
            s_gemini_model = st.text_input("GEMINI_MODEL", value=settings.gemini_model)
            s_cal_id = st.text_input("GOOGLE_CALENDAR_ID", value=settings.google_calendar_id)
            s_coord = st.text_input("COORDINATOR_EMAIL", value=settings.coordinator_email)
            s_office = st.text_input("EXAM_OFFICE_EMAIL", value=settings.exam_office_email)
            s_base_url = st.text_input(
                "APP_BASE_URL (Public URL for Confirm/Decline email links, e.g. https://your-site.netlify.app)",
                value=settings.app_base_url,
            )
            if st.form_submit_button("Save Settings to .env", type="primary"):
                save_env_config(
                    openrouter_api_key=s_or_key,
                    openrouter_model=s_or_model,
                    gemini_api_key=s_gemini_key,
                    gemini_model=s_gemini_model,
                    llm_provider=s_provider,
                    calendar_id=s_cal_id,
                    coordinator_email=s_coord,
                    exam_office_email=s_office,
                    app_base_url=s_base_url,
                )
                st.success("Saved settings to .env!")
                st.rerun()


if __name__ == "__main__":
    main()

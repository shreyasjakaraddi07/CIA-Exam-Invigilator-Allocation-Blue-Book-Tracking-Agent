"""Core business logic and named tools for Invigilator Allocation and Blue Book Tracking."""

from __future__ import annotations

import re
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any

from src.config import Settings, get_settings
from src.database import (
    Database,
    compute_confirmation_deadline,
    compute_exam_window,
    compute_late_deadline,
)
from src.google_services import GoogleAPIError, GoogleAuthError, GoogleCalendarClient, GmailClient
from src.models import ParseResult
from src.parsers import parse_seating_file


class NoFreeTeacherError(RuntimeError):
    """Raised when no free teacher is available for an exam room and slot."""


def _teacher_matches_event(teacher: dict[str, Any], event: dict[str, Any]) -> bool:
    """Check whether a shared Google Calendar event belongs to the given teacher."""
    t_email = teacher["email"].strip().lower()
    for att in event.get("attendees", []):
        if att.get("responseStatus") == "declined":
            continue
        if str(att.get("email", "")).strip().lower() == t_email:
            return True

    haystack = " ".join(
        [
            str(event.get("summary", "")),
            str(event.get("description", "")),
        ]
    )
    if t_email and t_email in haystack.lower():
        return True

    t_name = teacher["name"].strip()
    if t_name and re.search(rf"(?<!\w){re.escape(t_name)}(?!\w)", haystack, re.IGNORECASE):
        return True

    short_code = str(teacher.get("short_code", "")).strip()
    if short_code and len(short_code) >= 2:
        if re.search(rf"(?<!\w){re.escape(short_code)}(?!\w)", haystack, re.IGNORECASE):
            return True
    return False


def _timetable_conflicts_for_teacher(
    teacher: dict[str, Any],
    exam_date: str,
    start_time: str,
    end_time: str,
    timetable_entries: list[dict[str, Any]],
) -> bool:
    """Check unsynced uploaded timetable entries if any haven't been pushed to Google Calendar yet."""
    if not timetable_entries:
        return False
    exam_day_obj = datetime.strptime(exam_date, "%Y-%m-%d").date()
    weekday_full = exam_day_obj.strftime("%A").lower()
    weekday_short = exam_day_obj.strftime("%a").lower()

    for entry in timetable_entries:
        if int(entry.get("synced_to_calendar", 0)) == 1:
            # Already on Google Calendar; calendar check covers it
            continue
        eff = entry.get("effective_from", "2026-08-24")
        try:
            eff_date = datetime.strptime(eff, "%Y-%m-%d").date()
            if exam_day_obj < eff_date:
                continue
        except ValueError:
            pass

        e_day = entry.get("day_of_week", "").strip().lower()
        if e_day not in {weekday_full, weekday_short}:
            continue
        # Time overlap check
        if entry["end_time"] <= start_time or entry["start_time"] >= end_time:
            continue

        if entry.get("teacher_id") == teacher["id"]:
            return True
        t_label = entry.get("teacher_name", "").strip().lower()
        if t_label and (
            t_label == teacher["name"].strip().lower()
            or (teacher.get("short_code") and t_label == teacher["short_code"].strip().lower())
        ):
            return True
    return False


class InvigilationService:
    """Orchestrates parsing, shared calendar checks, allocations, Gmail notifications, and blue books."""

    def __init__(
        self,
        db: Database | None = None,
        calendar_client: GoogleCalendarClient | None = None,
        gmail_client: GmailClient | None = None,
        settings: Settings | None = None,
    ):
        self.settings = settings or get_settings()
        self.db = db or Database(self.settings.database_path)
        self.calendar_client = calendar_client or GoogleCalendarClient(self.settings)
        self.gmail_client = gmail_client or GmailClient(self.settings)

    # ------------------------------------------------------------------
    # Tool 1: parse_pdf
    # ------------------------------------------------------------------
    def parse_pdf(self, file_path: str | Path) -> ParseResult:
        """Parse college seating PDF/Word/text; scanned PDFs return Vision OCR results for confirmation."""
        return parse_seating_file(file_path, settings=self.settings)

    def save_confirmed_sessions(self, parse_result: ParseResult) -> list[int]:
        """Persist user-confirmed parsed room sessions and initialize their blue book records."""
        session_ids: list[int] = []
        for s in parse_result.sessions:
            sid = self.db.upsert_exam_session(
                exam_date=s.exam_date,
                start_time=s.start_time,
                room_number=s.room_number,
                sem_5_students=s.sem_5_students,
                sem_3_students=s.sem_3_students,
                total_students=s.total_students,
                semester_breakdown=s.semester_breakdown,
                source_file=parse_result.source_file,
                confirmed_by_user=True,
            )
            self.create_blue_book_record(sid)
            session_ids.append(sid)
        return session_ids

    # ------------------------------------------------------------------
    # Tool 2: get_free_teachers
    # ------------------------------------------------------------------
    def get_free_teachers(
        self,
        exam_date: str,
        start_time: str,
        exclude_teacher_ids: set[int] | None = None,
        check_calendar: bool = False,
    ) -> list[dict[str, Any]]:
        """Return active teachers from the DB (optionally checking Google Calendar if check_calendar=True),
        never double-booking a teacher in the same time slot, sorted by ascending active duty count."""
        teachers = self.db.list_teachers(active_only=True)
        if not teachers:
            raise NoFreeTeacherError(
                "No teachers are loaded in the database. Upload or add the teachers list (name, email) first."
            )

        start_dt, end_dt = compute_exam_window(exam_date, start_time, tz=self.settings.tz)
        end_time = end_dt.strftime("%H:%M")

        calendar_events: list[dict[str, Any]] = []
        timetable_entries: list[dict[str, Any]] = []
        if check_calendar:
            calendar_events = self.calendar_client.list_events_in_window(start_dt, end_dt)
            timetable_entries = self.db.list_timetable_entries()

        busy_db_ids = self.db.get_teacher_ids_busy_in_window(exam_date, start_time, end_time)
        duty_counts = self.db.get_active_teacher_duty_counts()
        excluded = exclude_teacher_ids or set()

        free: list[dict[str, Any]] = []
        for teacher in teachers:
            tid = int(teacher["id"])
            if tid in excluded or tid in busy_db_ids:
                continue
            if check_calendar:
                if any(_teacher_matches_event(teacher, ev) for ev in calendar_events):
                    continue
                if _timetable_conflicts_for_teacher(teacher, exam_date, start_time, end_time, timetable_entries):
                    continue
            enriched = dict(teacher)
            enriched["current_duty_count"] = duty_counts.get(tid, 0)
            free.append(enriched)

        free.sort(key=lambda t: (t["current_duty_count"], t["name"].lower()))
        return free

    def remove_teacher(self, teacher_id: int, hard_delete: bool = True) -> None:
        """Remove a teacher from the DB and clean up any Google Calendar duty events for them."""
        for event_id in self.db.get_teacher_calendar_event_ids(teacher_id):
            try:
                self.calendar_client.delete_event(event_id)
            except (GoogleAuthError, GoogleAPIError):
                pass
        self.db.delete_teacher(teacher_id, hard_delete=hard_delete)

    # ------------------------------------------------------------------
    # Tool 4: send_gmail
    # ------------------------------------------------------------------
    def send_gmail(
        self,
        to_email: str,
        subject: str,
        text_body: str,
        html_body: str | None = None,
        cc_emails: list[str] | None = None,
        thread_id: str | None = None,
    ) -> dict[str, str]:
        """Send an email through the real Gmail API."""
        return self.gmail_client.send_email(
            to_email=to_email,
            subject=subject,
            text_body=text_body,
            html_body=html_body,
            cc_emails=cc_emails,
            thread_id=thread_id,
        )

    # ------------------------------------------------------------------
    # Tool 3: assign_invigilator
    # ------------------------------------------------------------------
    def assign_invigilator(
        self,
        session_id: int,
        teacher_id: int | None = None,
        send_email: bool = True,
        now: datetime | None = None,
        check_calendar: bool = False,
    ) -> dict[str, Any]:
        """Assign the lowest-load eligible teacher from the DB to an exam session and immediately email them."""
        session = self.db.get_exam_session(session_id)
        if not session:
            raise ValueError(f"Exam session id={session_id} not found.")

        excluded = self.db.get_excluded_teacher_ids_for_session(session_id)
        free_teachers = self.get_free_teachers(
            session["exam_date"],
            session["start_time"],
            exclude_teacher_ids=excluded,
            check_calendar=check_calendar,
        )

        chosen: dict[str, Any] | None = None
        if teacher_id is not None:
            chosen = next((t for t in free_teachers if int(t["id"]) == int(teacher_id)), None)
            if not chosen:
                raise NoFreeTeacherError(
                    f"Teacher id={teacher_id} is not free or already excluded for "
                    f"Room {session['room_number']} on {session['exam_date']} {session['start_time']}."
                )
        else:
            if not free_teachers:
                self.db.add_allocation_log(
                    session_id=session_id,
                    action="NO_TEACHER_AVAILABLE",
                    details=(
                        f"No free teacher available for Room {session['room_number']} on "
                        f"{session['exam_date']} {session['start_time']}-{session['end_time']}."
                    ),
                )
                raise NoFreeTeacherError(
                    f"No free teacher is available for Room {session['room_number']} on "
                    f"{session['exam_date']} ({session['start_time']} - {session['end_time']}). "
                    "Please add more faculty or manually resolve the conflict."
                )
            chosen = free_teachers[0]

        current_dt = now or datetime.now(self.settings.tz)
        deadline_dt = compute_confirmation_deadline(
            session["exam_date"], session["start_time"], tz=self.settings.tz
        )
        token = secrets.token_urlsafe(24)

        alloc_id = self.db.create_allocation(
            session_id=session_id,
            teacher_id=int(chosen["id"]),
            confirmation_token=token,
            confirmation_deadline=deadline_dt.isoformat(timespec="seconds"),
            assigned_at=current_dt.isoformat(timespec="seconds"),
        )

        self.db.add_allocation_log(
            session_id=session_id,
            allocation_id=alloc_id,
            teacher_id=int(chosen["id"]),
            action="ASKED",
            details=(
                f"Assigned {chosen['name']} ({chosen['email']}) to Room {session['room_number']} "
                f"on {session['exam_date']} {session['start_time']}-{session['end_time']}. "
                f"Confirmation deadline: {deadline_dt.strftime('%Y-%m-%d %H:%M')}."
            ),
        )

        if send_email:
            self._send_assignment_email(alloc_id, session, chosen, token, deadline_dt)

        return self.db.get_allocation(alloc_id) or {}

    def _send_assignment_email(
        self,
        allocation_id: int,
        session: dict[str, Any],
        teacher: dict[str, Any],
        token: str,
        deadline_dt: datetime,
    ) -> None:
        start_dt, _ = compute_exam_window(
            session["exam_date"], session["start_time"], tz=self.settings.tz
        )
        day_name = start_dt.strftime("%A")
        confirm_url = f"{self.settings.app_base_url}/?action=confirm&token={token}"
        decline_url = f"{self.settings.app_base_url}/?action=decline&token={token}"
        subject = (
            f"[DSCE CSE Cyber Security] CIA Invigilation Duty: Room {session['room_number']} "
            f"on {session['exam_date']} ({session['start_time']})"
        )
        text_body = (
            f"Dear {teacher['name']},\n\n"
            "You have been allocated CIA Exam Invigilation duty as follows:\n"
            f"- Room Number: {session['room_number']}\n"
            f"- Date: {session['exam_date']}\n"
            f"- Day: {day_name}\n"
            f"- Time: {session['start_time']} to {session['end_time']} (1.5 hours)\n"
            f"- Total Students / Blue Books: {session['total_students']}\n\n"
            f"Please confirm or decline at least 2 hours before the exam starts "
            f"(by {deadline_dt.strftime('%Y-%m-%d %H:%M')}):\n\n"
            f"Option 1 - Click a link:\n"
            f"  CONFIRM: {confirm_url}\n"
            f"  DECLINE: {decline_url}\n\n"
            f"Option 2 - Reply to this email with the word CONFIRM or DECLINE.\n\n"
            "Regards,\nCIA Test Coordinator\nDepartment of CSE (Cyber Security), DSCE Bengaluru"
        )
        html_body = f"""
        <p>Dear <strong>{teacher['name']}</strong>,</p>
        <p>You have been allocated CIA Exam Invigilation duty:</p>
        <ul>
          <li><strong>Room Number:</strong> {session['room_number']}</li>
          <li><strong>Date:</strong> {session['exam_date']}</li>
          <li><strong>Day:</strong> {day_name}</li>
          <li><strong>Start – End Time:</strong> {session['start_time']} – {session['end_time']} (1.5 hrs)</li>
          <li><strong>Total Students / Blue Books:</strong> {session['total_students']}</li>
        </ul>
        <p>Please respond at least <strong>2 hours before the exam</strong> (by <strong>{deadline_dt.strftime('%Y-%m-%d %H:%M')}</strong>):</p>
        <p>
          <a href="{confirm_url}" style="background:#16a34a;color:#fff;padding:10px 18px;text-decoration:none;border-radius:5px;margin-right:10px;">Confirm Duty</a>
          <a href="{decline_url}" style="background:#dc2626;color:#fff;padding:10px 18px;text-decoration:none;border-radius:5px;">Decline Duty</a>
        </p>
        <p>Or reply directly to this email with <strong>CONFIRM</strong> or <strong>DECLINE</strong>.</p>
        <p>Regards,<br>CIA Test Coordinator<br>Department of CSE (Cyber Security), DSCE Bengaluru</p>
        """
        sent = self.send_gmail(
            to_email=teacher["email"],
            subject=subject,
            text_body=text_body,
            html_body=html_body,
        )
        self.db.update_allocation_email_ids(
            allocation_id=allocation_id,
            message_id=sent.get("message_id", ""),
            thread_id=sent.get("thread_id", ""),
        )

    def resend_pending_invites(self) -> dict[str, Any]:
        """Re-send Gmail invitations for all currently Pending allocations using the active Gmail sender."""
        pending = self.db.list_allocations(status="Pending")
        sent_ids: list[int] = []
        errors: list[str] = []
        for alloc in pending:
            alloc_id = int(alloc["id"])
            session = self.db.get_exam_session(int(alloc["session_id"]))
            teacher = self.db.get_teacher(int(alloc["teacher_id"]))
            if not session or not teacher:
                continue
            deadline_dt = datetime.fromisoformat(alloc["confirmation_deadline"])
            if deadline_dt.tzinfo is None:
                deadline_dt = deadline_dt.replace(tzinfo=self.settings.tz)
            try:
                self._send_assignment_email(
                    allocation_id=alloc_id,
                    session=session,
                    teacher=teacher,
                    token=alloc["confirmation_token"],
                    deadline_dt=deadline_dt,
                )
                self.db.add_allocation_log(
                    session_id=int(session["id"]),
                    allocation_id=alloc_id,
                    teacher_id=int(teacher["id"]),
                    action="RESENT",
                    details=f"Re-sent invitation email to {teacher['name']} ({teacher['email']}) for Room {session['room_number']}.",
                )
                sent_ids.append(alloc_id)
            except Exception as exc:
                errors.append(f"Allocation #{alloc_id} ({session['room_number']}): {exc}")
        return {"resent_count": len(sent_ids), "allocation_ids": sent_ids, "errors": errors}

    # ------------------------------------------------------------------
    # Tool 7: create_calendar_event
    # ------------------------------------------------------------------
    def create_calendar_event(self, allocation_id: int) -> dict[str, Any]:
        """Create or update a Google Calendar event on the shared calendar for a confirmed duty."""
        alloc = self.db.get_allocation(allocation_id)
        if not alloc:
            raise ValueError(f"Allocation id={allocation_id} not found.")

        existing_id = alloc.get("calendar_event_id") or None
        event = self.calendar_client.create_or_update_duty_event(
            room_number=alloc["room_number"],
            exam_date=alloc["exam_date"],
            start_time=alloc["start_time"],
            end_time=alloc["end_time"],
            teacher_name=alloc["teacher_name"],
            teacher_email=alloc["teacher_email"],
            existing_event_id=existing_id,
        )
        event_id = str(event.get("id", ""))
        self.db.update_allocation_calendar_id(allocation_id, event_id)
        self.db.add_allocation_log(
            session_id=int(alloc["session_id"]),
            allocation_id=allocation_id,
            teacher_id=int(alloc["teacher_id"]),
            action="CALENDAR_UPDATED" if existing_id else "CALENDAR_CREATED",
            details=f"Google Calendar event {event_id} synced for {alloc['teacher_name']} in {alloc['room_number']}.",
        )
        return event

    # ------------------------------------------------------------------
    # Confirmation link/reply handler & Tool 6: replace_invigilator
    # ------------------------------------------------------------------
    def process_teacher_response(
        self,
        allocation_id: int,
        decision: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Process a teacher's Confirmed or Declined decision (via link, reply, or UI)."""
        alloc = self.db.get_allocation(allocation_id)
        if not alloc:
            raise ValueError(f"Allocation id={allocation_id} not found.")
        if alloc["status"] != "Pending":
            return {"allocation": alloc, "changed": False, "message": f"Already {alloc['status']}."}

        ts = (now or datetime.now(self.settings.tz)).isoformat(timespec="seconds")
        norm = decision.strip().capitalize()
        if norm == "Confirmed":
            self.db.update_allocation_status(allocation_id, "Confirmed", responded_at=ts)
            self.db.add_allocation_log(
                session_id=int(alloc["session_id"]),
                allocation_id=allocation_id,
                teacher_id=int(alloc["teacher_id"]),
                action="CONFIRMED",
                details=f"{alloc['teacher_name']} confirmed invigilation for Room {alloc['room_number']}.",
            )
            cal_event = self.create_calendar_event(allocation_id)
            return {
                "allocation": self.db.get_allocation(allocation_id),
                "changed": True,
                "calendar_event": cal_event,
            }

        if norm == "Declined":
            self.db.update_allocation_status(allocation_id, "Declined", responded_at=ts)
            self.db.add_allocation_log(
                session_id=int(alloc["session_id"]),
                allocation_id=allocation_id,
                teacher_id=int(alloc["teacher_id"]),
                action="DECLINED",
                details=f"{alloc['teacher_name']} declined invigilation for Room {alloc['room_number']}.",
            )
            replacement = self.replace_invigilator(allocation_id, reason="Teacher declined", now=now)
            return {
                "allocation": self.db.get_allocation(allocation_id),
                "changed": True,
                "replacement": replacement,
            }

        raise ValueError(f"Unsupported confirmation decision: {decision!r}")

    def handle_confirmation_token(self, token: str, action: str) -> dict[str, Any]:
        """Handle a Confirm/Decline link click via unique confirmation_token."""
        alloc = self.db.get_allocation_by_token(token)
        if not alloc:
            raise ValueError("Invalid or expired confirmation token.")
        act = action.strip().lower()
        if act == "confirm":
            return self.process_teacher_response(int(alloc["id"]), "Confirmed")
        if act == "decline":
            return self.process_teacher_response(int(alloc["id"]), "Declined")
        raise ValueError(f"Invalid confirmation action: {action!r}")

    # ------------------------------------------------------------------
    # Tool 6: replace_invigilator
    # ------------------------------------------------------------------
    def replace_invigilator(
        self,
        allocation_id: int,
        reason: str = "Declined or missed 2-hour confirmation deadline",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Automatically pick another free teacher, email them, and log the replacement."""
        old_alloc = self.db.get_allocation(allocation_id)
        if not old_alloc:
            raise ValueError(f"Allocation id={allocation_id} not found.")

        if old_alloc.get("calendar_event_id"):
            self.calendar_client.delete_event(old_alloc["calendar_event_id"])

        session_id = int(old_alloc["session_id"])
        try:
            new_alloc = self.assign_invigilator(session_id=session_id, send_email=True, now=now)
        except NoFreeTeacherError as exc:
            # Notify coordinator so failure is never silent
            if self.settings.coordinator_email:
                try:
                    self.send_gmail(
                        to_email=self.settings.coordinator_email,
                        subject=(
                            f"[ACTION REQUIRED] No Free Invigilator for Room {old_alloc['room_number']} "
                            f"on {old_alloc['exam_date']}"
                        ),
                        text_body=(
                            f"Automatic replacement failed after {old_alloc['teacher_name']} "
                            f"({reason}) for Room {old_alloc['room_number']} on {old_alloc['exam_date']} "
                            f"{old_alloc['start_time']}-{old_alloc['end_time']}.\n\nDetails: {exc}"
                        ),
                    )
                except (GoogleAuthError, GoogleAPIError):
                    pass
            raise

        self.db.update_allocation_status(
            allocation_id,
            status=old_alloc["status"] if old_alloc["status"] in ("Declined", "TimedOut") else "Replaced",
            replaced_by_allocation_id=int(new_alloc["id"]),
            notes=reason,
        )
        self.db.add_allocation_log(
            session_id=session_id,
            allocation_id=int(new_alloc["id"]),
            teacher_id=int(new_alloc["teacher_id"]),
            replaced_teacher_id=int(old_alloc["teacher_id"]),
            action="REPLACED",
            details=(
                f"Replaced {old_alloc['teacher_name']} with {new_alloc['teacher_name']} "
                f"for Room {old_alloc['room_number']} ({old_alloc['exam_date']} {old_alloc['start_time']}). "
                f"Reason: {reason}."
            ),
        )
        return new_alloc

    # ------------------------------------------------------------------
    # Tool 5: check_confirmation
    # ------------------------------------------------------------------
    def check_confirmation(self, now: datetime | None = None) -> dict[str, Any]:
        """Poll Gmail replies for Pending allocations and enforce the 2-hour confirmation rule."""
        current_dt = now or datetime.now(self.settings.tz)
        if current_dt.tzinfo is None:
            current_dt = current_dt.replace(tzinfo=self.settings.tz)

        pending = self.db.list_allocations(status="Pending")
        summary: dict[str, Any] = {
            "checked": len(pending),
            "confirmed": [],
            "declined_and_replaced": [],
            "timed_out_and_replaced": [],
            "errors": [],
        }

        for alloc in pending:
            alloc_id = int(alloc["id"])
            # 1. Check Gmail thread reply if a thread exists
            if alloc.get("gmail_thread_id"):
                try:
                    reply = self.gmail_client.check_thread_reply(
                        thread_id=alloc["gmail_thread_id"],
                        teacher_email=alloc["teacher_email"],
                        sent_message_id=alloc.get("gmail_message_id", ""),
                    )
                    if reply == "Confirmed":
                        self.process_teacher_response(alloc_id, "Confirmed", now=current_dt)
                        summary["confirmed"].append(alloc_id)
                        continue
                    if reply == "Declined":
                        res = self.process_teacher_response(alloc_id, "Declined", now=current_dt)
                        summary["declined_and_replaced"].append(
                            {"old_id": alloc_id, "new_id": res.get("replacement", {}).get("id")}
                        )
                        continue
                except Exception as exc:
                    summary["errors"].append(f"Allocation {alloc_id} reply check failed: {exc}")

            # 2. Enforce 2-hour-before-exam confirmation rule
            deadline_dt = datetime.fromisoformat(alloc["confirmation_deadline"])
            if deadline_dt.tzinfo is None:
                deadline_dt = deadline_dt.replace(tzinfo=self.settings.tz)

            if current_dt >= deadline_dt:
                self.db.update_allocation_status(
                    alloc_id,
                    status="TimedOut",
                    responded_at=current_dt.isoformat(timespec="seconds"),
                )
                self.db.add_allocation_log(
                    session_id=int(alloc["session_id"]),
                    allocation_id=alloc_id,
                    teacher_id=int(alloc["teacher_id"]),
                    action="TIMED_OUT",
                    details=(
                        f"{alloc['teacher_name']} did not confirm by deadline "
                        f"{deadline_dt.strftime('%Y-%m-%d %H:%M')} (2 hrs before exam)."
                    ),
                )
                try:
                    new_alloc = self.replace_invigilator(
                        alloc_id,
                        reason="No confirmation received 2 hours before exam start",
                        now=current_dt,
                    )
                    summary["timed_out_and_replaced"].append(
                        {"old_id": alloc_id, "new_id": new_alloc.get("id")}
                    )
                except Exception as exc:
                    summary["errors"].append(
                        f"Allocation {alloc_id} timed out, replacement failed: {exc}"
                    )

        return summary

    # ------------------------------------------------------------------
    # Tool 8: create_blue_book_record
    # ------------------------------------------------------------------
    def create_blue_book_record(self, session_id: int) -> int:
        """Create or sync the blue book record for a room-session (issued = total students)."""
        session = self.db.get_exam_session(session_id)
        if not session:
            raise ValueError(f"Exam session id={session_id} not found.")
        late_dt = compute_late_deadline(
            session["exam_date"], session["start_time"], tz=self.settings.tz
        )
        return self.db.upsert_blue_book_record(
            session_id=session_id,
            blue_books_issued=int(session["total_students"]),
            late_deadline=late_dt.isoformat(timespec="seconds"),
        )

    def reset_for_next_exam(self) -> dict[str, int]:
        """Reset exam sessions, allocations, logs, and blue books for the next exam while keeping teachers & timetable."""
        return self.db.reset_exam_data_for_next_exam()

    # ------------------------------------------------------------------
    # Tool 9: update_blue_book_received
    # ------------------------------------------------------------------
    def update_blue_book_received(
        self,
        session_id: int,
        blue_books_received: int,
        remarks: str = "",
        now: datetime | None = None,
        auto_reset_when_all_returned: bool = False,
    ) -> dict[str, Any]:
        """Record received blue books for a room-session and flag Mismatch if received != issued.
        When auto_reset_when_all_returned=True and all rooms are Received, resets exam data for the next exam.
        """
        ts = (now or datetime.now(self.settings.tz)).isoformat(timespec="seconds")
        updated = self.db.record_blue_books_received(
            session_id=session_id,
            blue_books_received=blue_books_received,
            remarks=remarks,
            received_at=ts,
        )
        updated["auto_reset"] = False
        if auto_reset_when_all_returned and self.db.all_blue_books_returned():
            updated["reset_counts"] = self.reset_for_next_exam()
            updated["auto_reset"] = True
        return updated

    # ------------------------------------------------------------------
    # Tool 10: check_late_blue_books
    # ------------------------------------------------------------------
    def check_late_blue_books(self, now: datetime | None = None) -> dict[str, Any]:
        """Check blue book records; if unreturned 2 hrs after exam ends (1.5h + 2h), email invigilator + CC coordinator."""
        current_dt = now or datetime.now(self.settings.tz)
        if current_dt.tzinfo is None:
            current_dt = current_dt.replace(tzinfo=self.settings.tz)

        records = self.db.list_blue_book_records()
        summary: dict[str, Any] = {"checked": 0, "marked_late": [], "errors": []}

        for rec in records:
            if rec["status"] != "Pending" or int(rec.get("late_alert_sent", 0)) == 1:
                continue
            summary["checked"] += 1

            late_dt = datetime.fromisoformat(rec["late_deadline"])
            if late_dt.tzinfo is None:
                late_dt = late_dt.replace(tzinfo=self.settings.tz)

            if current_dt < late_dt:
                continue

            invig_email = rec.get("invigilator_email")
            invig_name = rec.get("invigilator_name") or "Invigilator"
            cc_list = [e for e in [self.settings.coordinator_email, self.settings.exam_office_email] if e]

            recipient = invig_email or self.settings.coordinator_email
            if not recipient:
                summary["errors"].append(
                    f"Room {rec['room_number']} ({rec['exam_date']}) is Late, but neither invigilator nor coordinator email is configured."
                )
                continue

            if invig_email:
                cc_emails = cc_list
            else:
                cc_emails = [self.settings.exam_office_email] if self.settings.exam_office_email else []

            subject = (
                f"[LATE BLUE BOOK ALERT] Room {rec['room_number']} - "
                f"{rec['exam_date']} ({rec['start_time']} - {rec['end_time']})"
            )
            text_body = (
                f"Dear {invig_name},\n\n"
                f"Blue books for Room {rec['room_number']} on {rec['exam_date']} "
                f"({rec['start_time']} - {rec['end_time']}) have NOT been recorded as returned "
                f"within 2 hours after the exam ended.\n\n"
                f"- Blue books issued: {rec['blue_books_issued']}\n"
                f"- Current status: Late\n\n"
                "Please submit the blue books immediately to the Department CIA Coordinator / Exam Office.\n\n"
                "Regards,\nDSCE CSE (Cyber Security) Invigilation & Blue Book Agent"
            )
            try:
                self.send_gmail(
                    to_email=recipient,
                    subject=subject,
                    text_body=text_body,
                    cc_emails=cc_emails,
                )
                self.db.mark_blue_book_late(
                    int(rec["id"]), sent_at=current_dt.isoformat(timespec="seconds")
                )
                summary["marked_late"].append(
                    {
                        "session_id": rec["session_id"],
                        "room": rec["room_number"],
                        "exam_date": rec["exam_date"],
                        "emailed": recipient,
                        "cc": cc_emails,
                    }
                )
            except Exception as exc:
                summary["errors"].append(
                    f"Failed sending late alert for Room {rec['room_number']}: {exc}"
                )

        return summary

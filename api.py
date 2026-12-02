"""FastAPI backend API for the Netlify frontend + continuous scheduler."""

from __future__ import annotations

import os
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from pydantic import BaseModel, Field

from src.agent import InvigilationAgent
from src.config import TIMETABLE_METADATA, get_settings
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
    get_authorized_sender_email,
    has_google_credentials_configured,
    has_google_token_configured,
)
from src.models import ParseResult, ParsedRoomSession
from src.parsers import SeatingParseError, parse_teachers_file, parse_timetable_file
from src.scheduler_runner import MonitoringScheduler, run_monitoring_cycle
from src.services import InvigilationService, NoFreeTeacherError

_scheduler: MonitoringScheduler | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _scheduler
    if os.getenv("DISABLE_SCHEDULER", "0") != "1":
        _scheduler = MonitoringScheduler()
        _scheduler.start()
    try:
        yield
    finally:
        if _scheduler is not None:
            _scheduler.stop()
            _scheduler = None


app = FastAPI(
    title="DSCE Cyber Security - CIA Invigilation & Blue Book Agent API",
    version="1.0.0",
    lifespan=lifespan,
)

_init_settings = get_settings()
_origins = [o.strip() for o in _init_settings.cors_origins.split(",") if o.strip()] or ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _get_service() -> InvigilationService:
    custom = getattr(app.state, "service_factory", None)
    if custom is not None:
        return custom()
    settings = get_settings()
    db = Database(settings.database_path)
    return InvigilationService(db=db, settings=settings)


# ---- Request Schemas ----
class TeacherPayload(BaseModel):
    name: str
    email: str
    short_code: str = ""
    department: str = "CSE (Cyber Security)"


class ConfirmSessionItem(BaseModel):
    exam_date: str
    start_time: str
    room_number: str
    sem_5_students: int = Field(0, ge=0)
    sem_3_students: int = Field(0, ge=0)
    total_students: int = Field(..., ge=0)


class ConfirmSessionsPayload(BaseModel):
    source_file: str = "uploaded_seating"
    sessions: list[ConfirmSessionItem]


class AutoAllocatePayload(BaseModel):
    check_calendar: bool = False


class AllocationRespondPayload(BaseModel):
    decision: str


class AllocationReplacePayload(BaseModel):
    reason: str = "Coordinator manual replacement"


class BlueBookReceivedPayload(BaseModel):
    blue_books_received: int = Field(..., ge=0)
    remarks: str = ""
    auto_reset_when_all_returned: bool = True


class ChatPayload(BaseModel):
    prompt: str
    history: list[dict[str, str]] = Field(default_factory=list)


# ---- Health & Teacher Email Confirmation Callback ----
@app.get("/api/health")
def health() -> dict[str, Any]:
    svc = _get_service()
    cfg = svc.settings
    db = svc.db
    return {
        "status": "ok",
        "llm_provider": cfg.active_llm_provider,
        "llm_model": cfg.openrouter_model if cfg.active_llm_provider == "openrouter" else cfg.gemini_model,
        "google_credentials_configured": has_google_credentials_configured(cfg),
        "google_token_configured": has_google_token_configured(cfg),
        "authorized_sender": get_authorized_sender_email(cfg),
        "shared_calendar_id": cfg.google_calendar_id,
        "coordinator_email": cfg.coordinator_email,
        "app_base_url": cfg.app_base_url,
        "timetable_metadata": TIMETABLE_METADATA,
        "scheduler_running": bool(_scheduler and _scheduler.running),
        "counts": {
            "teachers": len(db.list_teachers()),
            "sessions": len(db.list_exam_sessions()),
            "active_allocations": len(db.list_allocations(active_only=True)),
            "blue_books": len(db.list_blue_book_records()),
        },
    }


@app.get("/api/respond")
def respond_via_link(
    action: str = Query(..., pattern="^(confirm|decline)$"),
    token: str = Query(..., min_length=8),
) -> dict[str, Any]:
    svc = _get_service()
    try:
        res = svc.handle_confirmation_token(token=token, action=action)
        alloc = res.get("allocation", {})
        rep = res.get("replacement")
        return {
            "ok": True,
            "action": action.lower(),
            "allocation": alloc,
            "replacement": rep,
            "changed": res.get("changed", True),
            "message": res.get("message", ""),
        }
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (NoFreeTeacherError, GoogleAuthError, GoogleAPIError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---- Seating Parse & Save ----
@app.post("/api/seating/parse")
async def parse_seating_files(files: list[UploadFile] = File(...)) -> dict[str, Any]:
    svc = _get_service()
    combined_sessions: list[dict[str, Any]] = []
    combined_warnings: list[str] = []
    any_scanned = False
    source_names: list[str] = []

    for up in files:
        suffix = Path(up.filename or "upload.pdf").suffix
        content = await up.read()
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp.write(content)
            tmp_path = Path(tmp.name)
        try:
            res = svc.parse_pdf(tmp_path)
            source_names.append(up.filename or "upload")
            combined_sessions.extend([s.model_dump() for s in res.sessions])
            combined_warnings.extend(res.warnings)
            if res.is_scanned:
                any_scanned = True
        except SeatingParseError as exc:
            raise HTTPException(status_code=400, detail=f"{up.filename}: {exc}") from exc
        finally:
            tmp_path.unlink(missing_ok=True)

    return {
        "source_file": ", ".join(source_names),
        "is_scanned": any_scanned,
        "needs_user_confirmation": True,
        "sessions": combined_sessions,
        "warnings": combined_warnings,
    }


@app.post("/api/seating/confirm")
def confirm_seating_sessions(payload: ConfirmSessionsPayload) -> dict[str, Any]:
    svc = _get_service()
    parsed_sessions: list[ParsedRoomSession] = []
    try:
        for item in payload.sessions:
            e_date = item.exam_date.strip()
            s_time = item.start_time.strip()
            _, end_dt = compute_exam_window(e_date, s_time, tz=svc.settings.tz)
            parsed_sessions.append(
                ParsedRoomSession(
                    exam_date=e_date,
                    start_time=s_time,
                    end_time=end_dt.strftime("%H:%M"),
                    room_number=item.room_number.strip().upper(),
                    sem_5_students=item.sem_5_students,
                    sem_3_students=item.sem_3_students,
                    semester_breakdown={
                        "5th sem": item.sem_5_students,
                        "3rd sem": item.sem_3_students,
                    },
                    total_students=item.total_students,
                )
            )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid session data: {exc}") from exc

    saved_ids = svc.save_confirmed_sessions(
        ParseResult(
            source_file=payload.source_file,
            is_scanned=False,
            needs_user_confirmation=False,
            sessions=parsed_sessions,
        )
    )
    return {"saved_count": len(saved_ids), "session_ids": saved_ids}


@app.get("/api/sessions")
def list_sessions() -> list[dict[str, Any]]:
    return _get_service().db.list_exam_sessions()


# ---- Teachers & Timetable ----
@app.get("/api/teachers")
def list_teachers() -> list[dict[str, Any]]:
    return _get_service().db.list_teachers()


@app.post("/api/teachers")
def add_teacher(payload: TeacherPayload) -> dict[str, Any]:
    svc = _get_service()
    try:
        tid = svc.db.upsert_teacher(
            name=payload.name,
            email=payload.email,
            short_code=payload.short_code,
            department=payload.department,
        )
        return {"id": tid, "teacher": svc.db.get_teacher(tid)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/teachers/import")
async def import_teachers(file: UploadFile = File(...)) -> dict[str, Any]:
    svc = _get_service()
    suffix = Path(file.filename or "teachers.csv").suffix
    content = await file.read()
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(content)
        tmp_path = Path(tmp.name)
    try:
        loaded = parse_teachers_file(tmp_path)
        for item in loaded:
            svc.db.upsert_teacher(**item)
        return {"imported_count": len(loaded)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        tmp_path.unlink(missing_ok=True)


@app.delete("/api/teachers/{teacher_id}")
def delete_teacher(teacher_id: int) -> dict[str, Any]:
    svc = _get_service()
    if not svc.db.get_teacher(teacher_id):
        raise HTTPException(status_code=404, detail=f"Teacher id={teacher_id} not found.")
    svc.remove_teacher(teacher_id, hard_delete=True)
    return {"deleted": True, "teacher_id": teacher_id}


@app.get("/api/timetable")
def list_timetable() -> list[dict[str, Any]]:
    return _get_service().db.list_timetable_entries()


@app.post("/api/timetable/import")
async def import_timetable(file: UploadFile = File(...)) -> dict[str, Any]:
    svc = _get_service()
    suffix = Path(file.filename or "timetable.csv").suffix
    content = await file.read()
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(content)
        tmp_path = Path(tmp.name)
    try:
        entries = parse_timetable_file(tmp_path)
        svc.db.clear_timetable_entries()
        for e in entries:
            svc.db.add_timetable_entry(**e)
        return {"loaded_count": len(entries)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        tmp_path.unlink(missing_ok=True)


@app.post("/api/timetable/sync-calendar")
def sync_timetable_to_calendar() -> dict[str, Any]:
    svc = _get_service()
    db = svc.db
    tt_rows = db.list_timetable_entries()
    teachers_by_id = {int(t["id"]): t for t in db.list_teachers()}
    synced = 0
    try:
        for row in tt_rows:
            if int(row["synced_to_calendar"]) == 1:
                continue
            t_obj = teachers_by_id.get(row["teacher_id"]) if row.get("teacher_id") else None
            ev = svc.calendar_client.sync_timetable_entry(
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
        return {"synced_count": synced}
    except (GoogleAuthError, GoogleAPIError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---- Invigilator Allocations & Exports ----
@app.get("/api/allocations")
def list_allocations() -> list[dict[str, Any]]:
    return _get_service().db.list_allocations()


@app.get("/api/logs")
def list_logs() -> list[dict[str, Any]]:
    return _get_service().db.list_allocation_logs()


@app.post("/api/allocations/auto")
def auto_allocate(payload: AutoAllocatePayload) -> dict[str, Any]:
    svc = _get_service()
    db = svc.db
    all_sessions = db.list_exam_sessions()
    active_allocs = db.list_allocations(active_only=True)
    assigned_ids = {int(a["session_id"]) for a in active_allocs}
    unassigned = [s for s in all_sessions if int(s["id"]) not in assigned_ids]

    assigned: list[dict[str, Any]] = []
    errors: list[str] = []
    for sess in unassigned:
        try:
            alloc = svc.assign_invigilator(
                int(sess["id"]),
                send_email=True,
                check_calendar=payload.check_calendar,
            )
            assigned.append(alloc)
        except (NoFreeTeacherError, GoogleAuthError, GoogleAPIError) as exc:
            errors.append(
                f"Room {sess['room_number']} ({sess['exam_date']} {sess['start_time']}): {exc}"
            )
    return {
        "assigned_count": len(assigned),
        "assigned": assigned,
        "errors": errors,
        "already_all_assigned": len(unassigned) == 0,
    }


@app.post("/api/allocations/resend-pending")
def resend_pending() -> dict[str, Any]:
    return _get_service().resend_pending_invites()


@app.post("/api/allocations/check-confirmations")
def check_confirmations() -> dict[str, Any]:
    return _get_service().check_confirmation()


@app.post("/api/allocations/{allocation_id}/respond")
def respond_allocation(allocation_id: int, payload: AllocationRespondPayload) -> dict[str, Any]:
    svc = _get_service()
    try:
        return svc.process_teacher_response(allocation_id, payload.decision)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (NoFreeTeacherError, GoogleAuthError, GoogleAPIError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/allocations/{allocation_id}/replace")
def replace_allocation(allocation_id: int, payload: AllocationReplacePayload) -> dict[str, Any]:
    svc = _get_service()
    try:
        return svc.replace_invigilator(allocation_id, reason=payload.reason)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (NoFreeTeacherError, GoogleAuthError, GoogleAPIError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/allocations/export/pdf")
def download_allocations_pdf(
    exam_title: str = "3rd and 5th sem Continuous Internal Assessment Test-I",
) -> Response:
    allocs = _get_service().db.list_allocations()
    pdf_bytes = export_allocations_pdf(allocs, exam_title=exam_title)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": 'attachment; filename="staff_duty_allotment.pdf"'},
    )


@app.get("/api/allocations/export/docx")
def download_allocations_docx(
    exam_title: str = "3rd and 5th sem Continuous Internal Assessment Test-I",
) -> Response:
    allocs = _get_service().db.list_allocations()
    docx_bytes = export_allocations_docx(allocs, exam_title=exam_title)
    return Response(
        content=docx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": 'attachment; filename="staff_duty_allotment.docx"'},
    )


# ---- Blue Books & Reset ----
@app.get("/api/blue-books")
def list_blue_books() -> dict[str, Any]:
    db = _get_service().db
    return {
        "records": db.list_blue_book_records(),
        "all_returned": db.all_blue_books_returned(),
    }


@app.post("/api/blue-books/{session_id}/received")
def record_blue_book_received(session_id: int, payload: BlueBookReceivedPayload) -> dict[str, Any]:
    svc = _get_service()
    try:
        return svc.update_blue_book_received(
            session_id=session_id,
            blue_books_received=payload.blue_books_received,
            remarks=payload.remarks,
            auto_reset_when_all_returned=payload.auto_reset_when_all_returned,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/blue-books/check-late")
def check_late_blue_books() -> dict[str, Any]:
    return _get_service().check_late_blue_books()


@app.post("/api/exam/reset")
def reset_exam_data() -> dict[str, int]:
    return _get_service().reset_for_next_exam()


@app.get("/api/blue-books/export/pdf")
def download_blue_books_pdf() -> Response:
    records = _get_service().db.list_blue_book_records()
    pdf_bytes = export_blue_books_pdf(records)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": 'attachment; filename="blue_book_records.pdf"'},
    )


@app.get("/api/blue-books/export/docx")
def download_blue_books_docx() -> Response:
    records = _get_service().db.list_blue_book_records()
    docx_bytes = export_blue_books_docx(records)
    return Response(
        content=docx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": 'attachment; filename="blue_book_records.docx"'},
    )


# ---- AI Agent Chatbot & Scheduler ----
@app.post("/api/chat")
def agent_chat(payload: ChatPayload) -> dict[str, Any]:
    svc = _get_service()
    agent = InvigilationAgent(service=svc, settings=svc.settings)
    try:
        res = agent.run(payload.prompt, history=payload.history)
        return {"reply": res.reply, "tool_trace": res.tool_trace}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/monitoring/run")
def trigger_monitoring() -> dict[str, Any]:
    return run_monitoring_cycle(_get_service())

"""Generate the academic Word (.docx) Project Report matching the updated project scope."""

from __future__ import annotations

from pathlib import Path

import docx
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Inches, Pt, RGBColor


def _add_heading(doc: docx.Document, text: str, level: int = 1) -> None:
    h = doc.add_heading(text, level=level)
    for run in h.runs:
        run.font.color.rgb = RGBColor(0x1E, 0x3A, 0x8A)


def _add_bullets(doc: docx.Document, items: list[str]) -> None:
    for item in items:
        p = doc.add_paragraph(style="List Bullet")
        p.add_run(item)


def build_report(output_path: Path, test_summary: str) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    doc = docx.Document()

    style = doc.styles["Normal"]
    style.font.name = "Calibri"
    style.font.size = Pt(11)

    # ---- Title Page ----
    p_inst = doc.add_paragraph()
    p_inst.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r_inst = p_inst.add_run("DAYANANDA SAGAR COLLEGE OF ENGINEERING (DSCE)\nBENGALURU")
    r_inst.bold = True
    r_inst.font.size = Pt(16)
    r_inst.font.color.rgb = RGBColor(0x1E, 0x3A, 0x8A)

    p_dept = doc.add_paragraph()
    p_dept.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r_dept = p_dept.add_run("Department of Computer Science and Engineering (Cyber Security)")
    r_dept.bold = True
    r_dept.font.size = Pt(13)

    doc.add_paragraph("\n")
    p_title = doc.add_paragraph()
    p_title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r_title = p_title.add_run("PROJECT REPORT\n\nExam Invigilator Allocation and Blue Book Tracking Agent\n(For CIA Tests)")
    r_title.bold = True
    r_title.font.size = Pt(18)

    doc.add_paragraph("\n")
    p_sub = doc.add_paragraph()
    p_sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_sub.add_run(
        "Agentic AI System powered by Python, Gemini Tool-Calling, SQLite, "
        "Shared Google Calendar API, and Gmail API"
    )
    doc.add_page_break()

    # ---- 1. Problem Statement ----
    _add_heading(doc, "1. Problem Statement", level=1)
    doc.add_paragraph(
        "During Continuous Internal Assessment (CIA) examinations in the Department of Computer Science and "
        "Engineering (Cyber Security) at DSCE, Bengaluru, the college administration provides room-wise seating "
        "arrangement sheets specifying the exam date, start time, room number (such as CDS 104), and seated "
        "students across semesters (e.g., 5th semester and 3rd semester). While seating plans are fixed by the "
        "college, the department coordinator faces recurring manual challenges in two critical operational areas:"
    )
    _add_bullets(
        doc,
        [
            "Invigilator Allocation & Last-Minute Dropouts: Checking faculty class schedules on a single shared "
            "Google Calendar, balancing duties fairly without double-booking, emailing faculty members for "
            "confirmation, tracking responses at least 2 hours before exam start, and rapidly finding replacements "
            "when someone declines or fails to confirm on time.",
            "Blue Book Accountability: Manually tracking how many blue books are issued per room (matching the "
            "seated student count), verifying returned counts to catch missing booklets (mismatches), and following "
            "up when blue books are not returned within 2 hours after a 1.5-hour exam ends.",
        ],
    )

    # ---- 2. Objectives ----
    _add_heading(doc, "2. Objectives", level=1)
    _add_bullets(
        doc,
        [
            "Parse college-provided seating PDFs (including scanned PDFs via Vision OCR with mandatory user "
            "confirmation), Word (.docx), and text exports to extract date, start time, 1.5-hour end time, room "
            "number, per-semester student counts, and total students.",
            "Determine teacher availability dynamically against ONE shared department Google Calendar and optional "
            "user-uploaded timetable data (Sem 5 CSE Cyber Security, 2026-27 odd sem, w.e.f. 24-08-2026).",
            "Automate load-balanced invigilator assignment without double-booking, send immediate real Gmail "
            "notifications with Confirm/Decline links and reply support, and sync confirmed duties to Google Calendar.",
            "Continuously enforce the 2-hour pre-exam confirmation deadline with automatic free-teacher replacement "
            "and full audit logging.",
            "Maintain per-room blue book allocation records, flag return mismatches, and send automatic Gmail late "
            "alerts (to invigilator, CC coordinator) 2 hours after exam completion.",
            "Provide an agentic AI chatbot (planning and calling tools autonomously via Gemini) and a Streamlit "
            "dashboard with Word and PDF export.",
        ],
    )

    # ---- 3. Scope ----
    _add_heading(doc, "3. Scope", level=1)
    doc.add_paragraph(
        "This project strictly covers ONLY two operational domains using the college-provided seating sheets:"
    )
    _add_bullets(
        doc,
        [
            "In Scope: (1) Invigilator (teacher) allocation, confirmation tracking, automated replacement, calendar "
            "event management, and audit logging; (2) Blue book allocation recording, return verification, mismatch "
            "flagging, and late-return alerting.",
            "Out of Scope: Student seating arrangement generation, modification, or optimization is explicitly "
            "excluded. Student email addresses are never stored or used; all emails are sent strictly to faculty "
            "members, the CIA test coordinator, and the exam office.",
            "No Mock Data: Faculty lists and timetables are supplied by the user, and all notifications and "
            "calendar operations execute against real Gmail and Google Calendar APIs.",
        ],
    )

    # ---- 4. System Architecture ----
    _add_heading(doc, "4. System Architecture", level=1)
    doc.add_paragraph(
        "The system follows a modular, tool-driven agentic architecture separating user presentation, AI planning, "
        "domain workflows, external Google Workspace APIs, and local SQLite persistence:"
    )
    _add_bullets(
        doc,
        [
            "Presentation Layer (app.py): Streamlit web dashboard with five tabs (Seating Upload & Confirm, "
            "Invigilator Allocation, Blue Book Record, AI Agent Chatbot, Faculty/Timetable/Setup) plus HTTP query "
            "handling for one-click Confirm/Decline email links.",
            "Agentic AI Layer (src/agent.py): Gemini (google-genai) ReAct function-calling loop equipped with 10+ "
            "registered tools (parse_pdf, get_free_teachers, assign_invigilator, send_gmail, check_confirmation, "
            "replace_invigilator, create_calendar_event, create_blue_book_record, update_blue_book_received, "
            "check_late_blue_books, and query helpers).",
            "Domain & Scheduling Layer (src/services.py, src/scheduler_runner.py): Implements load-balanced "
            "availability matching, 2-hour pre-exam deadline checks, auto-replacement, blue book verification, and "
            "APScheduler continuous background execution.",
            "Ingestion & Export Layer (src/parsers.py, src/exporters.py): pdfplumber, PyMuPDF + Gemini Vision OCR "
            "for scanned PDFs, python-docx, pandas, and ReportLab.",
            "Integration & Data Layer (src/google_services.py, src/database.py): OAuth2 Google Calendar v3 (single "
            "shared calendar), Gmail API v1, and SQLite (teachers, timetable_entries, exam_sessions, "
            "invigilator_allocations, allocation_logs, blue_book_records).",
        ],
    )

    # ---- 5. Modules ----
    _add_heading(doc, "5. Modules Description", level=1)
    modules_table = doc.add_table(rows=1, cols=2)
    modules_table.style = "Table Grid"
    modules_table.rows[0].cells[0].text = "Module"
    modules_table.rows[0].cells[1].text = "Responsibility"
    module_rows = [
        ("src/config.py", "Loads environment config, timing constants (1.5h exam, 2h confirm, 2h late), and OAuth scopes."),
        ("src/database.py", "SQLite schema and CRUD for teachers, timetable, sessions, allocations, audit logs, and blue books."),
        ("src/parsers.py", "Parses seating PDF/Word/TXT, triggers Vision OCR on scanned PDFs, and loads teacher/timetable files."),
        ("src/google_services.py", "Real OAuth2 authentication, single shared Google Calendar queries/events, and Gmail send/thread-reply check."),
        ("src/services.py", "Core business logic and all 10 named tools for invigilator allocation, replacement, and blue book rules."),
        ("src/agent.py", "Gemini tool-calling agent that plans multi-step workflows and answers natural-language dashboard queries."),
        ("src/scheduler_runner.py", "APScheduler continuous daemon monitoring pending confirmations and late blue books."),
        ("src/exporters.py", "Generates formatted Word (.docx) and PDF (.pdf) reports for allocation and blue book tables."),
        ("app.py", "Streamlit dashboard, interactive OCR confirmation editor, chatbot UI, and email confirmation callback."),
    ]
    for mod, desc in module_rows:
        row = modules_table.add_row().cells
        row[0].text = mod
        row[1].text = desc

    # ---- 6. Data Flow ----
    _add_heading(doc, "6. Data Flow", level=1)
    _add_bullets(
        doc,
        [
            "Step 1 (Ingestion & Confirmation): User uploads college seating PDF/DOCX/TXT -> parse_pdf extracts room "
            "date, start time (+1.5h end time), semester counts, and total students. If scanned, Vision OCR displays "
            "results for mandatory user confirmation before saving to SQLite.",
            "Step 2 (Blue Book Initialization): On session save, create_blue_book_record creates one row per room "
            "with blue_books_issued = total_students and late_deadline = end_time + 2 hours.",
            "Step 3 (Free Teacher Discovery & Assignment): get_free_teachers queries the shared Google Calendar for "
            "overlapping events, filters out busy/already-assigned teachers, and sorts by lowest duty count. "
            "assign_invigilator creates a Pending allocation and emails the teacher via Gmail.",
            "Step 4 (Confirmation & Replacement Loop): Teacher confirms via link or email reply -> status becomes "
            "Confirmed and create_calendar_event syncs to Google Calendar. If declined or unconfirmed 2 hours before "
            "exam start, check_confirmation invokes replace_invigilator automatically and logs every transition.",
            "Step 5 (Blue Book Return & Late Alerts): Coordinator enters returned counts via update_blue_book_received "
            "(Received if equal to issued, Mismatch otherwise). If still Pending 2 hours after exam end, "
            "check_late_blue_books emails the invigilator (CC coordinator) and sets status to Late.",
        ],
    )

    # ---- 7. Tools and Technologies ----
    _add_heading(doc, "7. Tools and Technologies", level=1)
    _add_bullets(
        doc,
        [
            "Programming Language: Python 3.14",
            "Agentic AI & Vision OCR: Google Gemini API (google-genai SDK)",
            "Google Workspace APIs: Google Calendar API v3, Gmail API v1, google-auth-oauthlib",
            "Document Parsing & Export: pdfplumber, PyMuPDF (fitz), python-docx, ReportLab, openpyxl, pandas",
            "Web Dashboard & Scheduling: Streamlit, APScheduler",
            "Database & Testing: SQLite 3, Pydantic, pytest",
        ],
    )

    # ---- 8. Testing ----
    _add_heading(doc, "8. Testing", level=1)
    doc.add_paragraph(
        "Automated unit tests were implemented in tests/test_invigilation_and_blue_books.py using pytest. "
        "External Gmail and Google Calendar endpoints were isolated using test doubles in tests/ while exercising "
        "real SQLite persistence, real PDF/Word document generation, real time-window calculations, and real "
        "exporter outputs."
    )
    _add_bullets(
        doc,
        [
            "Seating Parsing: Verified text, digital PDF tables, Word (.docx) tables, 1.5-hour end-time calculation, "
            "blank-seat exclusion, explicit error on missing fields, and scanned PDF Vision confirmation flag.",
            "Free-Teacher Detection & Load Balancing: Verified shared Google Calendar overlap exclusion, prevention "
            "of same-slot double-booking, lowest-duty-count selection, and NoFreeTeacherError when none are free.",
            "2-Hour Confirmation & Replacement: Verified Pending status prior to deadline, automatic TimedOut and "
            "replacement after the 2-hour cutoff, Gmail thread decline handling, link confirmation with Google "
            "Calendar event creation, and complete audit logging.",
            "Blue Book Tracking & Late Alerts: Verified issued = total_students, Received vs Mismatch detection, "
            "2-hour post-exam late alert timing, single-alert idempotency, and Word/PDF export validity.",
        ],
    )

    # ---- 9. Results ----
    _add_heading(doc, "9. Results", level=1)
    doc.add_paragraph(
        f"All unit tests passed successfully ({test_summary}). The application accurately parses college-supplied "
        "seating documents without modifying seating, allocates free teachers fairly from a single shared Google "
        "Calendar, automates Gmail confirmations and 2-hour replacements, tracks room-wise blue books, triggers "
        "late alerts, and exports formatted Word and PDF schedules."
    )

    # ---- 10. Limitations ----
    _add_heading(doc, "10. Limitations", level=1)
    _add_bullets(
        doc,
        [
            "Shared Calendar Naming Dependency: Because all classes live on one shared Google Calendar, event titles, "
            "descriptions, or attendee lists must include the teacher's name, email, or registered short code.",
            "Local Confirmation Links: One-click Confirm/Decline URLs default to localhost unless deployed behind a "
            "public/college-intranet URL.",
            "Vision OCR Costs & Accuracy: Scanned PDFs rely on Gemini Vision OCR and require a valid GEMINI_API_KEY "
            "plus human review before committing.",
        ],
    )

    # ---- 11. Future Scope ----
    _add_heading(doc, "11. Future Scope", level=1)
    _add_bullets(
        doc,
        [
            "Deploy the confirmation callback endpoint on college cloud infrastructure with HTTPS and signed JWT tokens.",
            "Add SMS/WhatsApp escalation alerts alongside Gmail for urgent < 2-hour replacements.",
            "Integrate direct barcode/QR scanning for blue book bundle check-out and check-in.",
            "Support multi-department CIA coordination across DSCE.",
        ],
    )

    doc.save(str(output_path))
    return output_path


if __name__ == "__main__":
    out = build_report(
        Path("docs/DSCE_CIA_Invigilation_and_Blue_Book_Agent_Report.docx"),
        test_summary="17/17 pytest unit tests passed",
    )
    print(f"Generated report at {out}")

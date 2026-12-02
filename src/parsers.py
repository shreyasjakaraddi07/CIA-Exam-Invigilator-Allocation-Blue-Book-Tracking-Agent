"""Parsers for college seating PDFs (digital + scanned Vision OCR), Word/text exports, teachers, and timetables."""

from __future__ import annotations

import csv
import io
import json
import re
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

import openpyxl
import pdfplumber

from src.config import Settings, get_settings
from src.database import compute_exam_window
from src.models import ParseResult, ParsedRoomSession


class SeatingParseError(ValueError):
    """Raised with a clear explanation when a seating file cannot be parsed reliably."""


_EMPTY_CELL_TOKENS = {
    "", "-", "--", "---", "na", "n/a", "nil", "none", "empty", "vacant", "blank", "x"
}

_DATE_PATTERNS = [
    r"(?:Date\s*[:\-]?\s*)(\d{4}[-/]\d{1,2}[-/]\d{1,2})",
    r"(?:Date\s*[:\-]?\s*)(\d{1,2}[-/]\d{1,2}[-/]\d{2,4})",
    r"(?:Date\s*[:\-]?\s*)(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{2,4})",
    r"\b(\d{4}-\d{2}-\d{2})\b",
    r"\b(\d{1,2}[-/]\d{1,2}[-/]\d{4})\b",
    r"\b(\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\s+\d{4})\b",
]

_TIME_PATTERNS = [
    r"(?:Time|Start\s*Time|Timing|Session)\s*[:\-]?\s*(\d{1,2}[:.]\d{2}\s*(?:AM|PM|am|pm)?)",
    r"\b(\d{1,2}[:.]\d{2}\s*(?:AM|PM|am|pm))\b",
    r"\b([01]?\d[:.][0-5]\d)\s*(?:-|to)\s*[0-2]?\d[:.][0-5]\d",
]

_ROOM_PATTERN = re.compile(
    r"(?:Room\s*(?:No\.?|Number)?\s*[:\-]\s*|Room\s+No\.?\s+)"
    r"([A-Za-z0-9][A-Za-z0-9 \t&/\-\.]{0,40}?)"
    r"(?=\s+(?:Date|Time|Start\s*Time|Timing|Session|CSCY|Sem(?:ester)?|\d+(?:st|nd|rd|th)\s*sem)\b|\s*\||\r?\n|$)",
    re.IGNORECASE,
)

# Matches DSCE-style USNs like 1DS23CY001 or generic seat entries like 1DS24CS045
_USN_PATTERN = re.compile(r"\b\d[A-Za-z]{2}\d{2}[A-Za-z]{2,4}\d{2,4}\b")


def normalize_date(raw_date: str) -> str:
    """Parse common date strings into YYYY-MM-DD."""
    cleaned = re.sub(r"\s+", " ", raw_date.strip()).replace(".", "-")
    formats = [
        "%Y-%m-%d", "%Y/%m/%d",
        "%d-%m-%Y", "%d/%m/%Y",
        "%d-%m-%y", "%d/%m/%y",
        "%d %b %Y", "%d %B %Y",
        "%d-%b-%Y", "%d-%B-%Y",
    ]
    for fmt in formats:
        try:
            return datetime.strptime(cleaned, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    raise SeatingParseError(f"Unrecognized exam date format: {raw_date!r}.")


def normalize_time(raw_time: str) -> str:
    """Parse 12-hour or 24-hour time strings into 24-hour HH:MM."""
    cleaned = re.sub(r"\s+", " ", raw_time.strip()).replace(".", ":").upper()
    for fmt in ("%I:%M %p", "%I:%M%p", "%H:%M"):
        try:
            return datetime.strptime(cleaned, fmt).strftime("%H:%M")
        except ValueError:
            continue
    raise SeatingParseError(f"Unrecognized exam start time format: {raw_time!r}.")


def _normalize_sem_label(header_text: str) -> str | None:
    """Classify a column/section header into a normalized semester label."""
    low = header_text.lower()
    if any(k in low for k in ("5th", "v sem", "sem 5", "sem-5", "sem5", "5 sem")):
        return "5th sem"
    if any(k in low for k in ("3rd", "iii sem", "sem 3", "sem-3", "sem3", "3 sem")):
        return "3rd sem"
    m = re.search(r"(\d+)(?:st|nd|rd|th)?\s*sem", low)
    if m:
        num = int(m.group(1))
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(num, "th")
        return f"{num}{suffix} sem"
    m2 = re.search(r"sem(?:ester)?\s*[-:]?\s*(\d+)", low)
    if m2:
        num = int(m2.group(1))
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(num, "th")
        return f"{num}{suffix} sem"
    return None


def _is_filled_seat_cell(cell_val: str) -> bool:
    """Return True if a table cell represents a seated student rather than blank/header/metadata."""
    val = re.sub(r"\s+", " ", (cell_val or "").strip())
    low = val.lower()
    if low in _EMPTY_CELL_TOKENS:
        return False
    if _normalize_sem_label(val) is not None and not _USN_PATTERN.search(val):
        return False
    if low in {"usn", "roll no", "seat", "seat no", "bench", "sl no", "sl.no", "s.no", "student", "name", "total"}:
        return False
    if re.fullmatch(r"\d{1,2}", val):
        # Likely a serial/bench number column, not a student USN/name
        return False
    return True


def _extract_date_and_time(text: str) -> tuple[str | None, str | None]:
    found_date: str | None = None
    for pat in _DATE_PATTERNS:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            try:
                found_date = normalize_date(m.group(1))
                break
            except SeatingParseError:
                continue

    found_time: str | None = None
    for pat in _TIME_PATTERNS:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            try:
                found_time = normalize_time(m.group(1))
                break
            except SeatingParseError:
                continue

    return found_date, found_time


def _split_into_room_blocks(text: str) -> list[tuple[str, str]]:
    """Split text into (room_number, block_text) chunks using Room headers."""
    matches = list(_ROOM_PATTERN.finditer(text))
    if not matches:
        return []
    blocks: list[tuple[str, str]] = []
    for idx, match in enumerate(matches):
        room_num = re.sub(r"\s+", " ", match.group(1).strip()).upper()
        start = match.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        # Include preceding header lines (date/time) up to 250 chars before first room if useful
        prefix_start = max(0, start - 250) if idx == 0 else start
        blocks.append((room_num, text[prefix_start:end]))
    return blocks


def _count_semesters_from_tables(tables: list[list[list[str | None]]]) -> dict[str, int]:
    """Count filled student seats per semester across structured tables."""
    counts: dict[str, int] = {}
    for table in tables:
        if not table or len(table) < 2:
            continue
        # Find header row containing semester names
        header_idx = None
        sem_cols: dict[int, str] = {}
        for r_idx, row in enumerate(table[:3]):
            candidate_cols: dict[int, str] = {}
            for c_idx, cell in enumerate(row):
                sem = _normalize_sem_label(str(cell or ""))
                if sem:
                    candidate_cols[c_idx] = sem
            if candidate_cols:
                header_idx = r_idx
                sem_cols = candidate_cols
                break
        if header_idx is None or not sem_cols:
            continue

        for row in table[header_idx + 1 :]:
            row_text = " ".join(str(c or "") for c in row).lower()
            if "total" in row_text and not _USN_PATTERN.search(row_text):
                continue
            for c_idx, sem_label in sem_cols.items():
                if c_idx < len(row):
                    cell_str = str(row[c_idx] or "")
                    if _is_filled_seat_cell(cell_str):
                        counts[sem_label] = counts.get(sem_label, 0) + 1
    return counts


def _count_semesters_from_text_block(block_text: str) -> dict[str, int]:
    """Fallback text-based semester count extraction from explicit summary lines or USN columns."""
    counts: dict[str, int] = {}

    # Pattern 1: Explicit summary counts like "5th sem: 24" or "CSCY 5th Sem - 24 students"
    summary_pat = re.compile(
        r"(?:CSCY\s*)?(\d+(?:st|nd|rd|th)?\s*sem(?:ester)?)\s*(?:students|count)?\s*[:=\-]\s*(\d+)\b",
        re.IGNORECASE,
    )
    for m in summary_pat.finditer(block_text):
        sem_label = _normalize_sem_label(m.group(1))
        if sem_label:
            counts[sem_label] = counts.get(sem_label, 0) + int(m.group(2))
    if counts:
        return counts

    # Pattern 2: Side-by-side columns or section-wise USNs under semester headings
    lines = [ln.strip() for ln in block_text.splitlines() if ln.strip()]
    # Check if a single header line lists two semesters side-by-side
    for idx, line in enumerate(lines):
        sems_in_line = [
            (m.start(), _normalize_sem_label(m.group(0)))
            for m in re.finditer(r"(?:\d+(?:st|nd|rd|th)\s*sem|sem\s*\d+)", line, re.IGNORECASE)
        ]
        sems_in_line = [(pos, lbl) for pos, lbl in sems_in_line if lbl]
        if len(sems_in_line) >= 2:
            # First pass: collect typical x-positions of each column from full rows
            col_x_samples: dict[int, list[int]] = {i: [] for i in range(len(sems_in_line))}
            data_rows: list[list[re.Match[str]]] = []
            for sub_line in lines[idx + 1 :]:
                if _ROOM_PATTERN.search(sub_line):
                    break
                if "total" in sub_line.lower() and not _USN_PATTERN.search(sub_line):
                    continue
                usns = list(_USN_PATTERN.finditer(sub_line))
                if usns:
                    data_rows.append(usns)
                    if len(usns) == len(sems_in_line):
                        for u_idx, um in enumerate(usns):
                            col_x_samples[u_idx].append(um.start())

            col_anchors = [
                (sum(col_x_samples[i]) / len(col_x_samples[i])) if col_x_samples[i] else float(sems_in_line[i][0])
                for i in range(len(sems_in_line))
            ]

            for usns in data_rows:
                if len(usns) == len(sems_in_line):
                    for u_idx in range(len(usns)):
                        lbl = sems_in_line[u_idx][1]
                        counts[lbl] = counts.get(lbl, 0) + 1
                else:
                    for um in usns:
                        best_col = min(range(len(sems_in_line)), key=lambda i: abs(col_anchors[i] - um.start()))
                        lbl = sems_in_line[best_col][1]
                        counts[lbl] = counts.get(lbl, 0) + 1
            if counts:
                return counts

    # Pattern 3: Sequential sections ("5th Sem" followed by USNs, then "3rd Sem" followed by USNs)
    current_sem: str | None = None
    for line in lines:
        lbl = _normalize_sem_label(line)
        if lbl and not _USN_PATTERN.search(line):
            current_sem = lbl
            continue
        if current_sem:
            usns = _USN_PATTERN.findall(line)
            if usns:
                counts[current_sem] = counts.get(current_sem, 0) + len(usns)
    return counts


def _build_session(
    exam_date: str,
    start_time: str,
    room_number: str,
    sem_counts: dict[str, int],
    explicit_total: int | None = None,
    notes: str = "",
) -> ParsedRoomSession:
    _, end_dt = compute_exam_window(exam_date, start_time)
    sem5 = sem_counts.get("5th sem", 0)
    sem3 = sem_counts.get("3rd sem", 0)
    computed_total = sum(sem_counts.values())
    total = explicit_total if (explicit_total is not None and explicit_total > 0 and computed_total == 0) else computed_total
    if total == 0:
        raise SeatingParseError(
            f"Room {room_number} on {exam_date} at {start_time} has 0 detected students. "
            "Verify the seating table format or confirm counts manually."
        )
    return ParsedRoomSession(
        exam_date=exam_date,
        start_time=start_time,
        end_time=end_dt.strftime("%H:%M"),
        room_number=room_number.strip().upper(),
        sem_5_students=sem5,
        sem_3_students=sem3,
        semester_breakdown=sem_counts,
        total_students=total,
        confidence_notes=notes,
    )


def parse_seating_text(
    text: str,
    source_file: str = "input.txt",
    tables: list[list[list[str | None]]] | None = None,
    default_date: str | None = None,
    default_time: str | None = None,
) -> ParseResult:
    """Parse digital seating text (and optional tables) into structured room-session records."""
    if not text or not text.strip():
        raise SeatingParseError(f"'{source_file}' contains no extractable text.")

    global_date, global_time = _extract_date_and_time(text)
    global_date = global_date or default_date
    global_time = global_time or default_time
    room_blocks = _split_into_room_blocks(text)
    if not room_blocks:
        raise SeatingParseError(
            f"Could not locate any Room No (e.g. 'Room No: CDS 104') in '{source_file}'."
        )

    sessions: list[ParsedRoomSession] = []
    warnings: list[str] = []

    for idx, (room_num, block) in enumerate(room_blocks):
        b_date, b_time = _extract_date_and_time(block)
        exam_date = b_date or global_date
        start_time = b_time or global_time
        if not exam_date:
            raise SeatingParseError(
                f"Missing exam date for room {room_num} in '{source_file}'."
            )
        if not start_time:
            raise SeatingParseError(
                f"Missing exam start time for room {room_num} in '{source_file}'."
            )

        sem_counts: dict[str, int] = {}
        if tables:
            if len(room_blocks) == 1:
                sem_counts = _count_semesters_from_tables(tables)
            elif len(tables) == len(room_blocks):
                sem_counts = _count_semesters_from_tables([tables[idx]])
        if not sem_counts:
            sem_counts = _count_semesters_from_text_block(block)

        total_match = re.search(r"Total\s*(?:Students)?\s*[:=\-]\s*(\d+)", block, re.IGNORECASE)
        explicit_total = int(total_match.group(1)) if total_match else None

        if explicit_total is not None and sem_counts and explicit_total != sum(sem_counts.values()):
            warnings.append(
                f"Room {room_num}: Explicit total ({explicit_total}) differs from counted seats "
                f"({sum(sem_counts.values())}). Please confirm."
            )

        sessions.append(
            _build_session(
                exam_date=exam_date,
                start_time=start_time,
                room_number=room_num,
                sem_counts=sem_counts,
                explicit_total=explicit_total,
            )
        )

    return ParseResult(
        source_file=source_file,
        is_scanned=False,
        needs_user_confirmation=bool(warnings),
        sessions=sessions,
        raw_excerpt=text[:1500],
        warnings=warnings,
    )


def _parse_scanned_pdf_with_vision(file_path: Path, settings: Settings | None = None) -> ParseResult:
    """Render scanned PDF pages to PNG and use OpenRouter or Gemini Vision OCR to extract room/seat counts."""
    import base64

    import requests

    cfg = settings or get_settings()
    provider = cfg.active_llm_provider
    if not provider:
        raise SeatingParseError(
            f"'{file_path.name}' appears to be a scanned image PDF (no extractable text), "
            "and neither OPENROUTER_API_KEY nor GEMINI_API_KEY is configured for Vision OCR. "
            "Set OPENROUTER_API_KEY or GEMINI_API_KEY in .env, or upload a digital PDF/Word/text export."
        )

    png_pages: list[bytes] = []
    try:
        import pymupdf

        doc = pymupdf.open(str(file_path))
        try:
            for page_num in range(len(doc)):
                pix = doc[page_num].get_pixmap(dpi=200)
                png_pages.append(pix.tobytes("png"))
        finally:
            doc.close()
    except ImportError:
        import pypdfium2

        pdf_doc = pypdfium2.PdfDocument(str(file_path))
        try:
            for page_num in range(len(pdf_doc)):
                pil_img = pdf_doc[page_num].render(scale=2.0).to_pil()
                buf = io.BytesIO()
                pil_img.save(buf, format="PNG")
                png_pages.append(buf.getvalue())
        finally:
            pdf_doc.close()

    prompt = (
        "You are reading a scanned college exam seating arrangement sheet for DSCE Bengaluru.\n"
        "Extract ONLY room-level counts per exam session (do NOT list student names or USNs).\n"
        "For EVERY room and session visible, return a JSON object with key `sessions` (list) and `warnings` (list of strings).\n"
        "Each item in `sessions` MUST have:\n"
        "- `exam_date`: string YYYY-MM-DD\n"
        "- `start_time`: string HH:MM in 24-hour format\n"
        "- `room_number`: string (e.g. 'CDS 104')\n"
        "- `sem_5_students`: integer count of filled seats/entries for 5th semester\n"
        "- `sem_3_students`: integer count of filled seats/entries for 3rd semester\n"
        "- `semester_breakdown`: object mapping each semester label (e.g. '5th sem', '3rd sem') to its filled seat count\n"
        "- `total_students`: integer total seated students in that room\n"
        "- `confidence_notes`: note any blurry or uncertain field; never guess silently.\n"
        "Return valid JSON only."
    )

    if provider == "openrouter":
        content_parts: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for png_bytes in png_pages:
            b64 = base64.b64encode(png_bytes).decode("ascii")
            content_parts.append(
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}
            )
        resp = requests.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {cfg.openrouter_api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": cfg.openrouter_model,
                "messages": [{"role": "user", "content": content_parts}],
                "response_format": {"type": "json_object"},
                "max_tokens": 1500,
                "temperature": 0.1,
            },
            timeout=90,
        )
        if resp.status_code >= 400:
            raise SeatingParseError(
                f"OpenRouter Vision OCR error ({resp.status_code}): {resp.text}"
            )
        raw_json_text = resp.json()["choices"][0]["message"]["content"]
    else:
        from google import genai
        from google.genai import types

        image_parts = [
            types.Part.from_bytes(data=png_bytes, mime_type="image/png")
            for png_bytes in png_pages
        ]
        client = genai.Client(api_key=cfg.gemini_api_key)
        response = client.models.generate_content(
            model=cfg.gemini_model,
            contents=[prompt, *image_parts],
            config=types.GenerateContentConfig(response_mime_type="application/json"),
        )
        raw_json_text = response.text

    try:
        data = json.loads(raw_json_text)
    except Exception as exc:
        raise SeatingParseError(
            f"Vision OCR returned invalid JSON for scanned PDF '{file_path.name}': {exc}"
        ) from exc

    raw_sessions = data.get("sessions", [])
    if not raw_sessions:
        raise SeatingParseError(
            f"Vision OCR could not detect any room seating sessions in '{file_path.name}'."
        )

    sessions: list[ParsedRoomSession] = []
    for item in raw_sessions:
        exam_date = normalize_date(str(item["exam_date"]))
        start_time = normalize_time(str(item["start_time"]))
        _, end_dt = compute_exam_window(exam_date, start_time)
        breakdown = {str(k): int(v) for k, v in (item.get("semester_breakdown") or {}).items()}
        sem5 = int(item.get("sem_5_students", breakdown.get("5th sem", 0)))
        sem3 = int(item.get("sem_3_students", breakdown.get("3rd sem", 0)))
        if not breakdown:
            if sem5:
                breakdown["5th sem"] = sem5
            if sem3:
                breakdown["3rd sem"] = sem3
        total = int(item.get("total_students", sum(breakdown.values())))
        sessions.append(
            ParsedRoomSession(
                exam_date=exam_date,
                start_time=start_time,
                end_time=end_dt.strftime("%H:%M"),
                room_number=str(item["room_number"]).strip().upper(),
                sem_5_students=sem5,
                sem_3_students=sem3,
                semester_breakdown=breakdown,
                total_students=total,
                confidence_notes=str(item.get("confidence_notes", "")),
            )
        )

    warnings = [str(w) for w in data.get("warnings", [])]
    warnings.insert(
        0,
        "Scanned PDF processed via Vision OCR. Please verify every date, time, room, and student count before confirming.",
    )
    return ParseResult(
        source_file=file_path.name,
        is_scanned=True,
        needs_user_confirmation=True,
        sessions=sessions,
        raw_excerpt="[Extracted from scanned PDF pages via Vision OCR]",
        warnings=warnings,
    )


def _read_docx_content(path: Path) -> tuple[list[str], list[list[list[str | None]]]]:
    """Extract paragraphs and tables from a .docx file using python-docx or stdlib XML fallback."""
    try:
        import docx

        doc = docx.Document(str(path))
        paragraphs = [p.text for p in doc.paragraphs if p.text.strip()]
        tables: list[list[list[str | None]]] = []
        for tbl in doc.tables:
            grid: list[list[str | None]] = []
            for row in tbl.rows:
                grid.append([c.text.strip() for c in row.cells])
            tables.append(grid)
        return paragraphs, tables
    except ImportError:
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        with zipfile.ZipFile(str(path), "r") as zf:
            xml_bytes = zf.read("word/document.xml")
        root = ET.fromstring(xml_bytes)
        body = root.find("w:body", ns)
        paragraphs: list[str] = []
        tables: list[list[list[str | None]]] = []
        if body is None:
            return paragraphs, tables

        for child in body:
            tag = child.tag.split("}")[-1]
            if tag == "p":
                txt = "".join(t.text or "" for t in child.findall(".//w:t", ns)).strip()
                if txt:
                    paragraphs.append(txt)
            elif tag == "tbl":
                grid = []
                for tr in child.findall("w:tr", ns):
                    row_cells: list[str | None] = []
                    for tc in tr.findall("w:tc", ns):
                        c_txt = " ".join(
                            "".join(t.text or "" for t in p.findall(".//w:t", ns)).strip()
                            for p in tc.findall("w:p", ns)
                        ).strip()
                        row_cells.append(c_txt)
                    grid.append(row_cells)
                tables.append(grid)
        return paragraphs, tables


def parse_seating_file(file_path: str | Path, settings: Settings | None = None) -> ParseResult:
    """Parse a college seating PDF, Word (.docx), or plain text file.

    Automatically detects scanned PDFs and routes them to Vision OCR with
    `needs_user_confirmation=True` so the user always confirms before continuing.
    """
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"Seating file not found: '{path}'")

    ext = path.suffix.lower()
    if ext in {".txt", ".csv", ".md"}:
        text = path.read_text(encoding="utf-8", errors="replace")
        return parse_seating_text(text, source_file=path.name)

    if ext == ".docx":
        paragraphs, tables = _read_docx_content(path)
        table_lines = [" | ".join(str(c or "") for c in row) for tbl in tables for row in tbl]
        full_text = "\n".join(paragraphs + table_lines)
        return parse_seating_text(full_text, source_file=path.name, tables=tables)

    if ext == ".pdf":
        page_texts: list[str] = []
        all_tables: list[list[list[str | None]]] = []
        page_results: list[ParsedRoomSession] = []
        warnings: list[str] = []

        with pdfplumber.open(str(path)) as pdf:
            for page in pdf.pages:
                txt = (page.extract_text() or "").strip()
                page_texts.append(txt)
                tables = page.extract_tables() or []
                all_tables.extend(tables)

        combined_text = "\n\n".join(t for t in page_texts if t)
        if len(re.sub(r"\s+", "", combined_text)) < 40:
            return _parse_scanned_pdf_with_vision(path, settings=settings)

        # Parse multi-page PDFs page-by-page so each page can use its own tables and rooms
        if len(page_texts) > 1:
            with pdfplumber.open(str(path)) as pdf:
                global_date, global_time = _extract_date_and_time(combined_text)
                per_page_ok = True
                for page in pdf.pages:
                    p_text = (page.extract_text() or "").strip()
                    if not p_text:
                        continue
                    p_tables = page.extract_tables() or []
                    if not _split_into_room_blocks(p_text):
                        per_page_ok = False
                        break
                    try:
                        p_res = parse_seating_text(
                            p_text,
                            source_file=path.name,
                            tables=p_tables,
                            default_date=global_date,
                            default_time=global_time,
                        )
                        page_results.extend(p_res.sessions)
                        warnings.extend(p_res.warnings)
                    except SeatingParseError:
                        per_page_ok = False
                        break
                if per_page_ok and page_results:
                    return ParseResult(
                        source_file=path.name,
                        is_scanned=False,
                        needs_user_confirmation=bool(warnings),
                        sessions=page_results,
                        raw_excerpt=combined_text[:1500],
                        warnings=warnings,
                    )

        return parse_seating_text(combined_text, source_file=path.name, tables=all_tables)

    raise SeatingParseError(
        f"Unsupported seating file format '{ext}'. Upload a PDF, Word (.docx), or text (.txt) file."
    )


def _load_tabular_rows(path: Path) -> tuple[list[str], list[dict[str, Any]]]:
    """Load rows from CSV, Excel (.xlsx/.xlsm), or JSON without requiring pandas."""
    ext = path.suffix.lower()
    if ext == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            if not reader.fieldnames:
                return [], []
            cols = [str(c).strip().lower().replace(" ", "_") for c in reader.fieldnames]
            rows = []
            for raw_row in reader:
                rows.append(
                    {
                        str(k).strip().lower().replace(" ", "_"): ("" if v is None else str(v).strip())
                        for k, v in raw_row.items()
                        if k is not None
                    }
                )
            return cols, rows

    if ext in {".xlsx", ".xlsm"}:
        wb = openpyxl.load_workbook(str(path), data_only=True)
        ws = wb.active
        all_rows = list(ws.iter_rows(values_only=True))
        if len(all_rows) < 2:
            return [], []
        cols = [str(c or "").strip().lower().replace(" ", "_") for c in all_rows[0]]
        rows = []
        for raw_row in all_rows[1:]:
            if all(v is None or str(v).strip() == "" for v in raw_row):
                continue
            row_dict = {
                cols[idx]: ("" if idx >= len(raw_row) or raw_row[idx] is None else str(raw_row[idx]).strip())
                for idx in range(len(cols))
            }
            rows.append(row_dict)
        return cols, rows

    if ext == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data = data.get("rows") or data.get("teachers") or data.get("timetable") or []
        if not isinstance(data, list) or not data:
            return [], []
        cols = sorted({str(k).strip().lower().replace(" ", "_") for item in data for k in item.keys()})
        rows = [
            {str(k).strip().lower().replace(" ", "_"): ("" if v is None else str(v).strip()) for k, v in item.items()}
            for item in data
        ]
        return cols, rows

    raise ValueError(f"Unsupported tabular format '{ext}'. Use CSV, XLSX, or JSON.")


def parse_teachers_file(file_path: str | Path) -> list[dict[str, str]]:
    """Load user-supplied teacher list (name, email, optional short_code) from CSV, Excel, or JSON."""
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"Teachers file not found: '{path}'")

    cols, rows = _load_tabular_rows(path)
    if not rows:
        raise ValueError("Uploaded teachers file is empty.")

    name_col = next((c for c in ("name", "teacher_name", "faculty_name", "faculty") if c in cols), None)
    email_col = next((c for c in ("email", "email_id", "mail") if c in cols), None)
    code_col = next((c for c in ("short_code", "initials", "code", "alias") if c in cols), None)
    dept_col = next((c for c in ("department", "dept") if c in cols), None)

    if not name_col or not email_col:
        raise ValueError(
            "Teachers file must contain 'name' and 'email' columns. "
            f"Found columns: {cols}"
        )

    teachers: list[dict[str, str]] = []
    for idx, row in enumerate(rows):
        name = str(row.get(name_col, "")).strip()
        email = str(row.get(email_col, "")).strip().lower()
        if not name or "@" not in email:
            raise ValueError(f"Row {idx + 1} in teachers file has invalid name or email: {name!r}, {email!r}")
        teachers.append(
            {
                "name": name,
                "email": email,
                "short_code": row.get(code_col, "").strip() if code_col else "",
                "department": row.get(dept_col, "").strip() or "CSE (Cyber Security)" if dept_col else "CSE (Cyber Security)",
            }
        )
    return teachers


def parse_timetable_file(file_path: str | Path) -> list[dict[str, str]]:
    """Load user-supplied timetable (e.g. Sem 5 CSE Cyber Security, 2026-27 odd sem, w.e.f. 24-08-2026)."""
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"Timetable file not found: '{path}'")

    ext = path.suffix.lower()
    if ext == ".docx":
        _, tables = _read_docx_content(path)
        table_rows = [[str(c or "") for c in row] for tbl in tables for row in tbl]
        if len(table_rows) < 2:
            raise ValueError("No timetable table found in Word document.")
        cols = [str(c).strip().lower().replace(" ", "_") for c in table_rows[0]]
        rows = [
            {cols[i]: (r[i] if i < len(r) else "") for i in range(len(cols))}
            for r in table_rows[1:]
        ]
    else:
        cols, rows = _load_tabular_rows(path)

    if not rows:
        raise ValueError("Uploaded timetable file is empty.")

    required = {
        "day": ("day", "day_of_week", "weekday"),
        "start": ("start_time", "start", "from"),
        "end": ("end_time", "end", "to"),
        "subject": ("subject", "activity", "course", "course_name"),
        "teacher": ("teacher", "teacher_name", "faculty", "faculty_name", "initials"),
    }

    col_map: dict[str, str] = {}
    for key, candidates in required.items():
        found = next((c for c in candidates if c in cols), None)
        if not found:
            raise ValueError(
                f"Timetable file is missing a column for '{key}' (expected one of {candidates}). "
                f"Found columns: {cols}"
            )
        col_map[key] = found

    entries: list[dict[str, str]] = []
    for row in rows:
        day_val = str(row.get(col_map["day"], "")).strip()
        if not day_val:
            continue
        entries.append(
            {
                "day_of_week": day_val,
                "start_time": normalize_time(str(row[col_map["start"]])),
                "end_time": normalize_time(str(row[col_map["end"]])),
                "subject": str(row[col_map["subject"]]).strip(),
                "teacher_name": str(row[col_map["teacher"]]).strip(),
                "room": str(row.get("room", "")).strip(),
                "semester": str(row.get("semester", "")).strip() or "5th Sem",
                "academic_term": str(row.get("academic_term", "")).strip() or "2026-27 Odd Sem",
                "effective_from": str(row.get("effective_from", "")).strip() or "2026-08-24",
            }
        )
    return entries

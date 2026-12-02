"""Export Invigilator Allocation (official DSCE Staff Duty Allotment format) and Blue Book Record tables to Word (.docx) and PDF (.pdf)."""

from __future__ import annotations

import html
import zipfile
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from src.config import DEPARTMENT_NAME, INSTITUTION_NAME

LOGO_PATH = Path(__file__).resolve().parent.parent / "assets" / "dsce_logo.png"


def _fmt_12h(hhmm: str) -> str:
    """Format 24h 'HH:MM' into college style like '9.30 am' or '2.00 pm'."""
    dt = datetime.strptime(hhmm.strip(), "%H:%M")
    hour = dt.hour % 12 or 12
    suffix = "am" if dt.hour < 12 else "pm"
    return f"{hour}.{dt.minute:02d} {suffix}"


def _format_date_ddmmyyyy(iso_date: str) -> str:
    try:
        return datetime.strptime(iso_date.strip(), "%Y-%m-%d").strftime("%d-%m-%Y")
    except ValueError:
        return iso_date


def _infer_month_year(allocations: list[dict[str, Any]]) -> str:
    dates = sorted({str(a.get("exam_date", "")).strip() for a in allocations if a.get("exam_date")})
    if not dates:
        return datetime.now().strftime("%B %Y")
    try:
        return datetime.strptime(dates[0], "%Y-%m-%d").strftime("%B %Y")
    except ValueError:
        return datetime.now().strftime("%B %Y")


def _session_column_labels(slots: list[tuple[str, str]]) -> list[str]:
    """Build clean session headers like 'Morning Session\\n(9.30 am to 11.00 am)'."""
    morning = [s for s in slots if s[0] < "13:00"]
    afternoon = [s for s in slots if s[0] >= "13:00"]
    m_roman = ["I", "II", "III", "IV"]
    labels: list[str] = []
    m_idx = 0
    a_idx = 0
    for start_t, end_t in slots:
        time_range = f"({_fmt_12h(start_t)} to {_fmt_12h(end_t)})"
        if start_t < "13:00":
            if len(morning) == 1:
                labels.append(f"Morning Session\n{time_range}")
            else:
                suffix = m_roman[m_idx] if m_idx < len(m_roman) else str(m_idx + 1)
                labels.append(f"Morning Session {suffix}\n{time_range}")
            m_idx += 1
        else:
            if len(afternoon) == 1:
                labels.append(f"Afternoon Session\n{time_range}")
            else:
                suffix = m_roman[a_idx] if a_idx < len(m_roman) else str(a_idx + 1)
                labels.append(f"Afternoon Session {suffix}\n{time_range}")
            a_idx += 1
    return labels


def _build_staff_duty_matrix(
    allocations: list[dict[str, Any]],
    include_pending_tag: bool = False,
) -> tuple[list[str], list[list[str]], list[tuple[int, int]]]:
    """Pivot allocations into DSCE Staff Duty Allotment rows grouped by Date and Room No.

    Preserves multiple invigilators if more than one is assigned to the same room and session.
    Returns (headers, rows, date_row_spans).
    """
    active = [a for a in allocations if a.get("status") in ("Confirmed", "Pending")]
    source = active if active else allocations

    slots = sorted(
        {
            (str(a.get("start_time", "")).strip(), str(a.get("end_time", "")).strip())
            for a in source
            if a.get("start_time") and a.get("end_time")
        }
    )
    if not slots:
        slots = [("09:30", "11:00"), ("14:00", "15:30")]

    headers = ["Date", "Room No.", *_session_column_labels(slots)]

    priority = {"Confirmed": 0, "Pending": 1}
    lookup: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    dates_rooms: dict[str, set[str]] = {}

    ordered = sorted(
        source,
        key=lambda a: (priority.get(a.get("status", ""), 9), int(a.get("id", 0) or 0)),
    )
    for a in ordered:
        d = str(a.get("exam_date", "")).strip()
        rm = str(a.get("room_number", "")).strip()
        st_t = str(a.get("start_time", "")).strip()
        en_t = str(a.get("end_time", "")).strip()
        if not (d and rm):
            continue
        dates_rooms.setdefault(d, set()).add(rm)
        key = (d, rm, st_t, en_t)
        bucket = lookup.setdefault(key, [])
        t_name = str(a.get("teacher_name", "")).strip()
        if not any(str(x.get("teacher_name", "")).strip() == t_name for x in bucket):
            bucket.append(a)

    rows: list[list[str]] = []
    date_spans: list[tuple[int, int]] = []
    for d in sorted(dates_rooms.keys()):
        rooms = sorted(dates_rooms[d])
        start_idx = len(rows)
        display_date = _format_date_ddmmyyyy(d)
        for r_i, rm in enumerate(rooms):
            row = [display_date if r_i == 0 else "", rm]
            for st_t, en_t in slots:
                recs = lookup.get((d, rm, st_t, en_t), [])
                if recs:
                    names: list[str] = []
                    for rec in recs:
                        name = str(rec.get("teacher_name", "")).strip()
                        if include_pending_tag and rec.get("status") == "Pending":
                            name = f"{name} (Pending)"
                        names.append(name)
                    row.append("\n".join(names))
                else:
                    row.append("-")
            rows.append(row)
        end_idx = len(rows) - 1
        if end_idx >= start_idx:
            date_spans.append((start_idx, end_idx))

    return headers, rows, date_spans


def export_allocations_pdf(
    allocations: list[dict[str, Any]],
    exam_title: str = "3rd and 5th sem Continuous Internal Assessment Test-I",
    month_year: str | None = None,
    include_pending_tag: bool = False,
) -> bytes:
    """Export Page 1 as the clean DSCE Staff Duty Allotment sheet and Page 2 as the detailed record."""
    headers, rows, date_spans = _build_staff_duty_matrix(
        allocations, include_pending_tag=include_pending_tag
    )
    subtitle_month = month_year or _infer_month_year(allocations)

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=48,
        rightMargin=48,
        topMargin=42,
        bottomMargin=42,
    )
    page_w = A4[0] - doc.leftMargin - doc.rightMargin  # ~499 pt

    styles = getSampleStyleSheet()
    college_style = ParagraphStyle(
        "CollegeTitle",
        parent=styles["Normal"],
        fontName="Times-Bold",
        fontSize=13.5,
        leading=16,
        alignment=TA_CENTER,
    )
    college_sub_style = ParagraphStyle(
        "CollegeSub",
        parent=styles["Normal"],
        fontName="Times-Bold",
        fontSize=8.5,
        leading=11,
        alignment=TA_CENTER,
    )
    exam_title_style = ParagraphStyle(
        "ExamTitle",
        parent=styles["Normal"],
        fontName="Times-Bold",
        fontSize=11,
        leading=14,
        alignment=TA_CENTER,
    )
    th_style = ParagraphStyle(
        "TblHeader",
        parent=styles["Normal"],
        fontName="Times-Bold",
        fontSize=9.5,
        leading=12,
        alignment=TA_CENTER,
    )
    date_cell_style = ParagraphStyle(
        "DateCell",
        parent=styles["Normal"],
        fontName="Times-Bold",
        fontSize=9.5,
        leading=12,
        alignment=TA_CENTER,
    )
    body_cell_style = ParagraphStyle(
        "BodyCell",
        parent=styles["Normal"],
        fontName="Times-Roman",
        fontSize=9.5,
        leading=12,
        alignment=TA_CENTER,
    )
    sign_left = ParagraphStyle(
        "SignLeft",
        parent=styles["Normal"],
        fontName="Times-Bold",
        fontSize=10.5,
        alignment=TA_LEFT,
    )
    sign_right = ParagraphStyle(
        "SignRight",
        parent=styles["Normal"],
        fontName="Times-Bold",
        fontSize=10.5,
        alignment=TA_RIGHT,
    )

    # Format ordinals like 3rd / 5th with superscripts to match official template
    formatted_title = html.escape(exam_title)
    formatted_title = (
        formatted_title.replace("3rd", "3<sup>rd</sup>")
        .replace("5th", "5<sup>th</sup>")
        .replace("1st", "1<sup>st</sup>")
        .replace("2nd", "2<sup>nd</sup>")
        .replace("4th", "4<sup>th</sup>")
        .replace("6th", "6<sup>th</sup>")
        .replace("7th", "7<sup>th</sup>")
        .replace("8th", "8<sup>th</sup>")
    )

    college_lines = [
        Paragraph("DAYANANDA SAGAR COLLEGE OF ENGINEERING", college_style),
        Paragraph("(An Autonomous Institute Affiliated to VTU, Belagavi)", college_sub_style),
        Paragraph("Shavige Malleshwara Hills, Kumaraswamy Layout, Bengaluru-560078", college_sub_style),
    ]
    if LOGO_PATH.exists():
        logo_img = Image(str(LOGO_PATH), width=52, height=52)
        header_tbl = Table(
            [[logo_img, college_lines, ""]],
            colWidths=[58, page_w - 116, 58],
        )
        header_tbl.setStyle(
            TableStyle(
                [
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("ALIGN", (0, 0), (0, 0), "LEFT"),
                    ("ALIGN", (1, 0), (1, 0), "CENTER"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 0),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                    ("TOPPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                ]
            )
        )
        header_block: list[Any] = [header_tbl]
    else:
        header_block = college_lines

    elements: list[Any] = [
        *header_block,
        Spacer(1, 14),
        Paragraph(formatted_title, exam_title_style),
        Paragraph(html.escape(subtitle_month), exam_title_style),
        Spacer(1, 12),
        Paragraph("<u>Staff Duty Allotment</u>", exam_title_style),
        Spacer(1, 8),
    ]

    num_sessions = max(1, len(headers) - 2)
    date_w = 78.0
    room_w = 78.0
    sess_w = (page_w - date_w - room_w) / num_sessions
    col_widths = [date_w, room_w, *([sess_w] * num_sessions)]

    table_data: list[list[Any]] = [
        [Paragraph(html.escape(h).replace("\n", "<br/>"), th_style) for h in headers]
    ]
    for r in rows:
        table_data.append(
            [
                Paragraph(html.escape(r[0]).replace("\n", "<br/>"), date_cell_style),
                *[Paragraph(html.escape(c).replace("\n", "<br/>"), body_cell_style) for c in r[1:]],
            ]
        )

    style_cmds: list[Any] = [
        ("GRID", (0, 0), (-1, -1), 0.8, colors.black),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("BACKGROUND", (0, 0), (-1, -1), colors.white),
    ]
    for start_r, end_r in date_spans:
        if end_r > start_r:
            # +1 offset for header row at index 0
            style_cmds.append(("SPAN", (0, start_r + 1), (0, end_r + 1)))

    tbl = Table(table_data, colWidths=col_widths, repeatRows=1)
    tbl.setStyle(TableStyle(style_cmds))
    elements.append(tbl)
    elements.append(Spacer(1, 36))

    sig_table = Table(
        [[Paragraph("Test Coordinator", sign_left), Paragraph("HOD", sign_right)]],
        colWidths=[page_w * 0.65, page_w * 0.35],
    )
    sig_table.setStyle(
        TableStyle(
            [
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 24),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    elements.append(sig_table)

    doc.build(elements)
    return buf.getvalue()


def _minimal_docx_bytes(paragraphs: list[str], headers: list[str], rows: list[list[str]]) -> bytes:
    """Pure-stdlib minimal valid .docx fallback when lxml/python-docx DLLs are blocked by OS policy."""
    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    p_xml = "".join(
        f'<w:p><w:r><w:t>{xml_escape(p)}</w:t></w:r></w:p>' for p in paragraphs
    )
    all_rows = [headers, *rows]
    tr_xml_list: list[str] = []
    for r in all_rows:
        tcs = "".join(
            f'<w:tc><w:p><w:r><w:t>{xml_escape(str(c))}</w:t></w:r></w:p></w:tc>'
            for c in r
        )
        tr_xml_list.append(f"<w:tr>{tcs}</w:tr>")
    tbl_xml = f"<w:tbl>{''.join(tr_xml_list)}</w:tbl>" if all_rows else ""
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{w_ns}"><w:body>{p_xml}{tbl_xml}<w:sectPr/></w:body></w:document>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/>'
        "</Relationships>"
    )
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("word/document.xml", doc_xml)
    return buf.getvalue()


def export_allocations_docx(
    allocations: list[dict[str, Any]],
    exam_title: str = "3rd and 5th sem Continuous Internal Assessment Test-I",
    month_year: str | None = None,
) -> bytes:
    """Export Staff Duty Allotment in the official DSCE Portrait Word (.docx) format."""
    headers, rows, date_spans = _build_staff_duty_matrix(allocations)
    subtitle_month = month_year or _infer_month_year(allocations)

    try:
        import docx
        from docx.enum.table import WD_ALIGN_VERTICAL, WD_TABLE_ALIGNMENT
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn
        from docx.shared import Inches, Pt
    except ImportError:
        return _minimal_docx_bytes(
            [
                "DAYANANDA SAGAR COLLEGE OF ENGINEERING",
                "(An Autonomous Institute Affiliated to VTU, Belagavi)",
                "Shavige Malleshwara Hills, Kumaraswamy Layout, Bengaluru-560078",
                exam_title,
                subtitle_month,
                "Staff Duty Allotment",
            ],
            headers,
            rows,
        )

    doc = docx.Document()
    section = doc.sections[0]
    section.left_margin = Inches(0.65)
    section.right_margin = Inches(0.65)
    section.top_margin = Inches(0.6)
    section.bottom_margin = Inches(0.6)

    def _add_centered(text: str, size: float, bold: bool = True, underline: bool = False) -> None:
        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_after = Pt(2)
        run = p.add_run(text)
        run.font.name = "Times New Roman"
        run.font.size = Pt(size)
        run.bold = bold
        run.underline = underline

    if LOGO_PATH.exists():
        hdr_tbl = doc.add_table(rows=1, cols=3)
        hdr_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        # Remove borders from header table
        tbl_pr = hdr_tbl._tbl.tblPr
        borders = OxmlElement("w:tblBorders")
        for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
            el = OxmlElement(f"w:{edge}")
            el.set(qn("w:val"), "none")
            borders.append(el)
        tbl_pr.append(borders)

        c0, c1, c2 = hdr_tbl.rows[0].cells
        c0.width = Inches(0.85)
        c1.width = Inches(5.5)
        c2.width = Inches(0.85)
        c0.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        c1.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        c0.paragraphs[0].add_run().add_picture(str(LOGO_PATH), width=Inches(0.72))

        p_title = c1.paragraphs[0]
        p_title.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p_title.paragraph_format.space_after = Pt(1)
        r1 = p_title.add_run("DAYANANDA SAGAR COLLEGE OF ENGINEERING")
        r1.font.name = "Times New Roman"
        r1.font.size = Pt(13.5)
        r1.bold = True

        for sub_line in (
            "(An Autonomous Institute Affiliated to VTU, Belagavi)",
            "Shavige Malleshwara Hills, Kumaraswamy Layout, Bengaluru-560078",
        ):
            p_sub = c1.add_paragraph()
            p_sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
            p_sub.paragraph_format.space_after = Pt(1)
            rs = p_sub.add_run(sub_line)
            rs.font.name = "Times New Roman"
            rs.font.size = Pt(8.5)
            rs.bold = True
    else:
        _add_centered("DAYANANDA SAGAR COLLEGE OF ENGINEERING", 14, bold=True)
        _add_centered("(An Autonomous Institute Affiliated to VTU, Belagavi)", 9, bold=True)
        _add_centered("Shavige Malleshwara Hills, Kumaraswamy Layout, Bengaluru-560078", 9, bold=True)
    doc.add_paragraph().paragraph_format.space_after = Pt(6)
    _add_centered(exam_title, 11, bold=True)
    _add_centered(subtitle_month, 11, bold=True)
    doc.add_paragraph().paragraph_format.space_after = Pt(4)
    _add_centered("Staff Duty Allotment", 11, bold=True, underline=True)

    table = doc.add_table(rows=1 + len(rows), cols=len(headers))
    table.style = "Table Grid"
    table.alignment = WD_TABLE_ALIGNMENT.CENTER

    for c_idx, h_text in enumerate(headers):
        cell = table.rows[0].cells[c_idx]
        cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        cell.text = h_text
        cell.paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER
        for run in cell.paragraphs[0].runs:
            run.font.name = "Times New Roman"
            run.bold = True
            run.font.size = Pt(10)

    for r_idx, row_vals in enumerate(rows, start=1):
        for c_idx, val in enumerate(row_vals):
            cell = table.rows[r_idx].cells[c_idx]
            cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
            cell.text = val
            cell.paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER
            for run in cell.paragraphs[0].runs:
                run.font.name = "Times New Roman"
                run.bold = c_idx == 0
                run.font.size = Pt(10)

    for start_r, end_r in date_spans:
        if end_r > start_r:
            top_cell = table.rows[start_r + 1].cells[0]
            bottom_cell = table.rows[end_r + 1].cells[0]
            date_text = top_cell.text
            top_cell.merge(bottom_cell)
            top_cell.text = date_text
            top_cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
            top_cell.paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER
            for run in top_cell.paragraphs[0].runs:
                run.font.name = "Times New Roman"
                run.bold = True
                run.font.size = Pt(10)

    doc.add_paragraph("\n")
    sig_tbl = doc.add_table(rows=1, cols=2)
    sig_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    c_left = sig_tbl.rows[0].cells[0]
    c_right = sig_tbl.rows[0].cells[1]
    c_left.text = "Test Coordinator"
    c_right.text = "HOD"
    c_right.paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.RIGHT
    for cell in (c_left, c_right):
        for run in cell.paragraphs[0].runs:
            run.font.name = "Times New Roman"
            run.bold = True
            run.font.size = Pt(10.5)

    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _blue_book_rows(records: list[dict[str, Any]]) -> tuple[list[str], list[list[str]]]:
    headers = [
        "Date",
        "Time",
        "Room",
        "5th Sem",
        "3rd Sem",
        "Total",
        "Issued",
        "Invigilator",
        "Received",
        "Status",
    ]
    rows: list[list[str]] = []
    for r in records:
        rows.append(
            [
                str(r.get("exam_date", "")),
                f"{r.get('start_time', '')} - {r.get('end_time', '')}",
                str(r.get("room_number", "")),
                str(r.get("sem_5_students", 0)),
                str(r.get("sem_3_students", 0)),
                str(r.get("total_students", 0)),
                str(r.get("blue_books_issued", 0)),
                str(r.get("invigilator_name") or "Unassigned"),
                "-" if r.get("blue_books_received") is None else str(r["blue_books_received"]),
                str(r.get("status", "")),
            ]
        )
    return headers, rows


def _build_word_table_bytes(title: str, headers: list[str], rows: list[list[str]]) -> bytes:
    try:
        import docx
        from docx.enum.section import WD_ORIENT
        from docx.enum.table import WD_TABLE_ALIGNMENT
        from docx.shared import Inches, Pt, RGBColor
    except ImportError:
        return _minimal_docx_bytes([INSTITUTION_NAME, DEPARTMENT_NAME, title], headers, rows)

    doc = docx.Document()
    section = doc.sections[0]
    section.orientation = WD_ORIENT.LANDSCAPE
    section.page_width, section.page_height = section.page_height, section.page_width
    section.left_margin = Inches(0.5)
    section.right_margin = Inches(0.5)

    h1 = doc.add_heading(INSTITUTION_NAME, level=1)
    h1.runs[0].font.color.rgb = RGBColor(0x1E, 0x3A, 0x8A)
    p_dept = doc.add_paragraph(DEPARTMENT_NAME)
    p_dept.runs[0].bold = True
    doc.add_heading(title, level=2)

    table = doc.add_table(rows=1 + len(rows), cols=len(headers))
    table.style = "Table Grid"
    table.alignment = WD_TABLE_ALIGNMENT.CENTER

    for c_idx, h_text in enumerate(headers):
        cell = table.rows[0].cells[c_idx]
        cell.text = h_text
        for run in cell.paragraphs[0].runs:
            run.bold = True
            run.font.size = Pt(9)

    for r_idx, row_vals in enumerate(rows, start=1):
        for c_idx, val in enumerate(row_vals):
            cell = table.rows[r_idx].cells[c_idx]
            cell.text = val
            for run in cell.paragraphs[0].runs:
                run.font.size = Pt(8.5)

    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _build_pdf_table_bytes(title: str, headers: list[str], rows: list[list[str]]) -> bytes:
    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=landscape(A4),
        leftMargin=24,
        rightMargin=24,
        topMargin=24,
        bottomMargin=24,
    )
    styles = getSampleStyleSheet()
    cell_style = ParagraphStyle("Cell", parent=styles["Normal"], fontSize=8, leading=10)
    header_style = ParagraphStyle(
        "HeaderCell", parent=styles["Normal"], fontSize=8.5, leading=10, textColor=colors.white
    )

    elements = [
        Paragraph(f"<b>{INSTITUTION_NAME}</b>", styles["Title"]),
        Paragraph(f"<b>{DEPARTMENT_NAME}</b>", styles["Normal"]),
        Spacer(1, 6),
        Paragraph(f"<b>{title}</b>", styles["Heading2"]),
        Spacer(1, 10),
    ]

    data = [[Paragraph(f"<b>{h}</b>", header_style) for h in headers]]
    for row in rows:
        data.append([Paragraph(val, cell_style) for val in row])

    table = Table(data, repeatRows=1)
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e3a8a")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f1f5f9")]),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    elements.append(table)
    doc.build(elements)
    return buf.getvalue()


def export_blue_books_docx(records: list[dict[str, Any]]) -> bytes:
    headers, rows = _blue_book_rows(records)
    return _build_word_table_bytes("CIA Blue Book Allocation & Return Record", headers, rows)


def export_blue_books_pdf(records: list[dict[str, Any]]) -> bytes:
    headers, rows = _blue_book_rows(records)
    return _build_pdf_table_bytes("CIA Blue Book Allocation & Return Record", headers, rows)

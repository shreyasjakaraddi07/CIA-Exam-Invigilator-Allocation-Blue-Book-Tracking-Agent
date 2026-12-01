"""Pydantic models for parsed seating data, allocations, blue books, and agent tool results."""

from __future__ import annotations

from pydantic import BaseModel, Field


class ParsedRoomSession(BaseModel):
    """Structured room-session record extracted from a college seating PDF/Word/text file.

    Note: Seating arrangement details per student seat are NEVER stored or modified;
    only room, date, time, per-semester student counts, and total students are extracted.
    """

    exam_date: str = Field(..., description="Exam date in YYYY-MM-DD format")
    start_time: str = Field(..., description="Exam start time in HH:MM (24-hour) format")
    end_time: str = Field(..., description="Exam end time in HH:MM (start + 1.5 hours)")
    room_number: str = Field(..., description="Room / classroom number, e.g. CDS 104")
    sem_5_students: int = Field(0, ge=0)
    sem_3_students: int = Field(0, ge=0)
    semester_breakdown: dict[str, int] = Field(default_factory=dict)
    total_students: int = Field(..., ge=0)
    confidence_notes: str = ""


class ParseResult(BaseModel):
    """Outcome of parsing a seating file (digital PDF, scanned PDF via Vision/OCR, Word, or text)."""

    source_file: str
    is_scanned: bool = False
    needs_user_confirmation: bool = True
    sessions: list[ParsedRoomSession] = Field(default_factory=list)
    raw_excerpt: str = ""
    warnings: list[str] = Field(default_factory=list)

"""Application configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

EXAM_DURATION_MINUTES = 90          # 1.5 hours
CONFIRMATION_LEAD_MINUTES = 120     # 2 hours before exam start
LATE_RETURN_WAIT_MINUTES = 120      # 2 hours after exam ends

GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
]

DEPARTMENT_NAME = "Department of Computer Science and Engineering (Cyber Security)"
INSTITUTION_NAME = "Dayananda Sagar College of Engineering (DSCE), Bengaluru"
TIMETABLE_METADATA = "Sem 5 CSE Cyber Security, 2026-27 Odd Sem, w.e.f. 24-08-2026"


@dataclass
class Settings:
    """Runtime settings for database, Google APIs, Gemini LLM, and contacts."""

    database_path: Path = field(
        default_factory=lambda: Path(os.getenv("DATABASE_PATH", "data/invigilation.db"))
    )
    gemini_api_key: str = field(default_factory=lambda: os.getenv("GEMINI_API_KEY", "").strip())
    gemini_model: str = field(
        default_factory=lambda: os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
    )
    openrouter_api_key: str = field(
        default_factory=lambda: os.getenv("OPENROUTER_API_KEY", "").strip()
    )
    openrouter_model: str = field(
        default_factory=lambda: os.getenv("OPENROUTER_MODEL", "openrouter/free").strip()
    )
    llm_provider: str = field(
        default_factory=lambda: os.getenv("LLM_PROVIDER", "auto").strip().lower()
    )
    google_credentials_path: Path = field(
        default_factory=lambda: Path(os.getenv("GOOGLE_CREDENTIALS_PATH", "credentials.json"))
    )
    google_token_path: Path = field(
        default_factory=lambda: Path(os.getenv("GOOGLE_TOKEN_PATH", "token.json"))
    )
    google_credentials_json: str = field(
        default_factory=lambda: os.getenv("GOOGLE_CREDENTIALS_JSON", "").strip()
    )
    google_token_json: str = field(
        default_factory=lambda: os.getenv("GOOGLE_TOKEN_JSON", "").strip()
    )
    google_calendar_id: str = field(
        default_factory=lambda: os.getenv("GOOGLE_CALENDAR_ID", "primary").strip()
    )
    timezone_name: str = field(default_factory=lambda: os.getenv("TIMEZONE", "Asia/Kolkata").strip())
    coordinator_email: str = field(
        default_factory=lambda: os.getenv("COORDINATOR_EMAIL", "").strip()
    )
    exam_office_email: str = field(
        default_factory=lambda: os.getenv("EXAM_OFFICE_EMAIL", "").strip()
    )
    app_base_url: str = field(
        default_factory=lambda: os.getenv("APP_BASE_URL", "http://localhost:8501").rstrip("/")
    )
    cors_origins: str = field(
        default_factory=lambda: os.getenv("CORS_ORIGINS", "*").strip()
    )
    scheduler_interval_seconds: int = field(
        default_factory=lambda: int(os.getenv("SCHEDULER_INTERVAL_SECONDS", "60"))
    )

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone_name)

    @property
    def active_llm_provider(self) -> str:
        if self.llm_provider in {"openrouter", "gemini"}:
            return self.llm_provider
        if self.openrouter_api_key:
            return "openrouter"
        if self.gemini_api_key:
            return "gemini"
        return ""


def get_settings() -> Settings:
    """Return a fresh Settings instance reflecting current environment variables."""
    load_dotenv(override=True)
    return Settings()

"""Real Google Calendar (single shared calendar) and Gmail API integrations."""

from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from src.config import GOOGLE_SCOPES, Settings, get_settings


class GoogleAuthError(RuntimeError):
    """Raised when Google OAuth2 credentials or token are missing or invalid."""


class GoogleAPIError(RuntimeError):
    """Raised when a Google Calendar or Gmail API call fails."""


def get_google_credentials(settings: Settings | None = None) -> Credentials:
    """Load valid Google OAuth2 credentials from token.json or GOOGLE_TOKEN_JSON env var."""
    cfg = settings or get_settings()
    token_path = Path(cfg.google_token_path)
    creds_path = Path(cfg.google_credentials_path)

    creds: Credentials | None = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), GOOGLE_SCOPES)
    elif cfg.google_token_json:
        try:
            token_info = json.loads(cfg.google_token_json)
            creds = Credentials.from_authorized_user_info(token_info, GOOGLE_SCOPES)
        except Exception as exc:
            raise GoogleAuthError(f"Invalid GOOGLE_TOKEN_JSON environment value: {exc}") from exc

    if creds and creds.valid:
        return creds

    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            if token_path.exists() or not cfg.google_token_json:
                try:
                    token_path.write_text(creds.to_json(), encoding="utf-8")
                except OSError:
                    pass
            return creds
        except Exception as exc:
            raise GoogleAuthError(
                f"Failed to refresh Google OAuth token ({token_path}): {exc}. "
                "Please re-authenticate using the Setup page or `python -m src.google_services`."
            ) from exc

    if not creds_path.exists() and not cfg.google_credentials_json:
        raise GoogleAuthError(
            f"Google OAuth credentials file not found at '{creds_path}' (and GOOGLE_CREDENTIALS_JSON not set). "
            "Download your OAuth 2.0 Desktop Client JSON from Google Cloud Console, "
            "save it as 'credentials.json', and authorize Gmail + Calendar."
        )

    raise GoogleAuthError(
        f"Google OAuth token not found at '{token_path}' (and GOOGLE_TOKEN_JSON not set). "
        "Run OAuth authorization first via the Dashboard Setup tab or "
        "`python -m src.google_services`."
    )


def has_google_credentials_configured(settings: Settings | None = None) -> bool:
    cfg = settings or get_settings()
    return Path(cfg.google_credentials_path).exists() or bool(cfg.google_credentials_json)


def has_google_token_configured(settings: Settings | None = None) -> bool:
    cfg = settings or get_settings()
    return Path(cfg.google_token_path).exists() or bool(cfg.google_token_json)


def run_oauth_flow(
    settings: Settings | None = None,
    port: int = 0,
    select_account: bool = True,
) -> Credentials:
    """Run interactive browser OAuth2 consent flow and persist token.json."""
    cfg = settings or get_settings()
    creds_path = Path(cfg.google_credentials_path)
    token_path = Path(cfg.google_token_path)
    if creds_path.exists():
        flow = InstalledAppFlow.from_client_secrets_file(str(creds_path), GOOGLE_SCOPES)
    elif cfg.google_credentials_json:
        client_config = json.loads(cfg.google_credentials_json)
        flow = InstalledAppFlow.from_client_config(client_config, GOOGLE_SCOPES)
    else:
        raise GoogleAuthError(
            f"Cannot start OAuth flow: '{creds_path}' does not exist and GOOGLE_CREDENTIALS_JSON is not set."
        )
    auth_kwargs: dict[str, Any] = {"access_type": "offline"}
    if select_account:
        auth_kwargs["prompt"] = "select_account consent"
    creds = flow.run_local_server(port=port, **auth_kwargs)
    token_path.write_text(creds.to_json(), encoding="utf-8")
    return creds


def clear_google_token(settings: Settings | None = None) -> None:
    """Delete the saved OAuth token.json so a different Google sender account can be authorized."""
    cfg = settings or get_settings()
    token_path = Path(cfg.google_token_path)
    if token_path.exists():
        token_path.unlink()


def get_authorized_sender_email(settings: Settings | None = None) -> str | None:
    """Return the currently authorized Gmail sender address, or None if not authorized."""
    cfg = settings or get_settings()
    if not has_google_token_configured(cfg):
        return None
    try:
        creds = get_google_credentials(cfg)
        gmail = build("gmail", "v1", credentials=creds, cache_discovery=False)
        profile = gmail.users().getProfile(userId="me").execute()
        return str(profile.get("emailAddress", "")).strip() or None
    except Exception:
        return None


class GoogleCalendarClient:
    """Wrapper over Google Calendar API v3 targeting ONE shared department calendar."""

    def __init__(self, settings: Settings | None = None, service: Any = None):
        self.settings = settings or get_settings()
        self._service = service

    @property
    def service(self) -> Any:
        if self._service is None:
            creds = get_google_credentials(self.settings)
            self._service = build("calendar", "v3", credentials=creds, cache_discovery=False)
        return self._service

    def list_events_in_window(
        self,
        start_dt: datetime,
        end_dt: datetime,
        calendar_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch all events on the shared calendar overlapping [start_dt, end_dt]."""
        cal_id = calendar_id or self.settings.google_calendar_id
        events: list[dict[str, Any]] = []
        page_token: str | None = None
        try:
            while True:
                resp = (
                    self.service.events()
                    .list(
                        calendarId=cal_id,
                        timeMin=start_dt.isoformat(),
                        timeMax=end_dt.isoformat(),
                        singleEvents=True,
                        orderBy="startTime",
                        pageToken=page_token,
                    )
                    .execute()
                )
                events.extend(resp.get("items", []))
                page_token = resp.get("nextPageToken")
                if not page_token:
                    break
            return events
        except HttpError as exc:
            raise GoogleAPIError(
                f"Google Calendar API error while reading '{cal_id}': {exc}"
            ) from exc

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
        """Create or update a confirmed CIA invigilation duty event on the shared calendar."""
        cal_id = calendar_id or self.settings.google_calendar_id
        tz = self.settings.tz
        start_dt = datetime.strptime(f"{exam_date} {start_time}", "%Y-%m-%d %H:%M").replace(tzinfo=tz)
        end_dt = datetime.strptime(f"{exam_date} {end_time}", "%Y-%m-%d %H:%M").replace(tzinfo=tz)

        body = {
            "summary": f"CIA Invigilation Duty - {room_number} ({teacher_name})",
            "location": f"Room {room_number}, DSCE Bengaluru",
            "description": (
                f"Department of CSE (Cyber Security) - CIA Invigilation Duty\n"
                f"Room: {room_number}\n"
                f"Invigilator: {teacher_name} ({teacher_email})\n"
                f"Date: {exam_date} ({start_dt.strftime('%A')})\n"
                f"Time: {start_time} - {end_time}"
            ),
            "start": {"dateTime": start_dt.isoformat(), "timeZone": self.settings.timezone_name},
            "end": {"dateTime": end_dt.isoformat(), "timeZone": self.settings.timezone_name},
            "attendees": [{"email": teacher_email, "displayName": teacher_name}],
        }

        try:
            if existing_event_id:
                return (
                    self.service.events()
                    .update(calendarId=cal_id, eventId=existing_event_id, body=body, sendUpdates="all")
                    .execute()
                )
            return (
                self.service.events()
                .insert(calendarId=cal_id, body=body, sendUpdates="all")
                .execute()
            )
        except HttpError as exc:
            raise GoogleAPIError(
                f"Google Calendar API error creating/updating duty event: {exc}"
            ) from exc

    def delete_event(self, event_id: str, calendar_id: str | None = None) -> None:
        if not event_id:
            return
        cal_id = calendar_id or self.settings.google_calendar_id
        try:
            self.service.events().delete(calendarId=cal_id, eventId=event_id).execute()
        except HttpError as exc:
            if getattr(exc, "resp", None) and getattr(exc.resp, "status", None) == 404:
                return
            raise GoogleAPIError(f"Google Calendar API error deleting event {event_id}: {exc}") from exc

    def sync_timetable_entry(
        self,
        day_of_week: str,
        start_time: str,
        end_time: str,
        subject: str,
        teacher_name: str,
        teacher_email: str = "",
        room: str = "",
        effective_from: str = "2026-08-24",
        semester: str = "5th Sem",
        academic_term: str = "2026-27 Odd Sem",
        calendar_id: str | None = None,
    ) -> dict[str, Any]:
        """Publish a weekly recurring class event onto the shared Google Calendar."""
        cal_id = calendar_id or self.settings.google_calendar_id
        tz = self.settings.tz
        day_map = {
            "monday": 0, "mon": 0,
            "tuesday": 1, "tue": 1,
            "wednesday": 2, "wed": 2,
            "thursday": 3, "thu": 3,
            "friday": 4, "fri": 4,
            "saturday": 5, "sat": 5,
            "sunday": 6, "sun": 6,
        }
        rrule_day_map = {0: "MO", 1: "TU", 2: "WE", 3: "TH", 4: "FR", 5: "SA", 6: "SU"}
        target_wd = day_map.get(day_of_week.strip().lower())
        if target_wd is None:
            raise ValueError(f"Unsupported day_of_week: {day_of_week!r}")

        base_date = datetime.strptime(effective_from, "%Y-%m-%d").date()
        delta_days = (target_wd - base_date.weekday()) % 7
        first_date = base_date + timedelta(days=delta_days)

        start_dt = datetime.strptime(f"{first_date.isoformat()} {start_time}", "%Y-%m-%d %H:%M").replace(tzinfo=tz)
        end_dt = datetime.strptime(f"{first_date.isoformat()} {end_time}", "%Y-%m-%d %H:%M").replace(tzinfo=tz)

        body: dict[str, Any] = {
            "summary": f"[{semester}] {subject} - {teacher_name}",
            "location": room or "DSCE CSE (Cyber Security)",
            "description": (
                f"{academic_term} | w.e.f. {effective_from}\n"
                f"Subject: {subject}\n"
                f"Faculty: {teacher_name}"
            ),
            "start": {"dateTime": start_dt.isoformat(), "timeZone": self.settings.timezone_name},
            "end": {"dateTime": end_dt.isoformat(), "timeZone": self.settings.timezone_name},
            "recurrence": [f"RRULE:FREQ=WEEKLY;BYDAY={rrule_day_map[target_wd]};COUNT=18"],
        }
        if teacher_email:
            body["attendees"] = [{"email": teacher_email, "displayName": teacher_name}]

        try:
            return self.service.events().insert(calendarId=cal_id, body=body).execute()
        except HttpError as exc:
            raise GoogleAPIError(f"Google Calendar API error syncing timetable entry: {exc}") from exc


class GmailClient:
    """Wrapper over real Gmail API v1 for sending duty/alert emails and reading confirmations."""

    def __init__(self, settings: Settings | None = None, service: Any = None):
        self.settings = settings or get_settings()
        self._service = service

    @property
    def service(self) -> Any:
        if self._service is None:
            creds = get_google_credentials(self.settings)
            self._service = build("gmail", "v1", credentials=creds, cache_discovery=False)
        return self._service

    def send_email(
        self,
        to_email: str,
        subject: str,
        text_body: str,
        html_body: str | None = None,
        cc_emails: list[str] | None = None,
        thread_id: str | None = None,
    ) -> dict[str, str]:
        """Send an email via Gmail API. Never sends to students; caller passes teacher/coordinator/office."""
        msg = MIMEMultipart("alternative")
        msg["To"] = to_email
        msg["Subject"] = subject
        if cc_emails:
            valid_cc = [e.strip() for e in cc_emails if e and e.strip()]
            if valid_cc:
                msg["Cc"] = ", ".join(valid_cc)

        msg.attach(MIMEText(text_body, "plain", "utf-8"))
        if html_body:
            msg.attach(MIMEText(html_body, "html", "utf-8"))

        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("utf-8")
        payload: dict[str, Any] = {"raw": raw}
        if thread_id:
            payload["threadId"] = thread_id

        try:
            sent = self.service.users().messages().send(userId="me", body=payload).execute()
            return {
                "message_id": str(sent.get("id", "")),
                "thread_id": str(sent.get("threadId", "")),
            }
        except HttpError as exc:
            raise GoogleAPIError(f"Gmail API error sending email to {to_email}: {exc}") from exc

    def check_thread_reply(
        self,
        thread_id: str,
        teacher_email: str,
        sent_message_id: str = "",
    ) -> str | None:
        """Inspect a Gmail thread for a teacher's CONFIRM or DECLINE reply.

        Returns 'Confirmed', 'Declined', or None if no decisive reply exists yet.
        """
        if not thread_id:
            return None
        try:
            thread = (
                self.service.users()
                .threads()
                .get(userId="me", id=thread_id, format="full")
                .execute()
            )
        except HttpError as exc:
            raise GoogleAPIError(f"Gmail API error reading thread {thread_id}: {exc}") from exc

        teacher_email_lower = teacher_email.strip().lower()
        for message in thread.get("messages", []):
            if sent_message_id and message.get("id") == sent_message_id:
                continue
            headers = {
                h["name"].lower(): h["value"]
                for h in message.get("payload", {}).get("headers", [])
            }
            sender = headers.get("from", "").lower()
            if teacher_email_lower not in sender:
                continue

            body_text = _extract_plain_text(message.get("payload", {}))
            cleaned = _strip_quoted_reply(body_text).strip().upper()
            if not cleaned:
                continue

            if re.search(r"\b(DECLINE|DECLINED|REJECT|UNAVAILABLE|CANNOT|NO)\b", cleaned):
                return "Declined"
            if re.search(r"\b(CONFIRM|CONFIRMED|ACCEPT|ACCEPTED|YES|OKAY|OK)\b", cleaned):
                return "Confirmed"
        return None


def _extract_plain_text(payload: dict[str, Any]) -> str:
    """Recursively extract text/plain parts from a Gmail message payload."""
    mime_type = payload.get("mimeType", "")
    body_data = payload.get("body", {}).get("data")
    if mime_type == "text/plain" and body_data:
        return base64.urlsafe_b64decode(body_data).decode("utf-8", errors="replace")

    parts = payload.get("parts", [])
    chunks: list[str] = []
    for part in parts:
        txt = _extract_plain_text(part)
        if txt:
            chunks.append(txt)
    if not chunks and body_data:
        return base64.urlsafe_b64decode(body_data).decode("utf-8", errors="replace")
    return "\n".join(chunks)


def _strip_quoted_reply(text: str) -> str:
    """Strip standard email reply quotes so original email text isn't matched."""
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(">"):
            continue
        if re.match(r"^On .+ wrote:$", stripped):
            break
        if stripped.startswith("-----Original Message-----"):
            break
        lines.append(line)
    return "\n".join(lines)


if __name__ == "__main__":
    print("Starting Google OAuth2 authorization flow for Gmail + Calendar...")
    run_oauth_flow()
    print("Authorization successful! Token saved.")

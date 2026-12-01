"""Agentic AI planner and tool-calling orchestrator supporting OpenRouter and Gemini."""

from __future__ import annotations

import inspect
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Union, get_args, get_origin, get_type_hints

import requests
from google import genai
from google.genai import types

from src.config import DEPARTMENT_NAME, INSTITUTION_NAME, Settings, get_settings
from src.services import InvigilationService

SYSTEM_INSTRUCTION = f"""
You are the Agentic AI Coordinator for CIA (Continuous Internal Assessment) Exam Invigilation Allocation and Blue Book Tracking at {DEPARTMENT_NAME}, {INSTITUTION_NAME}.

STRICT SCOPE RULES:
1. You NEVER generate, modify, or optimize student seating arrangements. The college provides the seating PDF/Word/text.
2. You only handle:
   (a) Invigilator (teacher) allocation, confirmation, replacement, and Google Calendar sync
   (b) Blue book allocation record, return count verification, mismatch detection, and late-return alerts
3. Student emails are NEVER used anywhere. Emails go only to teachers, the test coordinator, and the exam office.
4. If `parse_pdf` returns `is_scanned=True` or `needs_user_confirmation=True`, you MUST show the parsed room counts to the user and ask them to confirm or correct them before saving or assigning invigilators. Never silently guess.
5. If no teacher is free or parsing fails or credentials are missing, report the exact clear error to the user and ask how to proceed. Never invent or mock data.
6. Exam duration is always 1.5 hours (90 minutes). Confirmation deadline is 2 hours before exam start. Late blue book alert deadline is 2 hours after exam ends (3.5 hours after start).

When given a task or question, plan your steps, call the appropriate tools in order, verify their outputs, and give a concise, accurate summary grounded strictly in tool results.
""".strip()


@dataclass
class AgentRunResult:
    """Result of an agentic planning/execution turn including tool call trace."""

    reply: str
    tool_trace: list[dict[str, Any]] = field(default_factory=list)


class InvigilationAgent:
    """Gemini-powered agent that plans, calls tools, and acts autonomously."""

    def __init__(
        self,
        service: InvigilationService | None = None,
        settings: Settings | None = None,
    ):
        self.settings = settings or get_settings()
        self.service = service or InvigilationService(settings=self.settings)
        self.tool_registry: dict[str, Callable[..., Any]] = self._build_tools()

    def _build_tools(self) -> dict[str, Callable[..., Any]]:
        svc = self.service
        db = svc.db

        def parse_pdf(file_path: str) -> dict[str, Any]:
            """Parse a college seating PDF, Word (.docx), or text file for rooms, date, time, and student counts."""
            res = svc.parse_pdf(file_path)
            return res.model_dump()

        def get_free_teachers(exam_date: str, start_time: str, check_calendar: bool = False) -> dict[str, Any]:
            """Get eligible teachers from the DB (optionally checking Google Calendar if check_calendar=True), sorted by lowest duty count."""
            teachers = svc.get_free_teachers(exam_date=exam_date, start_time=start_time, check_calendar=check_calendar)
            return {"count": len(teachers), "free_teachers": teachers}

        def assign_invigilator(session_id: int, teacher_id: int | None = None) -> dict[str, Any]:
            """Assign the lowest-load free teacher to an exam session and send them a Gmail invite."""
            return svc.assign_invigilator(session_id=session_id, teacher_id=teacher_id, send_email=True)

        def send_gmail(to_email: str, subject: str, text_body: str) -> dict[str, Any]:
            """Send an email via Gmail API to a teacher, coordinator, or exam office (never students)."""
            return svc.send_gmail(to_email=to_email, subject=subject, text_body=text_body)

        def check_confirmation() -> dict[str, Any]:
            """Check Pending confirmations (Gmail replies + 2-hour deadline) and auto-replace if declined or timed out."""
            return svc.check_confirmation()

        def replace_invigilator(allocation_id: int, reason: str = "Declined or timed out") -> dict[str, Any]:
            """Replace an invigilator allocation with another free teacher, email them, and log the replacement."""
            return svc.replace_invigilator(allocation_id=allocation_id, reason=reason)

        def create_calendar_event(allocation_id: int) -> dict[str, Any]:
            """Create or update a Google Calendar event on the shared calendar for a confirmed invigilation duty."""
            return svc.create_calendar_event(allocation_id=allocation_id)

        def create_blue_book_record(session_id: int) -> dict[str, Any]:
            """Create or update the blue book allocation record for a session (issued = seated students)."""
            record_id = svc.create_blue_book_record(session_id=session_id)
            return {"record_id": record_id, "session_id": session_id}

        def update_blue_book_received(
            session_id: int,
            blue_books_received: int,
            remarks: str = "",
            auto_reset_when_all_returned: bool = False,
        ) -> dict[str, Any]:
            """Record received blue books for a room session, detect mismatches, and optionally reset when all rooms are returned."""
            return svc.update_blue_book_received(
                session_id=session_id,
                blue_books_received=blue_books_received,
                remarks=remarks,
                auto_reset_when_all_returned=auto_reset_when_all_returned,
            )

        def reset_for_next_exam() -> dict[str, int]:
            """Reset exam sessions, allocations, logs, and blue books for the next exam while keeping teachers and timetable."""
            return svc.reset_for_next_exam()

        def check_late_blue_books() -> dict[str, Any]:
            """Check for blue books unreturned 2 hours after exam end and send late alerts via Gmail."""
            return svc.check_late_blue_books()

        def query_allocations(
            exam_date: str = "", room_number: str = "", status: str = ""
        ) -> dict[str, Any]:
            """Query invigilator allocations from SQLite, optionally filtered by date, room, or status."""
            rows = db.list_allocations(status=status or None)
            if exam_date:
                rows = [r for r in rows if r["exam_date"] == exam_date]
            if room_number:
                rows = [r for r in rows if r["room_number"].upper() == room_number.strip().upper()]
            return {"count": len(rows), "allocations": rows}

        def query_blue_books(
            status: str = "", room_number: str = "", exam_date: str = ""
        ) -> dict[str, Any]:
            """Query blue book allocation records from SQLite, optionally filtered by status, room, or date."""
            rows = db.list_blue_book_records()
            if status:
                rows = [r for r in rows if r["status"].lower() == status.strip().lower()]
            if room_number:
                rows = [r for r in rows if r["room_number"].upper() == room_number.strip().upper()]
            if exam_date:
                rows = [r for r in rows if r["exam_date"] == exam_date]
            return {"count": len(rows), "records": rows}

        def query_audit_logs(session_id: int | None = None) -> dict[str, Any]:
            """Fetch invigilation audit log entries (ASKED, CONFIRMED, DECLINED, TIMED_OUT, REPLACED)."""
            rows = db.list_allocation_logs(session_id=session_id)
            return {"count": len(rows), "logs": rows}

        def list_teachers() -> dict[str, Any]:
            """List all active faculty members loaded in SQLite."""
            rows = db.list_teachers(active_only=True)
            return {"count": len(rows), "teachers": rows}

        return {
            "parse_pdf": parse_pdf,
            "get_free_teachers": get_free_teachers,
            "assign_invigilator": assign_invigilator,
            "send_gmail": send_gmail,
            "check_confirmation": check_confirmation,
            "replace_invigilator": replace_invigilator,
            "create_calendar_event": create_calendar_event,
            "create_blue_book_record": create_blue_book_record,
            "update_blue_book_received": update_blue_book_received,
            "reset_for_next_exam": reset_for_next_exam,
            "check_late_blue_books": check_late_blue_books,
            "query_allocations": query_allocations,
            "query_blue_books": query_blue_books,
            "query_audit_logs": query_audit_logs,
            "list_teachers": list_teachers,
        }

    def _openai_tool_schemas(self) -> list[dict[str, Any]]:
        """Build OpenAI/OpenRouter-compatible function-calling schemas from tool signatures."""
        type_map = {str: "string", int: "integer", float: "number", bool: "boolean"}
        schemas: list[dict[str, Any]] = []
        for name, fn in self.tool_registry.items():
            sig = inspect.signature(fn)
            try:
                hints = get_type_hints(fn)
            except Exception:
                hints = {}
            properties: dict[str, Any] = {}
            required: list[str] = []
            for p_name, param in sig.parameters.items():
                ann = hints.get(p_name, str)
                origin = get_origin(ann)
                if origin is Union:
                    non_none = [a for a in get_args(ann) if a is not type(None)]
                    ann = non_none[0] if non_none else str
                json_type = type_map.get(ann, "string")
                properties[p_name] = {"type": json_type}
                if param.default is inspect.Parameter.empty:
                    required.append(p_name)
            schemas.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": (inspect.getdoc(fn) or name).strip(),
                        "parameters": {
                            "type": "object",
                            "properties": properties,
                            "required": required,
                        },
                    },
                }
            )
        return schemas

    def run(
        self,
        user_prompt: str,
        history: list[dict[str, str]] | None = None,
        max_steps: int = 10,
    ) -> AgentRunResult:
        """Execute an agentic ReAct tool-calling loop via OpenRouter or Gemini."""
        provider = self.settings.active_llm_provider
        if provider == "openrouter":
            if not self.settings.openrouter_api_key:
                raise RuntimeError("OPENROUTER_API_KEY is not set in .env.")
            return self._run_openrouter(user_prompt, history=history, max_steps=max_steps)
        if provider == "gemini":
            if not self.settings.gemini_api_key:
                raise RuntimeError("GEMINI_API_KEY is not set in .env.")
            return self._run_gemini(user_prompt, history=history, max_steps=max_steps)
        raise RuntimeError(
            "No LLM API key configured. Set OPENROUTER_API_KEY or GEMINI_API_KEY in .env (or Tab 4 / Tab 5)."
        )

    def _run_openrouter(
        self,
        user_prompt: str,
        history: list[dict[str, str]] | None = None,
        max_steps: int = 10,
    ) -> AgentRunResult:
        """Run multi-step tool calling against OpenRouter's OpenAI-compatible API."""
        messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_INSTRUCTION}]
        for msg in history or []:
            role = "user" if msg.get("role") == "user" else "assistant"
            messages.append({"role": role, "content": msg["content"]})
        messages.append({"role": "user", "content": user_prompt})

        tools = self._openai_tool_schemas()
        headers = {
            "Authorization": f"Bearer {self.settings.openrouter_api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": self.settings.app_base_url,
            "X-Title": "DSCE CIA Invigilation & Blue Book Agent",
        }

        trace: list[dict[str, Any]] = []
        candidate_models = [self.settings.openrouter_model]
        for fallback in ("openrouter/free", "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"):
            if fallback not in candidate_models:
                candidate_models.append(fallback)

        for _ in range(max_steps):
            data = None
            last_err = ""
            for model_name in candidate_models:
                payload = {
                    "model": model_name,
                    "messages": messages,
                    "tools": tools,
                    "tool_choice": "auto",
                    "max_tokens": 1024,
                    "temperature": 0.2,
                }
                resp = requests.post(
                    "https://openrouter.ai/api/v1/chat/completions",
                    headers=headers,
                    json=payload,
                    timeout=60,
                )
                if resp.status_code < 400:
                    data = resp.json()
                    break
                last_err = f"OpenRouter API error ({resp.status_code}): {resp.text}"
                if resp.status_code not in (402, 404, 429):
                    raise RuntimeError(last_err)

            if data is None:
                raise RuntimeError(last_err)
            choice_msg = data["choices"][0]["message"]
            tool_calls = choice_msg.get("tool_calls") or []
            if not tool_calls:
                return AgentRunResult(
                    reply=choice_msg.get("content") or "Completed.",
                    tool_trace=trace,
                )

            messages.append(choice_msg)
            for tc in tool_calls:
                fn_info = tc.get("function", {})
                name = fn_info.get("name", "")
                raw_args = fn_info.get("arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                except Exception:
                    args = {}

                fn = self.tool_registry.get(name)
                if not fn:
                    output: Any = {"error": f"Unknown tool '{name}'"}
                else:
                    try:
                        output = fn(**args)
                    except Exception as exc:
                        output = {"error": f"{type(exc).__name__}: {exc}"}

                trace.append({"tool": name, "args": args, "result": output})
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.get("id", ""),
                        "content": json.dumps(output, default=str),
                    }
                )

        return AgentRunResult(
            reply="Stopped after reaching maximum planning steps. Please inspect the tool trace.",
            tool_trace=trace,
        )

    def _run_gemini(
        self,
        user_prompt: str,
        history: list[dict[str, str]] | None = None,
        max_steps: int = 10,
    ) -> AgentRunResult:
        """Execute an agentic ReAct tool-calling loop via Gemini API."""
        client = genai.Client(api_key=self.settings.gemini_api_key)
        tools = list(self.tool_registry.values())

        contents: list[Any] = []
        for msg in history or []:
            role = "user" if msg.get("role") == "user" else "model"
            contents.append(types.Content(role=role, parts=[types.Part.from_text(text=msg["content"])]))
        contents.append(types.Content(role="user", parts=[types.Part.from_text(text=user_prompt)]))

        config = types.GenerateContentConfig(
            system_instruction=SYSTEM_INSTRUCTION,
            tools=tools,
            temperature=0.2,
        )

        trace: list[dict[str, Any]] = []
        for _ in range(max_steps):
            response = client.models.generate_content(
                model=self.settings.gemini_model,
                contents=contents,
                config=config,
            )

            fn_calls = response.function_calls or []
            if not fn_calls:
                return AgentRunResult(reply=response.text or "Completed.", tool_trace=trace)

            # Append model turn (including function calls)
            if response.candidates and response.candidates[0].content:
                contents.append(response.candidates[0].content)

            response_parts: list[types.Part] = []
            for call in fn_calls:
                name = call.name
                args = dict(call.args or {})
                fn = self.tool_registry.get(name)
                if not fn:
                    output: Any = {"error": f"Unknown tool '{name}'"}
                else:
                    try:
                        output = fn(**args)
                    except Exception as exc:
                        output = {"error": f"{type(exc).__name__}: {exc}"}

                trace.append({"tool": name, "args": args, "result": output})
                response_parts.append(
                    types.Part.from_function_response(
                        name=name,
                        response={"result": json.loads(json.dumps(output, default=str))},
                    )
                )

            contents.append(types.Content(role="user", parts=response_parts))

        return AgentRunResult(
            reply="Stopped after reaching maximum planning steps. Please inspect the tool trace.",
            tool_trace=trace,
        )

# CIA Exam Invigilator Allocation & Blue Book Tracking Agent

**Department of Computer Science and Engineering (Cyber Security)**  
**Dayananda Sagar College of Engineering (DSCE), Bengaluru**

An agentic AI Python application built for **CIA (Continuous Internal Assessment)** test administration. Powered by **Gemini (`google-genai`)** tool calling, **SQLite**, **Streamlit**, **APScheduler**, **real Google Calendar API** (single shared department calendar), and **real Gmail API**.

---

## Project Scope

The college supplies the exam seating sheet (PDF, scanned PDF, Word `.docx`, or text export). **This system never generates, edits, or optimizes student seating.** It focuses strictly on two operational workflows:

1. **Invigilator (Teacher) Allocation**
   - Parses college seating sheets for `date`, `start time` (exam duration = `1.5 hours`, so `end time = start + 1.5 hrs`), `room number` (e.g., `CDS 104`), semester-wise seated student counts (e.g., `5th sem`, `3rd sem`), and `total students`.
   - Scanned image PDFs are processed via **Vision OCR** and always presented to the user to confirm or correct before saving.
   - Checks **ONE shared Google Calendar** (`GOOGLE_CALENDAR_ID`) so a teacher is marked free only if they have no overlapping class/duty event during the 1.5-hour exam window. Also supports loading the department timetable (*Sem 5 CSE Cyber Security, 2026-27 odd sem, w.e.f. 24-08-2026*) from user-uploaded data and syncing it to the shared calendar.
   - Balances duty load across teachers and prevents double-booking in the same slot.
   - Sends an immediate **Gmail** notification with room, date, day, start/end time, and **Confirm / Decline** options (clickable links + email reply).
   - Enforces the **2-hour confirmation rule**: if declined or unconfirmed 2 hours before exam start, automatically selects the next free teacher, emails them, and logs the replacement.
   - Creates/updates Google Calendar events for confirmed duties and maintains a complete audit log (`ASKED`, `CONFIRMED`, `DECLINED`, `TIMED_OUT`, `REPLACED`, `CALENDAR_CREATED`).
   - Student emails are **never** used anywhere; emails go only to teachers, the test coordinator, and the exam office.

2. **Blue Book Allocation Record & Tracking**
   - Maintains one row per room and session:
     `Date | Time | Room | 5th sem students | 3rd sem students | Total students | Blue books issued | Invigilator | Blue books received | Status (Pending / Received / Late / Mismatch)`
   - Sets `blue_books_issued = total_students` seated in that room.
   - Flags `Mismatch` automatically if `blue_books_received != blue_books_issued`.
   - Enforces the **2-hour post-exam late-return rule** (`1.5 hrs exam + 2 hrs wait`): sends a **Gmail** alert to the room's invigilator, CCs the coordinator (and exam office if set), and marks status `Late`.

---

## Directory Structure

```text
exam-invigilation-agent/
├── app.py                          # Streamlit Dashboard, Confirmation Handler & AI Chatbot
├── requirements.txt                # Pinned Python dependencies
├── pyproject.toml                  # Pytest configuration
├── .env.example                    # Environment variable template
├── src/
│   ├── config.py                   # App settings & timing constants
│   ├── models.py                   # Pydantic models for parsed room sessions
│   ├── database.py                 # SQLite schema & persistence layer
│   ├── google_services.py          # Real OAuth2 Gmail & Shared Google Calendar clients
│   ├── parsers.py                  # Digital PDF, Scanned PDF (Vision OCR), Word, TXT, Teachers & Timetable parsers
│   ├── services.py                 # Core allocation, 2h confirmation, replacement & blue book tools
│   ├── agent.py                    # Gemini agentic AI planner & tool-calling loop
│   ├── scheduler_runner.py         # Continuous APScheduler monitoring runner
│   └── exporters.py                # Word (.docx) & PDF (.pdf) table exporters
├── tests/
│   └── test_invigilation_and_blue_books.py
├── scripts/
│   └── generate_report.py          # Generates the Word project report
└── docs/
    └── DSCE_CIA_Invigilation_and_Blue_Book_Agent_Report.docx
```

---

## Setup Instructions

### 1. Create Virtual Environment & Install Dependencies
```powershell
python -m venv .venv
.venv\Scripts\pip.exe install -r requirements.txt
```

### 2. Configure Environment Variables
Copy `.env.example` to `.env` and fill in your keys and emails:
```powershell
Copy-Item .env.example .env
```
Edit `.env`:
- `GEMINI_API_KEY`: From [Google AI Studio](https://aistudio.google.com/) (powers the Agentic AI Chatbot and Scanned PDF Vision OCR).
- `GOOGLE_CALENDAR_ID`: ID of the **single shared Google Calendar** containing all faculty classes (e.g., `primary` or `<calendar-id>@group.calendar.google.com`).
- `COORDINATOR_EMAIL`: Department CIA Coordinator email.
- `EXAM_OFFICE_EMAIL`: College Exam Office email.
- `APP_BASE_URL`: Base URL of the Streamlit dashboard (default `http://localhost:8501`) for Confirm/Decline email links.

### 3. Set Up Real Gmail & Google Calendar Credentials (`credentials.json`)
1. Open [Google Cloud Console](https://console.cloud.google.com/) and create/select a project.
2. Enable both APIs:
   - **Gmail API**
   - **Google Calendar API**
3. Configure **OAuth consent screen**:
   - Choose **External** (or Internal if using DSCE Google Workspace).
   - Add scopes:
     - `https://www.googleapis.com/auth/calendar`
     - `https://www.googleapis.com/auth/gmail.send`
     - `https://www.googleapis.com/auth/gmail.readonly`
     - `https://www.googleapis.com/auth/gmail.modify`
   - If External in Testing mode, add your sender account and test teacher emails under **Test users**.
4. Go to **APIs & Services -> Credentials -> Create Credentials -> OAuth client ID -> Desktop app**.
5. Download the JSON file and save it as `credentials.json` in the project root.
6. Authorize once (opens browser consent and saves `token.json`):
   ```powershell
   .venv\Scripts\python.exe -m src.google_services
   ```
   *(Or click **Authorize Google Workspace** inside Tab 5 of the Streamlit dashboard.)*

---

## Running the Application

### Start the Dashboard + Chatbot + Embedded Background Scheduler
```powershell
.venv\Scripts\python.exe -m streamlit run app.py
```

### Optional: Run the Continuous Scheduler Standalone
```powershell
.venv\Scripts\python.exe -m src.scheduler_runner
```

### Run Unit Tests
```powershell
.venv\Scripts\python.exe -m pytest -v
```

---

## Deploying Publicly (Netlify Frontend + FastAPI Backend)

Because teachers click **Confirm / Decline** links from their own phones/laptops, `APP_BASE_URL` must point to a public `https://` URL instead of `http://localhost:8501`.

### 1. Deploy the FastAPI Backend (`api.py`) on Render / Cloud Run
- Connect your GitHub repository to **Render** (`render.yaml` is included) or deploy the `Dockerfile` on **Google Cloud Run** / **Railway**.
- Set these environment variables on your backend host:
  - `APP_BASE_URL=https://<your-netlify-site>.netlify.app`
  - `GOOGLE_CREDENTIALS_JSON` = full JSON contents of your local `credentials.json`
  - `GOOGLE_TOKEN_JSON` = full JSON contents of your local `token.json`
  - `OPENROUTER_API_KEY` (or `GEMINI_API_KEY`), `COORDINATOR_EMAIL`, `GOOGLE_CALENDAR_ID=primary`
  - `DATABASE_PATH=/var/data/invigilation.db` (with Render persistent disk mounted at `/var/data`)

### 2. Deploy the Frontend (`netlify_frontend/`) on Netlify
1. Edit [netlify.toml](file:///c:/Users/sapta/Downloads/exam-invigilation-agent/netlify.toml) and replace `https://your-backend.onrender.com` with your live FastAPI backend URL, then push to GitHub.
2. In **Netlify** -> **Add new site -> Import an existing project** -> select this GitHub repo:
   - **Publish directory:** `netlify_frontend`
   - **Build command:** *(leave empty)*
3. Open `https://<your-netlify-site>.netlify.app` — teacher **Confirm / Decline** email links (`/?action=confirm&token=...`) now work from any device worldwide.


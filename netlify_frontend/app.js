(() => {
  const $ = (id) => document.getElementById(id);

  let parsePreview = null;
  let chatHistory = [];

  function getApiBase() {
    return (localStorage.getItem("dsce_api_base") || "").replace(/\/+$/, "");
  }

  function apiUrl(path) {
    return `${getApiBase()}${path}`;
  }

  async function apiFetch(path, options = {}) {
    const resp = await fetch(apiUrl(path), options);
    const contentType = resp.headers.get("content-type") || "";
    const isJson = contentType.includes("application/json");
    const data = isJson ? await resp.json() : await resp.text();
    if (!resp.ok) {
      const detail = isJson && data && data.detail ? data.detail : JSON.stringify(data);
      throw new Error(detail || `HTTP ${resp.status}`);
    }
    return data;
  }

  function showBanner(msg, type = "success") {
    const el = $("globalBanner");
    el.textContent = msg;
    el.className = `notice ${type}`;
    el.classList.remove("hidden");
  }

  function esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function renderTable(containerId, rows, cols, headers = {}) {
    const wrap = $(containerId);
    if (!rows || !rows.length) {
      wrap.innerHTML = `<p class="hint">No records yet.</p>`;
      return;
    }
    const ths = cols.map((c) => `<th>${esc(headers[c] || c.replace(/_/g, " ").toUpperCase())}</th>`).join("");
    const trs = rows
      .map((r) => {
        const tds = cols
          .map((c) => {
            const raw = r[c];
            const txt = raw === null || raw === undefined || raw === "" ? "-" : String(raw);
            if (c.toLowerCase() === "status") {
              return `<td><span class="badge ${esc(txt)}">${esc(txt)}</span></td>`;
            }
            return `<td>${esc(txt)}</td>`;
          })
          .join("");
        return `<tr>${tds}</tr>`;
      })
      .join("");
    wrap.innerHTML = `<table><thead><tr>${ths}</tr></thead><tbody>${trs}</tbody></table>`;
  }

  // ---- Teacher Confirm / Decline Callback (?action=confirm|decline&token=...) ----
  async function handleConfirmationParams() {
    const params = new URLSearchParams(window.location.search);
    const action = params.get("action");
    const token = params.get("token");
    if (!action || !token) return false;

    $("dashboardView").classList.add("hidden");
    $("confirmCardView").classList.remove("hidden");
    try {
      const res = await apiFetch(
        `/api/respond?action=${encodeURIComponent(action)}&token=${encodeURIComponent(token)}`
      );
      const a = res.allocation || {};
      if (action.toLowerCase() === "confirm") {
        $("confirmCardTitle").textContent = "Duty Confirmed";
        $("confirmCardBody").className = "notice success";
        $("confirmCardBody").innerHTML = `Thank you, <strong>${esc(a.teacher_name)}</strong>. Your CIA invigilation duty for Room <strong>${esc(a.room_number)}</strong> on <strong>${esc(a.exam_date)}</strong> (${esc(a.start_time)} - ${esc(a.end_time)}) is <strong>Confirmed</strong> and synced to Google Calendar.`;
      } else {
        const rep = res.replacement;
        $("confirmCardTitle").textContent = "Duty Declined";
        $("confirmCardBody").className = "notice warning";
        $("confirmCardBody").innerHTML = `You declined Room <strong>${esc(a.room_number)}</strong> on <strong>${esc(a.exam_date)}</strong> (${esc(a.start_time)} - ${esc(a.end_time)}).` +
          (rep ? ` Replacement automatically assigned to <strong>${esc(rep.teacher_name)}</strong>.` : "");
      }
    } catch (err) {
      $("confirmCardTitle").textContent = "Could Not Process Link";
      $("confirmCardBody").className = "notice error";
      $("confirmCardBody").textContent = err.message;
    }
    $("openDashboardBtn").classList.remove("hidden");
    $("openDashboardBtn").onclick = () => {
      window.history.replaceState({}, "", window.location.pathname);
      $("confirmCardView").classList.add("hidden");
      $("dashboardView").classList.remove("hidden");
      refreshAll();
    };
    return true;
  }

  async function refreshAll() {
    try {
      const health = await apiFetch("/api/health");
      $("backendStatusPill").textContent = `Connected (${health.authorized_sender || "Gmail pending"})`;
      $("mTeachers").textContent = health.counts.teachers;
      $("mSessions").textContent = health.counts.sessions;
      $("mAllocs").textContent = health.counts.active_allocations;
      $("mBlueBooks").textContent = health.counts.blue_books;
      $("systemDetailsBox").innerHTML =
        `LLM: <strong>${esc(health.llm_provider || "None")}</strong> (${esc(health.llm_model || "-")}) | ` +
        `Sender: <strong>${esc(health.authorized_sender || "Not authorized")}</strong> | ` +
        `APP_BASE_URL: <code>${esc(health.app_base_url)}</code>`;
    } catch (err) {
      $("backendStatusPill").textContent = "Backend Disconnected";
      showBanner(`Cannot reach FastAPI backend (${getApiBase() || "/api"}): ${err.message}`, "error");
      return;
    }

    const [sessions, allocs, logs, bbData, teachers, timetable] = await Promise.all([
      apiFetch("/api/sessions"),
      apiFetch("/api/allocations"),
      apiFetch("/api/logs"),
      apiFetch("/api/blue-books"),
      apiFetch("/api/teachers"),
      apiFetch("/api/timetable"),
    ]);

    renderTable("sessionsTableWrap", sessions, [
      "id", "exam_date", "start_time", "end_time", "room_number", "sem_5_students", "sem_3_students", "total_students", "source_file"
    ]);
    renderTable("allocationsTableWrap", allocs, [
      "id", "exam_date", "start_time", "end_time", "room_number", "total_students", "teacher_name", "teacher_email", "status", "confirmation_deadline", "responded_at"
    ]);
    renderTable("logsTableWrap", logs, [
      "created_at", "exam_date", "start_time", "room_number", "action", "teacher_name", "replaced_teacher_name", "details"
    ]);

    const pending = allocs.filter((a) => a.status === "Pending");
    if (pending.length) {
      $("manualOverrideBox").classList.remove("hidden");
      $("pendingAllocSelect").innerHTML = pending
        .map((a) => `<option value="${a.id}">#${a.id} | ${esc(a.exam_date)} ${esc(a.start_time)} | ${esc(a.room_number)} | ${esc(a.teacher_name)}</option>`)
        .join("");
    } else {
      $("manualOverrideBox").classList.add("hidden");
    }

    const bbRows = (bbData.records || []).map((r) => ({
      Date: r.exam_date,
      Time: `${r.start_time} - ${r.end_time}`,
      Room: r.room_number,
      "5th sem students": r.sem_5_students,
      "3rd sem students": r.sem_3_students,
      "Total students": r.total_students,
      "Blue books issued": r.blue_books_issued,
      Invigilator: r.invigilator_name || "Unassigned",
      "Blue books received": r.blue_books_received === null ? "-" : r.blue_books_received,
      status: r.status,
    }));
    renderTable("blueBooksTableWrap", bbRows, [
      "Date", "Time", "Room", "5th sem students", "3rd sem students", "Total students", "Blue books issued", "Invigilator", "Blue books received", "status"
    ]);

    const recs = bbData.records || [];
    if (recs.length) {
      $("recordBbBox").classList.remove("hidden");
      $("bbSessionSelect").innerHTML = recs
        .map((r) => `<option value="${r.session_id}" data-issued="${r.blue_books_issued}">${esc(r.exam_date)} ${esc(r.start_time)} | ${esc(r.room_number)} (Issued: ${r.blue_books_issued}, ${esc(r.status)})</option>`)
        .join("");
      const firstIssued = recs[0].blue_books_received ?? recs[0].blue_books_issued;
      $("bbReceivedInput").value = firstIssued;
      $("bbSessionSelect").onchange = () => {
        const opt = $("bbSessionSelect").selectedOptions[0];
        if (opt) $("bbReceivedInput").value = opt.dataset.issued || "0";
      };
    } else {
      $("recordBbBox").classList.add("hidden");
    }

    renderTable("teachersTableWrap", teachers, ["id", "name", "email", "short_code"]);
    $("removeTeacherSelect").innerHTML = teachers
      .map((t) => `<option value="${t.id}">${esc(t.name)} (${esc(t.email)})</option>`)
      .join("");

    renderTable("timetableTableWrap", timetable, [
      "day_of_week", "start_time", "end_time", "subject", "teacher_name", "room", "synced_to_calendar"
    ]);
  }

  function renderParsePreview() {
    if (!parsePreview) {
      $("parseReviewBox").classList.add("hidden");
      return;
    }
    $("parseReviewBox").classList.remove("hidden");
    const warns = (parsePreview.warnings || []).map((w) => `<div class="notice warning">${esc(w)}</div>`).join("");
    $("parseWarnings").innerHTML = warns;
    $("parseReviewBody").innerHTML = parsePreview.sessions
      .map(
        (s, idx) => `
      <tr>
        <td><input type="text" data-idx="${idx}" data-field="exam_date" value="${esc(s.exam_date)}" /></td>
        <td><input type="text" data-idx="${idx}" data-field="start_time" value="${esc(s.start_time)}" /></td>
        <td><input type="text" data-idx="${idx}" data-field="room_number" value="${esc(s.room_number)}" /></td>
        <td><input type="number" data-idx="${idx}" data-field="sem_5_students" value="${s.sem_5_students}" /></td>
        <td><input type="number" data-idx="${idx}" data-field="sem_3_students" value="${s.sem_3_students}" /></td>
        <td><input type="number" data-idx="${idx}" data-field="total_students" value="${s.total_students}" /></td>
        <td><button class="btn danger" data-del="${idx}">✕</button></td>
      </tr>`
      )
      .join("");

    $("parseReviewBody").querySelectorAll("input").forEach((inp) => {
      inp.onchange = (e) => {
        const i = Number(e.target.dataset.idx);
        const f = e.target.dataset.field;
        parsePreview.sessions[i][f] = e.target.type === "number" ? Number(e.target.value) : e.target.value;
      };
    });
    $("parseReviewBody").querySelectorAll("button[data-del]").forEach((btn) => {
      btn.onclick = (e) => {
        parsePreview.sessions.splice(Number(e.target.dataset.del), 1);
        renderParsePreview();
      };
    });
  }

  function wireEvents() {
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.onclick = () => {
        document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
        document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
        btn.classList.add("active");
        $(btn.dataset.tab).classList.add("active");
      };
    });

    $("apiBaseInput").value = getApiBase();
    $("saveApiBaseBtn").onclick = () => {
      localStorage.setItem("dsce_api_base", $("apiBaseInput").value.trim().replace(/\/+$/, ""));
      showBanner("Saved backend URL. Reconnecting...");
      refreshAll();
    };

    $("runMonitorBtn").onclick = async () => {
      try {
        const res = await apiFetch("/api/monitoring/run", { method: "POST" });
        showBanner(`Monitoring check complete: ${JSON.stringify(res)}`);
        refreshAll();
      } catch (e) { showBanner(e.message, "error"); }
    };

    $("parseSeatingBtn").onclick = async () => {
      const files = $("seatingFilesInput").files;
      if (!files.length) return showBanner("Select at least one seating file first.", "warning");
      const fd = new FormData();
      for (const f of files) fd.append("files", f);
      try {
        parsePreview = await apiFetch("/api/seating/parse", { method: "POST", body: fd });
        renderParsePreview();
      } catch (e) { showBanner(`Parse error: ${e.message}`, "error"); }
    };

    $("addPreviewRowBtn").onclick = () => {
      parsePreview.sessions.push({ exam_date: "2026-12-09", start_time: "09:30", room_number: "", sem_5_students: 0, sem_3_students: 0, total_students: 0 });
      renderParsePreview();
    };

    $("discardPreviewBtn").onclick = () => {
      parsePreview = null;
      $("parseWarnings").innerHTML = "";
      renderParsePreview();
    };

    $("confirmSaveSessionsBtn").onclick = async () => {
      try {
        const res = await apiFetch("/api/seating/confirm", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ source_file: parsePreview.source_file, sessions: parsePreview.sessions }),
        });
        parsePreview = null;
        $("parseWarnings").innerHTML = "";
        renderParsePreview();
        showBanner(`Saved ${res.saved_count} room session(s) and initialized blue book records.`);
        refreshAll();
      } catch (e) { showBanner(e.message, "error"); }
    };

    $("autoAllocateBtn").onclick = async () => {
      try {
        const res = await apiFetch("/api/allocations/auto", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ check_calendar: $("checkCalendarBox").checked }),
        });
        if (res.errors && res.errors.length) showBanner(res.errors.join(" | "), "error");
        else if (res.already_all_assigned) showBanner("All sessions already have an active invigilator.", "warning");
        else showBanner(`Allocated and emailed ${res.assigned_count} invigilator(s).`);
        refreshAll();
      } catch (e) { showBanner(e.message, "error"); }
    };

    $("resendPendingBtn").onclick = async () => {
      try {
        const res = await apiFetch("/api/allocations/resend-pending", { method: "POST" });
        showBanner(`Re-sent ${res.resent_count} pending invite(s).`);
        refreshAll();
      } catch (e) { showBanner(e.message, "error"); }
    };

    $("checkConfirmBtn").onclick = async () => {
      try {
        const res = await apiFetch("/api/allocations/check-confirmations", { method: "POST" });
        showBanner(`Confirmation check: ${JSON.stringify(res)}`);
        refreshAll();
      } catch (e) { showBanner(e.message, "error"); }
    };

    $("markConfirmedBtn").onclick = async () => {
      const id = $("pendingAllocSelect").value;
      try {
        await apiFetch(`/api/allocations/${id}/respond`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ decision: "Confirmed" }),
        });
        showBanner(`Allocation #${id} confirmed and synced to Google Calendar.`);
        refreshAll();
      } catch (e) { showBanner(e.message, "error"); }
    };

    $("markDeclinedBtn").onclick = async () => {
      const id = $("pendingAllocSelect").value;
      try {
        await apiFetch(`/api/allocations/${id}/respond`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ decision: "Declined" }),
        });
        showBanner(`Allocation #${id} declined and replaced automatically.`, "warning");
        refreshAll();
      } catch (e) { showBanner(e.message, "error"); }
    };

    $("forceReplaceBtn").onclick = async () => {
      const id = $("pendingAllocSelect").value;
      try {
        await apiFetch(`/api/allocations/${id}/replace`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ reason: "Coordinator manual replacement" }),
        });
        showBanner(`Allocation #${id} replaced.`);
        refreshAll();
      } catch (e) { showBanner(e.message, "error"); }
    };

    $("exportAllocPdfBtn").onclick = () => {
      const title = encodeURIComponent($("examTitleInput").value);
      window.open(apiUrl(`/api/allocations/export/pdf?exam_title=${title}`), "_blank");
    };
    $("exportAllocDocxBtn").onclick = () => {
      const title = encodeURIComponent($("examTitleInput").value);
      window.open(apiUrl(`/api/allocations/export/docx?exam_title=${title}`), "_blank");
    };
    $("exportBbPdfBtn").onclick = () => window.open(apiUrl("/api/blue-books/export/pdf"), "_blank");
    $("exportBbDocxBtn").onclick = () => window.open(apiUrl("/api/blue-books/export/docx"), "_blank");

    $("saveBbBtn").onclick = async () => {
      const sid = $("bbSessionSelect").value;
      try {
        const res = await apiFetch(`/api/blue-books/${sid}/received`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            blue_books_received: Number($("bbReceivedInput").value),
            remarks: $("bbRemarksInput").value,
            auto_reset_when_all_returned: $("bbAutoResetBox").checked,
          }),
        });
        if (res.auto_reset) showBanner("All blue books returned! Exam data reset for the next exam.");
        else if (res.status === "Mismatch") showBanner(`Mismatch flagged! Issued ${res.blue_books_issued} vs Received ${res.blue_books_received}.`, "error");
        else showBanner("Blue books marked as Received.");
        refreshAll();
      } catch (e) { showBanner(e.message, "error"); }
    };

    $("checkLateBbBtn").onclick = async () => {
      try {
        const res = await apiFetch("/api/blue-books/check-late", { method: "POST" });
        showBanner(`Late blue book check: ${JSON.stringify(res)}`);
        refreshAll();
      } catch (e) { showBanner(e.message, "error"); }
    };

    $("resetExamBtn").onclick = async () => {
      try {
        const res = await apiFetch("/api/exam/reset", { method: "POST" });
        showBanner(`Reset exam data: cleared ${res.cleared_sessions} sessions (faculty & timetable preserved).`);
        refreshAll();
      } catch (e) { showBanner(e.message, "error"); }
    };

    $("sendChatBtn").onclick = async () => {
      const prompt = $("chatInput").value.trim();
      if (!prompt) return;
      $("chatInput").value = "";
      chatHistory.push({ role: "user", content: prompt });
      renderChat();
      try {
        const res = await apiFetch("/api/chat", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ prompt, history: chatHistory.slice(0, -1) }),
        });
        chatHistory.push({ role: "assistant", content: res.reply, trace: res.tool_trace });
        renderChat();
      } catch (e) {
        chatHistory.push({ role: "assistant", content: `Error: ${e.message}` });
        renderChat();
      }
    };
    $("clearChatBtn").onclick = () => { chatHistory = []; renderChat(); };

    $("addTeacherBtn").onclick = async () => {
      try {
        await apiFetch("/api/teachers", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            name: $("tNameInput").value,
            email: $("tEmailInput").value,
            short_code: $("tCodeInput").value,
          }),
        });
        $("tNameInput").value = "";
        $("tEmailInput").value = "";
        $("tCodeInput").value = "";
        showBanner("Saved teacher.");
        refreshAll();
      } catch (e) { showBanner(e.message, "error"); }
    };

    $("importTeachersBtn").onclick = async () => {
      const f = $("teachersFileInput").files[0];
      if (!f) return showBanner("Select a teachers file first.", "warning");
      const fd = new FormData();
      fd.append("file", f);
      try {
        const res = await apiFetch("/api/teachers/import", { method: "POST", body: fd });
        showBanner(`Imported ${res.imported_count} teacher(s).`);
        refreshAll();
      } catch (e) { showBanner(e.message, "error"); }
    };

    $("removeTeacherBtn").onclick = async () => {
      const tid = $("removeTeacherSelect").value;
      if (!tid) return;
      try {
        await apiFetch(`/api/teachers/${tid}`, { method: "DELETE" });
        showBanner("Removed teacher.");
        refreshAll();
      } catch (e) { showBanner(e.message, "error"); }
    };

    $("importTimetableBtn").onclick = async () => {
      const f = $("timetableFileInput").files[0];
      if (!f) return showBanner("Select a timetable file first.", "warning");
      const fd = new FormData();
      fd.append("file", f);
      try {
        const res = await apiFetch("/api/timetable/import", { method: "POST", body: fd });
        showBanner(`Loaded ${res.loaded_count} timetable entries.`);
        refreshAll();
      } catch (e) { showBanner(e.message, "error"); }
    };

    $("syncCalendarBtn").onclick = async () => {
      try {
        const res = await apiFetch("/api/timetable/sync-calendar", { method: "POST" });
        showBanner(`Synced ${res.synced_count} timetable classes to Google Calendar.`);
        refreshAll();
      } catch (e) { showBanner(e.message, "error"); }
    };
  }

  function renderChat() {
    $("chatMessages").innerHTML = chatHistory
      .map((m) => {
        const traceHtml = m.trace && m.trace.length
          ? `<details style="margin-top:6px;"><summary>Tool Trace (${m.trace.length})</summary><pre>${esc(JSON.stringify(m.trace, null, 2))}</pre></details>`
          : "";
        return `<div class="chat-msg ${m.role}"><strong>${m.role === "user" ? "You" : "Agent"}:</strong><div>${esc(m.content).replace(/\n/g, "<br/>")}</div>${traceHtml}</div>`;
      })
      .join("");
  }

  document.addEventListener("DOMContentLoaded", async () => {
    wireEvents();
    const isConfirmFlow = await handleConfirmationParams();
    if (!isConfirmFlow) refreshAll();
  });
})();

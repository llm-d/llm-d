(() => {
  "use strict";

  const MAX_TOOL_EVENTS = 64;

  const G = window.GatewayUI;
  const {
    state,
    el,
    showError,
    clearError,
    formatStateLabel,
    formatLatency,
    makeInlineTracePill,
    makeStateBadge,
    renderMarkdownToElement,
    getActiveSession,
    syncTemplateSelect,
    renderTopTelemetry,
    apiFetch,
    parseSSEStream,
    setActiveView,
  } = G;

  function renderSidebar() {
    el.sidebarCounts.textContent = `${state.sessions.length} session${state.sessions.length === 1 ? "" : "s"}`;
    el.sessionList.replaceChildren();

    if (state.sessions.length === 0) {
      const empty = document.createElement("div");
      empty.className = "sidebar-meta";
      empty.textContent = "No sessions yet. Click + New Session.";
      el.sessionList.appendChild(empty);
      return;
    }

    for (const sess of state.sessions) {
      const item = document.createElement("div");
      item.className = "session-item" + (sess.id === state.activeSessionId ? " active" : "");
      item.addEventListener("click", () => {
        if (state.activeView !== "chat") {
          setActiveView("chat");
        }
        selectSession(sess.id);
      });

      const top = document.createElement("div");
      top.className = "session-item-top";

      const title = document.createElement("div");
      title.className = "session-title";
      title.textContent = sess.title || "New Session";
      top.appendChild(title);

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      const isConfirming = state.pendingDeleteId === sess.id;
      delBtn.className = isConfirming ? "btn-danger-confirm" : "btn-danger-ghost";
      delBtn.textContent = isConfirming ? "Confirm?" : "Delete";
      delBtn.disabled = sess.inflight > 0;
      delBtn.addEventListener("click", (evt) => {
        evt.stopPropagation();
        if (state.pendingDeleteId === sess.id) {
          state.pendingDeleteId = null;
          deleteSession(sess.id);
        } else {
          state.pendingDeleteId = sess.id;
          renderSidebar();
        }
      });
      top.appendChild(delBtn);
      item.appendChild(top);

      const runtimeRow = document.createElement("div");
      runtimeRow.className = "session-item-runtime";
      const actorSpan = document.createElement("span");
      actorSpan.textContent = sess.actor_name;
      runtimeRow.appendChild(actorSpan);
      const sessTpl = sess.actor_template || state.defaultTemplate || state.actorTemplate || "";
      if (sessTpl) {
        const tplPill = document.createElement("span");
        tplPill.className = "runtime-pill";
        tplPill.textContent = sessTpl;
        tplPill.title = `Harness Runtime: ${sessTpl}`;
        runtimeRow.appendChild(tplPill);
      }
      item.appendChild(runtimeRow);

      const meta = document.createElement("div");
      meta.className = "session-item-meta";
      meta.appendChild(makeStateBadge(sess.state));

      const countdown = document.createElement("span");
      if (sess.inflight > 0) {
        countdown.textContent = "in flight";
      } else if (
        sess.idle_seconds_remaining !== null &&
        sess.idle_seconds_remaining !== undefined
      ) {
        countdown.textContent = `idle ${Math.ceil(sess.idle_seconds_remaining)}s`;
      } else {
        const cnt = typeof sess.message_count === "number" ? sess.message_count : 0;
        countdown.textContent = `${cnt} msg${cnt === 1 ? "" : "s"}`;
      }
      meta.appendChild(countdown);
      item.appendChild(meta);

      el.sessionList.appendChild(item);
    }
  }

  function renderSessionHeader() {
    const active = getActiveSession();
    if (!active) {
      el.activeSessionTitle.textContent = "Select or create a session";
      el.activeSessionSub.textContent =
        "History loads directly from SQLite without waking suspended actors.";
      el.btnSuspendNow.disabled = true;
      el.promptInput.disabled = true;
      el.btnSend.disabled = true;
      return;
    }

    el.activeSessionTitle.textContent = active.title || "New Session";
    const tplName = active.actor_template || state.defaultTemplate || state.actorTemplate || "";
    const tplPart = tplName ? ` · runtime: ${tplName}` : "";
    const podPart = active.worker_pod ? ` · worker: ${active.worker_pod}` : "";
    el.activeSessionSub.textContent = `${active.id} · ${active.actor_name}${tplPart} · ${formatStateLabel(active.state)}${podPart}`;

    const canSuspend =
      !state.sending &&
      active.inflight === 0 &&
      formatStateLabel(active.state) === "RUNNING";
    el.btnSuspendNow.disabled = !canSuspend;
    el.promptInput.disabled = state.sending;
    el.btnSend.disabled = state.sending;
  }

  function isTranscriptNearBottom() {
    const gap = el.transcript.scrollHeight - el.transcript.scrollTop - el.transcript.clientHeight;
    return gap < 120;
  }

  function scrollTranscriptToBottom(force = false) {
    if (force || isTranscriptNearBottom()) {
      el.transcript.scrollTop = el.transcript.scrollHeight;
    }
  }

  function makeToolCard(toolEv, { isLive = false } = {}) {
    const status =
      toolEv.is_error || toolEv.status === "error"
        ? "error"
        : toolEv.status === "completed"
          ? "completed"
          : "running";

    const card = document.createElement("div");
    card.className = `tool-card tool-${status}`;

    const icon = document.createElement("span");
    icon.className = `tool-icon tool-icon-${status}`;
    if (status === "running") {
      const spinner = document.createElement("span");
      spinner.className = "tool-spinner";
      icon.appendChild(spinner);
    } else if (status === "error") {
      icon.textContent = "X";
      icon.title = "Tool failed";
    } else {
      icon.textContent = "OK";
      icon.title = "Tool completed";
    }
    card.appendChild(icon);

    const badge = document.createElement("span");
    badge.className = "tool-badge";
    badge.textContent = toolEv.tool || "tool";
    card.appendChild(badge);

    const lbl = document.createElement("span");
    lbl.className = "tool-label";
    lbl.textContent = toolEv.label || (status === "running" ? "running..." : "completed");
    if (toolEv.label) lbl.title = toolEv.label;
    card.appendChild(lbl);

    const dur = document.createElement("span");
    dur.className = "tool-duration";
    if (typeof toolEv.duration_ms === "number" && Number.isFinite(toolEv.duration_ms)) {
      dur.textContent = formatLatency(toolEv.duration_ms);
    } else if (status === "running" && isLive && typeof toolEv.startedAt === "number") {
      dur.textContent = `${((Date.now() - toolEv.startedAt) / 1000).toFixed(1)}s`;
      dur.dataset.toolCallId = toolEv.toolCallId || "";
    } else {
      dur.textContent = status === "running" ? "..." : "";
    }
    card.appendChild(dur);

    return card;
  }

  function makeToolsDetails(toolEvents) {
    if (!Array.isArray(toolEvents) || toolEvents.length === 0) return null;
    const details = document.createElement("details");
    details.className = "tools-details";

    const errCount = toolEvents.filter((t) => t && (t.is_error || t.status === "error")).length;
    const summary = document.createElement("summary");
    summary.className = "tools-summary";
    const errPart = errCount > 0 ? `, ${errCount} error${errCount === 1 ? "" : "s"}` : "";
    summary.textContent = `Tools used (${toolEvents.length}${errPart})`;
    details.appendChild(summary);

    const body = document.createElement("div");
    body.className = "tools-details-body";
    for (const ev of toolEvents) {
      body.appendChild(makeToolCard(ev, { isLive: false }));
    }
    details.appendChild(body);
    return details;
  }

  function makeSessionReadyCard(active) {
    const card = document.createElement("div");
    card.className = "ready-card";

    const head = document.createElement("div");
    head.className = "ready-card-head";

    const titleGroup = document.createElement("div");
    titleGroup.className = "ready-card-title-group";
    const h2 = document.createElement("h2");
    h2.className = "ready-card-title";
    h2.textContent = active.actor_name;
    titleGroup.appendChild(h2);

    const shortState = formatStateLabel(active.state);
    const stateBadge = makeStateBadge(active.state);
    if (shortState === "SUSPENDED") {
      stateBadge.title = "Provisioned directly from golden snapshot (0 vCPU/RAM)";
    }
    titleGroup.appendChild(stateBadge);
    head.appendChild(titleGroup);

    const prov = state.sessionProvisioning[active.id] || active.provisioning || null;
    if (prov && typeof prov.create_actor_ms === "number") {
      const hasEgress = typeof prov.apply_egress_policy_ms === "number";
      const totalProvMs = prov.create_actor_ms + (hasEgress ? prov.apply_egress_policy_ms : 0);
      const provPill = document.createElement("span");
      provPill.className = "ready-prov-pill";
      provPill.textContent = hasEgress
        ? `Created in ${formatLatency(totalProvMs)} (actor: ${formatLatency(prov.create_actor_ms)}, egress: ${formatLatency(prov.apply_egress_policy_ms)})`
        : `Created in ${formatLatency(totalProvMs)}`;
      head.appendChild(provPill);
    }
    card.appendChild(head);

    const metaRow = document.createElement("div");
    metaRow.className = "ready-card-meta";
    const tplName =
      active.actor_template ||
      (prov && prov.actor_template) ||
      state.defaultTemplate ||
      state.actorTemplate ||
      "default";
    const mdlName = (prov && prov.model_name) || state.modelName || "default";
    const idleSec = Math.round(state.idleTimeoutSeconds);

    const metaItems = [
      ["Runtime", tplName],
      ["Model", mdlName],
      ["State", shortState === "SUSPENDED" ? "SUSPENDED (golden snapshot)" : shortState],
    ];
    for (const [k, v] of metaItems) {
      const chip = document.createElement("span");
      chip.className = "ready-meta-chip";
      chip.appendChild(document.createTextNode(`${k}: `));
      const strong = document.createElement("strong");
      strong.textContent = v;
      chip.appendChild(strong);
      metaRow.appendChild(chip);
    }
    card.appendChild(metaRow);

    const stepsWrap = document.createElement("div");
    stepsWrap.className = "lifecycle-steps";
    const steps = [
      [
        "1",
        "Ready in SUSPENDED (0 vCPU/RAM)",
        "Provisioned from a golden gVisor snapshot. Switching sessions loads history from SQLite in <1ms without waking the actor.",
      ],
      [
        "2",
        "First turn wakes & streams live",
        "Sending a prompt restores the actor from MEMORY and streams LLM tokens plus live tool activity in real time.",
      ],
      [
        "3",
        `Auto-suspends after ${idleSec}s idle`,
        "Checkpoints /workspace and conversation state back to MEMORY while releasing cluster compute.",
      ],
    ];
    for (const [num, title, desc] of steps) {
      const stepEl = document.createElement("div");
      stepEl.className = "lifecycle-step";

      const stepHead = document.createElement("div");
      stepHead.className = "lifecycle-step-head";
      const numEl = document.createElement("span");
      numEl.className = "lifecycle-step-num";
      numEl.textContent = num;
      const titleEl = document.createElement("span");
      titleEl.className = "lifecycle-step-title";
      titleEl.textContent = title;
      stepHead.appendChild(numEl);
      stepHead.appendChild(titleEl);
      stepEl.appendChild(stepHead);

      const descEl = document.createElement("div");
      descEl.className = "lifecycle-step-desc";
      descEl.textContent = desc;
      stepEl.appendChild(descEl);
      stepsWrap.appendChild(stepEl);
    }
    card.appendChild(stepsWrap);

    return card;
  }

  function isLiveTurnMounted(liveTurn) {
    return Boolean(
      liveTurn &&
      state.activeSessionId === liveTurn.sessionId &&
      liveTurn.dom &&
      liveTurn.dom.row &&
      liveTurn.dom.row.isConnected
    );
  }

  function renderLiveTools(liveTurn) {
    if (!isLiveTurnMounted(liveTurn) || !liveTurn.dom.toolsWrap) return;
    const wrap = liveTurn.dom.toolsWrap;
    wrap.replaceChildren();
    for (const t of liveTurn.tools) {
      wrap.appendChild(makeToolCard(t, { isLive: true }));
    }
  }

  function renderLiveContent(liveTurn) {
    if (!isLiveTurnMounted(liveTurn) || !liveTurn.dom.contentWrap) return;
    const wrap = liveTurn.dom.contentWrap;
    wrap.replaceChildren();
    if (liveTurn.text) {
      const mdEl = renderMarkdownToElement(liveTurn.text);
      const cursor = document.createElement("span");
      cursor.className = "stream-cursor";
      const lastChild = mdEl.lastElementChild;
      if (lastChild && lastChild.tagName === "P") {
        lastChild.appendChild(cursor);
      } else {
        mdEl.appendChild(cursor);
      }
      wrap.appendChild(mdEl);
    }
  }

  function scheduleLiveContentRender(liveTurn) {
    if (!isLiveTurnMounted(liveTurn) || liveTurn.renderScheduled) return;
    liveTurn.renderScheduled = true;
    window.requestAnimationFrame(() => {
      liveTurn.renderScheduled = false;
      if (state.liveTurn !== liveTurn || !isLiveTurnMounted(liveTurn)) return;
      const shouldScroll = isTranscriptNearBottom();
      renderLiveContent(liveTurn);
      if (shouldScroll) {
        el.transcript.scrollTop = el.transcript.scrollHeight;
      }
    });
  }

  function updateLiveStatusDom(liveTurn) {
    if (!isLiveTurnMounted(liveTurn)) return;
    if (liveTurn.dom.statusDot) {
      liveTurn.dom.statusDot.className = `live-pulse-dot phase-${liveTurn.phase || "running"}`;
    }
    if (liveTurn.dom.statusText) {
      liveTurn.dom.statusText.textContent = liveTurn.statusText || "Running agent turn...";
    }
    if (liveTurn.dom.statusTimer) {
      const sec = ((Date.now() - liveTurn.startedAt) / 1000).toFixed(1);
      liveTurn.dom.statusTimer.textContent = `${sec}s`;
    }
  }

  function tickLiveTimers() {
    const liveTurn = state.liveTurn;
    if (!liveTurn) return;
    const sec = ((Date.now() - liveTurn.startedAt) / 1000).toFixed(1);
    el.inflightIndicator.textContent = `${liveTurn.statusText || "Running agent turn..."} (${sec}s)`;
    if (!isLiveTurnMounted(liveTurn)) return;
    if (liveTurn.dom.statusTimer) {
      liveTurn.dom.statusTimer.textContent = `${sec}s`;
    }
    if (liveTurn.dom.toolsWrap) {
      const runningDurEls = liveTurn.dom.toolsWrap.querySelectorAll(
        ".tool-duration[data-tool-call-id]"
      );
      for (const node of runningDurEls) {
        const cid = node.dataset.toolCallId;
        const found = liveTurn.tools.find(
          (t) => t.toolCallId === cid && t.status === "running"
        );
        if (found && typeof found.startedAt === "number") {
          node.textContent = `${((Date.now() - found.startedAt) / 1000).toFixed(1)}s`;
        }
      }
    }
  }

  function makeLiveTurnRow(liveTurn) {
    const row = document.createElement("div");
    row.className = "message-row assistant";

    const bubble = document.createElement("div");
    bubble.className = "message-bubble live-bubble";

    const statusBar = document.createElement("div");
    statusBar.className = "live-status-bar";

    const statusLeft = document.createElement("div");
    statusLeft.className = "live-status-left";
    const statusDot = document.createElement("span");
    statusDot.className = `live-pulse-dot phase-${liveTurn.phase || "running"}`;
    const statusText = document.createElement("span");
    statusText.className = "live-status-text";
    statusText.textContent = liveTurn.statusText || "Running agent turn...";
    statusLeft.appendChild(statusDot);
    statusLeft.appendChild(statusText);

    const statusTimer = document.createElement("span");
    statusTimer.className = "live-status-timer";
    statusTimer.textContent = `${((Date.now() - liveTurn.startedAt) / 1000).toFixed(1)}s`;

    statusBar.appendChild(statusLeft);
    statusBar.appendChild(statusTimer);
    bubble.appendChild(statusBar);

    const toolsWrap = document.createElement("div");
    toolsWrap.className = "tool-timeline";
    bubble.appendChild(toolsWrap);

    const contentWrap = document.createElement("div");
    bubble.appendChild(contentWrap);

    row.appendChild(bubble);

    const meta = document.createElement("div");
    meta.className = "message-meta";
    const roleSpan = document.createElement("span");
    roleSpan.textContent = "Agent (live)";
    meta.appendChild(roleSpan);
    if (liveTurn.wokeActor) {
      const wake = document.createElement("span");
      wake.className = "wake-badge";
      wake.textContent = "Waking from MEMORY snapshot";
      meta.appendChild(wake);
    }
    row.appendChild(meta);

    liveTurn.dom = { row, statusDot, statusText, statusTimer, toolsWrap, contentWrap };
    return row;
  }

  function renderTranscript() {
    el.transcript.replaceChildren();
    const active = getActiveSession();

    if (!active) {
      if (state.liveTurn) {
        state.liveTurn.dom = null;
      }
      const box = document.createElement("div");
      box.className = "empty-state";
      const h2 = document.createElement("h2");
      h2.textContent = "Interactive Sandbox Agent with Zero-Wake History";
      const p = document.createElement("p");
      p.textContent =
        "Create a session to provision a gVisor sandbox actor. Browsing transcripts reads directly from SQLite in <1ms without waking suspended actors; sending a turn lazily resumes from its MEMORY snapshot.";
      box.appendChild(h2);
      box.appendChild(p);
      el.transcript.appendChild(box);
      return;
    }

    const hasLiveForActive = Boolean(
      state.liveTurn && state.liveTurn.sessionId === active.id
    );
    if (state.liveTurn && !hasLiveForActive) {
      state.liveTurn.dom = null;
    }
    if (state.activeMessages.length === 0 && !hasLiveForActive) {
      el.transcript.appendChild(makeSessionReadyCard(active));
      return;
    }

    for (const msg of state.activeMessages) {
      const row = document.createElement("div");
      row.className = `message-row ${msg.role === "user" ? "user" : "assistant"}`;

      const bubble = document.createElement("div");
      bubble.className = "message-bubble";
      if (msg.role === "user") {
        bubble.textContent = msg.content;
      } else {
        const toolsEl = makeToolsDetails(msg.trace && msg.trace.tool_events);
        if (toolsEl) {
          bubble.appendChild(toolsEl);
        }
        bubble.appendChild(renderMarkdownToElement(msg.content));
      }
      row.appendChild(bubble);

      const meta = document.createElement("div");
      meta.className = "message-meta";
      const roleSpan = document.createElement("span");
      roleSpan.textContent = msg.role === "user" ? "You" : "Agent";
      meta.appendChild(roleSpan);

      if (msg.role === "assistant") {
        const tracePill = makeInlineTracePill(msg.trace);
        if (tracePill) {
          meta.appendChild(tracePill);
        } else if (msg.latency_ms > 0) {
          const latSpan = document.createElement("span");
          latSpan.textContent = `turn: ${formatLatency(msg.latency_ms)}`;
          meta.appendChild(latSpan);
        }
      }
      if (msg.role === "assistant" && msg.woke_actor) {
        const wake = document.createElement("span");
        wake.className = "wake-badge";
        wake.textContent = "Woke from MEMORY snapshot";
        meta.appendChild(wake);
      }
      row.appendChild(meta);
      el.transcript.appendChild(row);
    }

    if (hasLiveForActive) {
      el.transcript.appendChild(makeLiveTurnRow(state.liveTurn));
      renderLiveTools(state.liveTurn);
      renderLiveContent(state.liveTurn);
      updateLiveStatusDom(state.liveTurn);
    }

    scrollTranscriptToBottom(true);
  }

  async function loadSessions() {
    try {
      const data = await apiFetch("/api/sessions");
      state.sessions = data.sessions || [];
      state.atespace = data.atespace || state.atespace;
      const defTpl = data.default_template || data.actor_template || state.defaultTemplate;
      if (defTpl) {
        state.defaultTemplate = defTpl;
        state.actorTemplate = defTpl;
      }
      syncTemplateSelect(data.available_templates, defTpl);
      state.modelName = data.model_name || state.modelName;
      if (data.idle_timeout_seconds) {
        state.idleTimeoutSeconds = data.idle_timeout_seconds;
      }
      if (data.inference_objective && !state.activeSessionId) {
        const optExists = Array.from(el.tierSelect.options).some(
          (o) => o.value === data.inference_objective
        );
        if (optExists) el.tierSelect.value = data.inference_objective;
      }
      renderSidebar();
      renderSessionHeader();
      renderTopTelemetry();
    } catch (err) {
      showError(`Failed to load sessions: ${err.message}`);
    }
  }

  async function selectSession(sessionId, { preserveError = false } = {}) {
    if (!preserveError) {
      clearError();
    }
    state.pendingDeleteId = null;
    state.activeSessionId = sessionId;
    const targetSessionId = state.activeSessionId;
    const reqSeq = ++state.selectRequestSeq;
    try {
      const data = await apiFetch(`/api/sessions/${encodeURIComponent(targetSessionId)}`);
      const sess = data.session;
      if (sess) {
        const idx = state.sessions.findIndex((s) => s.id === sess.id);
        if (idx >= 0) {
          state.sessions[idx] = { ...state.sessions[idx], ...sess };
        } else {
          state.sessions.unshift(sess);
        }
      }
      if (state.activeSessionId !== targetSessionId || state.selectRequestSeq !== reqSeq) {
        renderSidebar();
        return;
      }
      state.activeMessages = data.messages || [];
      if (sess) {
        const readMs = typeof data.read_ms === "number" ? data.read_ms : 0;
        if (
          formatStateLabel(sess.state) === "SUSPENDED" ||
          data.served_from === "sqlite_zero_wake"
        ) {
          el.telemetryZeroWake.textContent = `Zero-Wake History: ${readMs < 1 ? "0ms" : `${readMs.toFixed(1)}ms`}`;
          el.pillZeroWake.classList.remove("pill-hidden");
        }
      }
      renderSidebar();
      renderSessionHeader();
      renderTopTelemetry();
      renderTranscript();
    } catch (err) {
      if (
        state.activeSessionId === targetSessionId &&
        state.selectRequestSeq === reqSeq &&
        !preserveError
      ) {
        showError(`Failed to load session history: ${err.message}`);
      }
    }
  }

  async function createSession() {
    clearError();
    el.btnNewSession.disabled = true;
    try {
      const chosenTemplate = el.templateSelect.value || state.selectedTemplate || "";
      const reqBody = chosenTemplate ? { actor_template: chosenTemplate } : {};
      const sess = await apiFetch("/api/sessions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(reqBody),
      });
      if (sess.provisioning) {
        state.sessionProvisioning[sess.id] = sess.provisioning;
        if (sess.provisioning.model_name && !state.modelName) {
          state.modelName = sess.provisioning.model_name;
        }
      }
      state.sessions.unshift(sess);
      if (state.activeView !== "chat") setActiveView("chat");
      await selectSession(sess.id);
    } catch (err) {
      showError(`Failed to create session: ${err.message}`);
    } finally {
      el.btnNewSession.disabled = false;
    }
  }

  async function deleteSession(sessionId) {
    clearError();
    try {
      await apiFetch(`/api/sessions/${encodeURIComponent(sessionId)}`, {
        method: "DELETE",
      });
      delete state.sessionProvisioning[sessionId];
      state.sessions = state.sessions.filter((s) => s.id !== sessionId);
      if (state.activeSessionId === sessionId) {
        state.activeSessionId = null;
        state.activeMessages = [];
        el.pillZeroWake.classList.add("pill-hidden");
      }
      renderSidebar();
      renderSessionHeader();
      renderTopTelemetry();
      renderTranscript();
    } catch (err) {
      showError(`Failed to delete session: ${err.message}`);
    }
  }

  async function suspendSessionById(sessionId) {
    if (!sessionId) return;
    clearError();
    try {
      const data = await apiFetch(
        `/api/sessions/${encodeURIComponent(sessionId)}/suspend`,
        { method: "POST" }
      );
      if (data.session) {
        const idx = state.sessions.findIndex((s) => s.id === sessionId);
        if (idx >= 0) state.sessions[idx] = { ...state.sessions[idx], ...data.session };
      }
      renderSidebar();
      renderSessionHeader();
      renderTopTelemetry();
      if (typeof G.renderDashboard === "function") G.renderDashboard();
    } catch (err) {
      showError(`Failed to suspend actor: ${err.message}`);
    } finally {
      renderSessionHeader();
    }
  }

  async function suspendActiveSession() {
    const active = getActiveSession();
    if (!active) return;
    el.btnSuspendNow.disabled = true;
    await suspendSessionById(active.id);
  }

  function setSendingState(sending) {
    state.sending = sending;
    el.promptInput.disabled = sending || !state.activeSessionId;
    el.btnSend.disabled = sending || !state.activeSessionId;
    el.chipCloneBench.disabled = sending;
    el.chipWarmResume.disabled = sending;
    renderSessionHeader();

    if (sending) {
      state.sendStartedAt = Date.now();
      const updateElapsed = () => {
        if (state.liveTurn) {
          tickLiveTimers();
          return;
        }
        const sec = ((Date.now() - state.sendStartedAt) / 1000).toFixed(1);
        el.inflightIndicator.textContent = `Running agent turn... ${sec}s`;
      };
      updateElapsed();
      state.sendTimerId = window.setInterval(updateElapsed, 200);
    } else {
      if (state.sendTimerId !== null) {
        window.clearInterval(state.sendTimerId);
        state.sendTimerId = null;
      }
      el.inflightIndicator.textContent = "";
    }
  }

  function upsertActiveMessage(msg) {
    if (!msg) return;
    if (msg.id !== undefined && msg.id !== null) {
      const existingIdx = state.activeMessages.findIndex((m) => m && m.id === msg.id);
      if (existingIdx >= 0) {
        state.activeMessages[existingIdx] = msg;
        return;
      }
    }
    state.activeMessages.push(msg);
  }

  function applyTurnDonePayload(targetSessionId, data) {
    state.liveTurn = null;
    if (data.session) {
      const idx = state.sessions.findIndex((s) => s.id === data.session.id);
      if (idx >= 0) {
        state.sessions[idx] = { ...state.sessions[idx], ...data.session };
      }
    }
    if (state.activeSessionId === targetSessionId) {
      state.activeMessages = state.activeMessages.filter((m) => m.id !== -1);
      if (data.user_message) upsertActiveMessage(data.user_message);
      if (data.assistant_message) {
        if (data.trace && !data.assistant_message.trace) {
          data.assistant_message.trace = data.trace;
        }
        upsertActiveMessage(data.assistant_message);
      }
      renderTranscript();
    }
    renderSidebar();
    renderSessionHeader();
    renderTopTelemetry();
  }

  async function sendPrompt(overrideText) {
    clearError();
    if (!state.activeSessionId) {
      await createSession();
      if (!state.activeSessionId) return;
    }
    const content = (overrideText !== undefined ? overrideText : el.promptInput.value).trim();
    if (!content || state.sending) return;

    const targetSessionId = state.activeSessionId;
    const activeSess = getActiveSession();
    const isSuspended =
      !activeSess ||
      formatStateLabel(activeSess.state) === "SUSPENDED" ||
      formatStateLabel(activeSess.state) === "SUSPENDING";
    el.promptInput.value = "";
    el.pillZeroWake.classList.add("pill-hidden");

    const tempMsg = {
      id: -1,
      session_id: targetSessionId,
      role: "user",
      content,
      latency_ms: 0,
      woke_actor: 0,
    };
    const liveTurn = {
      sessionId: targetSessionId,
      startedAt: Date.now(),
      phase: isSuspended ? "waking" : "running",
      statusText: isSuspended
        ? "Waking actor from MEMORY snapshot..."
        : "Sending prompt to actor...",
      workerPod: "",
      node: "",
      wokeActor: isSuspended,
      tools: [],
      toolSeq: 0,
      text: "",
      renderScheduled: false,
      dom: null,
    };
    state.activeMessages.push(tempMsg);
    state.liveTurn = liveTurn;
    renderTranscript();
    setSendingState(true);

    try {
      const resp = await fetch(
        `/api/sessions/${encodeURIComponent(targetSessionId)}/messages`,
        {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            Accept: "text/event-stream",
            "X-Gateway-Request": "1",
          },
          body: JSON.stringify({
            content,
            inference_objective: el.tierSelect.value,
          }),
        }
      );

      if (!resp.ok) {
        let errData = null;
        try {
          errData = await resp.json();
        } catch (_err) {
          errData = null;
        }
        const detail = errData && (errData.error || errData.detail);
        throw new Error(detail || `HTTP ${resp.status}`);
      }

      const contentType = (resp.headers.get("content-type") || "").toLowerCase();
      if (!contentType.includes("text/event-stream")) {
        const data = await resp.json();
        applyTurnDonePayload(targetSessionId, data);
        return;
      }

      let streamError = null;
      let completedPayload = null;

      await parseSSEStream(resp, (eventName, ev) => {
        if (!ev || typeof ev !== "object") return;
        if (eventName === "turn.started") {
          liveTurn.wokeActor = Boolean(ev.woke_actor);
          if (ev.session) {
            const idx = state.sessions.findIndex((s) => s.id === ev.session.id);
            if (idx >= 0) {
              state.sessions[idx] = { ...state.sessions[idx], ...ev.session };
            }
            renderSidebar();
            renderSessionHeader();
            renderTopTelemetry();
          }
          return;
        }
        if (eventName === "turn.status") {
          if (ev.phase) liveTurn.phase = ev.phase;
          if (ev.message) liveTurn.statusText = ev.message;
          if (ev.worker_pod) liveTurn.workerPod = ev.worker_pod;
          if (ev.node) liveTurn.node = ev.node;
          updateLiveStatusDom(liveTurn);
          return;
        }
        if (eventName === "tool.progress") {
          const toolName = ev.tool || "tool";
          const evStatus = ev.status || "running";
          let existing = null;
          let cid = ev.toolCallId || "";

          if (cid) {
            existing = liveTurn.tools.find((t) => t.toolCallId === cid) || null;
          } else if (evStatus !== "running") {
            // Match non-running tool events without toolCallId to the latest matching active call.
            for (let i = liveTurn.tools.length - 1; i >= 0; i -= 1) {
              const candidate = liveTurn.tools[i];
              if (candidate.status === "running" && candidate.tool === toolName) {
                existing = candidate;
                cid = candidate.toolCallId;
                break;
              }
            }
          }

          if (existing) {
            if (ev.label !== undefined && ev.label !== null) existing.label = ev.label;
            existing.status = evStatus;
            if (typeof ev.duration_ms === "number") existing.duration_ms = ev.duration_ms;
            if (ev.is_error !== undefined) existing.is_error = Boolean(ev.is_error);
          } else if (liveTurn.tools.length < MAX_TOOL_EVENTS) {
            if (!cid) {
              liveTurn.toolSeq = (liveTurn.toolSeq || 0) + 1;
              cid = `tool-${liveTurn.toolSeq}`;
              while (liveTurn.tools.some((t) => t.toolCallId === cid)) {
                liveTurn.toolSeq += 1;
                cid = `tool-${liveTurn.toolSeq}`;
              }
            }
            liveTurn.tools.push({
              toolCallId: cid,
              tool: toolName,
              label: ev.label || "",
              status: evStatus,
              duration_ms: typeof ev.duration_ms === "number" ? ev.duration_ms : null,
              is_error: Boolean(ev.is_error),
              startedAt: Date.now(),
            });
          } else {
            return;
          }

          if (isLiveTurnMounted(liveTurn)) {
            const shouldScroll = isTranscriptNearBottom();
            renderLiveTools(liveTurn);
            if (shouldScroll) scrollTranscriptToBottom(true);
          }
          return;
        }
        if (eventName === "assistant.delta") {
          if (typeof ev.delta === "string" && ev.delta) {
            liveTurn.text += ev.delta;
            scheduleLiveContentRender(liveTurn);
          }
          return;
        }
        if (eventName === "turn.done") {
          completedPayload = ev;
          return;
        }
        if (eventName === "turn.error") {
          const detail = ev.detail ? `: ${ev.detail}` : "";
          streamError = new Error(`${ev.error || "Actor turn failed"}${detail}`);
        }
      });

      if (streamError) {
        throw streamError;
      }
      if (completedPayload) {
        applyTurnDonePayload(targetSessionId, completedPayload);
      } else {
        state.liveTurn = null;
        if (state.activeSessionId === targetSessionId) {
          await selectSession(targetSessionId, { preserveError: true });
        }
      }
    } catch (err) {
      state.liveTurn = null;
      showError(`Turn failed: ${err.message}`);
      if (state.activeSessionId === targetSessionId) {
        await selectSession(targetSessionId, { preserveError: true });
      }
    } finally {
      state.liveTurn = null;
      setSendingState(false);
      if (typeof G.pollAll === "function") G.pollAll();
    }
  }

  Object.assign(G, {
    renderSidebar,
    renderSessionHeader,
    renderTranscript,
    loadSessions,
    selectSession,
    createSession,
    deleteSession,
    suspendSessionById,
    suspendActiveSession,
    sendPrompt,
  });
})();

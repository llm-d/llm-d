(() => {
  "use strict";

  const G = window.GatewayUI;
  const {
    state,
    el,
    clearError,
    syncTemplateSelect,
    renderTopTelemetry,
    renderSidebar,
    renderSessionHeader,
    renderDashboard,
    loadSessions,
    createSession,
    suspendActiveSession,
    sendPrompt,
    apiFetch,
    setActiveView,
  } = G;

  let pollInFlight = false;

  async function pollTraces() {
    try {
      const qs = state.dashSessionFilter
        ? `?session_id=${encodeURIComponent(state.dashSessionFilter)}`
        : "";
      const data = await apiFetch(`/api/traces${qs}`);
      state.traces = data;
      if (state.activeView === "dashboard") {
        renderDashboard();
      }
    } catch (_err) {
      // Keep existing trace view on transient error.
    }
  }

  async function pollTelemetry() {
    try {
      const data = await apiFetch("/api/telemetry");
      state.telemetry = data;
      if (data.atespace) state.atespace = data.atespace;
      const defTpl = data.default_template || data.actor_template || state.defaultTemplate;
      if (defTpl) {
        state.defaultTemplate = defTpl;
        state.actorTemplate = defTpl;
      }
      if (Array.isArray(data.available_templates)) {
        syncTemplateSelect(data.available_templates, defTpl);
      }
      if (data.model_name) state.modelName = data.model_name;
      if (data.idle_timeout_seconds) state.idleTimeoutSeconds = data.idle_timeout_seconds;
      if (Array.isArray(data.sessions)) {
        state.sessions = data.sessions;
      }
      renderSidebar();
      renderSessionHeader();
      renderTopTelemetry();
      if (state.activeView === "dashboard") {
        renderDashboard();
      }
    } catch (_err) {
      // Keep existing UI state on transient telemetry poll error.
    }
  }

  async function pollAll({ force = false } = {}) {
    if (!force && document.hidden) return;
    if (pollInFlight) return;
    pollInFlight = true;
    try {
      const tasks = [pollTelemetry()];
      if (state.activeView === "dashboard") {
        tasks.push(pollTraces());
      }
      await Promise.all(tasks);
    } finally {
      pollInFlight = false;
    }
  }

  G.pollTraces = pollTraces;
  G.pollTelemetry = pollTelemetry;
  G.pollAll = pollAll;

  // Wire event listeners (zero inline onclick attributes).
  el.templateSelect.addEventListener("change", () => {
    state.selectedTemplate = el.templateSelect.value;
  });
  el.btnViewChat.addEventListener("click", () => setActiveView("chat"));
  el.btnViewDashboard.addEventListener("click", () => setActiveView("dashboard"));
  el.btnDashRefresh.addEventListener("click", () => pollAll({ force: true }));
  el.dashSessionFilter.addEventListener("change", () => {
    state.dashSessionFilter = el.dashSessionFilter.value;
    pollTraces();
    renderDashboard();
  });
  el.btnNewSession.addEventListener("click", () => createSession());
  el.btnSuspendNow.addEventListener("click", () => suspendActiveSession());
  el.btnDismissError.addEventListener("click", () => clearError());
  el.btnSend.addEventListener("click", () => sendPrompt());
  el.chipCloneBench.addEventListener("click", () =>
    sendPrompt(el.chipCloneBench.dataset.prompt || "")
  );
  el.chipWarmResume.addEventListener("click", () =>
    sendPrompt(el.chipWarmResume.dataset.prompt || "")
  );
  el.promptInput.addEventListener("keydown", (evt) => {
    if (evt.key === "Enter" && !evt.shiftKey) {
      evt.preventDefault();
      sendPrompt();
    }
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      pollAll();
    }
  });

  // Initial boot (honor ?view=dashboard deep link).
  const initialView = new URLSearchParams(window.location.search).get("view");
  if (initialView === "dashboard") {
    setActiveView("dashboard");
  }
  loadSessions().then(() => pollAll({ force: true }));
  window.setInterval(() => {
    pollAll();
  }, 3000);
})();

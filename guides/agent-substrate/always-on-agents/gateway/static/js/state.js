(() => {
  "use strict";

  const G = (window.GatewayUI = window.GatewayUI || {});

  const state = {
    sessions: [],
    activeSessionId: null,
    activeMessages: [],
    pendingDeleteId: null,
    selectRequestSeq: 0,
    sending: false,
    sendStartedAt: 0,
    sendTimerId: null,
    liveTurn: null,
    sessionProvisioning: {},
    telemetry: null,
    traces: null,
    activeView: "chat",
    dashSessionFilter: "",
    atespace: "",
    actorTemplate: "",
    defaultTemplate: "",
    availableTemplates: [],
    selectedTemplate: "",
    templatesSignature: "",
    modelName: "",
    idleTimeoutSeconds: 60,
  };

  const el = {
    atespaceLabel: document.getElementById("atespace-label"),
    btnViewChat: document.getElementById("btn-view-chat"),
    btnViewDashboard: document.getElementById("btn-view-dashboard"),
    telemetryActorState: document.getElementById("telemetry-actor-state"),
    telemetryVllmHit: document.getElementById("telemetry-vllm-hit"),
    telemetryVllmOffload: document.getElementById("telemetry-vllm-offload"),
    pillZeroWake: document.getElementById("pill-zero-wake"),
    telemetryZeroWake: document.getElementById("telemetry-zero-wake"),
    templateSelect: document.getElementById("template-select"),
    btnNewSession: document.getElementById("btn-new-session"),
    sidebarCounts: document.getElementById("sidebar-counts"),
    sidebarIdlePolicy: document.getElementById("sidebar-idle-policy"),
    sessionList: document.getElementById("session-list"),
    chatHeader: document.getElementById("chat-header"),
    chatComposer: document.getElementById("chat-composer"),
    activeSessionTitle: document.getElementById("active-session-title"),
    activeSessionSub: document.getElementById("active-session-sub"),
    btnSuspendNow: document.getElementById("btn-suspend-now"),
    errorBanner: document.getElementById("error-banner"),
    errorBannerText: document.getElementById("error-banner-text"),
    btnDismissError: document.getElementById("btn-dismiss-error"),
    transcript: document.getElementById("transcript"),
    chipCloneBench: document.getElementById("chip-clone-bench"),
    chipWarmResume: document.getElementById("chip-warm-resume"),
    promptInput: document.getElementById("prompt-input"),
    btnSend: document.getElementById("btn-send"),
    tierSelect: document.getElementById("tier-select"),
    inflightIndicator: document.getElementById("inflight-indicator"),
    dashboardPane: document.getElementById("dashboard-pane"),
    dashRefreshMeta: document.getElementById("dash-refresh-meta"),
    dashSessionFilter: document.getElementById("dash-session-filter"),
    btnDashRefresh: document.getElementById("btn-dash-refresh"),
    dashFleetMeta: document.getElementById("dash-fleet-meta"),
    dashFleetBody: document.getElementById("dash-fleet-body"),
    dashLatencyMeta: document.getElementById("dash-latency-meta"),
    dashLatencyKpis: document.getElementById("dash-latency-kpis"),
    dashLatencyBars: document.getElementById("dash-latency-bars"),
    dashVllmMeta: document.getElementById("dash-vllm-meta"),
    dashVllmKpis: document.getElementById("dash-vllm-kpis"),
    dashCallsMeta: document.getElementById("dash-calls-meta"),
    dashCallsBody: document.getElementById("dash-calls-body"),
  };

  function showError(msg) {
    el.errorBannerText.textContent = msg;
    el.errorBanner.classList.remove("hidden");
  }

  function clearError() {
    el.errorBannerText.textContent = "";
    el.errorBanner.classList.add("hidden");
  }

  function formatStateLabel(raw) {
    const s = String(raw || "ACTOR_STATE_UNKNOWN");
    return s.replace(/^ACTOR_STATE_/, "");
  }

  function stateCssClass(raw) {
    const short = formatStateLabel(raw);
    if (short === "RUNNING") return "state-running";
    if (short === "SUSPENDED" || short === "SUSPENDING") return "state-suspended";
    if (short === "RESUMING") return "state-resuming";
    if (short === "CRASHED") return "state-crashed";
    return "state-unknown";
  }

  function formatBytes(bytes) {
    if (typeof bytes !== "number" || !Number.isFinite(bytes)) return "--";
    if (bytes === 0) return "0 B";
    const units = ["B", "KiB", "MiB", "GiB", "TiB"];
    let idx = 0;
    let val = bytes;
    while (val >= 1024 && idx < units.length - 1) {
      val /= 1024;
      idx += 1;
    }
    return `${val >= 100 ? val.toFixed(0) : val.toFixed(1)} ${units[idx]}`;
  }

  function formatLatency(ms) {
    if (typeof ms !== "number" || !Number.isFinite(ms)) return "N/A";
    if (ms >= 1000) return `${(ms / 1000).toFixed(2)}s`;
    return `${ms.toFixed(1)}ms`;
  }

  function formatShortTime(epochSec) {
    if (typeof epochSec !== "number" || !Number.isFinite(epochSec)) return "N/A";
    const d = new Date(epochSec * 1000);
    return d.toLocaleTimeString([], {
      hour12: false,
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  }

  function formatOptInt(val) {
    if (typeof val !== "number" || !Number.isFinite(val)) return "N/A";
    return Math.round(val).toLocaleString();
  }

  function makeInlineTracePill(trace) {
    if (
      !trace ||
      typeof trace.turn_server_ms !== "number" ||
      !Number.isFinite(trace.turn_server_ms)
    ) {
      return null;
    }
    const pill = document.createElement("span");
    pill.className = "trace-pill";

    const total = document.createElement("span");
    total.textContent = `Total ${formatLatency(trace.total_ms)}`;
    pill.appendChild(total);

    const sep1 = document.createElement("span");
    sep1.textContent = "|";
    pill.appendChild(sep1);

    const resumeSeg = document.createElement("span");
    resumeSeg.className = "trace-seg-label";
    const resumeDot = document.createElement("span");
    resumeDot.className = "seg-dot seg-dot-resume";
    resumeSeg.appendChild(resumeDot);
    resumeSeg.appendChild(
      document.createTextNode(`Resume ${formatLatency(trace.actor_resume_ms)}`)
    );
    pill.appendChild(resumeSeg);

    const sep2 = document.createElement("span");
    sep2.textContent = "|";
    pill.appendChild(sep2);

    const infSeg = document.createElement("span");
    infSeg.className = "trace-seg-label";
    const infDot = document.createElement("span");
    infDot.className = "seg-dot seg-dot-inference";
    infSeg.appendChild(infDot);
    const callPart =
      typeof trace.llm_call_count === "number"
        ? ` (${trace.llm_call_count} call${trace.llm_call_count === 1 ? "" : "s"})`
        : "";
    infSeg.appendChild(
      document.createTextNode(`llm-d ${formatLatency(trace.inference_ms)}${callPart}`)
    );
    pill.appendChild(infSeg);

    const sep3 = document.createElement("span");
    sep3.textContent = "|";
    pill.appendChild(sep3);

    const execSeg = document.createElement("span");
    execSeg.className = "trace-seg-label";
    const execDot = document.createElement("span");
    execDot.className = "seg-dot seg-dot-exec";
    execSeg.appendChild(execDot);
    execSeg.appendChild(
      document.createTextNode(`Tools ${formatLatency(trace.actor_exec_ms)}`)
    );
    pill.appendChild(execSeg);

    return pill;
  }

  function makeKpiCard(label, value, sub) {
    const card = document.createElement("div");
    card.className = "kpi-card";
    const lbl = document.createElement("div");
    lbl.className = "kpi-label";
    lbl.textContent = label;
    const val = document.createElement("div");
    val.className = "kpi-value";
    val.textContent = value;
    card.appendChild(lbl);
    card.appendChild(val);
    if (sub) {
      const subEl = document.createElement("div");
      subEl.className = "kpi-sub";
      subEl.textContent = sub;
      subEl.title = sub;
      card.appendChild(subEl);
    }
    return card;
  }

  function makeFinishBadge(reason) {
    const span = document.createElement("span");
    const val = reason ? String(reason) : "N/A";
    let cls = "finish-other";
    if (val === "stop") cls = "finish-stop";
    else if (val === "tool_calls") cls = "finish-tool";
    span.className = `finish-badge ${cls}`;
    span.textContent = val;
    return span;
  }

  function makeStateBadge(rawState) {
    const badge = document.createElement("span");
    badge.className = `state-badge ${stateCssClass(rawState)}`;
    const dot = document.createElement("span");
    dot.className = "state-dot";
    badge.appendChild(dot);
    badge.appendChild(document.createTextNode(formatStateLabel(rawState)));
    return badge;
  }

  /* Safe DOM-only inline markdown renderer using createElement and textContent. */
  function appendInlineMarkdown(parent, text) {
    const pattern = /(`[^`]+`|\*\*[^*]+\*\*|\*[^*]+\*)/g;
    let lastIndex = 0;
    let match;
    while ((match = pattern.exec(text)) !== null) {
      if (match.index > lastIndex) {
        parent.appendChild(
          document.createTextNode(text.slice(lastIndex, match.index))
        );
      }
      const token = match[0];
      if (token.startsWith("`") && token.endsWith("`")) {
        const code = document.createElement("code");
        code.textContent = token.slice(1, -1);
        parent.appendChild(code);
      } else if (token.startsWith("**") && token.endsWith("**")) {
        const strong = document.createElement("strong");
        strong.textContent = token.slice(2, -2);
        parent.appendChild(strong);
      } else if (token.startsWith("*") && token.endsWith("*")) {
        const em = document.createElement("em");
        em.textContent = token.slice(1, -1);
        parent.appendChild(em);
      }
      lastIndex = pattern.lastIndex;
    }
    if (lastIndex < text.length) {
      parent.appendChild(document.createTextNode(text.slice(lastIndex)));
    }
  }

  function splitTableRow(line) {
    let trimmed = line.trim();
    if (trimmed.startsWith("|")) trimmed = trimmed.slice(1);
    if (trimmed.endsWith("|")) trimmed = trimmed.slice(0, -1);
    return trimmed.split("|").map((c) => c.trim());
  }

  function isTableSeparator(line) {
    const cells = splitTableRow(line);
    return cells.length > 0 && cells.every((c) => /^:?-{3,}:?$/.test(c));
  }

  function renderMarkdownToElement(text) {
    const root = document.createElement("div");
    root.className = "md-content";
    const lines = String(text || "").replace(/\r\n/g, "\n").split("\n");
    let i = 0;

    while (i < lines.length) {
      const line = lines[i];

      if (line.trimStart().startsWith("```")) {
        const lang = line.trimStart().slice(3).trim();
        const codeLines = [];
        i += 1;
        while (i < lines.length && !lines[i].trimStart().startsWith("```")) {
          codeLines.push(lines[i]);
          i += 1;
        }
        if (i < lines.length) i += 1;
        const pre = document.createElement("pre");
        if (lang) {
          const langTag = document.createElement("span");
          langTag.className = "md-code-lang";
          langTag.textContent = lang;
          pre.appendChild(langTag);
        }
        const code = document.createElement("code");
        code.textContent = codeLines.join("\n");
        pre.appendChild(code);
        root.appendChild(pre);
        continue;
      }

      if (!line.trim()) {
        i += 1;
        continue;
      }

      const headingMatch = line.match(/^(#{1,3})\s+(.*)$/);
      if (headingMatch) {
        const level = headingMatch[1].length;
        const h = document.createElement(`h${level}`);
        appendInlineMarkdown(h, headingMatch[2]);
        root.appendChild(h);
        i += 1;
        continue;
      }

      if (line.includes("|") && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
        const headerCells = splitTableRow(line);
        i += 2;
        const bodyRows = [];
        while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
          bodyRows.push(splitTableRow(lines[i]));
          i += 1;
        }
        const wrap = document.createElement("div");
        wrap.className = "md-table-wrap";
        const table = document.createElement("table");
        const thead = document.createElement("thead");
        const trHead = document.createElement("tr");
        for (const hCell of headerCells) {
          const th = document.createElement("th");
          appendInlineMarkdown(th, hCell);
          trHead.appendChild(th);
        }
        thead.appendChild(trHead);
        table.appendChild(thead);

        const tbody = document.createElement("tbody");
        for (const row of bodyRows) {
          const tr = document.createElement("tr");
          for (let c = 0; c < headerCells.length; c += 1) {
            const td = document.createElement("td");
            appendInlineMarkdown(td, row[c] || "");
            tr.appendChild(td);
          }
          tbody.appendChild(tr);
        }
        table.appendChild(tbody);
        wrap.appendChild(table);
        root.appendChild(wrap);
        continue;
      }

      if (/^\s*[-*]\s+/.test(line)) {
        const ul = document.createElement("ul");
        while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
          const li = document.createElement("li");
          appendInlineMarkdown(li, lines[i].replace(/^\s*[-*]\s+/, ""));
          ul.appendChild(li);
          i += 1;
        }
        root.appendChild(ul);
        continue;
      }

      if (/^\s*\d+\.\s+/.test(line)) {
        const ol = document.createElement("ol");
        while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
          const li = document.createElement("li");
          appendInlineMarkdown(li, lines[i].replace(/^\s*\d+\.\s+/, ""));
          ol.appendChild(li);
          i += 1;
        }
        root.appendChild(ol);
        continue;
      }

      const paraLines = [];
      while (
        i < lines.length &&
        lines[i].trim() &&
        !lines[i].trimStart().startsWith("```") &&
        !/^#{1,3}\s+/.test(lines[i]) &&
        !/^\s*[-*]\s+/.test(lines[i]) &&
        !/^\s*\d+\.\s+/.test(lines[i])
      ) {
        if (lines[i].includes("|") && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
          break;
        }
        paraLines.push(lines[i]);
        i += 1;
      }
      const p = document.createElement("p");
      appendInlineMarkdown(p, paraLines.join(" "));
      root.appendChild(p);
    }

    return root;
  }

  function getActiveSession() {
    return state.sessions.find((s) => s.id === state.activeSessionId) || null;
  }

  function syncTemplateSelect(templates, defaultTemplate) {
    const defName = defaultTemplate || state.defaultTemplate || state.actorTemplate || "";
    if (defName) {
      state.defaultTemplate = defName;
      state.actorTemplate = defName;
    }
    const rawList =
      Array.isArray(templates) && templates.length > 0
        ? templates
        : defName
          ? [{ name: defName, ready: true, error: "", image_name: "", model_name: "" }]
          : [];
    const list = rawList.filter((t) => t && typeof t.name === "string" && t.name.trim());
    state.availableTemplates = list;

    const sig = list
      .map(
        (t) =>
          `${t.name}|${t.ready === false ? "0" : "1"}|${t.error || ""}|${t.image_name || ""}|${t.model_name || ""}`
      )
      .join(";");
    if (sig === state.templatesSignature && el.templateSelect.options.length > 0) {
      return;
    }
    state.templatesSignature = sig;

    const prev = state.selectedTemplate || el.templateSelect.value || "";
    el.templateSelect.replaceChildren();
    for (const tpl of list) {
      const opt = document.createElement("option");
      opt.value = tpl.name;
      let label = tpl.name;
      if (tpl.ready === false) {
        opt.disabled = true;
        label += tpl.error ? " (error)" : " (building)";
        if (tpl.error) opt.title = tpl.error;
      } else if (tpl.image_name) {
        opt.title = tpl.model_name
          ? `${tpl.image_name} (${tpl.model_name})`
          : tpl.image_name;
      }
      opt.textContent = label;
      el.templateSelect.appendChild(opt);
    }

    const prevEntry = list.find((t) => t.name === prev && t.ready !== false);
    const defEntry = list.find((t) => t.name === defName && t.ready !== false);
    const firstReady = list.find((t) => t.ready !== false);
    const chosen =
      (prevEntry && prevEntry.name) ||
      (defEntry && defEntry.name) ||
      (firstReady && firstReady.name) ||
      (list[0] && list[0].name) ||
      "";
    if (chosen) {
      el.templateSelect.value = chosen;
    }
    state.selectedTemplate = el.templateSelect.value || chosen;
  }

  function renderTopTelemetry() {
    const active = getActiveSession();
    if (state.atespace) {
      const activeTpl =
        (active && active.actor_template) || state.defaultTemplate || state.actorTemplate;
      const tplPart = activeTpl ? ` · runtime: ${activeTpl}` : "";
      el.atespaceLabel.textContent = `atespace: ${state.atespace}${tplPart} · model: ${state.modelName || "default"}`;
    }
    el.sidebarIdlePolicy.textContent = `idle: ${Math.round(state.idleTimeoutSeconds)}s`;

    if (active) {
      const shortState = formatStateLabel(active.state);
      const extra =
        active.inflight > 0
          ? " (in flight)"
          : active.idle_seconds_remaining !== null && active.idle_seconds_remaining !== undefined
            ? ` (${Math.ceil(active.idle_seconds_remaining)}s)`
            : "";
      el.telemetryActorState.textContent = `${active.actor_name}: ${shortState}${extra}`;
    } else {
      const counts = (state.telemetry && state.telemetry.actor_counts) || {};
      const running = counts.ACTOR_STATE_RUNNING || 0;
      const suspended = counts.ACTOR_STATE_SUSPENDED || 0;
      el.telemetryActorState.textContent = `${running} running / ${suspended} suspended`;
    }

    const vllm = state.telemetry && state.telemetry.vllm;
    if (vllm && vllm.pods_scraped > 0) {
      if (vllm.prefix_cache_hit_pct !== null && vllm.prefix_cache_hit_pct !== undefined) {
        el.telemetryVllmHit.textContent = `${vllm.prefix_cache_hit_pct.toFixed(1)}% (${Math.round(vllm.prefix_cache_hits_total)}/${Math.round(vllm.prefix_cache_queries_total)})`;
      } else {
        el.telemetryVllmHit.textContent = `0 queries (${vllm.pods_scraped} pods)`;
      }
      el.telemetryVllmOffload.textContent = `CPU->GPU ${formatBytes(vllm.kv_offload_cpu_to_gpu_bytes)} · GPU->CPU ${formatBytes(vllm.kv_offload_gpu_to_cpu_bytes)}`;
    } else if (vllm && vllm.error) {
      el.telemetryVllmHit.textContent = "n/a";
      el.telemetryVllmOffload.textContent = "n/a";
    }
  }

  async function apiFetch(url, options = {}) {
    const mergedHeaders = {
      "X-Gateway-Request": "1",
      ...(options.headers || {}),
    };
    const resp = await fetch(url, { ...options, headers: mergedHeaders });
    let data = null;
    try {
      data = await resp.json();
    } catch (_err) {
      data = null;
    }
    if (!resp.ok) {
      const detail = data && (data.error || data.detail);
      throw new Error(detail || `HTTP ${resp.status}`);
    }
    return data;
  }

  function dispatchSSEBlock(block, onEvent) {
    if (!block || !block.trim()) return;
    const lines = block.split(/\r?\n/);
    let eventName = "message";
    const dataLines = [];
    for (const line of lines) {
      if (!line || line.startsWith(":")) continue;
      if (line.startsWith("event:")) {
        eventName = line.slice(6).trim() || "message";
      } else if (line.startsWith("data:")) {
        let val = line.slice(5);
        if (val.startsWith(" ")) val = val.slice(1);
        dataLines.push(val);
      }
    }
    if (dataLines.length === 0) return;
    const rawData = dataLines.join("\n");
    let parsed = null;
    try {
      parsed = JSON.parse(rawData);
    } catch (_err) {
      parsed = { raw: rawData };
    }
    onEvent(eventName, parsed);
  }

  async function parseSSEStream(resp, onEvent) {
    if (!resp.body || typeof resp.body.getReader !== "function") {
      const text = await resp.text();
      const blocks = text.split(/\r?\n\r?\n/);
      for (const block of blocks) {
        dispatchSSEBlock(block, onEvent);
      }
      return;
    }
    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buf = "";
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      const parts = buf.split(/\r?\n\r?\n/);
      buf = parts.pop() || "";
      for (const block of parts) {
        dispatchSSEBlock(block, onEvent);
      }
    }
    buf += decoder.decode();
    if (buf.trim()) {
      dispatchSSEBlock(buf, onEvent);
    }
  }

  function setActiveView(view) {
    state.activeView = view === "dashboard" ? "dashboard" : "chat";
    const isDash = state.activeView === "dashboard";
    el.btnViewChat.classList.toggle("active", !isDash);
    el.btnViewChat.setAttribute("aria-selected", String(!isDash));
    el.btnViewDashboard.classList.toggle("active", isDash);
    el.btnViewDashboard.setAttribute("aria-selected", String(isDash));

    el.chatHeader.classList.toggle("pane-hidden", isDash);
    el.transcript.classList.toggle("pane-hidden", isDash);
    el.chatComposer.classList.toggle("pane-hidden", isDash);
    el.dashboardPane.classList.toggle("pane-hidden", !isDash);

    if (isDash) {
      if (typeof G.pollTraces === "function") G.pollTraces();
      if (typeof G.renderDashboard === "function") G.renderDashboard();
    }
  }

  Object.assign(G, {
    state,
    el,
    showError,
    clearError,
    formatStateLabel,
    stateCssClass,
    formatBytes,
    formatLatency,
    formatShortTime,
    formatOptInt,
    makeInlineTracePill,
    makeKpiCard,
    makeFinishBadge,
    makeStateBadge,
    renderMarkdownToElement,
    getActiveSession,
    syncTemplateSelect,
    renderTopTelemetry,
    apiFetch,
    parseSSEStream,
    setActiveView,
  });
})();

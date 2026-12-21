(() => {
  "use strict";

  const G = window.GatewayUI;
  const {
    state,
    el,
    formatStateLabel,
    formatBytes,
    formatLatency,
    formatShortTime,
    formatOptInt,
    makeKpiCard,
    makeFinishBadge,
    makeStateBadge,
  } = G;

  function syncDashSessionFilter() {
    const prev = state.dashSessionFilter;
    el.dashSessionFilter.replaceChildren();
    const allOpt = document.createElement("option");
    allOpt.value = "";
    allOpt.textContent = "All sessions";
    el.dashSessionFilter.appendChild(allOpt);

    let foundPrev = prev === "";
    for (const sess of state.sessions) {
      const opt = document.createElement("option");
      opt.value = sess.id;
      opt.textContent = `${sess.id} (${sess.actor_name})`;
      el.dashSessionFilter.appendChild(opt);
      if (sess.id === prev) foundPrev = true;
    }
    if (!foundPrev) {
      state.dashSessionFilter = "";
    }
    el.dashSessionFilter.value = state.dashSessionFilter;
  }

  function renderDashboardFleet() {
    el.dashFleetBody.replaceChildren();
    const filterId = state.dashSessionFilter;
    const rows = filterId
      ? state.sessions.filter((s) => s.id === filterId)
      : state.sessions;
    const running = rows.filter((s) => formatStateLabel(s.state) === "RUNNING").length;
    const suspended = rows.filter((s) => formatStateLabel(s.state) === "SUSPENDED").length;
    el.dashFleetMeta.textContent = `${rows.length} actor${rows.length === 1 ? "" : "s"} (${running} running, ${suspended} suspended)`;

    if (rows.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 8;
      td.className = "dash-empty";
      td.textContent = "No sessions provisioned yet.";
      tr.appendChild(td);
      el.dashFleetBody.appendChild(tr);
      return;
    }

    for (const sess of rows) {
      const tr = document.createElement("tr");

      const tdSess = document.createElement("td");
      tdSess.className = "cell-sans";
      const titleDiv = document.createElement("div");
      titleDiv.textContent = sess.title || "New Session";
      const idDiv = document.createElement("div");
      idDiv.className = "dash-panel-meta";
      idDiv.textContent = sess.id;
      tdSess.appendChild(titleDiv);
      tdSess.appendChild(idDiv);
      tr.appendChild(tdSess);

      const tdActor = document.createElement("td");
      tdActor.textContent = sess.actor_name || "N/A";
      tr.appendChild(tdActor);

      const tdRuntime = document.createElement("td");
      const sessTpl =
        sess.actor_template || state.defaultTemplate || state.actorTemplate || "N/A";
      const runtimePill = document.createElement("span");
      runtimePill.className = "runtime-pill";
      runtimePill.textContent = sessTpl;
      runtimePill.title = sessTpl;
      tdRuntime.appendChild(runtimePill);
      tr.appendChild(tdRuntime);

      const tdState = document.createElement("td");
      tdState.appendChild(makeStateBadge(sess.state));
      tr.appendChild(tdState);

      const tdWorker = document.createElement("td");
      const workerPart = sess.worker_pod || sess.worker || "";
      const nodePart = sess.node || "";
      if (workerPart && nodePart && workerPart !== nodePart) {
        tdWorker.textContent = `${workerPart} (${nodePart})`;
      } else {
        tdWorker.textContent = workerPart || nodePart || "N/A";
      }
      tr.appendChild(tdWorker);

      const tdInflight = document.createElement("td");
      tdInflight.textContent = String(sess.inflight || 0);
      tr.appendChild(tdInflight);

      const tdIdle = document.createElement("td");
      if (sess.inflight > 0) {
        tdIdle.textContent = "in flight";
      } else if (
        sess.idle_seconds_remaining !== null &&
        sess.idle_seconds_remaining !== undefined
      ) {
        tdIdle.textContent = `${Math.ceil(sess.idle_seconds_remaining)}s`;
      } else {
        tdIdle.textContent = "N/A";
      }
      tr.appendChild(tdIdle);

      const tdAction = document.createElement("td");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn btn-amber btn-xs";
      btn.textContent = "Suspend";
      const canSuspend =
        (sess.inflight || 0) === 0 && formatStateLabel(sess.state) === "RUNNING";
      btn.disabled = !canSuspend;
      btn.addEventListener("click", () => {
        btn.disabled = true;
        if (typeof G.suspendSessionById === "function") {
          G.suspendSessionById(sess.id);
        }
      });
      tdAction.appendChild(btn);
      tr.appendChild(tdAction);

      el.dashFleetBody.appendChild(tr);
    }
  }

  function renderDashboardLatency() {
    el.dashLatencyKpis.replaceChildren();
    el.dashLatencyBars.replaceChildren();

    const tracesData = state.traces;
    const summary = (tracesData && tracesData.summary) || {};
    const turns =
      (tracesData && Array.isArray(tracesData.turn_traces) && tracesData.turn_traces) || [];
    el.dashLatencyMeta.textContent = `${summary.total_turns || 0} turns · ${summary.total_llm_calls || 0} LLM calls`;

    el.dashLatencyKpis.appendChild(
      makeKpiCard(
        "Avg Resume / Router",
        formatLatency(summary.avg_actor_resume_ms),
        "Cold/warm wake + Envoy"
      )
    );
    el.dashLatencyKpis.appendChild(
      makeKpiCard(
        "Avg LLM Inference",
        formatLatency(summary.avg_inference_ms),
        "Outbound llm-d HTTP"
      )
    );
    el.dashLatencyKpis.appendChild(
      makeKpiCard(
        "Avg Actor Exec",
        formatLatency(summary.avg_actor_exec_ms),
        "Agent tools & harness"
      )
    );
    el.dashLatencyKpis.appendChild(
      makeKpiCard(
        "Avg Total Turn",
        formatLatency(summary.avg_total_ms),
        `${summary.total_turns || 0} recorded`
      )
    );

    if (turns.length === 0) {
      const empty = document.createElement("div");
      empty.className = "dash-empty";
      empty.textContent =
        "No turns traced yet. Send a message in Chat to populate latency breakdowns.";
      el.dashLatencyBars.appendChild(empty);
      return;
    }

    const recent = turns.slice(0, 15);
    let maxTotalMs = 1;
    for (const t of recent) {
      if (typeof t.total_ms === "number" && t.total_ms > maxTotalMs) {
        maxTotalMs = t.total_ms;
      }
    }

    for (const t of recent) {
      const row = document.createElement("div");
      row.className = "latency-row";

      const head = document.createElement("div");
      head.className = "latency-row-head";

      const idGroup = document.createElement("span");
      idGroup.className = "latency-row-id";
      idGroup.appendChild(
        document.createTextNode(`${formatShortTime(t.created_at)} · ${t.session_id} · ${t.actor_name}`)
      );
      if (t.woke_actor) {
        const woke = document.createElement("span");
        woke.className = "wake-badge";
        woke.textContent = "WOKE";
        idGroup.appendChild(woke);
      }
      head.appendChild(idGroup);

      const totalEl = document.createElement("span");
      totalEl.className = "latency-row-total";
      totalEl.textContent = formatLatency(t.total_ms);
      head.appendChild(totalEl);
      row.appendChild(head);

      const track = document.createElement("div");
      track.className = "bar-track";

      const totalVal = typeof t.total_ms === "number" && t.total_ms > 0 ? t.total_ms : 0;
      const scaledPct =
        totalVal > 0 ? Math.max(4, Math.min(100, (totalVal / maxTotalMs) * 100)) : 4;
      const scaled = document.createElement("div");
      scaled.className = "bar-scaled";
      scaled.style.width = `${scaledPct.toFixed(1)}%`;

      const hasBreakdown =
        typeof t.turn_server_ms === "number" && Number.isFinite(t.turn_server_ms);
      if (hasBreakdown) {
        const rMs = Math.max(0, Number(t.actor_resume_ms || 0));
        const iMs = Math.max(0, Number(t.inference_ms || 0));
        const eMs = Math.max(0, Number(t.actor_exec_ms || 0));
        const denom = Math.max(0.01, rMs + iMs + eMs);

        if (rMs > 0) {
          const segR = document.createElement("div");
          segR.className = "bar-seg bar-seg-resume";
          segR.style.width = `${((rMs / denom) * 100).toFixed(2)}%`;
          segR.title = `Actor Resume / Router: ${formatLatency(rMs)}`;
          scaled.appendChild(segR);
        }
        if (iMs > 0) {
          const segI = document.createElement("div");
          segI.className = "bar-seg bar-seg-inference";
          segI.style.width = `${((iMs / denom) * 100).toFixed(2)}%`;
          segI.title = `LLM Inference: ${formatLatency(iMs)}`;
          scaled.appendChild(segI);
        }
        if (eMs > 0) {
          const segE = document.createElement("div");
          segE.className = "bar-seg bar-seg-exec";
          segE.style.width = `${((eMs / denom) * 100).toFixed(2)}%`;
          segE.title = `Actor / Tools Exec: ${formatLatency(eMs)}`;
          scaled.appendChild(segE);
        }
      } else {
        const segU = document.createElement("div");
        segU.className = "bar-seg bar-seg-untraced";
        segU.style.width = "100%";
        segU.title = "Actor trace header omitted";
        scaled.appendChild(segU);
      }

      track.appendChild(scaled);
      row.appendChild(track);

      const detail = document.createElement("div");
      detail.className = "latency-row-detail";
      if (hasBreakdown) {
        const callsStr =
          typeof t.llm_call_count === "number"
            ? ` (${t.llm_call_count} call${t.llm_call_count === 1 ? "" : "s"})`
            : "";
        detail.textContent = `Resume ${formatLatency(t.actor_resume_ms)} | llm-d ${formatLatency(t.inference_ms)}${callsStr} | Actor ${formatLatency(t.actor_exec_ms)}`;
      } else {
        detail.textContent = "Breakdown N/A (actor omitted X-Agent-Turn-Trace)";
      }
      row.appendChild(detail);

      el.dashLatencyBars.appendChild(row);
    }
  }

  function renderDashboardVllm() {
    el.dashVllmKpis.replaceChildren();
    const vllm = state.telemetry && state.telemetry.vllm;
    const summary = (state.traces && state.traces.summary) || {};

    if (vllm && vllm.pods_scraped > 0) {
      el.dashVllmMeta.textContent = `${vllm.pods_scraped} decode pod${vllm.pods_scraped === 1 ? "" : "s"} scraped`;
    } else if (vllm && vllm.error) {
      el.dashVllmMeta.textContent = `scrape error: ${vllm.error}`;
    } else {
      el.dashVllmMeta.textContent = "waiting for metrics";
    }

    const hitVal =
      vllm && vllm.prefix_cache_hit_pct !== null && vllm.prefix_cache_hit_pct !== undefined
        ? `${vllm.prefix_cache_hit_pct.toFixed(1)}%`
        : "N/A";
    const hitSub =
      vllm && vllm.pods_scraped > 0
        ? `${Math.round(vllm.prefix_cache_hits_total || 0)} / ${Math.round(vllm.prefix_cache_queries_total || 0)} queries`
        : "No pods scraped";
    el.dashVllmKpis.appendChild(makeKpiCard("HBM Prefix-Cache Hit", hitVal, hitSub));

    const offloadVal =
      vllm && vllm.pods_scraped > 0 ? formatBytes(vllm.kv_offload_total_bytes) : "N/A";
    const offloadSub =
      vllm && vllm.pods_scraped > 0
        ? `CPU->GPU ${formatBytes(vllm.kv_offload_cpu_to_gpu_bytes)} | GPU->CPU ${formatBytes(vllm.kv_offload_gpu_to_cpu_bytes)}`
        : "Host-DRAM KV offload";
    el.dashVllmKpis.appendChild(
      makeKpiCard("Host-DRAM KV Offload", offloadVal, offloadSub)
    );

    const reqsRunning =
      vllm && vllm.num_requests_running !== null && vllm.num_requests_running !== undefined
        ? String(Math.round(vllm.num_requests_running))
        : "N/A";
    const reqsWaiting =
      vllm && vllm.num_requests_waiting !== null && vllm.num_requests_waiting !== undefined
        ? String(Math.round(vllm.num_requests_waiting))
        : "N/A";
    el.dashVllmKpis.appendChild(
      makeKpiCard(
        "Active / Waiting Reqs",
        `${reqsRunning} / ${reqsWaiting}`,
        "vLLM scheduler queue"
      )
    );

    const ttftVal =
      vllm && vllm.avg_ttft_ms !== null && vllm.avg_ttft_ms !== undefined
        ? formatLatency(vllm.avg_ttft_ms)
        : "N/A";
    const e2eVal =
      vllm && vllm.avg_e2e_ms !== null && vllm.avg_e2e_ms !== undefined
        ? formatLatency(vllm.avg_e2e_ms)
        : "N/A";
    el.dashVllmKpis.appendChild(
      makeKpiCard("Avg TTFT / E2E", `${ttftVal} / ${e2eVal}`, "vLLM Prometheus histograms")
    );

    const pTok = formatOptInt(summary.total_prompt_tokens);
    const cTok = formatOptInt(summary.total_completion_tokens);
    const cachedTok = formatOptInt(summary.total_cached_tokens);
    el.dashVllmKpis.appendChild(
      makeKpiCard(
        "Traced Tokens (P / C)",
        `${pTok} / ${cTok}`,
        `Cached prompt tokens: ${cachedTok}`
      )
    );
  }

  function renderDashboardCalls() {
    el.dashCallsBody.replaceChildren();
    const calls =
      (state.traces && Array.isArray(state.traces.llm_calls) && state.traces.llm_calls) || [];
    el.dashCallsMeta.textContent = `${calls.length} recent outbound call${calls.length === 1 ? "" : "s"}`;

    if (calls.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 9;
      td.className = "dash-empty";
      td.textContent = "No outbound LLM calls traced yet.";
      tr.appendChild(td);
      el.dashCallsBody.appendChild(tr);
      return;
    }

    for (const c of calls) {
      const tr = document.createElement("tr");

      const tdTime = document.createElement("td");
      tdTime.textContent = formatShortTime(c.created_at);
      tr.appendChild(tdTime);

      const tdSess = document.createElement("td");
      tdSess.textContent = c.session_id || "N/A";
      tr.appendChild(tdSess);

      const tdActor = document.createElement("td");
      tdActor.textContent = c.actor_name || "N/A";
      tr.appendChild(tdActor);

      const tdModel = document.createElement("td");
      tdModel.textContent = c.model || "N/A";
      tr.appendChild(tdModel);

      const tdEndpoint = document.createElement("td");
      if (c.routed_endpoint) {
        tdEndpoint.textContent = c.routed_endpoint;
        if (c.target_host) tdEndpoint.title = `via ${c.target_host}`;
      } else if (c.target_host) {
        tdEndpoint.textContent = c.target_host;
      } else {
        tdEndpoint.textContent = "N/A";
      }
      tr.appendChild(tdEndpoint);

      const tdFinish = document.createElement("td");
      tdFinish.appendChild(makeFinishBadge(c.finish_reason));
      tr.appendChild(tdFinish);

      const tdDur = document.createElement("td");
      tdDur.textContent = formatLatency(c.duration_ms);
      tr.appendChild(tdDur);

      const tdTok = document.createElement("td");
      tdTok.textContent = `${formatOptInt(c.prompt_tokens)} / ${formatOptInt(c.completion_tokens)} / ${formatOptInt(c.cached_tokens)}`;
      tr.appendChild(tdTok);

      const tdReq = document.createElement("td");
      const rawId = c.request_id || "";
      if (rawId) {
        tdReq.textContent = rawId.length > 22 ? `${rawId.slice(0, 22)}...` : rawId;
        tdReq.title = rawId;
      } else {
        tdReq.textContent = "N/A";
      }
      tr.appendChild(tdReq);

      el.dashCallsBody.appendChild(tr);
    }
  }

  function renderDashboard() {
    syncDashSessionFilter();
    renderDashboardFleet();
    renderDashboardLatency();
    renderDashboardVllm();
    renderDashboardCalls();
  }

  G.renderDashboard = renderDashboard;
})();
